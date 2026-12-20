# DV/HDV stream, recording, and preview

The capture path is built around `src/equip1d/dvsource.py`. It keeps one FireWire capture process alive, auto-detects whether the live bytes are raw DV or native HDV/MPEG-TS, and fans the resulting stream out to recording and preview consumers.

## Why there is one shared source

FireWire DV/HDV devices do not behave well when multiple processes compete for the camera. Older designs often stopped preview, started `dvgrab` for recording, then restarted preview later. That adds latency and can miss the first frames.

Current design:

1. When a camera is present, the daemon starts `dvgrab -buffers <n> -format raw -`.
2. dvgrab uses AV/C to switch to HDV/MPEG-TS output for native HDV sources; otherwise it emits raw DIF frames (DV25, DVCPRO50 or DVCPRO HD). Buildroot builds our dvgrab fork (computerequipmentgroup/dvgrab, from rpster/dvgrab), which receives DVCPRO50/HD itself; see [DVCPRO HD](dvcpro-hd.md).
3. A dedicated OS thread drains the stdout pipe with blocking reads and classifies the first bytes as `dv`, `dvcprohd` or `hdv`. A DIF frame start (header, subcode, VAUX and audio blocks in their fixed order) is checked first and its VS pack gives the DIF profile (`DvSource.dif_profile`); only then is the probe searched for an MPEG-TS packet run.
4. Recording is toggled by opening or closing a file sink on the already-flowing bytes.
5. Preview subscribers receive copies through bounded queues.
6. If the camera disappears, `dvgrab` exits unexpectedly, the muxer/writer fails, no bytes reach the recording writer, or the output file stops growing while the timer is running, the recorder reports an error state.

## Recording path

Important files:

- `src/equip1d/dvsource.py` — owns the `dvgrab` process and the recording write thread.
- `src/equip1d/recorder.py` — records user intent and capture metadata.
- `src/equip1d/service.py` — validates camera/storage state, starts/stops recording, publishes events.

A start command does this:

1. Rejects the command if already recording or USB-C disk mode is active.
2. Probes for a camera.
3. Checks at least one minute of estimated free capture space.
4. Ensures the shared source is running and waits briefly for stream format detection.
   With pre-record on (`prerecord_seconds`, default 10), the free-space check also counts the buffered pre-roll.
5. Opens `capture_YYYYMMDD_HHMMSS.mov` by default for DV, or `.dv`/`.avi` when selected in settings; native HDV always records as `capture_YYYYMMDD_HHMMSS.m2t` in `/data/captures`. MOV/AVI are FFmpeg stream-copy containers, so the original DV essence is preserved. DVCPRO HD records as `.mov` (an `avi` setting is recorded as MOV, since AVI has no DVCPRO HD tag) or `.dv`; the MOV mux forces the right codec tag (`dvh6`, `dvh5`, `dvhp`, `dvhq`). If the ROCK 2F clock is still unset and the stream is DV, the daemon first tries to use the DV camera datecode from the live stream for that timestamp.
6. With pre-record on, writes the last N seconds of the stream (kept in RAM while idle) ahead of the live bytes, starting on a clean DV frame or HDV GOP. See [Pre-record](prerecord.md).
7. Publishes the updated state, including `camera.format` and `recording.format`.

A stop command closes the recording sink and immediately publishes idle state plus the freshly closed capture list, so LEDs/UI do not wait on slower finalization. In the background the daemon reads the first raw DV frames for embedded camera recording date/time when applicable, stamps the capture file mtime when datecode is present, runs `sync`, republishes captures, then generates JPG thumbnails and republishes captures again.

## Preview path

`src/equip1d/preview.py` wraps `ffmpeg` around a `DvSource` subscription:

- `/api/preview.mjpg` transcodes DV or HDV to multipart MJPEG for browsers.
- `/api/stream.mkv` copies raw DV or HDV/MPEG-TS into a Matroska container for VLC and HDMI preview.

The two stream types share one busy lock. Only one preview/MKV consumer should be active at a time. `takeover=1` on `/api/stream.mkv` lets HDMI preempt a stale or browser-owned preview.

## Backpressure rules

Recording is the priority path:

- The `dvgrab` pipe is drained on a dedicated thread, not by the asyncio event loop.
- Preview queues are bounded and drop the oldest queued chunk if a consumer stalls.
- Recording has its own writer thread and queue.
- The pre-record buffer only keeps references to chunks the reader already has (O(1) append). Alignment and the pre-roll write run on the recording writer thread.
- Browser or HDMI preview can glitch without blocking the FireWire read loop.

## DIF header normalization

Some camcorders emit DV DIF blocks that are playable but rejected by parts of `ffmpeg`/libavformat. `DvSource` can normalize the DIF block ID byte at 80-byte boundaries. This runs only after the stream has been classified as raw DV or DVCPRO HD; HDV/MPEG-TS bytes are never normalized. Only the arbitrary low nibble of ID0 changes; ID1 (sequence and channel numbers) is never touched, and decoded DVCPRO HD output is identical before and after.

- Enabled by default: `EQUIP1_DV_NORMALIZE_DIF=1`
- Disable for debugging: `EQUIP1_DV_NORMALIZE_DIF=0`

## Useful tuning knobs

| Variable | Default | Purpose |
| --- | --- | --- |
| `EQUIP1_DV_BUFFERS` | `50` | `dvgrab -buffers` ring size |
| `EQUIP1_DVGRAB_DEBUG` | `0` | `1` adds `-debug all` to the dvgrab command (probe and receive-mode diagnostics in the debug log) |
| `EQUIP1_DV_PIPE_BYTES` | `1048576` | Target kernel pipe size between `dvgrab` and reader; raised to at least 4 MiB once DVCPRO HD is detected |
| `EQUIP1_DV_FORMAT_PROBE_BYTES` | `4096` | Minimum accumulated bytes before an unrecognized stream may default to DV; the default only happens after about 1.16 MB (two DVCPRO HD frames) without a DIF frame start or TS packet run |
| `EQUIP1_DV_RECORD_QUEUE` | `2048` | Recording writer queue length |
| `EQUIP1_RECORDING_FIRST_BYTES_TIMEOUT` | `5.0` | Seconds after record start before failing if no bytes reach the writer or output file |
| `EQUIP1_RECORDING_STALL_TIMEOUT` | `8.0` | Seconds before failing if an active recording stops writing bytes or growing on disk |
| `EQUIP1_DV_PREVIEW_QUEUE` | `32` | Preview subscriber queue length |
| `EQUIP1_PREVIEW_FPS` | `25` | Idle browser preview FPS |
| `EQUIP1_PREVIEW_SIZE` | `720:540` | Idle browser preview size |
| `EQUIP1_PREVIEW_RECORDING_FPS` | `2` | Browser preview FPS while recording |
| `EQUIP1_PREVIEW_RECORDING_SIZE` | `480:360` | Browser preview size while recording |
| `EQUIP1_PREVIEW_STALE_SECONDS` | `12` | Age after which an active stream can be treated as stale |

Prefer changing preview FPS/size before changing DV queue sizes.
