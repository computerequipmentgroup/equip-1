# Daemon and HTTP API

The daemon is the source of truth for recorder state and control. It is started with:

```sh
PYTHONPATH=src python -m equip1d.main
```

On the appliance image, `S60equip1d` runs the same module from `/opt/equip1`.

## Main modules

- `src/equip1d/main.py` — entrypoint, Uvicorn startup, optional captive portal redirect server; disabled by default so operating systems do not open captive-network assistants.
- `src/equip1d/api.py` — FastAPI routes, streaming responses, WebSocket endpoint, static web dashboard mount.
- `src/equip1d/service.py` — `Equip1Daemon`, command validation, monitor loop, state snapshots, event publishing.
- `src/equip1d/power.py` — optional PiSugar power-manager socket reader for battery status.
- `src/equip1d/models.py` — dataclass state model returned by `/api/state`.
- `src/equip1d/camera.py` and `deck.py` — FireWire camera detection and on-demand AV/C deck commands.
- `src/equip1d/camera_trigger.py` and `avc.py` — optional camera REC trigger: Equip-1 as an AV/C tape recorder target (see [Camera REC trigger](camera-rec-trigger.md)).
- `src/equip1d/tape_follow.py` — follow the camera's tape REC: AV/C TRANSPORT STATE watcher thread on a persistent `/dev/fw*` fd and the start/stop state machine (see [Follow the camera's tape](follow-camera-tape.md)).
- `src/equip1d/fwcdev.py` — the one firewire-cdev ABI layer (ioctls, events, config ROM unit directory) shared by the REC trigger and tape follow.
- `src/equip1d/settings.py` — shared INI settings loader/saver.

## Daemon modes

`state.mode` is one of:

| Mode | Meaning |
| --- | --- |
| `idle` | Camera detected, storage has room, ready to record |
| `no_camera` | No usable DV/HDV camera detected |
| `recording` | A capture file is currently being written |
| `storage_full` | Less than one minute of estimated capture capacity remains |
| `mounting` | `/data` is being mounted, remounted, or switched |
| `usb_transfer` | `/data` is exported over USB-C mass-storage mode |
| `converting` | One or more captures are being converted to MP4 |
| `error` | A command, monitor, recorder, storage, or USB operation failed |

`models.py` also reserves `booting` and `stopping` for UI/state compatibility. While `mounting` or `usb_transfer`, captures are hidden and live streaming is disabled.

## REST endpoints

| Method | Path | Purpose |
| --- | --- | --- |
| `GET` | `/api/state` | Full daemon state snapshot |
| `GET` | `/api/storage` | `state.storage` only |
| `GET` | `/api/system` | CPU, memory, model, and temperature stats |
| `GET` | `/api/network/wifi` | Current Wi-Fi setup/status summary |
| `GET` | `/api/network/wifi/scan` | Best-effort scan for visible SSIDs, including AP-mode scan via `iw ... ap-force` where supported |
| `POST` | `/api/network/wifi` | Save client Wi-Fi `ssid`/`password`, switch from AP to client mode, and restart networking |
| `POST` | `/api/network/ap` | Switch back to Equip-1 access-point mode and restart networking |
| `GET` | `/api/captures` | Capture files and thumbnail/download URLs; each row has `starred`. `?starred=true` returns starred clips only |
| `PUT` | `/api/captures/{name}/star` | Star a clip (its whole take: the original and its `.mp4` share one `<stem>.star` mark). Returns `{"name", "starred": true}` |
| `DELETE` | `/api/captures/{name}/star` | Unstar a clip. `404` for an unknown capture, `409` while `mounting`/`usb_transfer` |
| `GET` | `/api/captures/{name}/download` | Download a capture file by safe basename |
| `GET` | `/api/captures/{name}/thumbnail` | Download generated JPG thumbnail |
| `GET` | `/api/preview.mjpg` | Browser MJPEG preview stream |
| `GET` | `/api/stream.mkv` | Live DV or HDV copied into a Matroska stream for VLC/HDMI |
| `POST` | `/api/time` | Set device clock from browser time only if clock is unset |
| `POST` | `/api/settings/recording-format` | Set full-quality DV recording container to `mov`, `dv`, or `avi` |
| `POST` | `/api/settings/prerecord` | Set pre-record seconds (`seconds`, `0`..`30`, `0` = off). See [Pre-record](prerecord.md) |
| `POST` | `/api/settings/conversion` | Set automatic capture-to-MP4 mode (`off`, Blocking as `foreground`, or `background`), MP4 quality, and MP4 deinterlacing |
| `POST` | `/api/settings/auto-storage-switch` | Enable/disable idle USB/SD automatic switching |
| `POST` | `/api/settings/hdmi-preview` | Persist HDMI preview enabled/disabled for the preview watcher |
| `POST` | `/api/settings/oled-rotation` | Persist built-in OLED 180-degree rotation (`rotate_180` or `enabled`) |
| `POST` | `/api/settings/follow-camera-tape` | Persist and apply [follow the camera's tape](follow-camera-tape.md) (`enabled`) |
| `POST` | `/api/settings/lights` | Set LED enabled/disabled state |
| `POST` | `/api/settings/camera-rec-trigger` | Enable/disable the camera REC trigger (`enabled`); 409 while recording |
| `GET` | `/api/camera-rec-trigger/frames` | Last AV/C frames exchanged with the camera, for bring-up |
| `POST` | `/api/commands/start-recording` | Start recording to `/data/captures` |
| `POST` | `/api/commands/stop-recording` | Stop recording and schedule thumbnails |
| `POST` | `/api/commands/rescan-camera` | Publish a fresh state snapshot |
| `POST` | `/api/commands/deck-play` | Send AV/C play command with `dvcont` |
| `POST` | `/api/commands/deck-stop` | Send AV/C stop command |
| `POST` | `/api/commands/deck-rewind` | Send AV/C rewind command |
| `POST` | `/api/commands/deck-fast-forward` | Send AV/C fast-forward command |
| `POST` | `/api/commands/toggle-star` | Toggle the star of the clip being recorded, else of the clip recorded last (OLED up/down while recording); a no-op if there is none. Returns state |
| `POST` | `/api/commands/clear-error` | Clear current error and republish state |
| `POST` | `/api/commands/usb-storage-start` | Stop capture/preview and export `/data` over USB-C |
| `POST` | `/api/commands/usb-storage-stop` | Stop USB-C mass-storage mode and remount `/data` |
| `POST` | `/api/commands/storage-switch-usb` | Manually switch `/data` to USB-A storage |
| `POST` | `/api/commands/storage-switch-sd` | Manually switch `/data` back to SD fallback |
| `POST` | `/api/commands/convert-all-mp4` | Convert captures missing same-stem `.mp4` sidecars in the background |

Command failures are returned as HTTP `409` with a text `detail`. User errors such as invalid time payloads or Wi-Fi credentials are `400`; missing files are `404`.

The Wi-Fi setup flow is intentionally skippable: devices default to AP mode for direct dashboard control, but software update checks require the device itself to have upstream internet through client Wi-Fi/LAN. Dashboard URLs use the device IP address without an explicit port: `http://10.42.0.1` in AP mode, or the LAN IP shown by state/OLED in client mode. If client Wi-Fi fails to get an IP address, network startup falls back to AP mode.

`state.camera.format` is `"unknown"`, `"dv"` (DV25 and DVCPRO50), `"dvcprohd"`, or `"hdv"`. It starts as `"unknown"` after a camera appears and changes once the shared `dvgrab` stream emits enough bytes to classify the source. For DIF streams `state.camera.dif_profile` names the profile (for example `"dvcprohd-1080i60"`). DV recordings default to `.mov`, with `.dv` and `.avi` selectable through settings. `.mov`/`.avi` are FFmpeg stream-copy containers, not transcoded MP4 exports. Native HDV/MPEG-TS still records as `.m2t`.

`state.tape_follow` reports [follow the camera's tape](follow-camera-tape.md): `enabled` (the setting), `status` (`off`, `no_camera`, `notify`, `poll`, `unsupported`, `error`), `tape_state` (`record`, `record_pause`, `play`, `wind`, `stop`, `load_medium`, `no_camera`, `unknown`), `following` (the current recording was started by the tape and stops with it), `device`, `transactions` (AV/C queries sent since enabling) and `detail` (fallback reason or last error).

`state.settings.prerecord_seconds` is the requested pre-record length. `state.prerecord` reports the live buffer: `effective_seconds`, `clamped` (RAM-limited), measured `byte_rate`, `buffered_bytes`/`buffered_seconds`, `ram_cap_bytes`, and `last_seconds`/`last_bytes` of the pre-roll written into the current or last recording.

`state.recording.starred` is the star of the clip being recorded; `state.recording.last_filename` / `last_starred` describe the clip stopped most recently (in memory only, cleared by a storage switch, a reboot, or deleting that clip). Star changes publish a `captures` event (from the patched cache, no folder rescan) and a `state` event. Design: [clip-stars.md](clip-stars.md).

Example star calls (`PUT /api/captures/{name}/star`, `DELETE /api/captures/{name}/star`):

```sh
curl -X PUT    http://10.42.0.1/api/captures/capture_20261220_101500.mov/star
curl -X DELETE http://10.42.0.1/api/captures/capture_20261220_101500.mov/star
curl 'http://10.42.0.1/api/captures?starred=true'
```

`state.power` is optional PiSugar battery status. When `pisugar-server` is reachable at `/tmp/pisugar-server.sock`, `state.power.available` is `true` and `battery_percent` is populated for the OLED header indicator. Non-PiSugar builds or missing batteries report `available=false`.

## WebSocket events

`WS /api/events` sends an initial `state`, an initial `captures`, then future daemon events:

```json
{ "type": "state", "state": { "mode": "idle" }, "server_sent_at": 1783720000.0 }
{ "type": "captures", "captures": [], "server_sent_at": 1783720001.0 }
```

The WebSocket also accepts settings messages from the web UI:

```json
{ "type": "set-light-color", "colors": [[0, 0, 255], [0, 0, 255], [0, 0, 255]] }
{ "type": "set-lights-enabled", "enabled": true }
{ "type": "set-lights-brightness", "brightness": 0.25 }
{ "type": "set-recording-format", "format": "mov" }
{ "type": "set-auto-convert-mp4", "mode": "background" }
{ "type": "set-mp4-quality", "quality": "high" }
{ "type": "set-mp4-deinterlace", "enabled": true }
```

Light, conversion, storage, HDMI, and OLED rotation settings are persisted through `Equip1Settings` into `/etc/equip1/equip-1.ini`. The OLED UI uses the REST settings endpoints.

## Static dashboard serving

At startup `api.py` mounts `EQUIP1_WEB_DIR` at `/` when it exists. The default is:

```text
src/uis/web/.output/public
```

The Buildroot build runs `npm run generate` and stages this output into `/opt/equip1/uis/web/.output/public`.
