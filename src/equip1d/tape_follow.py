"""Follow the camera's tape REC: start/stop Equip-1 with the camera's tape.

Cameras such as the Sony VX2000 never send a record command over FireWire,
but every AV/C camcorder with a tape transport answers the tape recorder
subunit's TRANSPORT STATE query (opcode 0xD0, operand 0x7F). The answer's
opcode/operand is the current transport mode: RECORD 0xC2 with 0x75 (record)
or 0x7D (record pause), PLAY 0xC3, WIND 0xC4 (0x60 = stop), LOAD MEDIUM 0xC1.

Three layers, so the logic is testable without a bus:

* pure AV/C helpers: the two 4-byte command frames we send and the parser for
  what comes back;
* ``TapeFollower``: a pure state machine. Tape states go in, ``"start"`` /
  ``"stop"`` decisions come out. It debounces, is edge-triggered, and only
  stops recordings it started itself;
* ``TapeWatcher``: one OS thread with one persistent /dev/fw* fd on the
  camera. It arms an AV/C NOTIFY on TRANSPORT STATE (the camera answers
  INTERIM with the current mode and later CHANGED once the mode changes; we
  then re-arm). If the camera answers NOTIFY with NOT IMPLEMENTED/REJECTED or
  not at all, it falls back to a STATUS poll at ``poll_interval``. It only
  ever sends these two status-type queries (async FCP writes): no CONTROL
  command, no isochronous traffic, nothing that changes the camera.

The watcher never touches DvSource or the recording sink. Its tape states
reach the daemon through ``on_sample`` (called on the watcher thread), which
hands them to the event loop; the daemon calls start_recording /
stop_recording just like a UI button press.
"""

from __future__ import annotations

import os
import select
import threading
import time
from dataclasses import dataclass, replace
from typing import Any, Callable, Protocol

from . import fwcdev
from .logging import log

# ---- AV/C frames ------------------------------------------------------------

CTYPE_STATUS = 0x01
CTYPE_NOTIFY = 0x03

RESPONSE_NOT_IMPLEMENTED = 0x08
RESPONSE_ACCEPTED = 0x09
RESPONSE_REJECTED = 0x0A
RESPONSE_IN_TRANSITION = 0x0B
RESPONSE_STABLE = 0x0C
RESPONSE_CHANGED = 0x0D
RESPONSE_INTERIM = 0x0F

RESPONSE_NAMES = {
    RESPONSE_NOT_IMPLEMENTED: "NOT IMPLEMENTED",
    RESPONSE_ACCEPTED: "ACCEPTED",
    RESPONSE_REJECTED: "REJECTED",
    RESPONSE_IN_TRANSITION: "IN TRANSITION",
    RESPONSE_STABLE: "STABLE",
    RESPONSE_CHANGED: "CHANGED",
    RESPONSE_INTERIM: "INTERIM",
}

TAPE_RECORDER_0 = 0x20  # subunit_type 4 (tape recorder/player) << 3 | id 0
OP_TRANSPORT_STATE = 0xD0
OPERAND_QUERY = 0x7F

OP_LOAD_MEDIUM = 0xC1
OP_RECORD = 0xC2
OP_PLAY = 0xC3
OP_WIND = 0xC4
TRANSPORT_MODE_OPCODES = (OP_LOAD_MEDIUM, OP_RECORD, OP_PLAY, OP_WIND)

RECORD_PAUSE = 0x7D
WIND_STOP = 0x60

STATUS_FRAME = bytes((CTYPE_STATUS, TAPE_RECORDER_0, OP_TRANSPORT_STATE, OPERAND_QUERY))
NOTIFY_FRAME = bytes((CTYPE_NOTIFY, TAPE_RECORDER_0, OP_TRANSPORT_STATE, OPERAND_QUERY))

# ---- tape states ------------------------------------------------------------

TAPE_RECORD = "record"
TAPE_RECORD_PAUSE = "record_pause"
TAPE_PLAY = "play"
TAPE_WIND = "wind"
TAPE_STOP = "stop"
TAPE_LOAD_MEDIUM = "load_medium"
TAPE_NO_CAMERA = "no_camera"
TAPE_UNKNOWN = "unknown"  # no answer, NOT IMPLEMENTED, REJECTED, IN TRANSITION

START = "start"
STOP = "stop"


def tape_state_for_mode(opcode: int, operand: int) -> str:
    if opcode == OP_RECORD:
        # libavc1394 and dvgrab's -record-start treat every RECORD operand
        # except RECORD PAUSE as recording; so do we.
        return TAPE_RECORD_PAUSE if operand == RECORD_PAUSE else TAPE_RECORD
    if opcode == OP_PLAY:
        return TAPE_PLAY
    if opcode == OP_WIND:
        return TAPE_STOP if operand == WIND_STOP else TAPE_WIND
    if opcode == OP_LOAD_MEDIUM:
        return TAPE_LOAD_MEDIUM
    return TAPE_UNKNOWN


def tape_is_recording(tape_state: str) -> bool | None:
    """True/False for a definite answer, None when it says nothing."""

    if tape_state == TAPE_RECORD:
        return True
    if tape_state == TAPE_UNKNOWN:
        return None
    return False


@dataclass(frozen=True)
class AvcResponse:
    code: int
    subunit: int
    opcode: int
    operand: int

    @property
    def name(self) -> str:
        return RESPONSE_NAMES.get(self.code, f"0x{self.code:02X}")

    @property
    def is_transport_mode(self) -> bool:
        return self.opcode in TRANSPORT_MODE_OPCODES

    @property
    def tape_state(self) -> str:
        if self.code in (RESPONSE_STABLE, RESPONSE_INTERIM, RESPONSE_CHANGED) and self.is_transport_mode:
            return tape_state_for_mode(self.opcode, self.operand)
        return TAPE_UNKNOWN

    @property
    def refused(self) -> bool:
        # NOT IMPLEMENTED / REJECTED echo our TRANSPORT STATE opcode.
        return self.code in (RESPONSE_NOT_IMPLEMENTED, RESPONSE_REJECTED)


def parse_response(data: bytes) -> AvcResponse | None:
    """Parse an AV/C response frame (FCP payload, wire byte order)."""

    if len(data) < 4 or data[0] >> 4 != 0:  # CTS 0 = AV/C
        return None
    return AvcResponse(code=data[0] & 0x0F, subunit=data[1], opcode=data[2], operand=data[3])


def describe_response(response: AvcResponse) -> str:
    return f"{response.name} {response.subunit:02X} {response.opcode:02X} {response.operand:02X}"


# ---- pure state machine -------------------------------------------------------


class TapeFollower:
    """Turns a stream of tape states into start/stop decisions.

    * Debounce: a new tape state only counts after ``debounce`` consecutive
      definite answers agree. ``unknown`` answers (errors, timeouts, NOT
      IMPLEMENTED) neither count nor reset the count, so one failed query
      never stops a take.
    * Edge-triggered: only the tape *entering* record starts a recording.
      If a recording ends some other way while the tape keeps recording (UI
      stop, write failure, storage full) it is not restarted until the tape
      leaves record and comes back (dvgrab -record-start's re-arm lesson).
    * Ownership: only a recording this follower started is stopped when the
      tape leaves record (stop, record pause, play, wind, camera gone). A
      recording started from the UI/OLED, or one already running when the
      tape went into record, is left alone.
    """

    def __init__(self, debounce: int = 2):
        self.debounce = max(1, int(debounce))
        self.reset()

    def reset(self) -> None:
        self.tape_recording: bool | None = None  # debounced
        self.owned_filename: str | None = None
        self._pending: bool | None = None
        self._count = 0
        self._start_requested = False

    @property
    def following(self) -> bool:
        return self.owned_filename is not None

    def observe(self, tape_state: str, *, recording_active: bool, recording_filename: str | None = None) -> str | None:
        if self.owned_filename is not None and (not recording_active or recording_filename != self.owned_filename):
            # Our recording ended (UI stop, failure) or was replaced.
            self.owned_filename = None

        value = tape_is_recording(tape_state)
        if value is None:
            return None
        if value == self.tape_recording:
            self._pending, self._count = None, 0
            return None
        if value == self._pending:
            self._count += 1
        else:
            self._pending, self._count = value, 1
        if self._count < self.debounce:
            return None

        self.tape_recording = value
        self._pending, self._count = None, 0
        if value:
            if recording_active:
                return None  # someone else's recording: follow it, don't own it
            self._start_requested = True
            return START
        if self.owned_filename is not None and recording_active and recording_filename == self.owned_filename:
            return STOP
        return None

    def started(self, filename: str | None) -> None:
        self._start_requested = False
        self.owned_filename = filename

    def start_failed(self) -> None:
        self._start_requested = False
        self.owned_filename = None

    def stopped(self) -> None:
        self.owned_filename = None


# ---- FireWire backend -----------------------------------------------------------

FCP_RESPONSE_END = fwcdev.FCP_RESPONSE_OFFSET + fwcdev.FCP_COMMAND_LENGTH
AVC_UNIT_SPECIFIER = "0x00a02d"


class TapeDevice(Protocol):
    path: str
    node_id: int
    generation: int

    def fileno(self) -> int: ...
    def send_command(self, frame: bytes) -> None: ...
    def read_event(self) -> Any: ...
    def release_request(self, handle: int) -> None: ...
    def apply_bus_reset(self, event: Any) -> None: ...
    def close(self) -> None: ...


class CdevTapeDevice:
    """The camera's /dev/fwN plus our share of the FCP_RESPONSE register.

    The fd addresses the camera, so SEND_REQUEST goes to its FCP_COMMAND
    register. The FCP response region is allocated on our own card; juju lets
    every client share the FCP registers (dvgrab, dvcont and the DV Control
    trigger do too), and each one sees every frame written there, so frames
    are filtered by source node and opcode.
    """

    def __init__(self, device: fwcdev.FwCdevDevice):
        self.device = device
        self.path = device.path

    @property
    def node_id(self) -> int:
        return self.device.node_id

    @property
    def generation(self) -> int:
        return self.device.generation

    @classmethod
    def open(cls, path: str) -> "CdevTapeDevice | None":
        import fcntl

        device = fwcdev.FwCdevDevice.open(path)
        if device.is_local:
            device.close()
            return None
        try:
            arg = fwcdev.pack_allocate(fwcdev.FCP_RESPONSE_OFFSET, fwcdev.FCP_COMMAND_LENGTH, FCP_RESPONSE_END)
            fcntl.ioctl(device.fd, fwcdev.FW_CDEV_IOC_ALLOCATE, arg, True)
        except OSError:
            device.close()
            raise
        return cls(device)

    def fileno(self) -> int:
        return self.device.fileno()

    def send_command(self, frame: bytes) -> None:
        self.device.send_write(fwcdev.FCP_COMMAND_OFFSET, frame, self.device.generation)

    def read_event(self) -> Any:
        return self.device.read_event()

    def release_request(self, handle: int) -> None:
        self.device.release_request(handle)

    def apply_bus_reset(self, event: Any) -> None:
        self.device.apply_bus_reset(event)

    def close(self) -> None:
        self.device.close()


class CdevTapeBackend:
    """Finds the camera among /dev/fw* and waits on fds. Tests use a fake."""

    def __init__(self, pattern: str = "/dev/fw*", sysfs_root: str = "/sys/bus/firewire/devices"):
        self.pattern = pattern
        self.sysfs_root = sysfs_root

    def _has_avc_unit(self, path: str) -> bool:
        try:
            with open(os.path.join(self.sysfs_root, os.path.basename(path), "units"), encoding="utf-8") as handle:
                units = handle.read().lower()
        except OSError:
            return True  # no sysfs: let GET_INFO decide
        return AVC_UNIT_SPECIFIER in units

    def open_camera(self) -> TapeDevice | None:
        for path in fwcdev.device_paths(self.pattern):
            if not self._has_avc_unit(path):
                continue
            try:
                device = CdevTapeDevice.open(path)
            except OSError:
                continue
            if device is not None:
                return device
        return None

    def wait(self, device: TapeDevice | None, timeout: float, wake_fd: int) -> None:
        poller = select.poll()
        poller.register(wake_fd, select.POLLIN)
        if device is not None:
            poller.register(device.fileno(), select.POLLIN | select.POLLERR | select.POLLHUP)
        try:
            poller.poll(max(0.0, timeout) * 1000)
        except InterruptedError:
            pass


# ---- watcher thread ---------------------------------------------------------

POLL_INTERVAL_DEFAULT = 0.25
REPLY_TIMEOUT = 0.3  # AV/C targets must answer within 100 ms (or INTERIM)
VERIFY_INTERVAL = 2.0
IDLE_BACKOFF = 1.0
ERROR_BACKOFF = 1.0
MAX_ERRORS = 3
NOTIFY_MAX_FAILURES = 2
NOTIFY_MAX_MISMATCHES = 2

STATUS_OFF = "off"
STATUS_NO_CAMERA = "no_camera"
STATUS_NOTIFY = "notify"
STATUS_POLL = "poll"
STATUS_UNSUPPORTED = "unsupported"
STATUS_ERROR = "error"


@dataclass(frozen=True)
class TapeWatchSnapshot:
    running: bool = False
    status: str = STATUS_OFF
    tape_state: str | None = None
    device: str | None = None
    transactions: int = 0
    detail: str | None = None


class _Aborted(Exception):
    pass


class TapeWatcher:
    def __init__(
        self,
        on_sample: Callable[[str], Any],
        *,
        backend: Any | None = None,
        poll_interval: float = POLL_INTERVAL_DEFAULT,
        use_notify: bool = True,
        reply_timeout: float = REPLY_TIMEOUT,
        verify_interval: float = VERIFY_INTERVAL,
        idle_backoff: float = IDLE_BACKOFF,
        error_backoff: float = ERROR_BACKOFF,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.on_sample = on_sample
        self.backend = backend or CdevTapeBackend()
        self.poll_interval = max(0.05, float(poll_interval))
        self.use_notify = use_notify
        self.reply_timeout = reply_timeout
        self.verify_interval = verify_interval
        self.idle_backoff = idle_backoff
        self.error_backoff = error_backoff
        self.clock = clock
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._wake_r = -1
        self._wake_w = -1
        self._lock = threading.Lock()
        self._snapshot = TapeWatchSnapshot()
        self._device: TapeDevice | None = None
        self._reset_connection()

    # ---- daemon-facing API ------------------------------------------------

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def snapshot(self) -> TapeWatchSnapshot:
        with self._lock:
            return replace(self._snapshot, running=self.running)

    def start(self) -> None:
        if self.running:
            return
        self._stop.clear()
        self._wake_r, self._wake_w = os.pipe()
        self._set(status=STATUS_NO_CAMERA, tape_state=None, device=None, detail=None)
        self._thread = threading.Thread(target=self._run, name="tape-follow", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 2.0) -> None:
        thread = self._thread
        if thread is None:
            return
        self._stop.set()
        try:
            os.write(self._wake_w, b"x")
        except OSError:
            pass
        thread.join(timeout)
        self._thread = None
        for fd in (self._wake_r, self._wake_w):
            try:
                os.close(fd)
            except OSError:
                pass
        self._wake_r = self._wake_w = -1
        self._set(status=STATUS_OFF, tape_state=None, device=None, detail=None)

    # ---- thread ---------------------------------------------------------

    def _reset_connection(self) -> None:
        self._mode = STATUS_NOTIFY if self.use_notify else STATUS_POLL
        self._armed = False
        self._notify_state: str | None = None
        self._notify_failures = 0
        self._mismatches = 0
        self._errors = 0
        self._next_verify = 0.0

    def _set(self, **changes: Any) -> None:
        with self._lock:
            self._snapshot = replace(self._snapshot, **changes)

    def _emit(self, tape_state: str) -> None:
        self._set(tape_state=tape_state)
        if tape_state == TAPE_UNKNOWN:
            return
        try:
            self.on_sample(tape_state)
        except Exception as exc:  # never let the daemon side kill the thread
            log(f"tape follow: sample handler failed: {exc}", level="warning")

    def _run(self) -> None:
        while not self._stop.is_set():
            if self._device is None:
                try:
                    self._device = self.backend.open_camera()
                except OSError as exc:
                    self._device = None
                    self._set(detail=f"open failed: {exc}")
                if self._device is None:
                    self._set(status=STATUS_NO_CAMERA, device=None)
                    self._emit(TAPE_NO_CAMERA)
                    self._sleep(self.idle_backoff)
                    continue
                self._reset_connection()
                self._set(status=self._mode, device=self._device.path, detail=None)
                log(f"tape follow: watching {self._device.path} ({self._mode})")
            try:
                if self._mode == STATUS_NOTIFY:
                    self._notify_step()
                else:
                    self._poll_step()
                if self._errors >= MAX_ERRORS:
                    self._drop_device(f"{self._errors} failed queries")
                    self._sleep(self.error_backoff)
            except _Aborted:
                pass
            except OSError as exc:  # unplugged (ENODEV), ioctl refused, ...
                self._drop_device(str(exc))
                self._sleep(self.error_backoff)
        self._drop_device(None)

    def _drop_device(self, reason: str | None) -> None:
        if self._device is not None:
            if reason:
                log(f"tape follow: closing {self._device.path}: {reason}", level="warning")
            self._device.close()
            self._device = None
        if reason:
            self._set(status=STATUS_ERROR, detail=reason, tape_state=TAPE_UNKNOWN)

    def _sleep(self, seconds: float) -> None:
        if self._stop.is_set():
            return
        self.backend.wait(None, seconds, self._wake_r)

    def _next_event(self, deadline: float) -> Any:
        """Next fd event, or None at the deadline. Sleeps in poll(), never spins."""

        device = self._device
        while not self._stop.is_set():
            event = device.read_event()
            if event is not None:
                return event
            remaining = deadline - self.clock()
            if remaining <= 0:
                return None
            self.backend.wait(device, remaining, self._wake_r)
        raise _Aborted()

    def _frame_from(self, event: Any) -> AvcResponse | None:
        """Handle one event; return an AV/C response meant for us, if any."""

        device = self._device
        if isinstance(event, fwcdev.BusResetEvent):
            device.apply_bus_reset(event)
            self._armed = False  # a bus reset cancels pending NOTIFYs
            return None
        if isinstance(event, fwcdev.ResponseEvent):
            if event.rcode != fwcdev.RCODE_COMPLETE:
                self._errors += 1
                self._set(detail=f"FCP write rcode 0x{event.rcode:02X}")
            return None
        if isinstance(event, fwcdev.RequestEvent):
            device.release_request(event.handle)
            if not fwcdev.FCP_RESPONSE_OFFSET <= event.offset < FCP_RESPONSE_END:
                return None
            if event.source_node_id != device.node_id:
                return None
            response = parse_response(event.data)
            if response is None or response.subunit != TAPE_RECORDER_0:
                return None
            if response.code == RESPONSE_CHANGED and response.is_transport_mode:
                # The NOTIFY fired (so this camera's NOTIFY works): report
                # and re-arm.
                self._armed = False
                self._mismatches = 0
                self._notify_state = response.tape_state
                self._emit(response.tape_state)
                return None
            return response
        return None

    def _transact(self, frame: bytes) -> AvcResponse | None:
        """Send one query and wait for its answer; None on timeout."""

        notify = frame[0] == CTYPE_NOTIFY
        self._device.send_command(frame)
        with self._lock:
            self._snapshot = replace(self._snapshot, transactions=self._snapshot.transactions + 1)
        deadline = self.clock() + self.reply_timeout
        while True:
            event = self._next_event(deadline)
            if event is None:
                return None
            response = self._frame_from(event)
            if response is None:
                continue
            if response.refused and response.opcode == OP_TRANSPORT_STATE:
                return response
            if response.code == RESPONSE_IN_TRANSITION:
                return response
            if notify and response.code in (RESPONSE_INTERIM, RESPONSE_STABLE) and response.is_transport_mode:
                return response
            if not notify and response.code == RESPONSE_STABLE and response.is_transport_mode:
                return response
            # Anything else (answers to dvcont's CONTROL commands, stray
            # INTERIMs) is not ours.

    def _fall_back_to_poll(self, reason: str) -> None:
        log(f"tape follow: {reason}; polling every {self.poll_interval:g} s")
        self._mode = STATUS_POLL
        self._armed = False
        self._set(status=STATUS_POLL, detail=reason)

    def _notify_step(self) -> None:
        if not self._armed:
            errors_before = self._errors
            response = self._transact(NOTIFY_FRAME)
            if response is None:
                if self._errors > errors_before:
                    return  # the write itself failed (unplug, bus reset): not NOTIFY's fault
                self._notify_failures += 1
                if self._notify_failures >= NOTIFY_MAX_FAILURES:
                    self._fall_back_to_poll("no answer to NOTIFY")
                return
            if response.code == RESPONSE_INTERIM:
                previous = self._notify_state
                self._armed = True
                self._notify_failures = 0
                self._errors = 0
                self._notify_state = response.tape_state
                # After a CHANGED the INTERIM confirms the new state. A state
                # nobody has confirmed yet (first arm after connecting, or
                # the camera moved between CHANGED and re-arm) gets one quick
                # STATUS read instead, so the debounce has its second answer.
                confirmed = previous == response.tape_state
                self._next_verify = self.clock() + (self.verify_interval if confirmed else self.poll_interval)
                self._set(status=STATUS_NOTIFY)
                self._emit(response.tape_state)
                return
            if response.code == RESPONSE_STABLE:
                self._emit(response.tape_state)
            self._fall_back_to_poll(f"camera answered NOTIFY with {response.name}")
            return

        event = self._next_event(self._next_verify)
        if event is not None:
            self._frame_from(event)
            return
        # Quiet for verify_interval: one STATUS query checks that the camera
        # really keeps its NOTIFY (some only ever send the INTERIM).
        response = self._transact(STATUS_FRAME)
        self._next_verify = self.clock() + self.verify_interval
        if response is None:
            self._errors += 1
            self._set(detail="no answer to STATUS")
            return
        self._errors = 0
        state = response.tape_state
        self._emit(state)
        if state == TAPE_UNKNOWN or not self._armed:
            return
        if state != self._notify_state:
            # Counted until a CHANGED proves NOTIFY works, so a camera that
            # only ever sends the INTERIM ends up polled after two misses.
            self._mismatches += 1
            self._armed = False  # re-arm, which also re-reads the state
            if self._mismatches >= NOTIFY_MAX_MISMATCHES:
                self._fall_back_to_poll("NOTIFY missed a transport change")

    def _poll_step(self) -> None:
        response = self._transact(STATUS_FRAME)
        delay = self.poll_interval
        if response is None:
            self._errors += 1
            self._set(detail="no answer to STATUS", tape_state=TAPE_UNKNOWN)
            delay = self.error_backoff
        elif response.refused:
            # Answers, but has no tape transport to report (tapeless, or a
            # mode without one). Keep asking slowly in case that changes.
            self._errors = 0
            self._set(status=STATUS_UNSUPPORTED, detail=f"TRANSPORT STATE {response.name}")
            self._emit(TAPE_UNKNOWN)
            delay = self.error_backoff
        else:
            self._errors = 0
            if response.tape_state != TAPE_UNKNOWN:
                self._set(status=STATUS_POLL)
            self._emit(response.tape_state)
        deadline = self.clock() + delay
        while self._device is not None and not self._stop.is_set():
            event = self._next_event(deadline)
            if event is None:
                return
            self._frame_from(event)
