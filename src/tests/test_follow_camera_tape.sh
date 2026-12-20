#!/usr/bin/env bash
set -euo pipefail

fail() { echo "FAIL: $*" >&2; exit 1; }

root="$(CDPATH= cd -- "$(dirname -- "$0")/../.." && pwd)"
cd "$root"

fakes="$(mktemp -d)"
trap 'rm -rf "$fakes"' EXIT

# A scripted camera on a fake /dev/fw* fd: answers the AV/C queries the
# watcher sends with the events the kernel would deliver (write ack +
# REQUEST2 into our FCP_RESPONSE register, CHANGED when a NOTIFY fires).
cat > "$fakes/tapefakes.py" <<'PY'
import errno
import threading
import time
from collections import deque

from equip1d import fwcdev
from equip1d.tape_follow import (
    CTYPE_NOTIFY,
    CTYPE_STATUS,
    RESPONSE_CHANGED,
    RESPONSE_INTERIM,
    RESPONSE_NOT_IMPLEMENTED,
    RESPONSE_REJECTED,
    RESPONSE_STABLE,
)

LOCAL = 0xFFC0
CAMERA = 0xFFC1

REC = (0xC2, 0x75)
PAUSE = (0xC2, 0x7D)
STOPPED = (0xC4, 0x60)
PLAY = (0xC3, 0x75)


class FakeCamera:
    """notify: ok | not_implemented | rejected | silent | interim_only
    status: ok | not_implemented | silent"""

    def __init__(self, mode=STOPPED, notify="ok", status="ok"):
        self.mode = mode
        self.notify = notify
        self.status = status
        self.lock = threading.Lock()
        self.device = None
        self.armed = False
        self.received = []

    def set_mode(self, mode):
        with self.lock:
            self.mode = mode
            if self.armed and self.notify == "ok" and self.device is not None:
                self.armed = False
                self.device.deliver(bytes((RESPONSE_CHANGED, 0x20, *mode)))

    def answer(self, frame):
        with self.lock:
            self.received.append(bytes(frame))
            ctype = frame[0]
            if ctype == CTYPE_STATUS:
                if self.status == "silent":
                    return None
                if self.status == "not_implemented":
                    return bytes((RESPONSE_NOT_IMPLEMENTED, 0x20, 0xD0, 0x7F))
                return bytes((RESPONSE_STABLE, 0x20, *self.mode))
            if ctype == CTYPE_NOTIFY:
                if self.notify == "silent":
                    return None
                if self.notify == "not_implemented":
                    return bytes((RESPONSE_NOT_IMPLEMENTED, 0x20, 0xD0, 0x7F))
                if self.notify == "rejected":
                    return bytes((RESPONSE_REJECTED, 0x20, 0xD0, 0x7F))
                self.armed = True
                return bytes((RESPONSE_INTERIM, 0x20, *self.mode))
            return bytes((RESPONSE_NOT_IMPLEMENTED, *frame[1:4]))


class FakeDevice:
    def __init__(self, camera, path="/dev/fw1"):
        self.camera = camera
        self.path = path
        self.node_id = CAMERA
        self.generation = 1
        self.events = deque()
        self.unplugged = False
        self.closed = False
        self.released = []
        self.handle = 0
        camera.device = self

    def fileno(self):
        return -1

    def deliver(self, data, source=CAMERA, offset=fwcdev.FCP_RESPONSE_OFFSET):
        self.handle += 1
        self.events.append(fwcdev.RequestEvent(0, 1, offset, source, LOCAL, 0, self.generation, self.handle, data))

    def send_command(self, frame):
        if self.unplugged:
            raise OSError(errno.ENODEV, "No such device")
        self.events.append(fwcdev.ResponseEvent(0, fwcdev.RCODE_COMPLETE, b""))
        reply = self.camera.answer(frame)
        if reply is not None:
            self.deliver(reply)

    def read_event(self):
        if self.unplugged:
            raise OSError(errno.ENODEV, "No such device")
        try:
            return self.events.popleft()
        except IndexError:
            return None

    def release_request(self, handle):
        self.released.append(handle)

    def apply_bus_reset(self, event):
        self.node_id = event.node_id
        self.generation = event.generation

    def close(self):
        self.closed = True
        if self.camera.device is self:
            self.camera.device = None
            self.camera.armed = False


class FakeBackend:
    def __init__(self, camera=None):
        self.camera = camera
        self.opened = []
        self.waits = 0

    def open_camera(self):
        if self.camera is None:
            return None
        device = FakeDevice(self.camera)
        self.opened.append(device)
        return device

    def unplug(self):
        if self.opened:
            self.opened[-1].unplugged = True
        self.camera = None

    def wait(self, device, timeout, wake_fd):
        self.waits += 1
        if device is not None and device.events:
            return
        time.sleep(min(max(timeout, 0.0), 0.002))


def until(condition, message, timeout=3.0):
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError(f"timed out waiting for {message}")
        time.sleep(0.002)
PY

# 1. Pure AV/C frames and the state machine.
PYTHONPATH=src python3 - <<'PY' || fail "tape follow state machine must debounce, follow edges and only stop its own recordings"
from equip1d.tape_follow import (
    NOTIFY_FRAME, START, STATUS_FRAME, STOP, TAPE_NO_CAMERA, TAPE_PLAY, TAPE_RECORD,
    TAPE_RECORD_PAUSE, TAPE_STOP, TAPE_UNKNOWN, TAPE_WIND, TapeFollower, parse_response,
)

assert STATUS_FRAME == bytes.fromhex("0120d07f"), STATUS_FRAME.hex()
assert NOTIFY_FRAME == bytes.fromhex("0320d07f"), NOTIFY_FRAME.hex()
cases = {
    "0c20c275": TAPE_RECORD, "0c20c27d": TAPE_RECORD_PAUSE, "0c20c375": TAPE_PLAY,
    "0c20c460": TAPE_STOP, "0c20c465": TAPE_WIND, "0f20c275": TAPE_RECORD, "0d20c27d": TAPE_RECORD_PAUSE,
    "0820d07f": TAPE_UNKNOWN, "0a20d07f": TAPE_UNKNOWN, "0b20d07f": TAPE_UNKNOWN,
    "0920c275": TAPE_UNKNOWN,  # ACCEPTED is an answer to someone's CONTROL RECORD, not a state
}
for raw, expected in cases.items():
    got = parse_response(bytes.fromhex(raw)).tape_state
    assert got == expected, (raw, got, expected)
assert parse_response(b"\x0c\x20") is None
assert parse_response(bytes.fromhex("1c20c275")) is None  # CTS != AV/C

def run(follower, states, active=False, filename=None):
    out = []
    for state in states:
        out.append(follower.observe(state, recording_active=active, recording_filename=filename))
    return out

# Start needs two agreeing answers; unknown neither counts nor resets.
f = TapeFollower(debounce=2)
assert run(f, [TAPE_STOP, TAPE_STOP, TAPE_RECORD]) == [None, None, None]
assert run(f, [TAPE_UNKNOWN, TAPE_RECORD]) == [None, START]
f.started("a.mov")
assert f.following
# One stray PLAY during the take does not stop it.
assert run(f, [TAPE_PLAY, TAPE_RECORD, TAPE_RECORD], True, "a.mov") == [None, None, None]
# Errors never stop a take.
assert run(f, [TAPE_UNKNOWN] * 10, True, "a.mov") == [None] * 10
# Record pause (camera STBY) stops our recording after two answers.
assert run(f, [TAPE_RECORD_PAUSE, TAPE_RECORD_PAUSE], True, "a.mov") == [None, STOP]
f.stopped()
assert not f.following

# A recording started from the UI is never owned nor stopped by the tape.
f = TapeFollower(debounce=2)
assert run(f, [TAPE_STOP, TAPE_STOP]) == [None, None]
assert run(f, [TAPE_RECORD, TAPE_RECORD, TAPE_STOP, TAPE_STOP], True, "ui.mov") == [None, None, None, None]
assert not f.following

# The UI stopping our take while the tape records: no restart until the
# tape leaves record and comes back (edge-triggered re-arm).
f = TapeFollower(debounce=2)
assert run(f, [TAPE_RECORD, TAPE_RECORD]) == [None, START]
f.started("b.mov")
assert run(f, [TAPE_RECORD] * 5, False, None) == [None] * 5
assert not f.following
assert run(f, [TAPE_STOP, TAPE_STOP, TAPE_RECORD, TAPE_RECORD]) == [None, None, None, START]

# UI replaced our recording with its own: never stop that one.
f = TapeFollower(debounce=2)
run(f, [TAPE_RECORD, TAPE_RECORD]); f.started("c.mov")
assert run(f, [TAPE_STOP, TAPE_STOP], True, "ui2.mov") == [None, None]

# Camera gone counts as leaving record; start_failed leaves nothing owned.
f = TapeFollower(debounce=2)
run(f, [TAPE_RECORD, TAPE_RECORD]); f.started("d.mov")
assert run(f, [TAPE_NO_CAMERA, TAPE_NO_CAMERA], True, "d.mov") == [None, STOP]
f = TapeFollower(debounce=2)
assert run(f, [TAPE_RECORD, TAPE_RECORD]) == [None, START]
f.start_failed()
assert not f.following and run(f, [TAPE_STOP, TAPE_STOP], True, "x.mov") == [None, None]

# debounce=1 acts on the first answer.
f = TapeFollower(debounce=1)
assert run(f, [TAPE_RECORD]) == [START]
PY

# 2. Watcher: NOTIFY path, then every fallback to polling.
PYTHONPATH="src:$fakes" python3 - <<'PY' || fail "tape watcher must use NOTIFY and fall back to STATUS polling"
import time
from equip1d.tape_follow import (
    NOTIFY_FRAME, STATUS_FRAME, STATUS_NO_CAMERA, STATUS_NOTIFY, STATUS_POLL, STATUS_UNSUPPORTED,
    TAPE_NO_CAMERA, TAPE_PLAY, TAPE_RECORD, TAPE_RECORD_PAUSE, TAPE_STOP, TapeWatcher,
)
from tapefakes import PAUSE, PLAY, REC, STOPPED, FakeBackend, FakeCamera, until

def watcher(camera, **kwargs):
    samples = []
    backend = FakeBackend(camera)
    options = dict(poll_interval=0.01, reply_timeout=0.02, verify_interval=60.0, idle_backoff=0.01, error_backoff=0.01)
    options.update(kwargs)
    w = TapeWatcher(samples.append, backend=backend, **options)
    return w, samples, backend

# NOTIFY: INTERIM gives the state, CHANGED the next one, re-arm confirms it.
camera = FakeCamera(STOPPED, notify="ok")
w, samples, backend = watcher(camera)
w.start()
# INTERIM, then one quick STATUS read confirms the not yet confirmed state.
until(lambda: samples == [TAPE_STOP, TAPE_STOP], "INTERIM state + confirming STATUS")
assert camera.received == [NOTIFY_FRAME, STATUS_FRAME], camera.received
assert w.snapshot().status == STATUS_NOTIFY
camera.set_mode(REC)
until(lambda: samples[-2:] == [TAPE_RECORD, TAPE_RECORD], "CHANGED + re-armed INTERIM")
camera.set_mode(PAUSE)
until(lambda: samples[-2:] == [TAPE_RECORD_PAUSE, TAPE_RECORD_PAUSE], "record pause")
# Event-driven: while the tape does nothing, nothing is sent.
sent = len(camera.received)
time.sleep(0.2)
assert len(camera.received) == sent, camera.received[sent:]
# After a CHANGED the re-arm's INTERIM is the confirmation: only NOTIFYs.
assert all(frame == NOTIFY_FRAME for frame in camera.received[2:]), camera.received
assert w.snapshot().transactions == len(camera.received)
w.stop()
assert backend.opened[-1].closed and not w.running
assert w.snapshot().status == "off"
# Every inbound request was released back to the kernel.
assert backend.opened[-1].released == list(range(1, backend.opened[-1].handle + 1))

# NOTIFY refused (NOT IMPLEMENTED or REJECTED) or ignored -> STATUS polling.
for notify in ("not_implemented", "rejected", "silent"):
    camera = FakeCamera(STOPPED, notify=notify)
    w, samples, backend = watcher(camera)
    w.start()
    until(lambda: w.snapshot().status == STATUS_POLL, f"fallback after NOTIFY {notify}")
    assert w.snapshot().detail, w.snapshot()
    until(lambda: samples.count(TAPE_STOP) >= 2, f"polled states after {notify}")
    camera.set_mode(REC)
    until(lambda: samples[-2:] == [TAPE_RECORD, TAPE_RECORD], f"polled record after {notify}")
    assert camera.received.count(NOTIFY_FRAME) <= 2, (notify, camera.received[:5])
    assert camera.received[-1] == STATUS_FRAME
    w.stop()

# NOTIFY that only ever sends the INTERIM: the quiet-time STATUS check sees
# the change, and after two misses the watcher polls instead.
camera = FakeCamera(STOPPED, notify="interim_only")
w, samples, backend = watcher(camera, verify_interval=0.03)
w.start()
until(lambda: camera.armed and samples.count(TAPE_STOP) >= 2, "armed")
camera.set_mode(REC)
until(lambda: TAPE_RECORD in samples, "STATUS check catches the missed change")
# Re-armed after the miss (INTERIM + confirming STATUS) before the next change.
until(lambda: camera.armed and samples.count(TAPE_RECORD) >= 3, "re-armed after the miss")
assert w.snapshot().status == STATUS_NOTIFY
camera.set_mode(STOPPED)
until(lambda: w.snapshot().status == STATUS_POLL, "fallback after missed CHANGEs", timeout=5)
camera.set_mode(PLAY)
until(lambda: samples[-1] == TAPE_PLAY, "polling works after the fallback")
w.stop()

# Forced polling (follow_camera_tape_notify = false) never sends NOTIFY.
camera = FakeCamera(STOPPED)
w, samples, backend = watcher(camera, use_notify=False)
w.start()
until(lambda: len(camera.received) >= 3, "polls")
assert NOTIFY_FRAME not in camera.received
w.stop()

# TRANSPORT STATE not implemented at all: "unsupported", no samples.
camera = FakeCamera(STOPPED, notify="not_implemented", status="not_implemented")
w, samples, backend = watcher(camera)
w.start()
until(lambda: w.snapshot().status == STATUS_UNSUPPORTED, "unsupported")
time.sleep(0.05)
assert samples == [], samples
w.stop()

# No camera: report it (the follower treats it as "not recording") and back
# off; a camera appearing later is picked up.
w, samples, backend = watcher(None, idle_backoff=0.02)
w.start()
until(lambda: samples.count(TAPE_NO_CAMERA) >= 2, "no camera samples")
assert w.snapshot().status == STATUS_NO_CAMERA
backend.camera = FakeCamera(REC)
until(lambda: samples[-1] == TAPE_RECORD, "camera plugged in")
# Unplugged mid-watch: the fd errors, it is closed, no-camera again.
backend.unplug()
until(lambda: samples[-1] == TAPE_NO_CAMERA, "unplug")
assert backend.opened[-1].closed
w.stop()

# Camera stops answering: errors, reopen, never a recording state invented.
camera = FakeCamera(REC, notify="ok")
w, samples, backend = watcher(camera, verify_interval=0.02)
w.start()
until(lambda: TAPE_RECORD in samples, "first state")
camera.status = "silent"
camera.notify = "silent"
camera.set_mode(STOPPED)  # changes, but nobody hears about it
until(lambda: len(backend.opened) >= 2, "reopen after repeated failures", timeout=5)
assert TAPE_STOP not in samples and backend.opened[0].closed
w.stop()

# Frames that are not ours (other node, other register, CONTROL answers to
# dvcont) are ignored.
camera = FakeCamera(STOPPED, notify="ok")
w, samples, backend = watcher(camera)
w.start()
until(lambda: samples == [TAPE_STOP, TAPE_STOP], "armed")
device = backend.opened[-1]
device.deliver(bytes((0x0D, 0x20, 0xC2, 0x75)), source=0xFFC2)  # another node
device.deliver(bytes((0x0D, 0x20, 0xC2, 0x75)), offset=0xFFFFF0000B00)  # FCP_COMMAND
device.deliver(bytes((0x09, 0x20, 0xC2, 0x75)))  # ACCEPTED (someone's CONTROL RECORD)
time.sleep(0.05)
assert samples == [TAPE_STOP, TAPE_STOP], samples
w.stop()
PY

# 3. The real /dev/fw* wrapper: right register, right bytes, right region.
PYTHONPATH=src python3 - <<'PY' || fail "cdev tape device must allocate FCP_RESPONSE and write queries to FCP_COMMAND"
import fcntl
import os
import struct
from equip1d import fwcdev, tape_follow

calls = []

def fake_ioctl(fd, request, arg, mutate=False):
    calls.append((request, bytes(arg)))
    if request == fwcdev.FW_CDEV_IOC_GET_INFO:
        # Fill the bus reset struct the kernel writes: camera node 0xFFC1, local 0xFFC0.
        reset_ptr = fwcdev.GET_INFO.unpack(bytes(arg))[3]
        import ctypes
        ctypes.memmove(reset_ptr, fwcdev.EVENT_BUS_RESET_STRUCT.pack(0, 0, 0xFFC1, 0xFFC0, 0xFFC0, 0xFFC0, 0xFFC0, 7), 36)
    return 0

real_ioctl, real_open, real_close = fcntl.ioctl, os.open, os.close
fcntl.ioctl = fake_ioctl
os.open = lambda path, flags: 99
os.close = lambda fd: None
try:
    device = tape_follow.CdevTapeDevice.open("/dev/fw1")
    assert device is not None and device.node_id == 0xFFC1 and device.generation == 7
    allocate = [arg for request, arg in calls if request == fwcdev.FW_CDEV_IOC_ALLOCATE]
    offset, _, length, _, end = fwcdev.ALLOCATE.unpack(allocate[0])
    assert (offset, length, end) == (0xFFFFF0000D00, 0x200, 0xFFFFF0000F00), (hex(offset), length, hex(end))
    device.send_command(tape_follow.NOTIFY_FRAME)
    request = [arg for request, arg in calls if request == fwcdev.FW_CDEV_IOC_SEND_REQUEST][-1]
    tcode, length, offset, _, data_ptr, generation = fwcdev.SEND_REQUEST.unpack(request)
    import ctypes
    assert (tcode, length, offset, generation) == (fwcdev.TCODE_WRITE_QUADLET_REQUEST, 4, 0xFFFFF0000B00, 7)
    assert ctypes.string_at(data_ptr, 4) == bytes.fromhex("0320d07f")
    # The local node is never the camera.
    calls.clear()
    def local_ioctl(fd, request, arg, mutate=False):
        if request == fwcdev.FW_CDEV_IOC_GET_INFO:
            import ctypes
            reset_ptr = fwcdev.GET_INFO.unpack(bytes(arg))[3]
            ctypes.memmove(reset_ptr, fwcdev.EVENT_BUS_RESET_STRUCT.pack(0, 0, 0xFFC0, 0xFFC0, 0xFFC0, 0xFFC0, 0xFFC0, 7), 36)
        calls.append(request)
        return 0
    fcntl.ioctl = local_ioctl
    assert tape_follow.CdevTapeDevice.open("/dev/fw0") is None
    assert fwcdev.FW_CDEV_IOC_ALLOCATE not in calls
finally:
    fcntl.ioctl, os.open, os.close = real_ioctl, real_open, real_close
PY

# 4. Daemon end to end: the real TapeWatcher on the fake camera, only the
#    recorder, camera probe, storage and dvgrab stubbed.
PYTHONPATH="src:$fakes" python3 - <<'PY' || fail "tape REC/STOP must reach the daemon recorder, and only for recordings it started"
import asyncio
import os
import tempfile
import time
from pathlib import Path

for name in list(os.environ):
    if name.startswith("EQUIP1_FOLLOW_CAMERA_TAPE"):
        os.environ.pop(name)

from equip1d.camera import CameraProbe
from equip1d.recorder import RecorderProcessState
from equip1d.service import Equip1Daemon
from equip1d.settings import Equip1Settings
from equip1d.storage import StorageSnapshot
from equip1d.tape_follow import STATUS_NOTIFY, STATUS_POLL, TapeWatcher
from tapefakes import PAUSE, PLAY, REC, STOPPED, FakeBackend, FakeCamera

events = []
requested = []  # requested_at per start: the pre-roll is measured back from it


class StubRecorder:
    def __init__(self):
        self.state = RecorderProcessState()
        self.count = 0

    def start(self, **kwargs):
        self.count += 1
        name = f"clip{self.count}" + kwargs["extension"]
        events.append(("start", name))
        requested.append(kwargs.get("requested_at"))
        self.state = RecorderProcessState(active=True, filename=name, started_at_monotonic=time.monotonic())
        return self.state

    def stop(self, timeout=2.0):
        events.append(("stop", self.state.filename))
        self.state = RecorderProcessState()
        return self.state

    def poll(self):
        return None

    def elapsed_seconds(self):
        return 0


async def noop(*args, **kwargs):
    return None


async def until(condition, message, timeout=3.0):
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError(f"timed out waiting for {message}; events={events}")
        await asyncio.sleep(0.005)


def make_daemon(tmp, camera, enabled=True, **watcher_options):
    settings = Equip1Settings(Path(tmp) / "equip-1.ini")
    if enabled:
        settings.save_follow_camera_tape(True)
    daemon = Equip1Daemon(capture_dir=tmp, settings=settings)
    assert daemon.follow_camera_tape is enabled
    backend = FakeBackend(camera)
    options = dict(poll_interval=0.01, reply_timeout=0.02, verify_interval=60.0, idle_backoff=0.01, error_backoff=0.01)
    options.update(watcher_options)
    daemon.tape_watcher = TapeWatcher(daemon._on_tape_sample, backend=backend, **options)
    daemon.camera.probe = lambda: CameraProbe(connected=True, device="/dev/fw1", name="Sony DCR-VX2000")
    daemon.storage.snapshot = lambda: StorageSnapshot(
        capture_dir=tmp, total_bytes=1 << 40, used_bytes=0, free_bytes=1 << 40, recording_minutes_available=120,
    )
    daemon._storage_snapshot_ttl = -1
    daemon.dv.ensure_running = noop
    daemon.dv.stop = noop
    daemon.dv._stream_format = "dv"
    daemon.preview.stop = noop
    daemon._finalize_recording = noop
    daemon.recorder = StubRecorder()
    return daemon, backend


with tempfile.TemporaryDirectory() as tmp:
    # Default off: no watcher thread, nothing sent to the camera.
    camera = FakeCamera(REC)
    daemon, backend = make_daemon(tmp, camera, enabled=False)

    async def off():
        await daemon.start_monitor()
        await asyncio.sleep(0.05)
        state = await daemon.snapshot()
        assert state["settings"]["follow_camera_tape"] is False
        assert state["tape_follow"]["enabled"] is False and state["tape_follow"]["status"] == "off"
        assert not daemon.tape_watcher.running and camera.received == [] and events == []
        await daemon.shutdown()

    asyncio.run(off())

with tempfile.TemporaryDirectory() as tmp:
    camera = FakeCamera(STOPPED, notify="ok")
    daemon, backend = make_daemon(tmp, camera)

    async def main():
        await daemon.start_monitor()
        await until(lambda: camera.armed, "NOTIFY armed")

        # Camera REC -> Equip-1 records; STBY (record pause) -> it stops.
        camera.set_mode(REC)
        await until(lambda: daemon.recorder.state.active, "tape REC to start the recorder")
        # A tape start is a normal start_recording: pre-record gets its REC moment.
        assert requested[-1] is not None and requested[-1] <= time.monotonic(), requested
        state = await daemon.snapshot()
        assert state["tape_follow"]["following"] is True, state["tape_follow"]
        assert state["tape_follow"]["tape_state"] == "record"
        assert state["tape_follow"]["status"] == "notify"
        camera.set_mode(PAUSE)
        await until(lambda: not daemon.recorder.state.active, "record pause to stop the recorder")
        assert events == [("start", "clip1.mov"), ("stop", "clip1.mov")], events
        assert (await daemon.snapshot())["tape_follow"]["following"] is False

        # Again, this time stopping the tape.
        camera.set_mode(REC)
        await until(lambda: daemon.recorder.state.active, "second take")
        camera.set_mode(STOPPED)
        await until(lambda: not daemon.recorder.state.active, "tape stop")
        assert events[-2:] == [("start", "clip2.mov"), ("stop", "clip2.mov")], events

        # A UI recording is not stopped because the tape is not running,
        # nor when the tape goes in and out of record meanwhile.
        events.clear()
        await daemon.start_recording()
        await asyncio.sleep(0.05)
        camera.set_mode(REC)
        await asyncio.sleep(0.05)
        camera.set_mode(STOPPED)
        await asyncio.sleep(0.05)
        assert daemon.recorder.state.active and events == [("start", "clip3.mov")], events
        assert (await daemon.snapshot())["tape_follow"]["following"] is False
        await daemon.stop_recording()

        # UI stops a tape take: not restarted while the tape keeps recording.
        events.clear()
        camera.set_mode(REC)
        await until(lambda: daemon.recorder.state.active, "tape take")
        await daemon.stop_recording()
        await asyncio.sleep(0.05)
        assert not daemon.recorder.state.active, events
        camera.set_mode(STOPPED)
        await asyncio.sleep(0.05)
        assert events == [("start", "clip4.mov"), ("stop", "clip4.mov")], events

        # Refused start (storage full): an error, no ownership, no retry loop.
        events.clear()
        daemon.storage.has_recording_space = lambda minimum_minutes=1, extra_bytes=0: False
        camera.set_mode(REC)
        await until(lambda: "Storage full" in (daemon._tape_follow_error or ""), "start failure surfaced")
        assert events == [] and not daemon.tape_follower.following
        daemon.storage.has_recording_space = lambda minimum_minutes=1, extra_bytes=0: True
        daemon.error = None
        camera.set_mode(STOPPED)
        await asyncio.sleep(0.05)

        # Turning it off while a tape take runs leaves the take running.
        camera.set_mode(REC)
        await until(lambda: daemon.recorder.state.active, "take before disabling")
        state = await daemon.set_follow_camera_tape(False)
        assert state["settings"]["follow_camera_tape"] is False and not daemon.tape_watcher.running
        camera.set_mode(STOPPED)
        await asyncio.sleep(0.05)
        assert daemon.recorder.state.active
        await daemon.stop_recording()
        assert Equip1Settings(Path(tmp) / "equip-1.ini").load_follow_camera_tape() is False
        state = await daemon.set_follow_camera_tape(True)
        assert state["settings"]["follow_camera_tape"] is True and daemon.tape_watcher.running
        await daemon.shutdown()
        assert not daemon.tape_watcher.running and backend.opened[-1].closed

    asyncio.run(main())

with tempfile.TemporaryDirectory() as tmp:
    # NOTIFY refused -> polling; debounce, stray answers and errors.
    camera = FakeCamera(STOPPED, notify="not_implemented")
    daemon, backend = make_daemon(tmp, camera)
    events.clear()

    async def poll_main():
        await daemon.start_monitor()
        await until(lambda: daemon.tape_watcher.snapshot().status == STATUS_POLL, "fallback to polling")
        camera.set_mode(REC)
        await until(lambda: daemon.recorder.state.active, "polled REC")
        state = await daemon.snapshot()
        assert state["tape_follow"]["status"] == "poll" and state["tape_follow"]["following"] is True

        # One stray PLAY answer mid-take must not stop it (debounce = 2).
        await daemon._follow_tape_sample("play")
        await daemon._follow_tape_sample("record")
        assert daemon.recorder.state.active, events

        # The camera stops answering: the take keeps running.
        camera.status = "silent"
        await asyncio.sleep(0.15)
        assert daemon.recorder.state.active, events
        camera.status = "ok"

        camera.set_mode(PAUSE)
        await until(lambda: not daemon.recorder.state.active, "polled record pause")
        assert [e[0] for e in events] == ["start", "stop"], events

        # Camera unplugged during a tape take: stop and close the file.
        camera.set_mode(REC)
        await until(lambda: daemon.recorder.state.active, "take before unplug")
        backend.unplug()
        await until(lambda: not daemon.recorder.state.active, "unplug stops the tape take")
        assert (await daemon.snapshot())["tape_follow"]["status"] == "no_camera"
        await daemon.shutdown()

    asyncio.run(poll_main())

with tempfile.TemporaryDirectory() as tmp:
    # Tape follow and the DV Control REC trigger at once (a Canon with a tape
    # both sends RECORD/STOP and reports its tape): one capture per take,
    # stopped exactly once, whichever path is first. The trigger's daemon
    # side is driven directly; its listener has its own test.
    camera = FakeCamera(STOPPED, notify="ok")
    daemon, backend = make_daemon(tmp, camera)
    events.clear()

    async def both_main():
        await daemon.start_monitor()
        await until(lambda: camera.armed, "NOTIFY armed")

        # DV Control first: tape follow sees someone else's recording.
        await daemon._camera_trigger_command("record")
        camera.set_mode(REC)
        await until(lambda: daemon.tape_watcher.snapshot().tape_state == "record", "tape REC seen")
        await asyncio.sleep(0.05)
        assert not daemon.tape_follower.following
        camera.set_mode(PAUSE)
        await asyncio.sleep(0.05)
        assert daemon.recorder.state.active, "tape follow must not stop a DV Control capture"
        await daemon._camera_trigger_command("stop")
        assert events == [("start", "clip1.mov"), ("stop", "clip1.mov")], events

        # Tape first: the trigger's RECORD is a quiet "Already recording".
        events.clear()
        camera.set_mode(REC)
        await until(lambda: daemon.tape_follower.following, "tape take")
        await daemon._camera_trigger_command("record")
        assert daemon.camera_trigger.snapshot().error is None
        await daemon._camera_trigger_command("stop")
        camera.set_mode(PAUSE)
        await until(lambda: not daemon.tape_follower.following, "ownership dropped")
        await asyncio.sleep(0.05)
        assert events == [("start", "clip2.mov"), ("stop", "clip2.mov")], events

        # Both at the same moment: still one capture.
        events.clear()
        camera.set_mode(REC)
        await daemon._camera_trigger_command("record")
        await asyncio.sleep(0.1)
        await daemon._camera_trigger_command("stop")
        camera.set_mode(STOPPED)
        await asyncio.sleep(0.05)
        assert [e[0] for e in events] == ["start", "stop"], events
        assert daemon.camera_trigger.snapshot().error is None
        await daemon.shutdown()

    asyncio.run(both_main())
PY

grep -q 'follow_camera_tape = false' src/buildroot/overlay/etc/equip1/equip-1.ini || fail "default INI must include follow_camera_tape = false"
grep -q '`follow_camera_tape`' src/docs/runtime-settings.md || fail "runtime settings doc must document follow_camera_tape"
grep -q '/api/settings/follow-camera-tape' src/equip1d/api.py || fail "REST API must expose the follow camera tape setting"
grep -q '/api/settings/follow-camera-tape' src/docs/daemon-api.md || fail "daemon API doc must list the follow camera tape endpoint"
grep -q 'setFollowCameraTape' src/uis/web/composables/useEquip1State.ts || fail "web composable must expose setFollowCameraTape"
grep -q 'Follow Camera Tape' src/uis/web/pages/index.vue || fail "web settings must show the Follow Camera Tape toggle"
grep -q 'tape_follow' src/uis/oled/screens.py || fail "OLED idle screen must show the tape follow indicator"
test -f src/docs/follow-camera-tape.md || fail "src/docs/follow-camera-tape.md must exist"

echo "ok - follow camera tape: NOTIFY/poll watcher, debounce, ownership and daemon start/stop"
