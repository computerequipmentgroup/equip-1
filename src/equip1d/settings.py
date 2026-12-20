from __future__ import annotations

import configparser
import os
from pathlib import Path
from typing import Any, Callable

SETTINGS_FILE_DEFAULT = "/etc/equip1/equip-1.ini"
LEGACY_LIGHTS_CONFIG_DEFAULT = "/etc/equip1/lights.json"
LIGHTS_BRIGHTNESS_DEFAULT = 0.25
CAPTURE_FILENAME_PREFIX_DEFAULT = "capture_"
CAPTURE_FILENAME_TEMPLATE_DEFAULT = "{date}_{time}"
AUTO_CONVERT_MP4_DEFAULT = True
AUTO_CONVERT_MP4_MODE_DEFAULT = "background"
AUTO_CONVERT_MP4_MODE_OPTIONS = ("off", "foreground", "background")
RECORDING_FORMAT_DEFAULT = "mov"
RECORDING_FORMAT_OPTIONS = ("dv", "mov", "avi")
MP4_QUALITY_DEFAULT = "high"
MP4_DEINTERLACE_DEFAULT = False
MP4_QUALITY_OPTIONS = ("small", "balanced", "high", "max")
# Camera-triggered recording (AV/C tape recorder target) stays off until it
# has been verified on a real camera; see docs/camera-rec-trigger.md.
CAMERA_REC_TRIGGER_DEFAULT = False
# Follow the camera's tape REC (AV/C TRANSPORT STATE); see docs/follow-camera-tape.md.
FOLLOW_CAMERA_TAPE_DEFAULT = False
FOLLOW_CAMERA_TAPE_POLL_SECONDS_DEFAULT = 0.25
FOLLOW_CAMERA_TAPE_DEBOUNCE_DEFAULT = 2
FOLLOW_CAMERA_TAPE_NOTIFY_DEFAULT = True
# Pre-record: seconds of stream kept in RAM and written ahead of REC; 0 = off.
# See src/docs/prerecord.md for the default and the maximum.
PRERECORD_SECONDS_DEFAULT = 10
PRERECORD_SECONDS_MAX = 30


class Equip1Settings:
    """Small INI-backed settings store for user-facing device preferences.

    The file is intentionally shared across settings areas so future user
    preferences can add sections instead of growing one-off JSON files.
    """

    def __init__(self, path: str | os.PathLike[str] | None = None):
        self.path = Path(path or os.environ.get("EQUIP1_SETTINGS_FILE", SETTINGS_FILE_DEFAULT)).expanduser()

    def get(self, section: str, option: str, default: str | None = None, *, env: str | None = None) -> str | None:
        if env and env in os.environ:
            return os.environ[env]
        parser = self._read()
        if not parser.has_section(section):
            return default
        return parser.get(section, option, fallback=default)

    def get_bool(self, section: str, option: str, default: bool = False, *, env: str | None = None) -> bool:
        if env and env in os.environ:
            return _parse_bool(os.environ[env], default)
        parser = self._read()
        if not parser.has_section(section):
            return default
        try:
            return parser.getboolean(section, option, fallback=default)
        except ValueError:
            return default

    def get_int(self, section: str, option: str, default: int, *, env: str | None = None) -> int:
        value = self.get(section, option, None, env=env)
        if value is None:
            return default
        try:
            return int(value)
        except (TypeError, ValueError):
            return default

    def get_float(self, section: str, option: str, default: float, *, env: str | None = None) -> float:
        value = self.get(section, option, None, env=env)
        if value is None:
            return default
        try:
            return float(value)
        except (TypeError, ValueError):
            return default

    def load_lights(
        self,
        *,
        count: int,
        fallback_colors: list[list[int]],
        coerce_colors: Callable[[Any, int], list[list[int]] | None],
    ) -> tuple[list[list[int]], bool, float] | None:
        parser = self._read()
        if not parser.has_section("lights"):
            return None

        colors = None
        raw_colors = parser.get("lights", "default_colors", fallback=None)
        if raw_colors:
            colors = coerce_colors(_parse_color_list(raw_colors), count)

        try:
            enabled = parser.getboolean("lights", "enabled", fallback=True)
        except ValueError:
            enabled = True
        brightness = self.get_float("lights", "brightness", LIGHTS_BRIGHTNESS_DEFAULT)
        return (colors if colors is not None else fallback_colors), enabled, _clamp_float(brightness, 0.0, 1.0)

    def save_lights(self, *, colors: list[list[int]], enabled: bool, brightness: float) -> None:
        parser = self._read()
        if not parser.has_section("lights"):
            parser.add_section("lights")
        parser.set("lights", "enabled", _format_bool(enabled))
        parser.set("lights", "brightness", _format_float(_clamp_float(brightness, 0.0, 1.0)))
        parser.set("lights", "default_colors", _format_colors(colors))
        self._write(parser)

    def load_capture_naming(self) -> tuple[str, str]:
        prefix = self.get(
            "recording",
            "capture_prefix",
            CAPTURE_FILENAME_PREFIX_DEFAULT,
            env="EQUIP1_CAPTURE_PREFIX",
        )
        template = self.get(
            "recording",
            "filename_template",
            CAPTURE_FILENAME_TEMPLATE_DEFAULT,
            env="EQUIP1_FILENAME_TEMPLATE",
        )
        return (
            prefix if prefix is not None else CAPTURE_FILENAME_PREFIX_DEFAULT,
            template or CAPTURE_FILENAME_TEMPLATE_DEFAULT,
        )

    def save_capture_naming(self, *, prefix: str, template: str) -> None:
        parser = self._read()
        if not parser.has_section("recording"):
            parser.add_section("recording")
        parser.set("recording", "capture_prefix", prefix)
        parser.set("recording", "filename_template", template)
        self._write(parser)

    def load_recording_format(self) -> str:
        value = self.get(
            "recording",
            "recording_format",
            RECORDING_FORMAT_DEFAULT,
            env="EQUIP1_RECORDING_FORMAT",
        )
        return normalize_recording_format(value)

    def save_recording_format(self, value: str) -> None:
        self.save_value("recording", "recording_format", normalize_recording_format(value))

    def load_auto_convert_mp4_mode(self) -> str:
        mode = self.get(
            "recording",
            "auto_convert_mp4_mode",
            None,
            env="EQUIP1_AUTO_CONVERT_MP4_MODE",
        )
        if mode is not None:
            return normalize_auto_convert_mp4_mode(mode)
        enabled = self.get_bool(
            "recording",
            "auto_convert_mp4",
            AUTO_CONVERT_MP4_DEFAULT,
            env="EQUIP1_AUTO_CONVERT_MP4",
        )
        return AUTO_CONVERT_MP4_MODE_DEFAULT if enabled else "off"

    def load_auto_convert_mp4(self) -> bool:
        return self.load_auto_convert_mp4_mode() != "off"

    def save_auto_convert_mp4_mode(self, mode: str) -> None:
        clean = normalize_auto_convert_mp4_mode(mode)
        parser = self._read()
        if not parser.has_section("recording"):
            parser.add_section("recording")
        parser.set("recording", "auto_convert_mp4_mode", clean)
        parser.set("recording", "auto_convert_mp4", _format_bool(clean != "off"))
        self._write(parser)

    def save_auto_convert_mp4(self, enabled: bool) -> None:
        self.save_auto_convert_mp4_mode("foreground" if enabled else "off")

    def load_mp4_quality(self) -> str:
        quality = self.get("recording", "mp4_quality", MP4_QUALITY_DEFAULT, env="EQUIP1_MP4_QUALITY")
        return normalize_mp4_quality(quality)

    def save_mp4_quality(self, quality: str) -> None:
        self.save_value("recording", "mp4_quality", normalize_mp4_quality(quality))

    def load_mp4_deinterlace(self) -> bool:
        return self.get_bool(
            "recording",
            "mp4_deinterlace",
            MP4_DEINTERLACE_DEFAULT,
            env="EQUIP1_MP4_DEINTERLACE",
        )

    def save_mp4_deinterlace(self, enabled: bool) -> None:
        self.save_value("recording", "mp4_deinterlace", _format_bool(enabled))

    def load_camera_rec_trigger(self) -> bool:
        return self.get_bool(
            "recording",
            "camera_rec_trigger",
            CAMERA_REC_TRIGGER_DEFAULT,
            env="EQUIP1_CAMERA_REC_TRIGGER",
        )

    def save_camera_rec_trigger(self, enabled: bool) -> None:
        self.save_value("recording", "camera_rec_trigger", _format_bool(enabled))

    def load_follow_camera_tape(self) -> bool:
        return self.get_bool(
            "recording",
            "follow_camera_tape",
            FOLLOW_CAMERA_TAPE_DEFAULT,
            env="EQUIP1_FOLLOW_CAMERA_TAPE",
        )

    def save_follow_camera_tape(self, enabled: bool) -> None:
        self.save_value("recording", "follow_camera_tape", _format_bool(enabled))

    def load_follow_camera_tape_tuning(self) -> tuple[float, int, bool]:
        """(poll interval seconds, debounce count, try NOTIFY first)."""

        interval = self.get_float(
            "recording",
            "follow_camera_tape_poll_seconds",
            FOLLOW_CAMERA_TAPE_POLL_SECONDS_DEFAULT,
            env="EQUIP1_FOLLOW_CAMERA_TAPE_POLL_SECONDS",
        )
        debounce = self.get_int(
            "recording",
            "follow_camera_tape_debounce",
            FOLLOW_CAMERA_TAPE_DEBOUNCE_DEFAULT,
            env="EQUIP1_FOLLOW_CAMERA_TAPE_DEBOUNCE",
        )
        notify = self.get_bool(
            "recording",
            "follow_camera_tape_notify",
            FOLLOW_CAMERA_TAPE_NOTIFY_DEFAULT,
            env="EQUIP1_FOLLOW_CAMERA_TAPE_NOTIFY",
        )
        return _clamp_float(interval, 0.05, 5.0), max(1, min(10, debounce)), notify

    def load_prerecord_seconds(self) -> int:
        value = self.get(
            "recording",
            "prerecord_seconds",
            None,
            env="EQUIP1_PRERECORD_SECONDS",
        )
        return normalize_prerecord_seconds(value)

    def save_prerecord_seconds(self, value: Any) -> None:
        self.save_value("recording", "prerecord_seconds", str(normalize_prerecord_seconds(value)))

    def save_value(self, section: str, option: str, value: str) -> None:
        parser = self._read()
        if not parser.has_section(section):
            parser.add_section(section)
        parser.set(section, option, value)
        self._write(parser)

    def _read(self) -> configparser.ConfigParser:
        parser = configparser.ConfigParser()
        try:
            parser.read(self.path, encoding="utf-8")
        except configparser.Error:
            # Treat malformed settings as absent rather than taking down the
            # daemon; the next successful save will rewrite the file.
            return configparser.ConfigParser()
        return parser

    def _write(self, parser: configparser.ConfigParser) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self.path.with_name(f".{self.path.name}.tmp")
        with tmp_path.open("w", encoding="utf-8") as handle:
            parser.write(handle)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, self.path)


def _parse_bool(value: str | None, default: bool) -> bool:
    if value is None:
        return default
    return value.strip().lower() not in {"0", "false", "no", "off"}


def _format_bool(value: bool) -> str:
    return "true" if value else "false"


def normalize_recording_format(value: str | None) -> str:
    recording_format = (value or RECORDING_FORMAT_DEFAULT).strip().lower().lstrip(".")
    aliases = {
        "quicktime": "mov",
        "qt": "mov",
        "raw": "dv",
        "dif": "dv",
    }
    recording_format = aliases.get(recording_format, recording_format)
    return recording_format if recording_format in RECORDING_FORMAT_OPTIONS else RECORDING_FORMAT_DEFAULT


def normalize_prerecord_seconds(value: Any) -> int:
    if value is None or (isinstance(value, str) and not value.strip()):
        return PRERECORD_SECONDS_DEFAULT
    if isinstance(value, str) and value.strip().lower() in {"off", "false", "no", "none"}:
        return 0
    try:
        seconds = int(float(value))
    except (TypeError, ValueError):
        return PRERECORD_SECONDS_DEFAULT
    return max(0, min(PRERECORD_SECONDS_MAX, seconds))


def normalize_auto_convert_mp4_mode(value: str | None) -> str:
    mode = (value or AUTO_CONVERT_MP4_MODE_DEFAULT).strip().lower().replace("-", "_")
    aliases = {
        "0": "off",
        "false": "off",
        "no": "off",
        "disabled": "off",
        "disable": "off",
        "on": "foreground",
        "1": "foreground",
        "true": "foreground",
        "yes": "foreground",
        "fg": "foreground",
        "front": "foreground",
        "blocking": "foreground",
        "block": "foreground",
        "backgrounded": "background",
        "bg": "background",
        "back": "background",
        "nonblocking": "background",
        "non_blocking": "background",
        "nonblock": "background",
    }
    mode = aliases.get(mode, mode)
    return mode if mode in AUTO_CONVERT_MP4_MODE_OPTIONS else AUTO_CONVERT_MP4_MODE_DEFAULT


def normalize_mp4_quality(value: str | None) -> str:
    quality = (value or MP4_QUALITY_DEFAULT).strip().lower()
    aliases = {
        "low": "small",
        "medium": "balanced",
        "best": "max",
        "archive": "max",
        "archival": "max",
        "maximum": "max",
        "ultra": "max",
    }
    quality = aliases.get(quality, quality)
    return quality if quality in MP4_QUALITY_OPTIONS else MP4_QUALITY_DEFAULT


def _clamp_float(value: float, minimum: float, maximum: float) -> float:
    return max(minimum, min(maximum, value))


def _format_float(value: float) -> str:
    return f"{value:.3f}".rstrip("0").rstrip(".")


def _format_colors(colors: list[list[int]]) -> str:
    return ";".join(",".join(str(int(channel)) for channel in color[:3]) for color in colors)


def _parse_color_list(raw: str) -> list[list[str]]:
    return [
        [channel.strip() for channel in color.replace("/", ",").split(",")[:3]]
        for color in raw.replace("|", ";").split(";")
        if color.strip()
    ]
