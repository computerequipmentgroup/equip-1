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
"""

from __future__ import annotations

import threading

from equip1d.camera import CameraProbe
from fwfakes import LOCAL_NODE, FakeBackend, FakeBus, FakeDevice, request, wait_until

CAMERA_NODE = 0xFFC1

UNIT_INFO = "01 FF 30 FF FF FF FF FF"
SUBUNIT_INFO = "01 FF 31 07 FF FF FF FF"
INPUT_PLUG_SIGNAL_FORMAT = "01 FF 19 00 FF FF FF FF"
TRANSPORT_STATE = "01 20 D0 7F"
INPUT_SIGNAL_MODE = "01 20 79 FF"
RECORD = "00 20 C2 75"
WIND_STOP = "00 20 C4 60"


class VirtualCanon:
    def __init__(self):
        self.bus = FakeBus()
        self.local = FakeDevice(self.bus, "/dev/fw0", LOCAL_NODE)
        self.camera = FakeDevice(self.bus, "/dev/fw1", CAMERA_NODE)
        self.backend = FakeBackend(self.bus, [self.local, self.camera])
        self.plugged = False
        self._handle = 0
        self._lock = threading.Lock()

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
