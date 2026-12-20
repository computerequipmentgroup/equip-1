from __future__ import annotations

import glob
import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from stat import S_ISREG
from typing import Callable

from . import dif


@dataclass(frozen=True)
class MountInfo:
    source: str
    mount_point: str
    filesystem_type: str


DV_BYTES_PER_MINUTE = 216 * 1024 * 1024
RAW_DIF_EXTENSIONS = {".dv", ".dif"}
# MOV sample description tags of multi-channel DIF video. equip1d forces the
# HD tag per profile when it records (dvsource._recording_mux_command), so the
# tag alone tells 50 Hz from 60 Hz and 720p from 1080i.
MOV_DIF_TAG_PROFILES = {
    b"dv5n": dif.DVCPRO50_525,
    b"dv5p": dif.DVCPRO50_625,
    b"dvh5": dif.DVCPROHD_1080I50,
    b"dvh6": dif.DVCPROHD_1080I60,
    b"dvhp": dif.DVCPROHD_720P60,
    b"dvhq": dif.DVCPROHD_720P50,
}
CAPTURE_EXTENSIONS = {".dv", ".dif", ".m2t", ".mts", ".ts", ".avi", ".mov", ".mp4", ".mkv"}
THUMBNAIL_EXTENSION = ".jpg"
SIDECAR_EXTENSIONS = {".mp4"}
PRIMARY_CAPTURE_EXTENSIONS = CAPTURE_EXTENSIONS - SIDECAR_EXTENSIONS
# A starred take is marked by an empty-ish `<stem>.star` file next to it, the
# same way its thumbnail is `<stem>.jpg`: the .mov and its .mp4 export share
# the mark, and it travels with the clip to a computer. See docs/clip-stars.md.
STAR_EXTENSION = ".star"
STAR_FILE_CONTENT = b"Starred on Equip-1. Delete this file to unstar the clip.\n"
NNEDI_WEIGHTS_DEFAULT = "/opt/equip1/share/nnedi3_weights.bin"
MP4_SCALE_FILTER = "scale=trunc(iw/2)*2:trunc(ih/2)*2"
MP4_YADIF_FILTER = "yadif=mode=send_frame:parity=auto:deint=all"
# Width-limited and display-aspect correct: DVCPRO HD stores 1280/1440x1080 or
# 960x720 with non-square pixels, and 16:9 DV is 720 wide as well.
THUMBNAIL_FILTER = "scale=320:trunc(320/dar/2)*2,setsar=1"


def dif_bytes_per_minute(profile: dif.DifProfile | None) -> int:
    """Capture bytes per minute: DV25 rate times the DIF channel count."""

    channels = profile.channels if profile is not None else 1
    return DV_BYTES_PER_MINUTE * channels


def _mp4_video_filter_candidates(deinterlace: bool, nnedi_weights: str | os.PathLike[str] | None) -> list[tuple[str, str]]:
    if not deinterlace:
        return [("off", MP4_SCALE_FILTER)]

    filters: list[tuple[str, str]] = []
    weights_path = Path(nnedi_weights).expanduser() if nnedi_weights else None
    if weights_path and weights_path.is_file():
        # DV is normally bottom-field-first, but using frame flags lets FFmpeg
        # honor metadata if a source declares a different field order. ``af``
        # emits both fields, so interlaced 25/29.97 fps DV exports as smooth
        # 50/59.94 fps progressive video.
        nnedi = f"nnedi=weights='{_ffmpeg_filter_escape(str(weights_path))}':deint=interlaced:field=af:qual=fast"
        filters.append(("nnedi3", f"{nnedi},{MP4_SCALE_FILTER}"))

    # Keep the existing FFmpeg deinterlacer as a compatibility fallback for
    # builds without the nnedi filter or devices missing the weights file.
    filters.append(("yadif", f"{MP4_YADIF_FILTER},{MP4_SCALE_FILTER}"))
    filters.append(("off", MP4_SCALE_FILTER))
    return filters


def _ffmpeg_filter_escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace("'", "\\'").replace(":", "\\:")


@dataclass(frozen=True)
class StorageSnapshot:
    capture_dir: str
    total_bytes: int
    used_bytes: int
    free_bytes: int
    recording_minutes_available: int
    device: str | None = None
    device_kind: str = "unknown"
    mount_point: str | None = None
    filesystem_type: str | None = None


class StorageManager:
    def __init__(self, capture_dir: str | os.PathLike[str]):
        self.capture_dir = Path(capture_dir).expanduser()
        self.capture_dir.mkdir(parents=True, exist_ok=True)
        # Rate of the live stream for the free-minutes estimate; the daemon
        # raises it for DVCPRO50 (2x) and DVCPRO HD (4x).
        self.recording_bytes_per_minute = DV_BYTES_PER_MINUTE

    def snapshot(self) -> StorageSnapshot:
        mount = self._mount_for_capture_dir()
        if self._mount_source_missing(mount):
            # Avoid statvfs on a stale USB mount; it may fail or block after the
            # underlying /dev/sd* node disappeared.
            return self._unavailable_snapshot(mount)

        try:
            total, used, free = shutil.disk_usage(self.capture_dir)
        except OSError:
            # If USB storage is pulled without an explicit switch/unmount, /data
            # can remain as a stale mount and statvfs may fail. Keep the API/OLED
            # alive and report the mounted device as unavailable instead of
            # letting state generation crash.
            return self._unavailable_snapshot(mount)

        return StorageSnapshot(
            capture_dir=str(self.capture_dir),
            total_bytes=total,
            used_bytes=used,
            free_bytes=free,
            recording_minutes_available=int(free / max(1, self.recording_bytes_per_minute)),
            device=mount.source if mount else None,
            device_kind=self._device_kind(mount),
            mount_point=mount.mount_point if mount else None,
            filesystem_type=mount.filesystem_type if mount else None,
        )

    def _unavailable_snapshot(self, mount: MountInfo | None) -> StorageSnapshot:
        return StorageSnapshot(
            capture_dir=str(self.capture_dir),
            total_bytes=0,
            used_bytes=0,
            free_bytes=0,
            recording_minutes_available=0,
            device=mount.source if mount else None,
            device_kind=self._device_kind(mount),
            mount_point=mount.mount_point if mount else None,
            filesystem_type=mount.filesystem_type if mount else None,
        )

    def _mount_for_capture_dir(self) -> MountInfo | None:
        try:
            capture_dir = self.capture_dir.resolve()
        except OSError:
            capture_dir = self.capture_dir.absolute()

        best: MountInfo | None = None
        for mount in self._read_mounts():
            mount_path = Path(mount.mount_point)
            try:
                capture_dir.relative_to(mount_path)
            except ValueError:
                continue
            if best is None or len(mount.mount_point) > len(best.mount_point):
                best = mount
        return best

    @staticmethod
    def _read_mounts() -> list[MountInfo]:
        mounts: list[MountInfo] = []
        try:
            lines = Path("/proc/mounts").read_text(encoding="utf-8").splitlines()
        except OSError:
            return mounts

        for line in lines:
            fields = line.split()
            if len(fields) < 3:
                continue
            mounts.append(
                MountInfo(
                    source=StorageManager._decode_mount_field(fields[0]),
                    mount_point=StorageManager._decode_mount_field(fields[1]),
                    filesystem_type=fields[2],
                )
            )
        return mounts

    @staticmethod
    def _decode_mount_field(value: str) -> str:
        return value.replace("\\040", " ").replace("\\011", "\t").replace("\\012", "\n").replace("\\134", "\\")

    @staticmethod
    def _mount_source_missing(mount: MountInfo | None) -> bool:
        return mount is not None and mount.source.startswith("/dev/sd") and not Path(mount.source).exists()

    @staticmethod
    def _device_kind(mount: MountInfo | None) -> str:
        if mount is None:
            return "unknown"
        source = mount.source
        if source.startswith("/dev/mmcblk"):
            return "sd"
        if source.startswith("/dev/sd"):
            return "usb"
        if source.startswith("/dev/nvme"):
            return "nvme"
        if source in {"rootfs", "/dev/root"} or mount.mount_point == "/":
            return "rootfs"
        return "unknown"

    def has_recording_space(self, minimum_minutes: int = 1, extra_bytes: int = 0) -> bool:
        # extra_bytes: data written on top of the live stream at start (the
        # pre-record buffer), so it must fit in addition to the minimum.
        free = self.snapshot().free_bytes - max(0, int(extra_bytes))
        return int(free / max(1, self.recording_bytes_per_minute)) >= minimum_minutes

    def list_captures(self) -> list[dict]:
        captures: list[dict] = []
        entries: list[tuple[Path, os.stat_result]] = []
        starred_stems: set[str] = set()
        try:
            for path in self.capture_dir.iterdir():
                # Check the name before stat(): star marks and thumbnails are
                # recognised from the directory listing alone, so starring
                # costs no extra syscalls per clip.
                if self._is_ignored_capture_path(path):
                    continue
                suffix = path.suffix.lower()
                if suffix == STAR_EXTENSION:
                    starred_stems.add(path.stem)
                    continue
                if suffix not in CAPTURE_EXTENSIONS:
                    continue
                try:
                    file_stat = path.stat()
                except OSError:
                    continue
                if not S_ISREG(file_stat.st_mode):
                    continue
                entries.append((path, file_stat))
        except OSError:
            return captures

        for path, file_stat in sorted(entries, key=lambda item: item[1].st_mtime, reverse=True):
            thumbnail_path = self._thumbnail_path_for_capture(path)
            is_conversion = path.suffix.lower() in SIDECAR_EXTENSIONS
            capture = {
                "name": path.name,
                "path": str(path),
                "size_bytes": file_stat.st_size,
                "modified_at": file_stat.st_mtime,
                "duration_seconds": self._estimate_capture_duration_seconds(path, file_stat.st_size),
                "is_conversion": is_conversion,
                "conversion_of": path.stem if is_conversion else None,
                "starred": path.stem in starred_stems,
                "download_url": f"/api/captures/{path.name}/download",
                "watch_url": f"/api/captures/{path.name}/watch",
            }
            try:
                thumbnail_exists = thumbnail_path.exists()
            except OSError:
                thumbnail_exists = False
            if thumbnail_exists:
                capture["thumbnail_url"] = f"/api/captures/{path.name}/thumbnail"
            captures.append(capture)
        return captures

    def capture_path(self, name: str) -> Path | None:
        if not name or name != Path(name).name:
            return None
        path = self.capture_dir / name
        try:
            resolved_dir = self.capture_dir.resolve()
            resolved_path = path.resolve()
        except OSError:
            return None
        if resolved_path.parent != resolved_dir:
            return None
        if (
            not resolved_path.is_file()
            or resolved_path.suffix.lower() not in CAPTURE_EXTENSIONS
            or self._is_ignored_capture_path(resolved_path)
        ):
            return None
        return resolved_path

    def thumbnail_path(self, name: str) -> Path | None:
        capture = self.capture_path(name)
        if capture is None:
            return None
        thumbnail = self._thumbnail_path_for_capture(capture)
        if not thumbnail.is_file():
            return None
        return thumbnail

    def delete_capture(self, name: str, *, include_related: bool = False) -> bool:
        capture = self.capture_path(name)
        if capture is None:
            return False
        targets = [capture]
        if include_related and capture.suffix.lower() not in SIDECAR_EXTENSIONS:
            targets.extend(
                path
                for path in sorted(self.capture_dir.glob(f"{glob.escape(capture.stem)}.*"))
                if path.is_file() and path.suffix.lower() in SIDECAR_EXTENSIONS
            )
        for target in targets:
            target.unlink(missing_ok=True)
        # The thumbnail and the star belong to the take, not one file:
        # deleting only the MP4 export keeps the original's thumbnail and
        # star; deleting the last file of the take removes both so a later
        # clip with the same name starts clean.
        if not self._stem_has_capture(capture.stem):
            self._thumbnail_path_for_capture(capture).unlink(missing_ok=True)
            self._star_path(capture.stem).unlink(missing_ok=True)
            self._star_tmp_path(capture.stem).unlink(missing_ok=True)
        return True

    def _stem_has_capture(self, stem: str) -> bool:
        for path in self.capture_dir.glob(f"{glob.escape(stem)}.*"):
            if path.suffix.lower() in CAPTURE_EXTENSIONS and path.stem == stem and path.is_file():
                return True
        return False

    def _star_path(self, stem: str) -> Path:
        return self.capture_dir / f"{stem}{STAR_EXTENSION}"

    def _star_tmp_path(self, stem: str) -> Path:
        # Suffix ".tmp", not ".star": a leftover from a power cut never counts
        # as a star.
        return self.capture_dir / f"{stem}{STAR_EXTENSION}.tmp"

    def is_starred(self, name: str) -> bool:
        if not name or name != Path(name).name:
            return False
        return os.path.exists(self._star_path(Path(name).stem))

    def set_starred(self, name: str, starred: bool) -> bool | None:
        """Star or unstar a capture (and every file of its take). Returns the
        new state, or None when ``name`` is not a capture."""
        capture = self.capture_path(name)
        if capture is None:
            return None
        star = self._star_path(capture.stem)
        tmp = self._star_tmp_path(capture.stem)
        tmp.unlink(missing_ok=True)
        if starred:
            if not star.exists():
                # temp + fsync + rename + directory fsync: after a power cut
                # the mark is either fully there or not there at all.
                with open(tmp, "wb") as handle:
                    handle.write(STAR_FILE_CONTENT)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(tmp, star)
                self._fsync_capture_dir()
        elif star.exists():
            star.unlink(missing_ok=True)
            self._fsync_capture_dir()
        return starred

    def _fsync_capture_dir(self) -> None:
        try:
            fd = os.open(self.capture_dir, os.O_RDONLY)
        except OSError:
            return
        try:
            os.fsync(fd)
        except OSError:
            pass
        finally:
            os.close(fd)

    def generate_thumbnails_for_prefix(self, prefix: str | None, ffmpeg_bin: str = "ffmpeg") -> list[Path]:
        if not prefix:
            return []
        generated: list[Path] = []
        for path in sorted(self.capture_dir.glob(f"{prefix}*")):
            if not path.is_file() or path.suffix.lower() not in CAPTURE_EXTENSIONS:
                continue
            thumbnail = self.generate_thumbnail(path, ffmpeg_bin=ffmpeg_bin)
            if thumbnail is not None:
                generated.append(thumbnail)
        return generated

    def generate_thumbnail(self, capture_path: Path, ffmpeg_bin: str = "ffmpeg") -> Path | None:
        if not capture_path.is_file() or capture_path.suffix.lower() not in CAPTURE_EXTENSIONS:
            return None
        thumbnail_path = self._thumbnail_path_for_capture(capture_path)
        if thumbnail_path.exists() and thumbnail_path.stat().st_size > 0:
            return thumbnail_path
        if self.capture_ffmpeg_unsupported(capture_path) is not None:
            return None  # ffmpeg cannot decode it (DVCPRO HD 1035i)

        tmp_path = thumbnail_path.with_name(f"{thumbnail_path.stem}.tmp{thumbnail_path.suffix}")
        for seek in ("00:00:05", "00:00:00.5", "00:00:00"):
            try:
                result = subprocess.run(
                    [
                        ffmpeg_bin,
                        "-y",
                        "-hide_banner",
                        "-loglevel",
                        "error",
                        "-ss",
                        seek,
                        "-i",
                        str(capture_path),
                        "-frames:v",
                        "1",
                        "-vf",
                        THUMBNAIL_FILTER,
                        str(tmp_path),
                    ],
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=45,
                )
            except (OSError, subprocess.TimeoutExpired):
                tmp_path.unlink(missing_ok=True)
                return None
            if result.returncode == 0 and tmp_path.exists() and tmp_path.stat().st_size > 0:
                tmp_path.replace(thumbnail_path)
                return thumbnail_path
            tmp_path.unlink(missing_ok=True)
        return None

    def convert_capture_to_mp4(
        self,
        capture_path: Path,
        ffmpeg_bin: str = "ffmpeg",
        quality: str = "high",
        progress_callback: Callable[[int], None] | None = None,
        deinterlace: bool = True,
        nnedi_weights: str | os.PathLike[str] | None = NNEDI_WEIGHTS_DEFAULT,
        algorithm_callback: Callable[[str], None] | None = None,
    ) -> Path | None:
        if not capture_path.is_file() or capture_path.suffix.lower() not in CAPTURE_EXTENSIONS:
            return None
        if capture_path.suffix.lower() == ".mp4":
            return capture_path

        unsupported = self.capture_ffmpeg_unsupported(capture_path)
        if unsupported is not None:
            raise RuntimeError(unsupported)
        profile = self.capture_dif_profile(capture_path)
        if profile is not None and profile.progressive:
            # 720p DVCPRO HD is progressive (raw .dv or MOV dvhp/dvhq); field
            # deinterlacers would only soften it.
            deinterlace = False

        target_path = capture_path.with_suffix(".mp4")
        if target_path.exists() and target_path.stat().st_size > 0:
            if progress_callback is not None:
                progress_callback(100)
            return target_path

        tmp_path = target_path.with_name(f"{target_path.stem}.tmp{target_path.suffix}")
        tmp_path.unlink(missing_ok=True)
        presets = {
            "small": {"crf": "28", "qv": "7", "audio": ["-c:a", "aac", "-b:a", "128k"]},
            "balanced": {"crf": "23", "qv": "5", "audio": ["-c:a", "aac", "-b:a", "128k"]},
            "high": {"crf": "18", "qv": "3", "audio": ["-c:a", "aac", "-b:a", "128k"]},
            "max": {"crf": "14", "qv": "1", "audio": ["-c:a", "aac", "-b:a", "192k"]},
        }
        quality_name = str(quality).lower()
        preset = presets.get(quality_name, presets["high"])
        command_variants = [
            (algorithm, command)
            for algorithm, video_filter in _mp4_video_filter_candidates(deinterlace, nnedi_weights)
            for command in (
                [
                    ffmpeg_bin,
                    "-y",
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-i",
                    str(capture_path),
                    "-map",
                    "0:v:0",
                    "-map",
                    "0:a?",
                    "-vf",
                    video_filter,
                    "-c:v",
                    "libx264",
                    "-preset",
                    "veryfast",
                    "-crf",
                    preset["crf"],
                    "-pix_fmt",
                    "yuv420p",
                    *preset["audio"],
                    "-movflags",
                    "+faststart",
                    "-progress",
                    "pipe:1",
                    "-nostats",
                    str(tmp_path),
                ],
                [
                    ffmpeg_bin,
                    "-y",
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-i",
                    str(capture_path),
                    "-map",
                    "0:v:0",
                    "-map",
                    "0:a?",
                    "-vf",
                    video_filter,
                    "-c:v",
                    "mpeg4",
                    "-q:v",
                    preset["qv"],
                    "-pix_fmt",
                    "yuv420p",
                    *preset["audio"],
                    "-movflags",
                    "+faststart",
                    "-progress",
                    "pipe:1",
                    "-nostats",
                    str(tmp_path),
                ],
            )
        ]

        duration_seconds = self._estimate_capture_duration_seconds(capture_path)
        last_error = "ffmpeg conversion failed"
        if progress_callback is not None:
            progress_callback(0)
        for algorithm, command in command_variants:
            if algorithm_callback is not None:
                algorithm_callback(algorithm)
            try:
                return_code, output = self._run_ffmpeg_progress(command, duration_seconds, progress_callback)
            except OSError as exc:
                tmp_path.unlink(missing_ok=True)
                raise RuntimeError(str(exc)) from exc
            if return_code == 0 and tmp_path.exists() and tmp_path.stat().st_size > 0:
                if progress_callback is not None:
                    progress_callback(100)
                tmp_path.replace(target_path)
                return target_path
            last_error = output.strip() or last_error
            tmp_path.unlink(missing_ok=True)
        raise RuntimeError(last_error)

    @staticmethod
    def _estimate_capture_duration_seconds(capture_path: Path, size_bytes: int | None = None) -> float:
        # size_bytes: the size the caller already stat()ed (list_captures).
        if size_bytes is None:
            try:
                size_bytes = capture_path.stat().st_size
            except OSError:
                return 0.0
        rate = StorageManager._capture_bytes_per_minute(capture_path)
        return max(1.0, size_bytes / (rate / 60.0))

    @staticmethod
    def _capture_bytes_per_minute(capture_path: Path) -> int:
        if capture_path.suffix.lower() in RAW_DIF_EXTENSIONS | {".mov"}:
            return dif_bytes_per_minute(StorageManager.capture_dif_profile(capture_path))
        return DV_BYTES_PER_MINUTE

    @staticmethod
    def capture_ffmpeg_unsupported(capture_path: Path) -> str | None:
        """Why ffmpeg cannot read this capture, or None if it can."""

        profile = StorageManager.capture_dif_profile(capture_path)
        if profile is None or profile.ffmpeg_supported:
            return None
        return f"MP4 export and thumbnails are not supported for {profile.label} (ffmpeg has no decoder for it)"

    @staticmethod
    def capture_dif_profile(capture_path: Path) -> dif.DifProfile | None:
        """DIF profile of a capture: the first frame header of a raw .dv/.dif,
        or the DVCPRO50/HD sample description tag of a MOV. None for DV25 in
        MOV/AVI and for everything else."""

        suffix = capture_path.suffix.lower()
        if suffix == ".mov":
            return StorageManager._mov_dif_profile(capture_path)
        if suffix not in RAW_DIF_EXTENSIONS:
            return None
        try:
            with capture_path.open("rb") as handle:
                head = handle.read(dif.DIF_SEQUENCE_BYTES)
                if not dif.is_dif_frame_start(head, 0):
                    return None
                profile = dif.profile_at(head, 0)
                if profile is None or profile.channels == 1:
                    return profile
                # Same rule as the live classifier: trust a multi-channel
                # STYPE only if channel 1 follows, else it is plain DV.
                handle.seek(profile.channel_bytes)
                if dif.is_next_channel_header(head[1], handle.read(3)):
                    return profile
                return dif.profile_for(None, profile.fifty_hz)
        except OSError:
            return None

    @staticmethod
    def _mov_dif_profile(capture_path: Path) -> dif.DifProfile | None:
        # Walk the top-level atoms to moov (ffmpeg writes it after mdat) and
        # look for a DVCPRO50/HD sample description tag in its first 64 KiB.
        # While a capture is still being written there is no moov yet.
        try:
            with capture_path.open("rb") as handle:
                size = os.fstat(handle.fileno()).st_size
                offset = 0
                while offset + 8 <= size:
                    handle.seek(offset)
                    header = handle.read(16)
                    if len(header) < 8:
                        break
                    atom_size = int.from_bytes(header[:4], "big")
                    kind = header[4:8]
                    if atom_size == 1 and len(header) >= 16:
                        atom_size = int.from_bytes(header[8:16], "big")
                    elif atom_size == 0:
                        atom_size = size - offset
                    if atom_size < 8:
                        break
                    if kind == b"moov":
                        handle.seek(offset)
                        moov = handle.read(min(atom_size, 64 * 1024))
                        for tag, profile in MOV_DIF_TAG_PROFILES.items():
                            if tag in moov:
                                return profile
                        return None
                    offset += atom_size
        except OSError:
            pass
        return None

    @staticmethod
    def _run_ffmpeg_progress(
        command: list[str],
        duration_seconds: float,
        progress_callback: Callable[[int], None] | None,
    ) -> tuple[int, str]:
        proc = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        last_percent = -1
        stdout_lines: list[str] = []
        if proc.stdout is not None:
            for raw_line in proc.stdout:
                line = raw_line.strip()
                stdout_lines.append(line)
                seconds = StorageManager._progress_seconds(line)
                if seconds is None or duration_seconds <= 0:
                    continue
                percent = max(0, min(99, int((seconds / duration_seconds) * 100)))
                if progress_callback is not None and percent != last_percent:
                    last_percent = percent
                    progress_callback(percent)
        stderr = proc.stderr.read() if proc.stderr is not None else ""
        return proc.wait(), "\n".join(part for part in [stderr, "\n".join(stdout_lines)] if part)

    @staticmethod
    def _progress_seconds(line: str) -> float | None:
        key, sep, value = line.partition("=")
        if not sep:
            return None
        if key in {"out_time_us", "out_time_ms"}:
            try:
                return int(value) / 1_000_000.0
            except ValueError:
                return None
        if key != "out_time":
            return None
        try:
            hours, minutes, seconds = value.split(":")
            return (int(hours) * 3600) + (int(minutes) * 60) + float(seconds)
        except (ValueError, TypeError):
            return None

    @staticmethod
    def _is_ignored_capture_path(path: Path) -> bool:
        # In-progress writes (`*.tmp.*`) and the AppleDouble `._*` files macOS
        # leaves on exFAT after a USB mass-storage session.
        return path.stem.endswith(".tmp") or path.name.startswith("._")

    def _thumbnail_path_for_capture(self, capture_path: Path) -> Path:
        return capture_path.with_suffix(THUMBNAIL_EXTENSION)
