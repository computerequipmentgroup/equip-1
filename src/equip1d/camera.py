from __future__ import annotations

import glob
from dataclasses import dataclass


@dataclass(frozen=True)
class CameraProbe:
    connected: bool
    device: str | None = None
    name: str | None = None
    # False when no /dev/fw* exists at all: the FireWire card itself is
    # missing (PCIe link down, no power, wrong cable), not just the camera.
    firewire_card: bool = True


class FireWireCameraDetector:
    """Detect a DV/HDV camera exposed by the Linux FireWire stack."""

    def __init__(self, device_glob: str = "/dev/fw*"):
        self.device_glob = device_glob

    def probe(self) -> CameraProbe:
        devices = sorted(glob.glob(self.device_glob))
        # /dev/fw0 is commonly the host controller; a connected camera usually
        # appears as /dev/fw1 or higher.
        camera_devices = [path for path in devices if not path.endswith("fw0")]
        if not camera_devices:
            return CameraProbe(connected=False, firewire_card=bool(devices))
        return CameraProbe(
            connected=True,
            device=camera_devices[0],
            name="FireWire Camera",
        )
