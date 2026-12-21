from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Literal

from .settings import (
    AUTO_CONVERT_MP4_DEFAULT,
    AUTO_CONVERT_MP4_MODE_DEFAULT,
    CAMERA_REC_TRIGGER_DEFAULT,
    CAPTURE_FILENAME_PREFIX_DEFAULT,
    CAPTURE_FILENAME_TEMPLATE_DEFAULT,
    FOLLOW_CAMERA_TAPE_DEFAULT,
    LIGHTS_BRIGHTNESS_DEFAULT,
    MP4_DEINTERLACE_DEFAULT,
    MP4_QUALITY_DEFAULT,
    PRERECORD_SECONDS_DEFAULT,
    RECORDING_FORMAT_DEFAULT,
)

RecorderMode = Literal[
    "booting",
    "no_camera",
    "idle",
    "recording",
    "stopping",
    "converting",
    "storage_full",
    "mounting",
    "usb_transfer",
    "error",
]


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass
class CameraState:
    connected: bool = False
    name: str | None = None
    device: str | None = None
    format: str = "unknown"
    # DIF profile name of a DV/DVCPRO stream (dif.DifProfile.name), and the
    # extension a recording started now would get (without the dot).
    dif_profile: str | None = None
    capture_extension: str | None = None


@dataclass
class RecordingState:
    active: bool = False
    filename: str | None = None
    started_at: str | None = None
    elapsed_seconds: int = 0
    # Timecode of the frames written so far (HH:MM:SS:FF, pre-roll included):
    # counted from the stream, so it stands still when no frames arrive.
    timecode: str = "00:00:00:00"
    frames: int = 0
    timecode_fps: int = 25
    pid: int | None = None
    format: str = "unknown"
    # Star of the clip being recorded, and of the clip recorded last (shown
    # on the OLED; toggled by the up/down buttons while recording).
    starred: bool = False
    last_filename: str | None = None
    last_starred: bool = False


@dataclass
class StorageState:
    capture_dir: str
    total_bytes: int = 0
    used_bytes: int = 0
    free_bytes: int = 0
    recording_minutes_available: int = 0
    device: str | None = None
    device_kind: str = "unknown"
    mount_point: str | None = None
    filesystem_type: str | None = None


@dataclass
class NetworkState:
    ip: str | None = None
    hostname: str | None = None
    url: str | None = None
    mode: str = "offline"
    ssid: str | None = None
    password: str | None = None
    ap_ip: str | None = None
    iface: str | None = None


@dataclass
class DeckState:
    available: bool = False
    status: str = "unknown"
    timecode: str | None = None
    last_command: str | None = None
    error: str | None = None


@dataclass
class ErrorState:
    message: str
    detail: str | None = None
    at: str = field(default_factory=utc_now_iso)


@dataclass
class CaptureNamingState:
    prefix: str = CAPTURE_FILENAME_PREFIX_DEFAULT
    template: str = CAPTURE_FILENAME_TEMPLATE_DEFAULT


@dataclass
class PowerState:
    source: str = "none"
    available: bool = False
    battery_percent: int | None = None
    external_power: bool | None = None
    charging: bool | None = None


@dataclass
class LightsState:
    # Per-LED "standard" colors, one [r, g, b] per physical LED, authored at
    # full 0-255 brightness. Clients (OLED) dim each to the same level as the
    # fixed status colors before emitting. Defaults to full blue on every LED,
    # which dims to the no-camera blue.
    default_colors: list[list[int]] = field(
        default_factory=lambda: [[0, 0, 255], [0, 0, 255], [0, 0, 255]]
    )
    enabled: bool = True
    # Runtime brightness multiplier for normal/status LED output. Defaults to
    # a dim 25% level, while saved user settings can still override it.
    brightness: float = LIGHTS_BRIGHTNESS_DEFAULT


@dataclass
class ConversionState:
    auto_mp4_enabled: bool = AUTO_CONVERT_MP4_DEFAULT
    auto_mp4_mode: str = AUTO_CONVERT_MP4_MODE_DEFAULT
    mp4_quality: str = MP4_QUALITY_DEFAULT
    mp4_deinterlace_enabled: bool = MP4_DEINTERLACE_DEFAULT
    mp4_deinterlace_algorithm: str = "off"
    mp4_deinterlace_fallback: bool = False
    active: bool = False
    progress_percent: int = 0
    source: str | None = None
    target: str | None = None
    last_error: str | None = None


@dataclass
class SettingsState:
    auto_storage_switch: bool = True
    hdmi_preview_enabled: bool = True
    oled_rotate_180: bool = False
    recording_format: str = RECORDING_FORMAT_DEFAULT
    camera_rec_trigger: bool = CAMERA_REC_TRIGGER_DEFAULT
    follow_camera_tape: bool = FOLLOW_CAMERA_TAPE_DEFAULT
    prerecord_seconds: int = PRERECORD_SECONDS_DEFAULT


@dataclass
class CameraTriggerState:
    # Camera-triggered recording: Equip-1 answering as an AV/C tape recorder.
    # enabled is the saved setting; active means the config ROM unit is
    # advertised and the FCP listener is up.
    enabled: bool = CAMERA_REC_TRIGGER_DEFAULT
    active: bool = False
    status: str = "off"
    local_node: str | None = None
    controller: str | None = None
    last_command: str | None = None
    last_command_at: str | None = None
    reported_state: str | None = None
    error: str | None = None


@dataclass
class TapeFollowState:
    # Follow the camera's tape REC. enabled is the saved setting; status is
    # off | no_camera | notify | poll | unsupported | error; tape_state is the
    # last transport mode read from the camera; following means the current
    # recording was started by the tape and will stop with it.
    enabled: bool = FOLLOW_CAMERA_TAPE_DEFAULT
    status: str = "off"
    tape_state: str | None = None
    following: bool = False
    device: str | None = None
    transactions: int = 0
    detail: str | None = None


@dataclass
class PrerecordState:
    # Live pre-record buffer status; settings.prerecord_seconds is the request.
    requested_seconds: int = PRERECORD_SECONDS_DEFAULT
    effective_seconds: float = 0.0
    clamped: bool = False
    byte_rate: int | None = None
    limit_bytes: int = 0
    buffered_bytes: int = 0
    buffered_seconds: float = 0.0
    ram_cap_bytes: int = 0
    mem_total_bytes: int | None = None
    last_seconds: float | None = None
    last_bytes: int | None = None


@dataclass
class DaemonState:
    mode: RecorderMode
    camera: CameraState
    recording: RecordingState
    storage: StorageState
    network: NetworkState
    deck: DeckState
    power: PowerState = field(default_factory=PowerState)
    lights: LightsState = field(default_factory=LightsState)
    capture_naming: CaptureNamingState = field(default_factory=CaptureNamingState)
    conversion: ConversionState = field(default_factory=ConversionState)
    settings: SettingsState = field(default_factory=SettingsState)
    camera_trigger: CameraTriggerState = field(default_factory=CameraTriggerState)
    tape_follow: TapeFollowState = field(default_factory=TapeFollowState)
    prerecord: PrerecordState = field(default_factory=PrerecordState)
    error: ErrorState | None = None
    updated_at: str = field(default_factory=utc_now_iso)

    def to_dict(self) -> dict:
        return asdict(self)
