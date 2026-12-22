from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import perf
from .avc import TargetStatus, signal_mode_for_stream
from .camera import FireWireCameraDetector
from .camera_trigger import CameraRecTrigger
from .deck import DeckCommand, DeckControlError, DvcontDeckController
from .dvmetadata import stamp_file_from_dv_recording_date
from .dvsource import DvSource, STREAM_FORMAT_DVCPROHD, STREAM_FORMAT_HDV, STREAM_FORMAT_UNKNOWN, format_timecode
from .events import EventBus
from .logging import debug_enabled, log
from .models import (
    CameraState,
    CameraTriggerState,
    CaptureNamingState,
    ConversionState,
    DaemonState,
    DeckState,
    ErrorState,
    LightsState,
    PrerecordState,
    RecordingState,
    SettingsState,
    StorageState,
    TapeFollowState,
)
from .network import get_network_state
from .preview import MjpegPreview
from .power import PiSugarPowerMonitor
from .recorder import RecordingTracker
from .storage import NNEDI_WEIGHTS_DEFAULT, StorageManager, dif_bytes_per_minute
from .tape_follow import START, STOP, TapeFollower, TapeWatcher
from .settings import (
    CAPTURE_FILENAME_PREFIX_DEFAULT,
    CAPTURE_FILENAME_TEMPLATE_DEFAULT,
    Equip1Settings,
    LEGACY_LIGHTS_CONFIG_DEFAULT,
    LIGHTS_BRIGHTNESS_DEFAULT,
    normalize_auto_convert_mp4_mode,
    normalize_mp4_quality,
    normalize_prerecord_seconds,
    normalize_recording_format,
)


class CommandError(RuntimeError):
    pass


class CaptureNotFoundError(CommandError):
    pass


def _coerce_rgb(color: Any) -> list[int] | None:
    """Normalize a client-supplied color into a clamped [r, g, b] list, or
    None when it cannot be interpreted."""
    if isinstance(color, dict):
        values = [color.get("r"), color.get("g"), color.get("b")]
    elif isinstance(color, (list, tuple)):
        values = list(color[:3])
    else:
        return None
    if len(values) != 3:
        return None
    rgb: list[int] = []
    for value in values:
        try:
            channel = int(value)
        except (TypeError, ValueError):
            return None
        rgb.append(max(0, min(255, channel)))
    return rgb


LIGHTS_COUNT_DEFAULT = 3
USB_STORAGE_ACTIVE_FILE = Path("/run/equip1-usb-storage.active")
USB_LOG_EXPORT_INHIBIT_FILE = Path("/run/equip1-log-export.inhibit")
USB_GADGET_DIR = Path("/sys/kernel/config/usb_gadget") / os.environ.get("EQUIP1_USB_GADGET_NAME", "equip1")
_FILENAME_UNSAFE_RE = re.compile(r"[\\/:*?\"<>|\s]+")
_TAG_RE = re.compile(r"\{([a-zA-Z_]+)\}")


def _coerce_colors(value: Any, count: int) -> list[list[int]] | None:
    """Normalize a client payload into `count` [r, g, b] triples. Accepts a
    single color (applied to every LED) or a list of per-LED colors."""
    if isinstance(value, (list, tuple)) and value and isinstance(value[0], (list, tuple, dict)):
        colors: list[list[int]] = []
        for item in value:
            rgb = _coerce_rgb(item)
            if rgb is None:
                return None
            colors.append(rgb)
        # Pad short lists with the last color and truncate long ones so the
        # stored length always matches the LED count.
        return [list(colors[i] if i < len(colors) else colors[-1]) for i in range(count)]

    single = _coerce_rgb(value)
    if single is None:
        return None
    return [list(single) for _ in range(count)]


def _lights_count_from_env() -> int:
    try:
        return max(1, int(os.environ.get("EQUIP1_LIGHTS_COUNT", str(LIGHTS_COUNT_DEFAULT))))
    except ValueError:
        return LIGHTS_COUNT_DEFAULT


def _coerce_brightness(value: Any) -> float | None:
    try:
        brightness = float(value)
    except (TypeError, ValueError):
        return None
    return max(0.0, min(1.0, brightness))


def _coerce_bool(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() not in {"0", "false", "no", "off"}
    return bool(value)


def _light_colors_from_env(count: int) -> list[list[int]]:
    base = [0, 0, 255]
    raw = os.environ.get("EQUIP1_LIGHTS_DEFAULT_COLOR")
    if raw:
        parsed = _coerce_rgb([part.strip() for part in raw.split(",")])
        if parsed is not None:
            base = parsed
    return [list(base) for _ in range(count)]


def _clean_capture_naming_value(value: Any, default: str, max_length: int, *, allow_empty: bool = False) -> str:
    if not isinstance(value, str):
        return default
    cleaned = value.replace("\x00", "").strip()
    if not cleaned:
        return "" if allow_empty else default
    return cleaned[:max_length]


def _filename_tag_values(recorded_at: datetime) -> dict[str, str]:
    return {
        "date": recorded_at.strftime("%Y%m%d"),
        "time": recorded_at.strftime("%H%M%S"),
        "datetime": recorded_at.strftime("%Y%m%d_%H%M%S"),
        "year": recorded_at.strftime("%Y"),
        "month": recorded_at.strftime("%m"),
        "day": recorded_at.strftime("%d"),
        "hour": recorded_at.strftime("%H"),
        "minute": recorded_at.strftime("%M"),
        "second": recorded_at.strftime("%S"),
    }


def _sanitize_filename_stem(value: str) -> str:
    stem = _FILENAME_UNSAFE_RE.sub("_", value).strip("._-")
    stem = re.sub(r"_+", "_", stem)
    if not stem:
        stem = _render_capture_filename_stem(
            CAPTURE_FILENAME_PREFIX_DEFAULT,
            CAPTURE_FILENAME_TEMPLATE_DEFAULT,
            datetime.now(timezone.utc),
        )
    return stem[:120].strip("._-") or "capture"


def _render_capture_filename_stem(prefix: str, template: str, recorded_at: datetime) -> str:
    tags = _filename_tag_values(recorded_at)

    def replace_tag(match: re.Match[str]) -> str:
        return tags.get(match.group(1).lower(), "")

    raw = f"{prefix}{_TAG_RE.sub(replace_tag, template)}"
    return _sanitize_filename_stem(raw)


class Equip1Daemon:
    def __init__(
        self,
        capture_dir: str | os.PathLike[str],
        host_url_port: int = 80,
        dvgrab_bin: str = "dvgrab",
        dvcont_bin: str = "dvcont",
        ffmpeg_bin: str = "ffmpeg",
        settings: Equip1Settings | None = None,
    ):
        self.settings = settings or Equip1Settings()
        self.capture_dir = Path(capture_dir).expanduser()
        self.storage = StorageManager(self.capture_dir)
        self.camera = FireWireCameraDetector()
        self.deck = DvcontDeckController(dvcont_bin=dvcont_bin)
        self.dv = DvSource(dvgrab_bin=dvgrab_bin)
        self.recorder = RecordingTracker(self.capture_dir, source=self.dv)
        self.ffmpeg_bin = ffmpeg_bin
        self.preview = MjpegPreview(self.dv, ffmpeg_bin=ffmpeg_bin, settings=self.settings)
        self.power = PiSugarPowerMonitor(self.settings)
        self.events = EventBus()
        self.host_url_port = host_url_port
        self._lock = asyncio.Lock()
        self._monitor_task: asyncio.Task | None = None
        self._usb_storage_task: asyncio.Task | None = None
        self._storage_switch_lock = asyncio.Lock()
        self._transient_mode: str | None = None
        self.auto_storage_switch = self.settings.get_bool(
            "recording", "auto_storage_switch", True, env="EQUIP1_AUTO_STORAGE_SWITCH"
        )
        self._auto_storage_cooldown_seconds = self.settings.get_float(
            "recording", "auto_storage_cooldown_seconds", 5.0, env="EQUIP1_AUTO_STORAGE_COOLDOWN_SECONDS"
        )
        self._last_auto_storage_attempt_at: dict[str, float] = {"usb": 0.0, "sd": 0.0}
        self._last_state: dict[str, Any] | None = None
        self._last_captures_storage_key: tuple[Any, ...] | None = None
        self._storage_snapshot_cache: tuple[float, Any] | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._last_conversion_progress_publish = 0.0
        self._storage_snapshot_ttl = self.settings.get_float(
            "performance", "storage_snapshot_ttl", 0.75, env="EQUIP1_STORAGE_SNAPSHOT_TTL"
        )
        self._captures_cache: tuple[float, list[dict]] | None = None
        self._captures_cache_ttl = self.settings.get_float(
            "performance", "captures_cache_ttl", 2.0, env="EQUIP1_CAPTURES_CACHE_TTL"
        )
        self._legacy_lights_config_path = Path(
            os.environ.get("EQUIP1_LIGHTS_CONFIG", LEGACY_LIGHTS_CONFIG_DEFAULT)
        ).expanduser()
        self._lights_count = _lights_count_from_env()
        self.lights_default_colors, self.lights_enabled, self.lights_brightness = self._load_light_settings()
        self.capture_naming_prefix, self.capture_naming_template = self._load_capture_naming()
        self.recording_format = self.settings.load_recording_format()
        self.auto_convert_mp4_mode = self.settings.load_auto_convert_mp4_mode()
        self.auto_convert_mp4 = self.auto_convert_mp4_mode != "off"
        self.mp4_quality = self.settings.load_mp4_quality()
        self.mp4_deinterlace = self.settings.load_mp4_deinterlace()
        self.prerecord_seconds = self.settings.load_prerecord_seconds()
        self.dv.configure_prerecord(self.prerecord_seconds)
        self.nnedi_weights = self.settings.get(
            "recording", "nnedi_weights", NNEDI_WEIGHTS_DEFAULT, env="EQUIP1_NNEDI_WEIGHTS"
        )
        self.hdmi_preview_enabled = self.settings.get_bool(
            "hdmi", "enabled", True, env="EQUIP1_HDMI_PREVIEW_ENABLED"
        )
        self.oled_rotate_180 = self.settings.get_bool("ui", "oled_rotate_180", False, env="EQUIP1_OLED_ROTATE_180")
        # Camera-triggered recording runs on its own thread with its own
        # /dev/fw* fds; it only reaches the recorder through start/stop below.
        self.camera_rec_trigger = self.settings.load_camera_rec_trigger()
        self.camera_trigger = CameraRecTrigger(self._on_camera_trigger_command)
        # Follow the camera's tape REC: a watcher thread with its own /dev/fw*
        # fd reads the camera's transport state; decisions are made here on
        # the event loop and only reach the recorder via start/stop_recording.
        self.follow_camera_tape = self.settings.load_follow_camera_tape()
        poll_seconds, debounce, use_notify = self.settings.load_follow_camera_tape_tuning()
        self.tape_follower = TapeFollower(debounce=debounce)
        self.tape_watcher = TapeWatcher(self._on_tape_sample, poll_interval=poll_seconds, use_notify=use_notify)
        self._tape_samples: asyncio.Queue | None = None
        self._tape_task: asyncio.Task | None = None
        self._tape_follow_error: str | None = None
        self._conversion_active = False
        self._conversion_progress_percent = 0
        self._conversion_source: str | None = None
        self._conversion_target: str | None = None
        self._conversion_last_error: str | None = None
        self._conversion_deinterlace_algorithm: str | None = None
        self._conversion_deinterlace_fallback = False
        self._conversion_task: asyncio.Task | None = None
        self._conversion_blocks_recording = True
        self._recording_date_hints: dict[str, datetime] = {}
        # Name of the clip most recently stopped, so the OLED can show/toggle
        # its star after recording. Not persisted: after a reboot the OLED
        # simply shows no "last clip" star until the next recording.
        self._last_capture_name: str | None = None
        self._star_lock = asyncio.Lock()
        self.error: ErrorState | None = None
        weights_path = Path(self.nnedi_weights).expanduser() if self.nnedi_weights else None
        self._debug_log(
            "mp4 deinterlace config "
            f"enabled={self.mp4_deinterlace} "
            f"weights={weights_path} "
            f"weights_exists={bool(weights_path and weights_path.is_file())} "
            f"algorithm={self._configured_deinterlace_algorithm()}"
        )

    @classmethod
    def from_env(cls) -> "Equip1Daemon":
        settings = Equip1Settings()
        capture_dir = settings.get("recording", "capture_dir", "~/captures", env="EQUIP1_CAPTURE_DIR") or "~/captures"
        port = settings.get_int("network", "port", 80, env="EQUIP1_PORT")
        dvgrab_bin = os.environ.get("EQUIP1_DVGRAB_BIN", "dvgrab")
        dvcont_bin = os.environ.get("EQUIP1_DVCONT_BIN", "dvcont")
        ffmpeg_bin = os.environ.get("EQUIP1_FFMPEG_BIN", "ffmpeg")
        return cls(
            capture_dir=capture_dir,
            host_url_port=port,
            dvgrab_bin=dvgrab_bin,
            dvcont_bin=dvcont_bin,
            ffmpeg_bin=ffmpeg_bin,
            settings=settings,
        )

    async def start_monitor(self) -> None:
        self._loop = asyncio.get_running_loop()
        self._cleanup_stale_usb_storage_state()
        if self.camera_rec_trigger and not self.camera_trigger.running:
            # Before the monitor spawns dvgrab: advertising the AV/C unit
            # resets the bus, and dvgrab should pick its camera afterwards.
            # start() returns after that reset; the lock keeps a UI REC (which
            # would spawn dvgrab itself) from starting in the meantime.
            async with self._lock:
                await asyncio.to_thread(self.camera_trigger.start)
        if self._monitor_task is None:
            self._monitor_task = asyncio.create_task(self._monitor_loop())
        if self.follow_camera_tape:
            self._start_tape_follow()

    async def stop_monitor(self) -> None:
        if self._monitor_task:
            self._monitor_task.cancel()
            try:
                await self._monitor_task
            except asyncio.CancelledError:
                pass
            self._monitor_task = None

    async def shutdown(self) -> None:
        await self._stop_tape_follow()
        await self.stop_monitor()
        if self.recorder.state.active:
            await asyncio.to_thread(self.recorder.stop)
        # After the capture is closed: removing the AV/C unit resets the bus.
        await asyncio.to_thread(self.camera_trigger.stop)
        await self.preview.stop()
        await self.dv.stop()
        await self.publish_state()

    async def snapshot(self) -> dict[str, Any]:
        started = time.perf_counter()
        async with self._lock:
            state = self._snapshot_unlocked().to_dict()
        perf.log_elapsed("daemon.snapshot", started)
        return state

    async def publish_state(self) -> dict[str, Any]:
        started = time.perf_counter()
        state = await self.snapshot()
        await self.events.publish({"type": "state", "state": state})
        perf.log_elapsed("daemon.publish_state", started)
        return state

    async def start_recording(self) -> dict[str, Any]:
        # The REC moment: pre-roll is measured back from here, even if the lock
        # or format/date waits below take a moment.
        requested_at = time.monotonic()
        async with self._lock:
            self._poll_recorder_unlocked()
            if self.recorder.state.active:
                raise CommandError("Already recording")
            if self._storage_operation_active():
                raise CommandError("Storage is mounting")
            if self._usb_transfer_active():
                raise CommandError("USB disk mode is active")
            if self._conversion_active and self._conversion_blocks_recording:
                raise CommandError("MP4 conversion already running")
            probe = self.camera.probe()
            if not probe.connected:
                raise CommandError("No DV/HDV camera detected")
            self._sync_recording_rate()
            if not self.storage.has_recording_space(
                minimum_minutes=1, extra_bytes=self.dv.prerecord_buffered_bytes()
            ):
                self.error = ErrorState(message="Storage full", detail="Less than one minute of capture space remains")
                raise CommandError("Storage full")

            now = datetime.now(timezone.utc)
            try:
                # The FireWire device is already held by the shared DV/HDV source, so
                # recording just opens a file on the live stream -- no preview
                # hand-off, no device acquisition, effectively instant.
                await self.dv.ensure_running(True)
                stream_format = await self.dv.wait_for_stream_format(timeout=2.0)
                if stream_format == STREAM_FORMAT_UNKNOWN:
                    raise CommandError(
                        "Could not determine DV/HDV stream format"
                    )
                recorded_at = await self._recording_datetime(now)
                filename_stem = self._render_capture_filename_stem(recorded_at)
                extension = self._recording_extension()
                self._debug_log(f"start-recording requested filename_stem={filename_stem} extension={extension}")
                await asyncio.to_thread(
                    self.recorder.start,
                    filename_stem=filename_stem,
                    extension=extension,
                    ffmpeg_bin=self.ffmpeg_bin,
                    requested_at=requested_at,
                )
                if self.recorder.state.filename:
                    self._recording_date_hints[self.recorder.state.filename] = recorded_at
                self._debug_log(f"recorder started filename={self.recorder.state.filename} pid={self.recorder.state.pid}")
                self.error = None
            except OSError as exc:
                self.error = ErrorState(message="Recorder failed", detail=str(exc))
                raise CommandError(str(exc)) from exc
            state = self._snapshot_unlocked().to_dict()
        await self.events.publish({"type": "state", "state": state})
        return state

    async def stop_recording(self, *, only_filename: str | None = None) -> dict[str, Any]:
        # only_filename: stop only if that recording is still the active one
        # (tape follow must never stop a recording someone else started).
        thumbnail_prefix: str | None = None
        recorded_at_hint: datetime | None = None
        async with self._lock:
            if self.recorder.state.active and (only_filename is None or self.recorder.state.filename == only_filename):
                thumbnail_prefix = self.recorder.state.filename
                if thumbnail_prefix is not None:
                    recorded_at_hint = self._recording_date_hints.pop(thumbnail_prefix, None)
                    self._last_capture_name = thumbnail_prefix
                self._debug_log(f"stop-recording requested filename={thumbnail_prefix} pid={self.recorder.state.pid}")
                await asyncio.to_thread(self.recorder.stop)
                self._debug_log(f"recorder stopped filename={thumbnail_prefix}")
                # Preview keeps running on the shared DV/HDV source; nothing to release.
            state = self._snapshot_unlocked().to_dict()
        await self.events.publish({"type": "state", "state": state})
        if thumbnail_prefix:
            # Push the closed capture immediately so UI state/LEDs do not wait on
            # slower mtime stamping, global sync, or thumbnail rendering. Those
            # finalization steps re-publish captures when they complete.
            await self.publish_captures()
            asyncio.create_task(self._finalize_recording(thumbnail_prefix, recorded_at_hint=recorded_at_hint))
        return state

    async def rescan_camera(self) -> dict[str, Any]:
        return await self.publish_state()

    async def deck_command(self, command: DeckCommand) -> dict[str, Any]:
        async with self._lock:
            probe = self.camera.probe()
            if not probe.connected:
                raise CommandError("No DV/HDV camera detected")
            try:
                await asyncio.to_thread(self.deck.command, command)
                self.error = None
            except DeckControlError as exc:
                self.error = ErrorState(message="Deck command failed", detail=str(exc))
                raise CommandError(str(exc)) from exc
            state = self._snapshot_unlocked().to_dict()
        await self.events.publish({"type": "state", "state": state})
        return state

    async def _recording_datetime(self, fallback: datetime) -> datetime:
        if not self._system_clock_unset():
            return fallback
        recorded_at = await self._wait_for_dv_recording_datetime()
        if recorded_at is None:
            return fallback
        self._debug_log(f"using DV camera date for filename recorded_at={recorded_at.isoformat()}")
        return recorded_at

    def _render_capture_filename_stem(self, recorded_at: datetime) -> str:
        return _render_capture_filename_stem(
            self.capture_naming_prefix,
            self.capture_naming_template,
            recorded_at,
        )

    def _sync_recording_rate(self) -> None:
        # Free-minutes estimates follow the live DIF profile: DVCPRO HD fills a
        # card four times faster than DV25.
        self.storage.recording_bytes_per_minute = dif_bytes_per_minute(self.dv.dif_profile)

    def _recording_extension(self) -> str:
        if self.dv.stream_format == STREAM_FORMAT_HDV:
            return ".m2t"
        extension = f".{normalize_recording_format(self.recording_format)}"
        profile = self.dv.dif_profile
        if profile is not None and not profile.ffmpeg_supported:
            return ".dv"  # ffmpeg cannot mux it (1035i): keep the raw DIF
        if extension == ".avi" and profile is not None and profile.channels > 1:
            # ffmpeg tags DVCPRO50/HD in AVI as DV25 'dvsd'; MOV keeps the same
            # stream copy with the right tag.
            return ".mov"
        return extension

    async def _wait_for_dv_recording_datetime(self, timeout: float = 1.5) -> datetime | None:
        deadline = time.monotonic() + timeout
        while True:
            recorded_at = self.dv.latest_recording_datetime
            if recorded_at is not None:
                return recorded_at
            if time.monotonic() >= deadline:
                return None
            await asyncio.sleep(0.05)

    @staticmethod
    def _system_clock_unset() -> bool:
        return time.time() < 1_600_000_000

    async def sync_time(self, epoch_seconds: float) -> dict[str, Any]:
        # The device has no RTC and no network time, so it boots at the epoch and
        # captures get stamped 1980 (FAT default). A connected browser knows the
        # real time, so let it bootstrap the clock -- but only while the system
        # clock still looks unset, so a client with a wrong clock can't move an
        # already-correct one.
        applied = False
        current = time.time()
        # 1_600_000_000 == 2020-09-13; anything earlier means the clock is unset.
        if current < 1_600_000_000 and epoch_seconds > 1_600_000_000:
            try:
                await asyncio.to_thread(self._apply_system_time, epoch_seconds)
                applied = True
            except Exception as exc:
                log(f"Time sync failed: {exc}", level="warning")
        return {"applied": applied, "now": time.time()}

    def _apply_system_time(self, epoch_seconds: float) -> None:
        stamp = datetime.fromtimestamp(epoch_seconds, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        # BusyBox- and GNU-compatible: set the UTC system clock, then persist to
        # the RTC if one exists (harmless no-op otherwise).
        subprocess.run(["date", "-u", "-s", stamp], check=False, timeout=10)
        subprocess.run(["hwclock", "-w"], check=False, timeout=10)

    async def clear_error(self) -> dict[str, Any]:
        async with self._lock:
            self.error = None
            state = self._snapshot_unlocked().to_dict()
        await self.events.publish({"type": "state", "state": state})
        return state

    async def _prepare_power_transition(self) -> None:
        async with self._lock:
            if self.recorder.state.active:
                await asyncio.to_thread(self.recorder.stop)
            await self.preview.stop()
            # Release the FireWire device so USB disk mode can unmount cleanly.
            await self.dv.stop()
            self._poll_recorder_unlocked()
            state = self._snapshot_unlocked().to_dict()
        await self.events.publish({"type": "state", "state": state})
        await asyncio.to_thread(subprocess.run, ["sync"], check=False, timeout=10)

    async def start_usb_storage(self) -> dict[str, Any]:
        if self._storage_operation_active():
            return await self.publish_state()
        if self._usb_transfer_active():
            return await self.publish_state()
        if self._usb_storage_task and not self._usb_storage_task.done():
            return await self.publish_state()
        state = await self._set_transient_mode("mounting")
        self._usb_storage_task = asyncio.create_task(self._run_usb_storage_start())
        return state

    async def _run_usb_storage_start(self) -> None:
        try:
            await self._prepare_power_transition()
            result = await asyncio.to_thread(
                subprocess.run,
                ["/usr/sbin/equip1-usb-storage", "start"],
                check=False,
                capture_output=True,
                text=True,
                timeout=120,
            )
            if result.returncode != 0:
                detail = (result.stderr or result.stdout or "USB disk mode failed").strip()
                self.error = ErrorState(message="USB disk failed", detail=detail)
            else:
                self.error = None
        except Exception as exc:
            self.error = ErrorState(message="USB disk failed", detail=str(exc))
        self._storage_snapshot_cache = None
        self._captures_cache = None
        state = await self._finish_storage_operation()
        await self.publish_captures_for_state(state)

    async def stop_usb_storage(self) -> dict[str, Any]:
        await self._set_transient_mode("mounting")
        result = await asyncio.to_thread(
            subprocess.run,
            ["/usr/sbin/equip1-usb-storage", "stop"],
            check=False,
            capture_output=True,
            text=True,
            timeout=60,
        )
        self._storage_snapshot_cache = None
        self._captures_cache = None
        if result.returncode != 0:
            detail = (result.stderr or result.stdout or "USB disk stop failed").strip()
            self.error = ErrorState(message="USB disk stop failed", detail=detail)
            state = await self._finish_storage_operation()
            await self.publish_captures_for_state(state)
            raise CommandError(detail)
        self.error = None
        state = await self._finish_storage_operation()
        await self.publish_captures_for_state(state)
        return state

    def _load_light_settings(self) -> tuple[list[list[int]], bool, float]:
        fallback = _light_colors_from_env(self._lights_count)
        loaded = self.settings.load_lights(
            count=self._lights_count,
            fallback_colors=fallback,
            coerce_colors=_coerce_colors,
        )
        if loaded is not None:
            return loaded
        return self._load_legacy_light_settings(fallback)

    def _load_legacy_light_settings(self, fallback: list[list[int]]) -> tuple[list[list[int]], bool, float]:
        try:
            data = json.loads(self._legacy_lights_config_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return fallback, True, LIGHTS_BRIGHTNESS_DEFAULT
        payload = data.get("default_colors") if isinstance(data, dict) else data
        colors = _coerce_colors(payload, self._lights_count)
        enabled = bool(data.get("enabled", True)) if isinstance(data, dict) else True
        brightness = _coerce_brightness(data.get("brightness")) if isinstance(data, dict) else None
        return (colors if colors is not None else fallback), enabled, (brightness if brightness is not None else LIGHTS_BRIGHTNESS_DEFAULT)

    def _save_light_settings(self) -> None:
        try:
            self.settings.save_lights(
                colors=self.lights_default_colors,
                enabled=self.lights_enabled,
                brightness=self.lights_brightness,
            )
        except OSError as exc:
            self._debug_log(f"could not save settings to {self.settings.path}: {exc}")

    def _load_capture_naming(self) -> tuple[str, str]:
        prefix, template = self.settings.load_capture_naming()
        return (
            _clean_capture_naming_value(prefix, CAPTURE_FILENAME_PREFIX_DEFAULT, 48, allow_empty=True),
            _clean_capture_naming_value(template, CAPTURE_FILENAME_TEMPLATE_DEFAULT, 96),
        )

    def _save_capture_naming(self) -> None:
        try:
            self.settings.save_capture_naming(
                prefix=self.capture_naming_prefix,
                template=self.capture_naming_template,
            )
        except OSError as exc:
            self._debug_log(f"could not save settings to {self.settings.path}: {exc}")

    def _save_recording_format(self) -> None:
        try:
            self.settings.save_recording_format(self.recording_format)
        except OSError as exc:
            self._debug_log(f"could not save settings to {self.settings.path}: {exc}")

    def _save_auto_convert_mp4_mode(self) -> None:
        try:
            self.settings.save_auto_convert_mp4_mode(self.auto_convert_mp4_mode)
        except OSError as exc:
            self._debug_log(f"could not save settings to {self.settings.path}: {exc}")

    def _save_auto_convert_mp4(self) -> None:
        self._save_auto_convert_mp4_mode()

    def _save_mp4_quality(self) -> None:
        try:
            self.settings.save_mp4_quality(self.mp4_quality)
        except OSError as exc:
            self._debug_log(f"could not save settings to {self.settings.path}: {exc}")

    def _save_mp4_deinterlace(self) -> None:
        try:
            self.settings.save_mp4_deinterlace(self.mp4_deinterlace)
        except OSError as exc:
            self._debug_log(f"could not save settings to {self.settings.path}: {exc}")

    def _save_prerecord_seconds(self) -> None:
        try:
            self.settings.save_prerecord_seconds(self.prerecord_seconds)
        except OSError as exc:
            self._debug_log(f"could not save settings to {self.settings.path}: {exc}")

    def _save_auto_storage_switch(self) -> None:
        try:
            self.settings.save_value("recording", "auto_storage_switch", "true" if self.auto_storage_switch else "false")
        except OSError as exc:
            self._debug_log(f"could not save settings to {self.settings.path}: {exc}")

    def _save_hdmi_preview_enabled(self) -> None:
        try:
            self.settings.save_value("hdmi", "enabled", "true" if self.hdmi_preview_enabled else "false")
        except OSError as exc:
            self._debug_log(f"could not save settings to {self.settings.path}: {exc}")

    def _save_oled_rotate_180(self) -> None:
        try:
            self.settings.save_value("ui", "oled_rotate_180", "true" if self.oled_rotate_180 else "false")
        except OSError as exc:
            self._debug_log(f"could not save settings to {self.settings.path}: {exc}")

    async def set_capture_naming(self, prefix: Any, template: Any) -> dict[str, Any]:
        next_prefix = _clean_capture_naming_value(prefix, CAPTURE_FILENAME_PREFIX_DEFAULT, 48, allow_empty=True)
        next_template = _clean_capture_naming_value(template, CAPTURE_FILENAME_TEMPLATE_DEFAULT, 96)
        async with self._lock:
            self.capture_naming_prefix = next_prefix
            self.capture_naming_template = next_template
            state = self._snapshot_unlocked().to_dict()
        await asyncio.to_thread(self._save_capture_naming)
        await self.events.publish({"type": "state", "state": state})
        return state

    async def set_recording_format(self, value: Any) -> dict[str, Any]:
        next_format = normalize_recording_format(str(value) if value is not None else None)
        async with self._lock:
            self._poll_recorder_unlocked()
            if self.recorder.state.active:
                raise CommandError("Stop recording before changing recording format")
            self.recording_format = next_format
            state = self._snapshot_unlocked().to_dict()
        await asyncio.to_thread(self._save_recording_format)
        await self.events.publish({"type": "state", "state": state})
        return state

    async def set_prerecord_seconds(self, value: Any) -> dict[str, Any]:
        seconds = normalize_prerecord_seconds(value)
        async with self._lock:
            self.prerecord_seconds = seconds
            # Safe while recording: the buffer is empty then and refills after stop.
            self.dv.configure_prerecord(seconds)
            state = self._snapshot_unlocked().to_dict()
        await asyncio.to_thread(self._save_prerecord_seconds)
        await self.events.publish({"type": "state", "state": state})
        return state

    async def set_auto_convert_mp4_mode(self, mode: Any) -> dict[str, Any]:
        next_mode = normalize_auto_convert_mp4_mode(str(mode) if mode is not None else None)
        async with self._lock:
            self.auto_convert_mp4_mode = next_mode
            self.auto_convert_mp4 = next_mode != "off"
            state = self._snapshot_unlocked().to_dict()
        await asyncio.to_thread(self._save_auto_convert_mp4_mode)
        await self.events.publish({"type": "state", "state": state})
        return state

    async def set_auto_convert_mp4(self, enabled: Any) -> dict[str, Any]:
        return await self.set_auto_convert_mp4_mode("foreground" if _coerce_bool(enabled) else "off")

    async def set_mp4_quality(self, quality: Any) -> dict[str, Any]:
        next_quality = normalize_mp4_quality(str(quality) if quality is not None else None)
        async with self._lock:
            self.mp4_quality = next_quality
            state = self._snapshot_unlocked().to_dict()
        await asyncio.to_thread(self._save_mp4_quality)
        await self.events.publish({"type": "state", "state": state})
        return state

    async def set_mp4_deinterlace(self, enabled: Any) -> dict[str, Any]:
        async with self._lock:
            self.mp4_deinterlace = _coerce_bool(enabled)
            state = self._snapshot_unlocked().to_dict()
        await asyncio.to_thread(self._save_mp4_deinterlace)
        await self.events.publish({"type": "state", "state": state})
        return state

    async def convert_all_captures_to_mp4(self) -> dict[str, Any]:
        async with self._lock:
            self._assert_capture_write_allowed_unlocked()

        captures = await self._list_captures_cached(force=True)
        sources = self._mp4_conversion_sources(captures)
        if not sources:
            return await self.snapshot()

        async with self._lock:
            if self._conversion_active:
                raise CommandError("MP4 conversion already running")
            first = sources[0]
            self._conversion_active = True
            self._conversion_progress_percent = 0
            self._conversion_source = first.name
            self._conversion_target = first.with_suffix(".mp4").name
            self._conversion_last_error = None
            self._conversion_blocks_recording = True
            self._prepare_conversion_algorithm_state_unlocked()
            state = self._snapshot_unlocked().to_dict()
        await self.events.publish({"type": "state", "state": state})
        self._conversion_task = asyncio.create_task(self._convert_capture_paths_to_mp4(sources), name="equip1-convert-all-mp4")
        return state

    async def convert_capture_to_mp4(self, name: str) -> dict[str, Any]:
        async with self._lock:
            self._assert_capture_write_allowed_unlocked()
        path = self.storage.capture_path(str(name or ""))
        if path is None:
            raise CommandError("Capture not found")
        if path.suffix.lower() == ".mp4":
            return await self.snapshot()
        target = path.with_suffix(".mp4")
        try:
            if target.exists() and target.stat().st_size > 0:
                return await self.snapshot()
        except OSError:
            pass
        async with self._lock:
            if self._conversion_active:
                raise CommandError("MP4 conversion already running")
            self._conversion_active = True
            self._conversion_progress_percent = 0
            self._conversion_source = path.name
            self._conversion_target = target.name
            self._conversion_last_error = None
            self._conversion_blocks_recording = True
            self._prepare_conversion_algorithm_state_unlocked()
            state = self._snapshot_unlocked().to_dict()
        await self.events.publish({"type": "state", "state": state})
        self._conversion_task = asyncio.create_task(self._convert_capture_paths_to_mp4([path]), name="equip1-convert-mp4")
        return state

    async def delete_capture(self, name: str, *, include_related: bool = False) -> dict[str, Any]:
        async with self._lock:
            self._poll_recorder_unlocked()
            if self.recorder.state.active:
                raise CommandError("Stop recording before deleting captures")
            if self._storage_operation_active():
                raise CommandError("Storage is mounting")
            if self._usb_transfer_active() or self._usb_storage_starting():
                raise CommandError("USB disk mode is active")
        deleted = await asyncio.to_thread(self.storage.delete_capture, str(name or ""), include_related=include_related)
        if not deleted:
            raise CommandError("Capture not found")
        if self._last_capture_name and self.storage.capture_path(self._last_capture_name) is None:
            self._last_capture_name = None
        await self._sync_storage("capture deletion")
        self._captures_cache = None
        await self.publish_captures()
        return await self.snapshot()

    def _assert_star_allowed(self) -> None:
        # Recording is fine (that is the point: star the take while rolling);
        # only refuse while the data drive is not ours to write.
        if self._storage_operation_active():
            raise CommandError("Storage is mounting")
        if self._usb_transfer_active() or self._usb_storage_starting():
            raise CommandError("USB disk mode is active")

    async def set_capture_starred(self, name: str, starred: Any) -> dict[str, Any]:
        self._assert_star_allowed()
        name = str(name or "")
        value = await asyncio.to_thread(self.storage.set_starred, name, _coerce_bool(starred))
        if value is None:
            raise CaptureNotFoundError("Capture not found")
        await self._publish_star_change(name, value)
        return {"name": name, "starred": value}

    async def toggle_current_star(self) -> dict[str, Any]:
        """Device button: toggle the star of the clip being recorded, else of
        the clip just recorded. A no-op (not an error) when there is neither,
        so a stray button press never puts the OLED into an error screen."""
        self._assert_star_allowed()
        async with self._star_lock:
            name = self.recorder.state.filename if self.recorder.state.active else self._last_capture_name
            if name:
                starred = not await asyncio.to_thread(self.storage.is_starred, name)
                value = await asyncio.to_thread(self.storage.set_starred, name, starred)
                if value is not None:
                    await self._publish_star_change(name, value, publish_state=False)
        return await self.publish_state()

    async def _publish_star_change(self, name: str, starred: bool, *, publish_state: bool = True) -> None:
        # Patch the cached list instead of rescanning the folder: a star only
        # changes one take, and a rescan of thousands of clips per tap is waste.
        stem = Path(name).stem
        if self._captures_cache is not None:
            _, captures = self._captures_cache
            for capture in captures:
                if Path(str(capture.get("name") or "")).stem == stem:
                    capture["starred"] = starred
            await self.events.publish({"type": "captures", "captures": [dict(capture) for capture in captures]})
        else:
            await self.publish_captures()
        if publish_state:
            await self.publish_state()

    def _configured_deinterlace_algorithm(self) -> str:
        if not self.mp4_deinterlace:
            return "off"
        weights_path = Path(self.nnedi_weights).expanduser() if self.nnedi_weights else None
        return "nnedi3" if weights_path and weights_path.is_file() else "yadif"

    def _prepare_conversion_algorithm_state_unlocked(self) -> None:
        algorithm = self._configured_deinterlace_algorithm()
        self._conversion_deinterlace_algorithm = algorithm
        self._conversion_deinterlace_fallback = self.mp4_deinterlace and algorithm != "nnedi3"

    def _set_conversion_algorithm(self, algorithm: str) -> None:
        if algorithm != self._conversion_deinterlace_algorithm:
            self._debug_log(f"mp4 conversion using deinterlace_algorithm={algorithm}")
        self._conversion_deinterlace_algorithm = algorithm
        self._conversion_deinterlace_fallback = self.mp4_deinterlace and algorithm != "nnedi3"

    def _assert_capture_write_allowed_unlocked(self) -> None:
        self._poll_recorder_unlocked()
        if self.recorder.state.active:
            raise CommandError("Stop recording before converting captures")
        if self._storage_operation_active():
            raise CommandError("Storage is mounting")
        if self._usb_transfer_active() or self._usb_storage_starting():
            raise CommandError("USB disk mode is active")
        if self._conversion_active:
            raise CommandError("MP4 conversion already running")

    def _mp4_conversion_sources(self, captures: list[dict[str, Any]]) -> list[Path]:
        sources: list[Path] = []
        seen: set[Path] = set()
        for capture in captures:
            name = str(capture.get("name") or "")
            path = self.storage.capture_path(name)
            if path is None or path.suffix.lower() == ".mp4":
                continue
            if self.storage.capture_ffmpeg_unsupported(path) is not None:
                continue  # DVCPRO HD 1035i: ffmpeg cannot decode it
            target = path.with_suffix(".mp4")
            try:
                if target.exists() and target.stat().st_size > 0:
                    continue
            except OSError:
                continue
            if path not in seen:
                seen.add(path)
                sources.append(path)
        return sources

    async def set_auto_storage_switch(self, enabled: Any) -> dict[str, Any]:
        async with self._lock:
            self.auto_storage_switch = _coerce_bool(enabled)
            state = self._snapshot_unlocked().to_dict()
        await asyncio.to_thread(self._save_auto_storage_switch)
        await self.events.publish({"type": "state", "state": state})
        return state

    async def set_hdmi_preview_enabled(self, enabled: Any) -> dict[str, Any]:
        async with self._lock:
            self.hdmi_preview_enabled = _coerce_bool(enabled)
            state = self._snapshot_unlocked().to_dict()
        await asyncio.to_thread(self._save_hdmi_preview_enabled)
        await self.events.publish({"type": "state", "state": state})
        return state

    async def set_oled_rotate_180(self, enabled: Any) -> dict[str, Any]:
        async with self._lock:
            self.oled_rotate_180 = _coerce_bool(enabled)
            state = self._snapshot_unlocked().to_dict()
        await asyncio.to_thread(self._save_oled_rotate_180)
        await self.events.publish({"type": "state", "state": state})
        return state

    async def set_camera_rec_trigger(self, enabled: Any) -> dict[str, Any]:
        next_enabled = _coerce_bool(enabled)
        async with self._lock:
            self._poll_recorder_unlocked()
            if next_enabled != self.camera_rec_trigger and self.recorder.state.active:
                # Adding or removing the config ROM unit resets the bus.
                raise CommandError("Stop recording before changing camera REC trigger")
            self.camera_rec_trigger = next_enabled
            if next_enabled != self.camera_trigger.running:
                # Adding or removing the unit resets the bus: stop dvgrab
                # first, as start_monitor() does; the monitor loop respawns it
                # once start()/stop() return after that reset.
                await self.preview.stop()
                await self.dv.stop()
            if next_enabled and not self.camera_trigger.running:
                await asyncio.to_thread(self.camera_trigger.start)
            elif not next_enabled and self.camera_trigger.running:
                await asyncio.to_thread(self.camera_trigger.stop)
            state = self._snapshot_unlocked().to_dict()
        await asyncio.to_thread(self._save_camera_rec_trigger)
        await self.events.publish({"type": "state", "state": state})
        return state

    def camera_trigger_frames(self) -> dict[str, Any]:
        snap = self.camera_trigger.snapshot()
        return {"enabled": self.camera_rec_trigger, "active": snap.active, "status": snap.status, "frames": snap.frames}

    def _on_camera_trigger_command(self, action: str):
        # Called on the fw-avc-target thread after the AV/C response is sent.
        loop = self._loop
        if loop is None or not loop.is_running():
            raise RuntimeError("daemon event loop is not running")
        return asyncio.run_coroutine_threadsafe(self._camera_trigger_command(action), loop)

    async def _camera_trigger_command(self, action: str) -> None:
        self._debug_log(f"camera REC trigger action={action}")
        try:
            if action == "record":
                await self.start_recording()
            elif action == "stop":
                await self.stop_recording()
        except Exception as exc:
            if isinstance(exc, CommandError) and str(exc) == "Already recording":
                return
            log(f"Camera REC trigger {action} failed: {exc}", level="warning")
            self.camera_trigger.intent_failed(f"{action}: {exc}")
            await self.publish_state()

    def _save_camera_rec_trigger(self) -> None:
        try:
            self.settings.save_camera_rec_trigger(self.camera_rec_trigger)
        except OSError as exc:
            self._debug_log(f"could not save settings to {self.settings.path}: {exc}")

    def _camera_trigger_state_unlocked(self, mode: str, recording_active: bool) -> CameraTriggerState:
        # Hand the listener thread a fresh, immutable view of the recorder so
        # status polls are answered truthfully (recording vs stopped).
        self.camera_trigger.update_status(
            TargetStatus(
                recording=recording_active,
                can_record=mode not in {"mounting", "usb_transfer", "storage_full", "converting"},
                signal_mode=signal_mode_for_stream(self.dv.stream_format, self.dv.stream_is_50hz, self.dv.dif_profile),
                stream_format=self.dv.stream_format,
            )
        )
        snap = self.camera_trigger.snapshot()
        return CameraTriggerState(
            enabled=self.camera_rec_trigger,
            active=snap.active,
            status=snap.status if self.camera_rec_trigger else "off",
            local_node=snap.local_node,
            controller=snap.controller,
            last_command=snap.last_command,
            last_command_at=snap.last_command_at,
            reported_state=snap.reported_state,
            error=snap.error,
        )

    async def set_follow_camera_tape(self, enabled: Any) -> dict[str, Any]:
        next_enabled = _coerce_bool(enabled)
        if next_enabled != self.follow_camera_tape:
            self.follow_camera_tape = next_enabled
            if next_enabled:
                self._start_tape_follow()
            else:
                # A recording the tape started keeps running; it just stops
                # following the tape.
                await self._stop_tape_follow()
        await asyncio.to_thread(self._save_follow_camera_tape)
        return await self.publish_state()

    def _save_follow_camera_tape(self) -> None:
        try:
            self.settings.save_follow_camera_tape(self.follow_camera_tape)
        except OSError as exc:
            self._debug_log(f"could not save settings to {self.settings.path}: {exc}")

    def _start_tape_follow(self) -> None:
        if self._loop is None:
            return  # start_monitor starts it once the loop runs
        self.tape_follower.reset()
        self._tape_follow_error = None
        if self._tape_task is None:
            self._tape_samples = asyncio.Queue()
            self._tape_task = asyncio.create_task(self._tape_follow_loop(), name="equip1-tape-follow")
        self.tape_watcher.start()

    async def _stop_tape_follow(self) -> None:
        if self.tape_watcher.running:
            await asyncio.to_thread(self.tape_watcher.stop)
        if self._tape_task is not None:
            self._tape_task.cancel()
            try:
                await self._tape_task
            except asyncio.CancelledError:
                pass
            self._tape_task = None
            self._tape_samples = None
        self.tape_follower.reset()

    def _on_tape_sample(self, tape_state: str) -> None:
        # Called on the tape-follow thread; hand the sample to the loop.
        loop, queue = self._loop, self._tape_samples
        if loop is None or queue is None:
            return
        try:
            loop.call_soon_threadsafe(queue.put_nowait, tape_state)
        except RuntimeError:
            pass  # loop closed during shutdown

    async def _tape_follow_loop(self) -> None:
        # One consumer, so a slow start_recording (stream classification can
        # take ~2 s) is finished before the next sample is judged.
        queue = self._tape_samples
        while True:
            tape_state = await queue.get()
            try:
                await self._follow_tape_sample(tape_state)
            except Exception as exc:
                log(f"tape follow: {exc}", level="warning")

    async def _follow_tape_sample(self, tape_state: str) -> None:
        recorder_state = self.recorder.state
        decision = self.tape_follower.observe(
            tape_state,
            recording_active=recorder_state.active,
            recording_filename=recorder_state.filename,
        )
        if decision == START:
            self._debug_log(f"tape follow: tape entered record ({tape_state}); starting")
            try:
                state = await self.start_recording()
            except CommandError as exc:
                self.tape_follower.start_failed()
                if str(exc) != "Already recording":  # UI or DV Control was first
                    self._tape_follow_error = f"start failed: {exc}"
                    log(f"tape follow: start failed: {exc}", level="warning")
                    await self.publish_state()
                return
            self._tape_follow_error = None
            self.tape_follower.started((state.get("recording") or {}).get("filename"))
        elif decision == STOP:
            owned = self.tape_follower.owned_filename
            self._debug_log(f"tape follow: tape left record ({tape_state}); stopping {owned}")
            self.tape_follower.stopped()
            await self.stop_recording(only_filename=owned)

    def _tape_follow_state_unlocked(self) -> TapeFollowState:
        snap = self.tape_watcher.snapshot()
        return TapeFollowState(
            enabled=self.follow_camera_tape,
            status=snap.status if self.follow_camera_tape else "off",
            tape_state=snap.tape_state if self.follow_camera_tape else None,
            following=self.tape_follower.following,
            device=snap.device,
            transactions=snap.transactions,
            detail=self._tape_follow_error or snap.detail,
        )

    async def set_light_color(self, payload: Any) -> dict[str, Any]:
        colors = _coerce_colors(payload, self._lights_count)
        if colors is None:
            raise CommandError("Invalid light color")
        async with self._lock:
            self.lights_default_colors = colors
            state = self._snapshot_unlocked().to_dict()
        await asyncio.to_thread(self._save_light_settings)
        await self.events.publish({"type": "state", "state": state})
        return state

    async def set_lights_enabled(self, enabled: bool) -> dict[str, Any]:
        async with self._lock:
            self.lights_enabled = _coerce_bool(enabled)
            state = self._snapshot_unlocked().to_dict()
        await asyncio.to_thread(self._save_light_settings)
        await self.events.publish({"type": "state", "state": state})
        return state

    async def set_lights_brightness(self, brightness: Any) -> dict[str, Any]:
        value = _coerce_brightness(brightness)
        if value is None:
            raise CommandError("Invalid light brightness")
        async with self._lock:
            self.lights_brightness = value
            state = self._snapshot_unlocked().to_dict()
        await asyncio.to_thread(self._save_light_settings)
        await self.events.publish({"type": "state", "state": state})
        return state

    async def switch_storage_usb(self) -> dict[str, Any]:
        return await self._switch_storage("usb")

    async def switch_storage_sd(self) -> dict[str, Any]:
        return await self._switch_storage("sd")

    async def _switch_storage(self, target: str, publish_pre_state: bool = True) -> dict[str, Any]:
        async with self._storage_switch_lock:
            await self._prepare_storage_switch(publish_pre_state=publish_pre_state)
            await self._set_transient_mode("mounting")
            result = await asyncio.to_thread(
                subprocess.run,
                ["/usr/sbin/equip1-storage-switch", target],
                check=False,
                capture_output=True,
                text=True,
                timeout=90,
            )
            self._storage_snapshot_cache = None
            self._captures_cache = None
            self._last_capture_name = None
            if result.returncode != 0:
                detail = (result.stderr or result.stdout or f"Storage switch to {target} failed").strip()
                self.error = ErrorState(message="Storage switch failed", detail=detail)
                state = await self._finish_storage_operation()
                await self.publish_captures_for_state(state)
                raise CommandError(detail)
            self.error = None
            state = await self._finish_storage_operation()
            await self.publish_captures_for_state(state)
            return state

    async def _prepare_storage_switch(self, publish_pre_state: bool = True) -> None:
        async with self._lock:
            self._poll_recorder_unlocked()
            if self.recorder.state.active:
                raise CommandError("Stop recording before switching storage")
            if self._storage_operation_active():
                raise CommandError("Storage is mounting")
            if self._usb_transfer_active() or self._usb_storage_starting():
                raise CommandError("USB disk mode is active")
            # Stop the shared DV/preview subprocesses before the helper checks
            # for dvgrab. This avoids switching storage while any capture-related
            # process is still alive, without silently stopping an active recording.
            await self.preview.stop()
            await self.dv.stop()
            state = self._snapshot_unlocked().to_dict()
        if publish_pre_state:
            await self.events.publish({"type": "state", "state": state})
        await asyncio.to_thread(subprocess.run, ["sync"], check=False, timeout=10)

    async def list_captures(self) -> list[dict]:
        if self._storage_operation_active() or self._usb_transfer_active():
            return []
        return await self._list_captures_cached()

    async def _list_captures_cached(self, *, force: bool = False) -> list[dict]:
        now = time.monotonic()
        if not force and self._captures_cache is not None:
            cached_at, captures = self._captures_cache
            if now - cached_at <= self._captures_cache_ttl:
                return [dict(capture) for capture in captures]

        started = time.perf_counter()
        captures = await asyncio.to_thread(self.storage.list_captures)
        perf.log_elapsed("storage.list_captures", started)
        self._captures_cache = (now, [dict(capture) for capture in captures])
        return captures

    async def publish_captures(self) -> list[dict]:
        captures = await self._list_captures_cached(force=True)
        await self.events.publish({"type": "captures", "captures": captures})
        return captures

    async def publish_captures_for_state(self, state: dict[str, Any]) -> list[dict]:
        self._last_captures_storage_key = self._captures_storage_key(state)
        if state.get("mode") in {"mounting", "usb_transfer"}:
            captures: list[dict] = []
            self._captures_cache = (time.monotonic(), [])
        else:
            captures = await self._list_captures_cached(force=True)
        await self.events.publish({"type": "captures", "captures": captures})
        return captures

    async def publish_captures_if_storage_changed(self, state: dict[str, Any]) -> list[dict] | None:
        key = self._captures_storage_key(state)
        if key == self._last_captures_storage_key:
            return None
        return await self.publish_captures_for_state(state)

    @staticmethod
    def _captures_storage_key(state: dict[str, Any]) -> tuple[Any, ...]:
        storage = state.get("storage") or {}
        return (
            state.get("mode") in {"mounting", "usb_transfer"},
            storage.get("capture_dir"),
            storage.get("device"),
            storage.get("device_kind"),
            storage.get("mount_point"),
            storage.get("filesystem_type"),
            storage.get("total_bytes"),
        )

    async def capture_path(self, name: str) -> Path | None:
        return await asyncio.to_thread(self.storage.capture_path, name)

    async def thumbnail_path(self, name: str) -> Path | None:
        return await asyncio.to_thread(self.storage.thumbnail_path, name)

    async def preview_stream(self):
        return await self._acquire_stream("mjpeg")

    async def mkv_stream(self, takeover: bool = False):
        return await self._acquire_stream("mkv", takeover=takeover)

    async def _acquire_stream(self, kind: str, takeover: bool = False):
        # MJPEG (browser preview) and Matroska (VLC/network players) share the
        # single FireWire claim and the preview busy-lock, so only one consumer
        # is ever active at a time.
        state = await self.snapshot()
        self._debug_log(f"{kind} stream requested mode={state['mode']} connected={state['camera']['connected']}", verbose=True)
        if state["mode"] in {"mounting", "usb_transfer"}:
            raise CommandError("Live streaming is not available while storage is unavailable")
        if not state["camera"]["connected"]:
            raise CommandError("No DV/HDV camera detected")
        try:
            if self.preview.active:
                active_seconds = self.preview.active_seconds
                stale_after = float(os.environ.get("EQUIP1_PREVIEW_STALE_SECONDS", "12"))
                if active_seconds < stale_after and not takeover:
                    raise CommandError(f"Stream already active ({active_seconds:.1f}s)")
                reason = "takeover" if takeover else "stale"
                self._debug_log(f"stream active for {active_seconds:.1f}s; stopping {reason} stream")
                try:
                    await asyncio.wait_for(self.preview.stop(), timeout=4.0)
                    self._debug_log("stale stream stopped before new stream")
                except asyncio.TimeoutError:
                    self._debug_log("stale stream stop timed out; starting new stream anyway")
            # Both idle and recording preview read the same live DV/HDV stream; the
            # only difference is a lighter filter while recording so the browser
            # feed yields CPU to the capture write.
            await self.dv.ensure_running(True)
            stream_format = await self.dv.wait_for_stream_format(timeout=2.0)
            if stream_format == STREAM_FORMAT_UNKNOWN:
                raise CommandError("Could not determine DV/HDV stream format")
            recording = state["mode"] == "recording"
            if kind == "mkv":
                return self.preview.stream_mkv(recording=recording)
            return self.preview.stream(recording=recording)
        except Exception as exc:
            raise CommandError(str(exc)) from exc

    def preview_media_type(self) -> str:
        return self.preview.media_type

    def mkv_media_type(self) -> str:
        return self.preview.mkv_media_type

    def _debug_log(self, message: str, verbose: bool = False) -> None:
        if verbose and not debug_enabled():
            return
        try:
            stamp = datetime.now(timezone.utc).isoformat()
            log_path = Path(os.environ.get("EQUIP1_DAEMON_DEBUG_LOG", "/var/log/equip1/daemon-debug.log"))
            log_path.parent.mkdir(parents=True, exist_ok=True)
            with log_path.open("a", encoding="utf-8") as handle:
                handle.write(f"{stamp} {message}\n")
        except OSError:
            pass

    async def _finalize_recording(self, prefix: str, recorded_at_hint: datetime | None = None) -> None:
        try:
            capture_path = self.capture_dir / prefix
            recorded_at = await asyncio.to_thread(
                stamp_file_from_dv_recording_date,
                capture_path,
            )
            if recorded_at is None and recorded_at_hint is not None:
                recorded_at = await asyncio.to_thread(self._stamp_capture_mtime, capture_path, recorded_at_hint)
            if recorded_at is not None:
                self._captures_cache = None
                self._debug_log(f"recorder stamped filename={prefix} recorded_at={recorded_at.isoformat()}")
        except Exception as exc:
            log(f"Recording finalization failed for {prefix}: {exc}", level="warning")
        finally:
            await self._sync_storage("recording finalization")
            # Re-publish after mtime stamping/global sync, then again after the
            # thumbnail is rendered. If enabled, the raw DV capture is then
            # converted to a laptop-friendly MP4 in the background.
            await self.publish_captures()
            await self._generate_thumbnails(prefix)
            await self._maybe_convert_recording_to_mp4(prefix)

    def _set_conversion_progress(self, percent: int) -> None:
        next_percent = max(0, min(100, int(percent)))
        if next_percent == self._conversion_progress_percent:
            return
        self._conversion_progress_percent = next_percent
        now = time.monotonic()
        if next_percent not in {0, 100} and now - self._last_conversion_progress_publish < 0.75:
            return
        self._last_conversion_progress_publish = now
        loop = self._loop
        if loop and loop.is_running():
            loop.call_soon_threadsafe(lambda: asyncio.create_task(self.publish_state()))

    async def _maybe_convert_recording_to_mp4(self, filename: str) -> None:
        if not self.auto_convert_mp4:
            return
        source_path = self.capture_dir / filename
        if source_path.suffix.lower() == ".mp4":
            self._debug_log(f"mp4 conversion skipped for MP4 capture {filename}")
            return
        unsupported = await asyncio.to_thread(self.storage.capture_ffmpeg_unsupported, source_path)
        if unsupported is not None:
            log(f"MP4 conversion skipped for {filename}: {unsupported}")
            return
        while True:
            async with self._lock:
                active = self._conversion_active
            if not active:
                break
            await asyncio.sleep(1.0)
        await self._convert_capture_paths_to_mp4([source_path], blocks_recording=self.auto_convert_mp4_mode != "background")

    async def _convert_capture_paths_to_mp4(self, sources: list[Path], *, blocks_recording: bool = True) -> None:
        try:
            for source_path in sources:
                await self._convert_capture_path_to_mp4(source_path, blocks_recording=blocks_recording)
        finally:
            await self._sync_storage("mp4 conversion")
            await self.publish_captures()
            async with self._lock:
                self._conversion_active = False
                self._conversion_blocks_recording = True
                state = self._snapshot_unlocked().to_dict()
            await self.events.publish({"type": "state", "state": state})
            if self._conversion_task is asyncio.current_task():
                self._conversion_task = None

    async def _convert_capture_path_to_mp4(self, source_path: Path, *, blocks_recording: bool = True) -> None:
        target_path = source_path.with_suffix(".mp4")
        async with self._lock:
            self._conversion_active = True
            self._conversion_blocks_recording = blocks_recording
            self._conversion_progress_percent = 0
            self._conversion_source = source_path.name
            self._conversion_target = target_path.name
            self._conversion_last_error = None
            self._prepare_conversion_algorithm_state_unlocked()
            state = self._snapshot_unlocked().to_dict()
        await self.events.publish({"type": "state", "state": state})
        try:
            converted = await asyncio.to_thread(
                self.storage.convert_capture_to_mp4,
                source_path,
                self.ffmpeg_bin,
                self.mp4_quality,
                self._set_conversion_progress,
                self.mp4_deinterlace,
                self.nnedi_weights,
                self._set_conversion_algorithm,
            )
            async with self._lock:
                self._conversion_progress_percent = 100
                self._conversion_target = converted.name if converted is not None else target_path.name
                self._conversion_last_error = None
            self._debug_log(f"mp4 conversion finished source={source_path.name} target={target_path.name}")
        except Exception as exc:
            async with self._lock:
                self._conversion_last_error = f"{source_path.name}: {exc}"
            log(f"MP4 conversion failed for {source_path.name}: {exc}", level="warning")
        finally:
            await self._sync_storage("mp4 conversion")
            await self.publish_captures()

    @staticmethod
    def _stamp_capture_mtime(path: Path, recorded_at: datetime) -> datetime | None:
        try:
            current = path.stat()
            os.utime(path, (current.st_atime, recorded_at.timestamp()))
        except OSError:
            return None
        return recorded_at

    async def _sync_storage(self, label: str) -> None:
        try:
            await asyncio.to_thread(subprocess.run, ["sync"], check=False, timeout=10)
        except Exception as exc:
            log(f"Storage sync failed after {label}: {exc}", level="warning")

    async def _generate_thumbnails(self, prefix: str) -> None:
        try:
            await asyncio.to_thread(self.storage.generate_thumbnails_for_prefix, prefix, self.ffmpeg_bin)
        except Exception as exc:
            log(f"Thumbnail generation failed for {prefix}: {exc}", level="warning")
        finally:
            await self._sync_storage("thumbnail generation")
            # Re-publish so the web UI picks up the new thumbnail (or the capture
            # even if thumbnailing failed).
            await self.publish_captures()

    async def _monitor_loop(self) -> None:
        while True:
            try:
                async with self._lock:
                    self._poll_recorder_unlocked()
                    state = self._snapshot_unlocked().to_dict()
                    if self.camera_rec_trigger and not self.recorder.state.active and self.camera_trigger.needs_setup:
                        # Advertising resets the bus: only here, under the
                        # lock and while not recording (see camera_trigger.py).
                        # After the snapshot, so the trigger's view is current.
                        await asyncio.to_thread(self.camera_trigger.retry_setup)
                        state = self._snapshot_unlocked().to_dict()
                # Keep the shared DV/HDV source claimed whenever a camera is present
                # (and we are not handing the bus/disk to USB mode), so recording
                # can start instantly on the already-flowing stream. Also stand
                # down while a USB-storage start is still in flight: that flag
                # only flips to "usb_transfer" once the helper succeeds, and the
                # helper refuses to run while dvgrab is alive -- so we must not
                # respawn the source in that window or we deadlock the hand-off.
                want_source = (
                    state["camera"]["connected"]
                    and state["mode"] not in {"mounting", "usb_transfer"}
                    and not self._usb_storage_starting()
                )
                try:
                    await self.dv.ensure_running(want_source)
                except Exception as exc:
                    self._debug_log(f"dv source ensure_running failed: {exc}")
                if state != self._last_state:
                    self._last_state = state
                    await self.events.publish({"type": "state", "state": state})
                switched = await self._auto_switch_storage_if_needed(state)
                if not switched:
                    await self.publish_captures_if_storage_changed(state)
            except Exception as exc:  # keep daemon alive even if probing fails
                async with self._lock:
                    self.error = ErrorState(message="Monitor failed", detail=str(exc))
                    state = self._snapshot_unlocked().to_dict()
                await self.events.publish({"type": "state", "state": state})
            await asyncio.sleep(1.0)

    def _poll_recorder_unlocked(self) -> None:
        if self.recorder.state.active:
            pid = self.recorder.state.pid
            rc = self.recorder.poll()
            if rc is not None:
                detail = self.dv.recording_error or f"recording exited with status {rc} (pid {pid})"
                self.error = ErrorState(message="Recording failed", detail=detail)

    async def _auto_switch_storage_if_needed(self, state: dict[str, Any]) -> bool:
        if not self.auto_storage_switch or self._storage_switch_lock.locked():
            return False
        if self._usb_storage_starting() or state.get("mode") in {"recording", "mounting", "usb_transfer"}:
            return False

        storage = state.get("storage") or {}
        kind = str(storage.get("device_kind") or "unknown")
        usb_present = self._usb_block_present()

        # If the active /data USB was pulled, restore the SD data partition.
        # This is deliberately skipped while recording; hot-swapping the capture
        # target underneath dvgrab is unsafe.
        if kind == "usb" and not usb_present:
            return await self._auto_switch_storage("sd", "USB storage disappeared; switching back to SD")

        # A newly inserted USB stick should become the capture volume when the
        # system is idle. The helper still enforces the unambiguous-exFAT rules.
        if usb_present and kind not in {"usb", "transfer"}:
            return await self._auto_switch_storage("usb", "USB storage detected; switching to USB")
        return False

    async def _auto_switch_storage(self, target: str, reason: str) -> bool:
        now = time.monotonic()
        if now - self._last_auto_storage_attempt_at.get(target, 0.0) < self._auto_storage_cooldown_seconds:
            return False
        self._last_auto_storage_attempt_at[target] = now
        self._debug_log(f"auto storage: {reason}")
        try:
            await self._switch_storage(target, publish_pre_state=False)
            return True
        except Exception as exc:
            self._debug_log(f"auto storage switch to {target} failed: {exc}")
            return False

    @staticmethod
    def _usb_block_present() -> bool:
        return any(Path("/sys/block").glob("sd*"))

    def _storage_operation_active(self) -> bool:
        return self._transient_mode == "mounting"

    async def _set_transient_mode(self, mode: str) -> dict[str, Any]:
        async with self._lock:
            self._transient_mode = mode
            self._storage_snapshot_cache = None
            self._captures_cache = (time.monotonic(), [])
            state = self._snapshot_unlocked().to_dict()
        await self.events.publish({"type": "state", "state": state})
        await self.events.publish({"type": "captures", "captures": []})
        return state

    async def _finish_storage_operation(self) -> dict[str, Any]:
        async with self._lock:
            self._transient_mode = None
            state = self._snapshot_unlocked().to_dict()
        await self.events.publish({"type": "state", "state": state})
        return state

    def _usb_gadget_bound(self) -> bool:
        try:
            return bool((USB_GADGET_DIR / "UDC").read_text(encoding="utf-8").strip())
        except OSError:
            return False

    def _cleanup_stale_usb_storage_state(self) -> None:
        if not USB_STORAGE_ACTIVE_FILE.exists() or self._usb_gadget_bound():
            return
        self._debug_log("removing stale USB disk active marker")
        for path in (USB_STORAGE_ACTIVE_FILE, USB_LOG_EXPORT_INHIBIT_FILE):
            try:
                path.unlink()
            except FileNotFoundError:
                pass
            except OSError as exc:
                self._debug_log(f"could not remove stale {path}: {exc}")

    def _usb_transfer_active(self) -> bool:
        if not USB_STORAGE_ACTIVE_FILE.exists():
            return False
        if self._storage_operation_active() or self._usb_gadget_bound():
            return True
        self._cleanup_stale_usb_storage_state()
        return False

    def _usb_storage_starting(self) -> bool:
        # True from the moment start_usb_storage schedules its task until that
        # task finishes -- covering the window before the ".active" flag exists.
        return self._usb_storage_task is not None and not self._usb_storage_task.done()

    def _storage_snapshot_cached(self):
        now = time.monotonic()
        if self._storage_snapshot_cache is not None:
            cached_at, snapshot = self._storage_snapshot_cache
            if now - cached_at <= self._storage_snapshot_ttl:
                return snapshot
        started = time.perf_counter()
        self._sync_recording_rate()
        snapshot = self.storage.snapshot()
        perf.log_elapsed("storage.snapshot", started)
        self._storage_snapshot_cache = (now, snapshot)
        return snapshot

    def _snapshot_unlocked(self) -> DaemonState:
        started = time.perf_counter()
        self._poll_recorder_unlocked()
        transient_mode = self._transient_mode
        usb_transfer_active = False if transient_mode == "mounting" else self._usb_transfer_active()
        probe_started = time.perf_counter()
        probe = self.camera.probe()
        perf.log_elapsed("camera.probe", probe_started)
        if transient_mode == "mounting":
            storage = StorageState(
                capture_dir=str(self.capture_dir),
                total_bytes=0,
                used_bytes=0,
                free_bytes=0,
                recording_minutes_available=0,
                device="Mounting",
                device_kind="mounting",
                mount_point=None,
                filesystem_type=None,
            )
        elif usb_transfer_active:
            storage = StorageState(
                capture_dir=str(self.capture_dir),
                total_bytes=0,
                used_bytes=0,
                free_bytes=0,
                recording_minutes_available=0,
                device="USB-C",
                device_kind="transfer",
                mount_point=None,
                filesystem_type=None,
            )
        else:
            snapshot = self._storage_snapshot_cached()
            storage = StorageState(
                capture_dir=snapshot.capture_dir,
                total_bytes=snapshot.total_bytes,
                used_bytes=snapshot.used_bytes,
                free_bytes=snapshot.free_bytes,
                recording_minutes_available=snapshot.recording_minutes_available,
                device=snapshot.device,
                device_kind=snapshot.device_kind,
                mount_point=snapshot.mount_point,
                filesystem_type=snapshot.filesystem_type,
            )
        recording_active = self.recorder.state.active
        rec_stats = self.dv.recording_stats() if recording_active else {}
        rec_frames = int(rec_stats.get("frames_written") or 0)
        rec_fps = int(rec_stats.get("timecode_fps") or 25)
        storage_available = transient_mode != "mounting" and not usb_transfer_active
        recording_starred = bool(
            storage_available and recording_active and self.recorder.state.filename
            and self.storage.is_starred(self.recorder.state.filename)
        )
        last_capture_name = self._last_capture_name if storage_available else None
        last_starred = bool(last_capture_name and self.storage.is_starred(last_capture_name))
        if transient_mode == "mounting":
            mode = "mounting"
        elif usb_transfer_active:
            mode = "usb_transfer"
        elif self.error:
            mode = "error"
        elif recording_active:
            mode = "recording"
        elif self._conversion_active and self._conversion_blocks_recording:
            mode = "converting"
        elif storage.recording_minutes_available < 1:
            mode = "storage_full"
        elif not probe.connected:
            mode = "no_camera"
        else:
            mode = "idle"

        network_started = time.perf_counter()
        network = get_network_state(self.host_url_port)
        perf.log_elapsed("network.state", network_started)
        dif_profile = self.dv.dif_profile
        # The UI shows this instead of re-deriving the container rules.
        capture_extension = (
            self._recording_extension().lstrip(".")
            if probe.connected and self.dv.stream_format != STREAM_FORMAT_UNKNOWN
            else None
        )
        state = DaemonState(
            mode=mode,
            camera=CameraState(
                connected=probe.connected,
                name=probe.name,
                device=probe.device,
                format=self.dv.stream_format if probe.connected else "unknown",
                dif_profile=dif_profile.name if probe.connected and dif_profile is not None else None,
                capture_extension=capture_extension,
            ),
            recording=RecordingState(
                active=recording_active,
                filename=self.recorder.state.filename,
                started_at=self.recorder.state.started_at_iso,
                elapsed_seconds=self.recorder.elapsed_seconds(),
                timecode=format_timecode(rec_frames, rec_fps),
                frames=rec_frames,
                timecode_fps=rec_fps,
                pid=self.recorder.state.pid,
                format=self.dv.stream_format if recording_active else "unknown",
                starred=recording_starred,
                last_filename=last_capture_name,
                last_starred=last_starred,
            ),
            storage=storage,
            network=network,
            # Deck status is no longer polled: probing it ran dvcont (AV/C
            # transactions) on the FireWire bus every second, contending with
            # the shared DV/HDV stream. Timecode is parsed passively from raw DV
            # subcode stream instead; on-demand transport commands
            # (deck_command) still use dvcont.
            deck=DeckState(
                available=probe.connected,
                status="unknown",
                timecode=self.dv.latest_timecode if probe.connected else None,
                last_command=self.deck.last_command,
                error=self.deck.last_error,
            ),
            power=self.power.snapshot(),
            lights=LightsState(
                default_colors=[list(color) for color in self.lights_default_colors],
                enabled=self.lights_enabled,
                brightness=self.lights_brightness,
            ),
            capture_naming=CaptureNamingState(
                prefix=self.capture_naming_prefix,
                template=self.capture_naming_template,
            ),
            conversion=ConversionState(
                auto_mp4_enabled=self.auto_convert_mp4,
                auto_mp4_mode=self.auto_convert_mp4_mode,
                mp4_quality=self.mp4_quality,
                mp4_deinterlace_enabled=self.mp4_deinterlace,
                mp4_deinterlace_algorithm=self._conversion_deinterlace_algorithm or self._configured_deinterlace_algorithm(),
                mp4_deinterlace_fallback=self._conversion_deinterlace_fallback if self._conversion_active else (self.mp4_deinterlace and self._configured_deinterlace_algorithm() != "nnedi3"),
                active=self._conversion_active,
                progress_percent=self._conversion_progress_percent,
                source=self._conversion_source,
                target=self._conversion_target,
                last_error=self._conversion_last_error,
            ),
            settings=SettingsState(
                auto_storage_switch=self.auto_storage_switch,
                hdmi_preview_enabled=self.hdmi_preview_enabled,
                oled_rotate_180=self.oled_rotate_180,
                recording_format=self.recording_format,
                camera_rec_trigger=self.camera_rec_trigger,
                follow_camera_tape=self.follow_camera_tape,
                prerecord_seconds=self.prerecord_seconds,
            ),
            camera_trigger=self._camera_trigger_state_unlocked(mode, recording_active),
            tape_follow=self._tape_follow_state_unlocked(),
            prerecord=PrerecordState(**self.dv.prerecord_status()),
            error=self.error,
        )
        perf.log_elapsed("daemon.snapshot_unlocked", started)
        return state
