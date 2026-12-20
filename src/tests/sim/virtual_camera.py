"""A virtual Canon XH-A1s with DV Control on, for the simulated-camera test.

It sits on the scripted FireWire bus from src/tests/fwfakes.py: Equip-1's
local node is /dev/fw0, the camera /dev/fw1. Commands are FCP writes into the
local FCP_COMMAND register; answers come back on the camera's fd, exactly
where the real CameraRecTrigger sends them. It also stands in for the camera
probe (camera.py), which only looks for a /dev/fw* node besides fw0.

The AV/C sequence is a plausible one, NOT a captured one: what an XH-A1s
really sends with DV Control on (order, poll rate, NOTIFY vs polling, whether
it sets INPUT SIGNAL MODE itself) is unknown until a camera is captured with
the frame log (GET /api/camera-rec-trigger/frames, docs/camera-rec-trigger.md).

Its tape transport answers tape follow too (docs/follow-camera-tape.md):
``set_tape`` moves the tape, and the TRANSPORT STATE queries Equip-1 sends
on its own client of /dev/fw1 (``TapeBackend``) are answered at once, with a
CHANGED for an armed NOTIFY.
"""

from __future__ import annotations

import errno
import select
import threading

from equip1d import fwcdev
from equip1d.camera import CameraProbe
from equip1d.tape_follow import CdevTapeDevice
from fwfakes import LOCAL_NODE, FakeBackend, FakeBus, FakeDevice, request, wait_until

CAMERA_NODE = 0xFFC1

UNIT_INFO = "01 FF 30 FF FF FF FF FF"
SUBUNIT_INFO = "01 FF 31 07 FF FF FF FF"
INPUT_PLUG_SIGNAL_FORMAT = "01 FF 19 00 FF FF FF FF"
TRANSPORT_STATE = "01 20 D0 7F"
INPUT_SIGNAL_MODE = "01 20 79 FF"
RECORD = "00 20 C2 75"
WIND_STOP = "00 20 C4 60"

# Tape transport modes, as (opcode, operand) of a TRANSPORT STATE answer.
TAPE_RECORD = (0xC2, 0x75)
TAPE_RECORD_PAUSE = (0xC2, 0x7D)
TAPE_STOP = (0xC4, 0x60)


class VirtualCanon:
    def __init__(self):
        self.bus = FakeBus()
        self.local = FakeDevice(self.bus, "/dev/fw0", LOCAL_NODE)
        self.camera = FakeDevice(self.bus, "/dev/fw1", CAMERA_NODE)
        self.backend = FakeBackend(self.bus, [self.local, self.camera])
        self.plugged = False
        self._handle = 0
        self._lock = threading.Lock()
        self.tape_mode = TAPE_STOP
        self._tape_lock = threading.Lock()
        self._notify_armed = False
        self.tape = TapeClient(self)

    def set_tape(self, mode: tuple[int, int]) -> None:
        """Move the tape (REC, STBY, stop); an armed NOTIFY fires CHANGED."""

        with self._tape_lock:
            self.tape_mode = mode
            if self._notify_armed:
                self._notify_armed = False
                self.tape.deliver(bytes((0x0D, 0x20, *mode)))

    def tape_answer(self, frame: bytes) -> bytes:
        with self._tape_lock:
            if frame[1:4] != bytes((0x20, 0xD0, 0x7F)):
                return bytes((0x08, *frame[1:4]))  # NOT IMPLEMENTED
            if frame[0] == 0x03:  # NOTIFY: INTERIM now, CHANGED later
                self._notify_armed = True
                return bytes((0x0F, 0x20, *self.tape_mode))
            return bytes((0x0C, 0x20, *self.tape_mode))  # STATUS: STABLE

    def probe(self) -> CameraProbe:
        if not self.plugged:
            return CameraProbe(connected=False)
        return CameraProbe(connected=True, device=self.camera.path, name="Canon XH A1S")

    def send(self, frame: str, timeout: float = 3.0) -> str:
        """One FCP command; returns the answer as "0C 20 ..." text. Blocking."""

        with self._lock:
            count = len(self.camera.sent)
            self._handle += 1
            self.local.events.append(
                request(frame, source=CAMERA_NODE, generation=self.local.generation, handle=self._handle)
            )
            wait_until(lambda: len(self.camera.sent) > count, timeout, f"answer to {frame}")
            return self.camera.sent[-1][1]

    def discover(self) -> list[str]:
        """After the bus reset: who is there, and is it a stopped recorder?"""

        return [self.send(frame) for frame in (UNIT_INFO, SUBUNIT_INFO, INPUT_PLUG_SIGNAL_FORMAT, TRANSPORT_STATE, INPUT_SIGNAL_MODE)]


class TapeClient(FakeDevice):
    """Equip-1's second client of the camera's /dev/fw1, the one tape follow
    opens. Queries written to the camera's FCP_COMMAND are acked and answered
    into Equip-1's FCP_RESPONSE register; unplugged, it fails like the kernel
    (ENODEV)."""

    def __init__(self, canon: VirtualCanon):
        super().__init__(canon.bus, "/dev/fw1", CAMERA_NODE)
        self.canon = canon
        self._handle = 0

    def allocate_fcp_response(self) -> int:
        self.log.append(("allocate response", self.path))
        return 3

    def deliver(self, data: bytes) -> None:
        self._handle += 1
        self.events.append(
            fwcdev.RequestEvent(0, 1, fwcdev.FCP_RESPONSE_OFFSET, CAMERA_NODE, LOCAL_NODE, 0, self.generation, self._handle, data)
        )

    def send_write(self, offset, payload, generation):
        if not self.canon.plugged:
            raise OSError(errno.ENODEV, "No such device")
        super().send_write(offset, payload, generation)
        self.events.append(fwcdev.ResponseEvent(0, fwcdev.RCODE_COMPLETE, b""))
        self.deliver(self.canon.tape_answer(bytes(payload)))

    def read_event(self):
        if not self.canon.plugged and not self.closed:
            raise OSError(errno.ENODEV, "No such device")
        return super().read_event()


class TapeBackend:
    """TapeWatcher's backend on the simulated bus: the camera is there while
    plugged in."""

    def __init__(self, canon: VirtualCanon):
        self.canon = canon

    def open_camera(self):
        if not self.canon.plugged:
            return None
        device = self.canon.tape
        device.closed = False
        device.events.clear()
        device.generation = self.canon.bus.generation  # GET_INFO
        device.allocate_fcp_response()
        return CdevTapeDevice(device)

    def wait(self, device, timeout, wake_fd):
        if device is not None and device.device.events:
            return
        select.select([wake_fd], [], [], max(0.0, min(timeout, 0.01)))
