"""Camera-triggered recording: Equip-1 as an AV/C tape recorder target.

With DV Control (Canon XH-A1s and HV-series) or REC control on similar Sony
and Panasonic cameras, the camera sends tape-recorder commands to an external
recorder over FCP. This module makes Equip-1 that recorder:

* it adds an AV/C unit directory to the local config ROM, so the camera sees
  an AV/C device;
* it listens on the local FCP_COMMAND register (shared with dvgrab/dvcont,
  which juju allows for FCP only) and answers in the controller's
  FCP_RESPONSE register via the controller's own /dev/fwN;
* RECORD and STOP become daemon start/stop callbacks; status polls are
  answered from the daemon's state snapshot.

Everything runs on one dedicated OS thread with its own fds. It never touches
DvSource or the recording sink: commands reach the daemon the same way a UI
button press does, and the response is sent before the command is acted on.

The config ROM entry lives and dies with the local fd: closing it (stop(), a
crash, process exit) removes the unit directory, so Equip-1 never advertises a
recorder nobody is listening for. Adding or removing it causes a bus reset,
which the kernel runs later from a work item (up to ~2 s after the last
reset). So every add or remove happens in start(), stop() or retry_setup(),
which the daemon calls with its lock held and only while not recording, and
each of them returns only once that bus reset has happened. The listener
thread itself never adds or removes the unit.
"""

from __future__ import annotations

import os
import select
import threading
import time
from collections import deque
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import Any, Callable, Protocol

from . import fwcdev
from .avc import (
    ACTION_RECORD,
    ACTION_STOP,
    TapeRecorderTarget,
    TargetStatus,
    describe_state,
    format_frame,
    node_is_broadcast,
)
from .logging import log

RETRY_SECONDS = 5.0
POLL_TIMEOUT_SECONDS = 0.25
# br_work requeues a reset by 2 s when the last one was recent; allow for that
# plus one more reset from a camera hotplug in between.
RESET_TIMEOUT_SECONDS = 4.5
RESCAN_SECONDS = 2.0
FRAME_LOG_SIZE = 64


class TriggerDevice(Protocol):
    path: str
    node_id: int
    local_node_id: int
    generation: int

    @property
    def is_local(self) -> bool: ...
    @property
    def name(self) -> str: ...
    def fileno(self) -> int: ...
    def get_info(self) -> Any: ...
    def apply_bus_reset(self, event: Any) -> None: ...
    def allocate_fcp_command(self) -> int: ...
    def add_descriptor(self, quadlets: list[int]) -> int: ...
    def send_write(self, offset: int, payload: bytes, generation: int) -> None: ...
    def release_request(self, handle: int) -> None: ...
    def read_event(self) -> Any: ...
    def close(self) -> None: ...


class CdevBackend:
    """Real /dev/fw* access. Tests swap in a scripted fake."""

    def __init__(self, pattern: str = "/dev/fw*", sysfs_root: str = "/sys/bus/firewire/devices"):
        self.pattern = pattern
        self.sysfs_root = sysfs_root

    def device_paths(self) -> list[str]:
        return fwcdev.device_paths(self.pattern)

    def open(self, path: str) -> TriggerDevice:
        return fwcdev.FwCdevDevice.open(path)

    def guid(self, device: TriggerDevice) -> int | None:
        return fwcdev.sysfs_guid(device.name, self.sysfs_root)

    def wait(self, devices: list[TriggerDevice], timeout: float) -> list[TriggerDevice]:
        if not devices:
            time.sleep(timeout)
            return []
        poller = select.poll()
        by_fd = {}
        for device in devices:
            by_fd[device.fileno()] = device
            poller.register(device.fileno(), select.POLLIN | select.POLLERR | select.POLLHUP)
        try:
            ready = poller.poll(timeout * 1000)
        except InterruptedError:
            return []
        return [by_fd[fd] for fd, _ in ready if fd in by_fd]


@dataclass
class TriggerSnapshot:
    active: bool = False
    status: str = "off"
    local_node: str | None = None
    controller: str | None = None
    last_command: str | None = None
    last_command_at: str | None = None
    reported_state: str | None = None
    error: str | None = None
    frames: list[str] = field(default_factory=list)


class CameraRecTrigger:
    def __init__(
        self,
        on_command: Callable[[str], Any],
        *,
        backend: Any | None = None,
        allow_local: bool | None = None,
        clock: Callable[[], float] = time.monotonic,
    ):
        if allow_local is None:
            allow_local = os.environ.get("EQUIP1_CAMERA_REC_TRIGGER_ALLOW_LOCAL", "0").strip().lower() in {"1", "true", "yes", "on"}
        self.on_command = on_command
        self.backend = backend or CdevBackend()
        self.clock = clock
        self.reset_timeout = RESET_TIMEOUT_SECONDS
        self.target = TapeRecorderTarget(allow_local=allow_local)
        self._status = TargetStatus()
        self._company_id = 0
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._local: TriggerDevice | None = None
        self._remotes: dict[str, TriggerDevice] = {}
        self._last_rescan = 0.0
        self._last_setup_attempt = -RETRY_SECONDS
        self._last_setup_error: str | None = None
        self._frames: deque[str] = deque(maxlen=FRAME_LOG_SIZE)
        self._snapshot = TriggerSnapshot()

    # ---- daemon-facing API --------------------------------------------

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def update_status(self, status: TargetStatus) -> None:
        # Reference swap: the listener thread reads whichever snapshot is
        # current when a frame arrives. The company_id comes from our GUID.
        self._status = replace(status, company_id=self._company_id)

    @property
    def needs_setup(self) -> bool:
        """Running but not advertised, and the retry interval has passed."""

        return self.running and self._local is None and self.clock() - self._last_setup_attempt >= RETRY_SECONDS

    def start(self) -> bool:
        """Advertise the AV/C unit and start listening. Returns True if live.

        Setup runs synchronously and returns after the bus reset from the new
        config ROM, so a caller holding the daemon lock knows no recording or
        dvgrab start overlaps it. If no FireWire controller is present yet,
        the daemon retries through retry_setup().
        """

        if self.running:
            return self._local is not None
        self._stop_event.clear()
        with self._lock:
            self._snapshot = TriggerSnapshot(status="starting")
        self._try_setup(force=True)
        self._thread = threading.Thread(target=self._run, name="fw-avc-target", daemon=True)
        self._thread.start()
        return self._local is not None

    def retry_setup(self) -> bool:
        """Retry advertising after a failed or lost setup; True once live.

        Only the daemon calls this, with its lock held and while not
        recording, for the same bus-reset reason as start().
        """

        if self.needs_setup:
            self._try_setup()
        return self._local is not None

    def stop(self) -> None:
        """Stop listening and remove the unit; returns after its bus reset."""

        self._stop_event.set()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=2.0)
        self._close_all(wait_reset=True)
        self._thread = None
        with self._lock:
            self._snapshot = TriggerSnapshot(frames=list(self._frames))

    def intent_failed(self, message: str) -> None:
        """The daemon could not act on the camera's REC: report the truth."""

        self.target.intent_failed()
        with self._lock:
            self._snapshot.error = message

    def snapshot(self) -> TriggerSnapshot:
        with self._lock:
            snap = replace(self._snapshot, frames=list(self._frames))
        if snap.active:
            snap.reported_state = describe_state(self.target.transport_state(self._status, self.clock()))
        return snap

    # ---- thread -------------------------------------------------------

    def _run(self) -> None:
        while not self._stop_event.is_set():
            try:
                self.step(POLL_TIMEOUT_SECONDS)
            except Exception as exc:  # keep the listener alive; never crash the daemon
                # Keep the local fd (and the unit) as they are: closing it
                # would reset the bus, maybe mid-recording. Remote fds are
                # reopened by the next rescan.
                log(f"camera REC trigger loop error: {exc}", level="warning")
                self._set_error(str(exc))
                self._close_remotes()
                self._stop_event.wait(1.0)
        # stop() closes the local fd and waits for the bus reset that causes.
        self._close_remotes()

    def step(self, timeout: float = 0.0) -> None:
        """One loop iteration; public so tests can drive it without a thread."""

        if self._local is None:
            # Not advertised: the daemon retries setup under its lock.
            if timeout:
                self._stop_event.wait(timeout)
            return
        now = self.clock()
        if now - self._last_rescan >= RESCAN_SECONDS:
            self._rescan_remotes()
        devices = [self._local, *self._remotes.values()]
        for device in self.backend.wait(devices, timeout):
            self._drain(device)
        self._flush_notifications()

    def _try_setup(self, force: bool = False) -> None:
        now = self.clock()
        if not force and now - self._last_setup_attempt < RETRY_SECONDS:
            return
        self._last_setup_attempt = now
        if self._status.recording:
            # The descriptor forces a bus reset; never add it mid-recording.
            self._set_status("waiting", "waiting for recording to stop before advertising")
            return
        local = None
        open_error: str | None = None
        try:
            for path in self.backend.device_paths():
                try:
                    device = self.backend.open(path)
                except OSError as exc:
                    # Permission denied or busy must not read as "no node".
                    open_error = f"cannot open {path}: {exc.strerror or exc}"
                    continue
                if device.is_local and local is None:
                    local = device
                else:
                    device.close()
            if local is None:
                self._setup_failed(open_error or "no local FireWire node (/dev/fw*)")
                return
            # Listen first, then advertise: dvgrab queries us as soon as the
            # bus reset from the new ROM finishes.
            local.allocate_fcp_command()
            # Settle the generation so only a reset after the descriptor counts.
            self._discard_events(local)
            local.get_info()
            before = local.generation
            local.add_descriptor(fwcdev.avc_unit_directory())
            if not self._await_bus_reset(local, before):
                log(f"camera REC trigger: no bus reset within {self.reset_timeout:.1f} s of advertising", level="warning")
        except OSError as exc:
            if local is not None:
                local.close()
            self._setup_failed(f"FireWire setup failed: {exc}")
            return
        self._last_setup_error = None
        # Open the controllers before the listener thread sees the local fd.
        self._rescan_remotes(local_path=local.path)
        self._local = local
        guid = self.backend.guid(local)
        # UNIT INFO company_ID: Equip-1 has no OUI of its own, so report the
        # OUI of the FireWire controller's GUID (top 24 bits).
        self._company_id = (guid >> 40) & 0xFFFFFF if guid else 0
        self._status = replace(self._status, company_id=self._company_id)
        with self._lock:
            self._snapshot.active = True
            self._snapshot.status = "listening"
            self._snapshot.local_node = f"{local.name} node 0x{local.node_id:04X}"
            self._snapshot.error = None
        log(f"camera REC trigger listening on {local.path} (AV/C tape recorder unit advertised)")

    def _setup_failed(self, message: str) -> None:
        self._set_status("error", message)
        if message != self._last_setup_error:
            # Once per distinct cause, not every retry.
            log(f"camera REC trigger setup failed: {message}", level="warning")
            self._last_setup_error = message

    def _discard_events(self, device: TriggerDevice) -> None:
        # Before the unit is advertised nothing is addressed to us as a
        # recorder: apply resets, release requests, drop the rest.
        for _ in range(256):
            event = device.read_event()
            if event is None:
                return
            if isinstance(event, fwcdev.BusResetEvent):
                device.apply_bus_reset(event)
            elif isinstance(event, fwcdev.RequestEvent):
                try:
                    device.release_request(event.handle)
                except OSError:
                    pass
                if event.offset == fwcdev.FCP_COMMAND_OFFSET:
                    self._record_frame("drop", event.source_node_id, event.data, "not advertised yet")

    def _await_bus_reset(self, device: TriggerDevice, after_generation: int) -> bool:
        """Block until ``device`` reports a generation newer than the given one."""

        # Wall clock, not self.clock: the timeout must hold with a test clock.
        deadline = time.monotonic() + self.reset_timeout
        while device.generation <= after_generation:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            if self.backend.wait([device], min(remaining, POLL_TIMEOUT_SECONDS)):
                self._discard_events(device)
        return True

    def _await_unit_removed(self, path: str, after_generation: int) -> None:
        # The local fd is closed, so watch the reset on a fresh client.
        try:
            probe = self.backend.open(path)
        except OSError as exc:
            log(f"camera REC trigger: cannot reopen {path} to wait for the bus reset: {exc}", level="debug")
            return
        try:
            if not self._await_bus_reset(probe, after_generation):
                log(f"camera REC trigger: no bus reset within {self.reset_timeout:.1f} s of removing the unit", level="warning")
        except OSError as exc:
            log(f"camera REC trigger: bus reset wait failed: {exc}", level="debug")
        finally:
            probe.close()

    def _rescan_remotes(self, local_path: str | None = None) -> None:
        self._last_rescan = self.clock()
        if local_path is None and self._local is not None:
            local_path = self._local.path
        try:
            paths = set(self.backend.device_paths())
        except OSError:
            return
        for path in list(self._remotes):
            if path not in paths:
                self._remotes.pop(path).close()
        for path in sorted(paths):
            if path in self._remotes or path == local_path:
                continue
            try:
                device = self.backend.open(path)
            except OSError:
                continue
            if device.is_local:
                device.close()
                continue
            self._remotes[path] = device

    def _drain(self, device: TriggerDevice) -> None:
        for _ in range(64):
            try:
                event = device.read_event()
            except OSError as exc:
                self._device_lost(device, exc)
                return
            if event is None:
                return
            self._handle_event(device, event)

    def _handle_event(self, device: TriggerDevice, event: Any) -> None:
        if isinstance(event, fwcdev.BusResetEvent):
            device.apply_bus_reset(event)
            if device is self._local:
                self.target.bus_reset()
                log(f"camera REC trigger bus reset generation={event.generation} local=0x{event.local_node_id:04X}", level="debug")
            return
        if isinstance(event, fwcdev.ResponseEvent):
            if event.rcode != fwcdev.RCODE_COMPLETE:
                log(f"camera REC trigger response write rcode=0x{event.rcode:02X}", level="debug")
            return
        if isinstance(event, fwcdev.RequestEvent):
            self._handle_request(device, event)

    def _handle_request(self, device: TriggerDevice, event: fwcdev.RequestEvent) -> None:
        # Release the kernel's copy first; for FCP the 1394 write response has
        # already been sent by the core.
        try:
            device.release_request(event.handle)
        except OSError:
            pass
        if event.offset != fwcdev.FCP_COMMAND_OFFSET:
            return
        local = self._local
        if local is None:
            return
        if local.generation >= 0 and event.generation < local.generation:
            self._record_frame("drop", event.source_node_id, event.data, "stale generation")
            return
        now = self.clock()
        status = self._status
        reply = self.target.handle(
            event.data,
            status=status,
            now=now,
            source_node=event.source_node_id,
            local_node=local.local_node_id,
            broadcast=node_is_broadcast(event.destination_node_id),
        )
        self._record_frame("rx", event.source_node_id, event.data, reply.note)
        if reply.response is not None:
            self._send(event.source_node_id, event.generation, reply.response)
        if reply.action is not None:
            self._dispatch(reply.action, event.source_node_id)

    def _send(self, node_id: int, generation: int, payload: bytes) -> None:
        device = self._device_for_node(node_id, generation)
        if device is None:
            self._record_frame("drop", node_id, payload, "no /dev/fw* for controller")
            return
        try:
            device.send_write(fwcdev.FCP_RESPONSE_OFFSET, payload, generation)
            self._record_frame("tx", node_id, payload, None)
        except OSError as exc:
            self._record_frame("drop", node_id, payload, f"send failed: {exc}")

    def _device_for_node(self, node_id: int, generation: int) -> TriggerDevice | None:
        local = self._local
        if local is not None and node_id == local.local_node_id:
            return local
        for refresh in (False, True):
            if refresh:
                # The controller may have just appeared (or node ids moved
                # with a bus reset whose event we have not read yet).
                self._rescan_remotes()
                for remote in list(self._remotes.values()):
                    try:
                        remote.get_info()
                    except OSError as exc:
                        self._device_lost(remote, exc)
            for remote in self._remotes.values():
                if remote.node_id == node_id:
                    return remote
        return None

    def _dispatch(self, action: str, node_id: int) -> None:
        stamp = datetime.now(timezone.utc).isoformat()
        controller = self._controller_label(node_id)
        with self._lock:
            self._snapshot.last_command = action
            self._snapshot.last_command_at = stamp
            self._snapshot.controller = controller
            self._snapshot.error = None
        log(f"camera REC trigger: {controller} sent {'RECORD' if action == ACTION_RECORD else 'STOP'}")
        try:
            self.on_command(action)
        except Exception as exc:
            self.target.intent_failed()
            self._set_error(f"{action} failed: {exc}")

    def _controller_label(self, node_id: int) -> str:
        for remote in self._remotes.values():
            if remote.node_id == node_id:
                guid = self.backend.guid(remote)
                return f"0x{guid:016x}" if guid else remote.name
        return f"node 0x{node_id:04X}"

    def _flush_notifications(self) -> None:
        if not self.target.pending_notifies:
            return
        local = self._local
        if local is None:
            return
        for node_id, payload in self.target.poll_notifications(self._status, self.clock()):
            self._send(node_id, local.generation, payload)

    def _record_frame(self, direction: str, node_id: int, data: bytes, note: str | None) -> None:
        line = f"{direction} 0x{node_id:04X} {format_frame(data)}" + (f" ({note})" if note else "")
        self._frames.append(f"{datetime.now(timezone.utc).strftime('%H:%M:%S.%f')[:-3]} {line}")
        log(f"camera REC trigger {line}", level="debug")

    def _device_lost(self, device: TriggerDevice, exc: Exception) -> None:
        if device is self._local:
            log(f"camera REC trigger lost local node: {exc}", level="warning")
            self._close_all()
            self._set_status("error", f"local FireWire node lost: {exc}")
            return
        self._remotes.pop(device.path, None)
        device.close()

    def _close_remotes(self) -> None:
        remotes = list(self._remotes.values())
        self._remotes.clear()
        for remote in remotes:
            remote.close()

    def _close_all(self, wait_reset: bool = False) -> None:
        self._close_remotes()
        local, self._local = self._local, None
        if local is not None:
            before: int | None = None
            if wait_reset:
                try:
                    local.get_info()
                    before = local.generation
                except OSError:
                    before = None
            # Closing the fd removes the unit directory (and its bus reset).
            local.close()
            if before is not None:
                self._await_unit_removed(local.path, before)
        with self._lock:
            self._snapshot.active = False

    def _set_status(self, status: str, error: str | None) -> None:
        with self._lock:
            self._snapshot.status = status
            self._snapshot.error = error
            self._snapshot.active = self._local is not None

    def _set_error(self, message: str) -> None:
        with self._lock:
            self._snapshot.error = message
