from __future__ import annotations

import os
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from .dvsource import DvSource


@dataclass
class RecorderProcessState:
    active: bool = False
    filename: str | None = None
    started_at_monotonic: float | None = None
    started_at_iso: str | None = None
    pid: int | None = None


class RecordingTracker:
    """Toggles the recording sink on the shared DV/HDV source and owns metadata.

    Recording no longer spawns its own dvgrab: the FireWire device is held
    continuously by the shared ``DvSource``, so starting a capture is just
    opening a file on the already-flowing stream. That makes record start
    effectively instant -- there is no preview hand-off or device acquisition.
    """

    def __init__(self, capture_dir: str | os.PathLike[str], source: DvSource):
        self.capture_dir = Path(capture_dir).expanduser()
        self.capture_dir.mkdir(parents=True, exist_ok=True)
        self.source = source
        self.state = RecorderProcessState()
        self._intent = False

    def capture_prefix(self, timestamp: str) -> Path:
        return self.capture_dir / f"capture_{timestamp}"

    def capture_path(self, stem: str, extension: str | None = None) -> Path:
        extension = extension or self.source.capture_extension
        if not extension.startswith("."):
            extension = f".{extension}"
        return self.capture_dir / f"{stem}{extension}"

    @staticmethod
    def _stem_taken(path: Path) -> bool:
        # A leftover thumbnail or star mark (e.g. the clip was deleted on a
        # computer) must not be inherited by a new recording of the same name.
        return path.exists() or path.with_suffix(".jpg").exists() or path.with_suffix(".star").exists()

    def unique_capture_path(self, stem: str, extension: str | None = None) -> Path:
        path = self.capture_path(stem, extension=extension)
        if not self._stem_taken(path):
            return path
        for index in range(1, 1000):
            candidate = self.capture_path(f"{stem}-{index:03d}", extension=extension)
            if not self._stem_taken(candidate):
                return candidate
        raise RuntimeError("Could not find an available capture filename")

    def start(
        self,
        timestamp: str | None = None,
        filename_stem: str | None = None,
        extension: str | None = None,
        ffmpeg_bin: str = "ffmpeg",
        requested_at: float | None = None,
    ) -> RecorderProcessState:
        if self.state.active:
            raise RuntimeError("Already recording")
        if filename_stem is None:
            if timestamp is None:
                timestamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
            path = self.unique_capture_path(f"capture_{timestamp}", extension=extension)
        else:
            path = self.unique_capture_path(filename_stem, extension=extension)
        self.source.start_recording(path, ffmpeg_bin=ffmpeg_bin, requested_at=requested_at)
        self._intent = True
        self.state = RecorderProcessState(
            active=True,
            filename=path.name,
            started_at_monotonic=time.monotonic(),
            started_at_iso=datetime.now(timezone.utc).isoformat(),
            pid=self.source._proc.pid if self.source._proc is not None else None,
        )
        return self.state

    def stop(self, timeout: float = 2.0) -> RecorderProcessState:
        self._intent = False
        self.source.stop_recording()
        self.state = RecorderProcessState()
        return self.state

    def poll(self) -> int | None:
        # Surfaces an unexpected loss of the recording (e.g. dvgrab died, a disk
        # write failed, or no bytes are reaching the sink while the timer is
        # running) the same way the old dvgrab-exit poll did.
        if self._intent:
            health_error = self.source.recording_health_error()
            if health_error and not self.source.recording_error:
                self.source.recording_error = health_error
        if self._intent and self.source.recording_error:
            self.source.stop_recording()
            self._intent = False
            self.state = RecorderProcessState()
            return 1
        if self._intent and not self.source.recording:
            self._intent = False
            self.state = RecorderProcessState()
            return 1
        return None

    def elapsed_seconds(self) -> int:
        if not self.state.active or self.state.started_at_monotonic is None:
            return 0
        return int(time.monotonic() - self.state.started_at_monotonic)
