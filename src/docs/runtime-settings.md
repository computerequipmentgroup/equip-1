# Runtime settings

Equip-1 reads user-facing settings from:

```text
/etc/equip1/equip-1.ini
```

The default file is stored in the Buildroot overlay at `src/buildroot/overlay/etc/equip1/equip-1.ini`. Environment variables with matching `EQUIP1_*` names override INI values, which is useful for development and one-off debugging.

## Settings loader

- Python code uses `src/equip1d/settings.py`.
- BusyBox init scripts source `src/buildroot/overlay/etc/equip1/settings-env.sh` and call `equip1_ini_default` to export defaults.
- Light settings are persisted by the daemon back into the INI file.

## Main INI sections

### `[recording]`

| Key | Common env override | Purpose |
| --- | --- | --- |
| `capture_dir` | `EQUIP1_CAPTURE_DIR` | Capture directory, normally `/data/captures` |
| `storage_label` | `EQUIP1_DATA_LABEL` | Preferred USB-A exFAT label, normally `EQUIP1` |
| `data_mount` | `EQUIP1_DATA_MNT` | Mount point for recordings, normally `/data` |
| `data_mount_options` | `EQUIP1_DATA_MOUNT_OPTS` | Mount options, normally `noatime` |
| `auto_storage_switch` | `EQUIP1_AUTO_STORAGE_SWITCH` | Enable idle USB/SD automatic switching |
| `auto_storage_cooldown_seconds` | `EQUIP1_AUTO_STORAGE_COOLDOWN_SECONDS` | Minimum spacing between auto-switch attempts |
| `camera_rec_trigger` | `EQUIP1_CAMERA_REC_TRIGGER` | Start/stop recording from the camera's REC button (Canon DV Control and similar): Equip-1 answers as an AV/C tape recorder. Default `false` until tested on a real camera; can only change while not recording. See [Camera REC trigger](camera-rec-trigger.md) |
| `follow_camera_tape` | `EQUIP1_FOLLOW_CAMERA_TAPE` | Record while the camera's tape records: pressing REC on a tape camcorder starts Equip-1, record pause/stop ends that recording. Recordings started from the UI/OLED are never stopped by it. Default `false`; can change at any time, also while recording. See [Follow the camera's tape](follow-camera-tape.md) |
| `follow_camera_tape_poll_seconds` | `EQUIP1_FOLLOW_CAMERA_TAPE_POLL_SECONDS` | STATUS poll interval used only when the camera does not support AV/C NOTIFY; default `0.25`, clamped to 0.05–5 |
| `follow_camera_tape_debounce` | `EQUIP1_FOLLOW_CAMERA_TAPE_DEBOUNCE` | Agreeing transport answers needed before starting/stopping; default `2` |
| `follow_camera_tape_notify` | `EQUIP1_FOLLOW_CAMERA_TAPE_NOTIFY` | Try AV/C NOTIFY first (`true`, default); `false` forces polling, for bring-up |
| `normalize_dif_headers` | `EQUIP1_DV_NORMALIZE_DIF` | Enable DV/DVCPRO HD DIF header normalization |
| `recording_format` | `EQUIP1_RECORDING_FORMAT` | Full-quality DV recording container: `mov`, `dv`, or `avi`; default `mov`. DVCPRO HD records `avi` as `mov` (see [DVCPRO HD](dvcpro-hd.md)) |
| `prerecord_seconds` | `EQUIP1_PRERECORD_SECONDS` | Seconds of stream kept in RAM and written ahead of REC, `0`..`30`, `0` = off; default `10`. Clamped by RAM, see [Pre-record](prerecord.md) |
| `auto_convert_mp4` | `EQUIP1_AUTO_CONVERT_MP4` | Legacy boolean for completed-capture sidecar `.mp4` conversion; `true` maps to the default `background` mode when no explicit mode is set; default `true` |
| `auto_convert_mp4_mode` | `EQUIP1_AUTO_CONVERT_MP4_MODE` | Auto-conversion mode: `off`, Blocking (`foreground`), or `background`; default `background` |
| `mp4_quality` | `EQUIP1_MP4_QUALITY` | MP4 preset: `small`, `balanced`, `high`, or `max`; default `high` |
| `mp4_deinterlace` | `EQUIP1_MP4_DEINTERLACE` | Apply FFmpeg `nnedi` deinterlacing during MP4 export; default `false` |
| `nnedi_weights` | `EQUIP1_NNEDI_WEIGHTS` | NNEDI weights file for MP4 deinterlacing, default `/opt/equip1/share/nnedi3_weights.bin` |

DV recordings default to `.mov`, with `.dv` and `.avi` available for users who prefer raw DV or AVI containers. `.mov` and `.avi` use FFmpeg stream copy, preserving the original DV video/audio essence without transcoding. HDV sources still record as native `.m2t`. The MP4 export mode labels on the OLED are `[OFF]`, `[FG]` (blocks the next recording while converting), and `[BG]` (background, allows another recording while converting). MP4 quality still uses `mp4_quality`; lower CRF means higher quality and larger files. The OLED settings screen also exposes `FORMAT [MOV/DV/AVI]`, `PRE-REC [OFF/5s/10s/20s/30s]`, and `MP4 deint [ON/OFF]` for export deinterlacing. On-demand Convert all remains available through the API, but not the OLED settings list. See [MP4 export options](mp4-export.md) for the full export flow and preset table.

### `[network]`

| Key | Common env override | Purpose |
| --- | --- | --- |
| `wifi_mode` | `EQUIP1_WIFI_MODE` | `ap`, `client`, or `off`; default `ap` so Wi-Fi setup is skippable |
| `client_ssid` | `EQUIP1_WIFI_CLIENT_SSID` | Saved client Wi-Fi SSID shown in status; credentials live in `/etc/wpa_supplicant.conf` |
| `client_fallback_ap` | `EQUIP1_CLIENT_FALLBACK_AP` | Return to AP mode if client Wi-Fi does not get an IP; default `true` |
| `host` | `EQUIP1_HOST` | Daemon bind host, default `0.0.0.0` |
| `port` | `EQUIP1_PORT` | Daemon/API port, default `80` in the Buildroot image |
| `ap_enabled` | `EQUIP1_AP_ENABLED` | Include AP details in daemon state |
| `ap_iface` | `EQUIP1_AP_IFACE` | AP network interface, default `wlan0` |
| `ap_ssid` | `EQUIP1_AP_SSID` | Access-point SSID |
| `ap_password` | `EQUIP1_AP_PASSWORD` | Access-point password |
| `ap_ip` | `EQUIP1_AP_IP` | Access-point IP, default `10.42.0.1` |
| `captive_enabled` | `EQUIP1_CAPTIVE_ENABLED` | Optional captive redirect server, disabled by default |
| `captive_port` | `EQUIP1_CAPTIVE_PORT` | Optional captive redirect server port |

The web dashboard includes a skippable Network section. Users can stay on the Equip-1 AP for normal recording control, or enter local Wi-Fi credentials so the device itself can reach GitHub for software updates. Dashboard URLs use the device IP address without an explicit port: `http://10.42.0.1` in AP mode, or the LAN IP shown by state/OLED in client mode. The Wi-Fi join UI scans visible SSIDs with a best-effort AP-mode scan where the wireless driver supports it. If client connection fails, the network init script rewrites `wifi_mode = ap` and restores the Equip-1 AP.

### `[preview]`

| Key | Env override | Purpose |
| --- | --- | --- |
| `fps` | `EQUIP1_PREVIEW_FPS` | Browser MJPEG preview FPS while idle |
| `size` | `EQUIP1_PREVIEW_SIZE` | Browser MJPEG preview size while idle |
| `quality` | `EQUIP1_PREVIEW_QUALITY` | MJPEG quality while idle |
| `recording_fps` | `EQUIP1_PREVIEW_RECORDING_FPS` | Lower FPS while recording |
| `recording_size` | `EQUIP1_PREVIEW_RECORDING_SIZE` | Lower size while recording |
| `recording_quality` | `EQUIP1_PREVIEW_RECORDING_QUALITY` | MJPEG quality while recording |
| `filter` | `EQUIP1_PREVIEW_FILTER` | Full custom idle ffmpeg video filter |
| `recording_filter` | `EQUIP1_PREVIEW_RECORDING_FILTER` | Full custom recording ffmpeg video filter |

### `[ui]`

| Key | Env override | Purpose |
| --- | --- | --- |
| `api_base` | `EQUIP1_API_BASE` | OLED API base URL |
| `api_timeout` | `EQUIP1_API_TIMEOUT` | OLED HTTP timeout |
| `state_fetch_interval` | `EQUIP1_STATE_FETCH_INTERVAL` | OLED polling interval |
| `oled_fps` | `EQUIP1_OLED_FPS` | OLED render loop FPS |
| `oled_rotate_180` | `EQUIP1_OLED_ROTATE_180` | Rotate the built-in OLED output 180 degrees |
| `boot_duration_seconds` | `EQUIP1_BOOT_DURATION_SECONDS` | Boot animation duration |
| `boot_hold_seconds` | `EQUIP1_BOOT_HOLD_SECONDS` | Boot logo hold time |

### `[lights]`

| Key | Purpose |
| --- | --- |
| `enabled` | Enables normal/status RGB LED output |
| `default_colors` | Semicolon-separated `r,g,b` triples for each LED |
| `brightness` | Runtime brightness multiplier, `0.0` to `1.0` |

The web UI changes these values over `WS /api/events`; the daemon writes them atomically. The OLED settings screen can also toggle LEDs through the daemon REST API.

The OLED settings screen exposes recording format, auto-MP4 conversion mode, MP4 deinterlacing, on-demand Convert all, auto storage switch, HDMI preview, OLED 180-degree flip, and LED toggles. When auto-MP4 conversion is enabled, the daemon keeps the original full-quality capture and writes a same-stem `.mp4` file after recording finalization. Blocking conversion blocks starting the next recording; background conversion allows it. Both modes publish capture-list/state updates when conversion starts and finishes.

### `[hdmi]`

| Key | Env override | Purpose |
| --- | --- | --- |
| `enabled` | `EQUIP1_HDMI_PREVIEW_ENABLED` | Start the HDMI preview watcher |
| `stream_url` | `EQUIP1_HDMI_STREAM_URL` | MKV stream URL, usually `/api/stream.mkv?takeover=1` |
| `fbdev` | `EQUIP1_HDMI_FBDEV` | Framebuffer device, default `/dev/fb0` |
| `poll_seconds` | `EQUIP1_HDMI_POLL_SECONDS` | HDMI status polling interval |
| `pix_fmt` | `EQUIP1_HDMI_PIX_FMT` | Override framebuffer pixel format |

### `[logging]`

| Key | Env override | Purpose |
| --- | --- | --- |
| `log_level` | `EQUIP1_LOG_LEVEL` | `quiet`, `error`, `warning`, `info`, or `debug` |

Debug logging also enables more verbose performance/debug output in several paths.

## Development-only and low-level knobs

Use these sparingly:

- `EQUIP1_DV_BUFFERS`, `EQUIP1_DV_PIPE_BYTES`, `EQUIP1_DV_RECORD_QUEUE`, `EQUIP1_DV_PREVIEW_QUEUE` for shared DV/HDV source buffering. DVCPRO HD raises the pipe to at least 4 MiB on its own.
- `EQUIP1_MEMINFO_PATH` to read the pre-record RAM budget from a file other than `/proc/meminfo` (tests).
- `EQUIP1_DVGRAB_BIN`, `EQUIP1_DVCONT_BIN`, `EQUIP1_FFMPEG_BIN` to run alternate binaries.
- `EQUIP1_DVGRAB_DEBUG=1` runs dvgrab with `-debug all`, so its one-time probe and receive-mode lines (CIP DBS/FN/FDF, channel, DVCPRO raw receive, DIF alignment) land in `/var/log/equip1/dvsource-debug.log`.
- `EQUIP1_WEB_DIR` to serve a different static dashboard directory.
- `EQUIP1_OLED_MOCK=1` to run OLED code without hardware.
- `EQUIP1_PERF_THRESHOLD_MS` to adjust performance log threshold.
