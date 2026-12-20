# Pre-record

With pre-record on, a recording file starts N seconds before REC was pressed. The shared DV/HDV stream is always flowing while a camera is connected (see [DV/HDV stream, recording, and preview](dv-stream-recording-preview.md)), so the daemon keeps the last N seconds in RAM and writes them ahead of the live stream when a recording starts. It also hides the start lag of camera-triggered recording: footage from the moment the camera's REC flag appeared is already in the buffer.

| Setting | Value |
| --- | --- |
| INI | `[recording] prerecord_seconds` (int seconds, `0` = off) |
| Env override | `EQUIP1_PRERECORD_SECONDS` |
| Range | `0`..`30` |
| Default | `10` |
| REST | `POST /api/settings/prerecord` with `{"seconds": 10}` |
| Web UI | Settings, **Pre-record** card: Off / 5s / 10s / 20s / 30s |
| OLED | Settings, `PRE-REC [OFF/5s/10s/20s/30s]`. A trailing `!` (for example `3s!`) means RAM limited the buffer to that length |

The setting can be changed at any time, also while recording. A shorter value applies at once. A longer value fills up from that moment.

### Default: 10 s

The user asked for 10 s. It costs about 40 MB of RAM for DV and 35 MB for HDV (including the 1 s margin), and that fits inside the RAM budget on every ROCK 2F (1, 2 and 4 GB). The CPU cost is close to zero: one deque append per chunk the reader already has. The price is about 36 MB more storage per DV clip, and files that start 10 s earlier than people who don't know about the feature expect. Set it to `0` to get the old behaviour back.

### Maximum: 30 s

- RAM: 30 s of DV is about 112 MB. That fits the 2 and 4 GB boards but not the 1 GB board, which clamps to about 17 s. A higher maximum would only ever be clamped.
- Write burst: when REC is pressed, the writer has to write N seconds of footage on top of the live stream. With a card that writes 10 MB/s, 30 s of DV takes about 11 s to write while live chunks wait in the recording queue (2048 entries, about 256 MB). Much more than that and a slow card would let the queue fill up.
- Anyone who needs more than 30 s before an event should just keep recording.

## How it works

Code: `src/equip1d/prerecord.py` (buffer and alignment) and a few hooks in `src/equip1d/dvsource.py`.

### Where the buffer lives

In the reader thread's path (`DvSource._reader_run`), after `_prepare_chunk` (format detection, DIF normalisation, date and timecode scanners), and only while no recording is active:

```text
os.read -> _prepare_chunk -> [recording?] -> rec_queue.put(chunk)    (unchanged)
                             [idle + pre-record on] -> PrerollBuffer.append(chunk)
                          -> preview fan-out                         (unchanged)
```

- **Off** (`prerecord_seconds = 0`): `DvSource._preroll` is `None`. The reader runs the same code as before (one extra attribute read per chunk), with no lock and no buffering, and the buffer's memory is freed.
- **Append**: O(1). `deque.append((arrival_time, chunk))` stores the `bytes` object `os.read`/`_prepare_chunk` already created, with no copy and no per-byte work. While the total is over the limit, whole oldest chunks are dropped with `popleft`.
- **Limit**: measured byte rate × (N + 1 s margin) + one read chunk. The rate is measured from the stream in about 1 s windows, and a window that spans a stall longer than 3 s is ignored. The limit is recomputed once per window, not per chunk. Before the first measurement, only the RAM cap bounds the buffer.
- **Not while recording**: the buffer is emptied at REC and fills up again after STOP. Back-to-back clips never share footage. A clip started less than N s after the previous stop gets only the footage since that stop.

### Hand-over (no gap, no duplicate bytes)

`DvSource.start_recording` opens the sink, starts the writer thread, and then, holding `_preroll_lock`:

1. `PrerollBuffer.take()` swaps out the deque in O(1).
2. Puts the resulting `PrerollFlush` into the new (empty) recording queue.
3. Publishes `_rec_queue`.

The reader appends under the same lock, and it checks `_rec_queue` again inside the lock. So every chunk goes to exactly one place: into the pre-roll (before the swap) or into the live queue (after it, behind the pre-roll). The reader holds the lock only for the append, never across `rec_queue.put`, so a slow disk can't make `start_recording` wait. `start_recording` holds it only for the swap. The hand-over happens at REC even if no new chunk arrives, for example when the stream has just stalled. `test_prerecord.sh` checks this with 25 start/stop cycles against a producer writing frame-tagged DV through a real pipe: every file must be one contiguous slice of the produced stream.

### Flush on the writer thread

The recording writer thread receives the `PrerollFlush` as its first queue item. All scanning happens on that thread, never on the reader thread or the event loop:

1. **Age trim**: chunks whose last byte arrived before `REC − N` are dropped (`REC − N − 0.25 s` for HDV, see below). This also throws away stale footage left in the buffer when the stream stalled, for example when the tape stopped or a cable glitched.
2. **Align** to a clean start (below). The leading chunks are joined into a window that doubles in size until a start point is found, usually within the first frame or GOP.
3. **Write** the aligned pre-roll piece by piece. The write stats are updated per piece, so the first-bytes and stall watchdogs see progress. Then the live chunks follow.

MOV/AVI recordings go through the same queue into the ffmpeg stream-copy muxer, which therefore sees one continuous DV stream from the first pre-roll frame. Container timestamps start at 0.

### Clean start points

- **DV / DIF** (DV25 525/60 and 625/50, DVCPRO HD): the first DIF block whose ID is a header block (SCT=0) of DIF sequence 0, channel 0 (Dseq=0, FSC=0, FSP/reserved=1, DBN=0). It must be followed by the two subcode blocks and the first VAUX block of the same sequence. The match is on the block IDs, not on a 120000/144000 frame size. DVCPRO HD channels 1 to 3 also have sequence-0 header blocks, but they don't match because their FSC/FSP bits differ, so the larger DVCPRO HD frames start correctly too. The DIF normaliser runs before buffering, so the pre-roll carries the same normalised IDs as the live stream.
- **HDV / MPEG-TS**: the scan finds 188-byte packet sync (three 0x47 bytes, 188 apart), then follows PAT → PMT → MPEG-2 video PID. The start is the first payload-unit-start packet on that PID whose video PES carries a sequence header (`00 00 01 B3`), which is a GOP start. The most recent PAT and PMT packets before it are written first. If none was buffered before it, the next ones in the buffer are used. Because those are the latest copies, the PAT/PMT continuity counters stay continuous into the live stream. If the GOP header in that packet says the GOP is open, its `broken_link` flag is set (the one byte that changes), so decoders and editors drop the leading B-frames that point into the cut-off previous GOP. Audio packets before the start point are dropped. The cutoff is half a GOP earlier than `REC − N`, so the pre-roll comes out at N ± 0.25 s instead of always short.

If the buffer holds no clean start point at all (for example a garbage stream or a nearly empty buffer), no pre-roll is written and the recording starts with the live stream as before.

### Clearing

The buffer is cleared:

- on camera disconnect or dvgrab exit (reader EOF),
- on every source stop and spawn. Storage switch, USB-C mass-storage mode and daemon shutdown all stop the shared source,
- on any stream format change (`dv` ↔ `hdv`, and future formats): units of two formats are never mixed.

## Filenames, dates and timecode

- The **filename** and `recording.started_at` use the moment REC was pressed (wall clock, or the live DV datecode when the system clock is unset). That is the moment the user means. Captures still sort by when REC was pressed.
- `recording.elapsed_seconds` (the UI timer) counts from REC and does not include the pre-roll.
- The daemon passes `requested_at` (monotonic time at the start of `Equip1Daemon.start_recording`) down to the source, so the pre-roll is measured back from the press even if the command waited briefly for the stream format or the DV date.
- The **file mtime** of raw `.dv` captures is stamped from the first frame's embedded camera datecode. That is an existing convention, and with pre-roll it now gives the time the footage in the file actually starts, N s before REC. This is intended: mtime describes the content.
- The live **timecode** in state is unaffected. The first frame of the file carries the tape timecode from N s earlier.

## State

`state.settings.prerecord_seconds` is the requested value. `state.prerecord` is the live status:

| Field | Meaning |
| --- | --- |
| `requested_seconds` | Requested pre-record length |
| `effective_seconds` | What the buffer can hold. Lower than requested when clamped |
| `clamped` | `true` when the RAM budget limits the buffer (also logged once as a warning) |
| `byte_rate` | Measured stream rate, in bytes/s |
| `limit_bytes` | Current byte limit |
| `buffered_bytes` / `buffered_seconds` | Current fill |
| `ram_cap_bytes`, `mem_total_bytes` | RAM budget and MemTotal at the last configure |
| `last_seconds` / `last_bytes` | Pre-roll actually written into the current or last recording |

## Memory

The budget is read from `/proc/meminfo` each time pre-record is configured (daemon start and every setting change):

```text
cap = min(6 % of MemTotal, 25 % of MemAvailable)
```

If `/proc/meminfo` can't be read (development on macOS), the cap is 56 MB, the 1 GB board's budget. `EQUIP1_MEMINFO_PATH` points the reader at another file, which the tests use to fake 1, 2 and 4 GB boards.

Buffer size for 10 s (N + 1 s margin):

| Format | Rate | 10 s buffer |
| --- | --- | --- |
| DV25 (SD) | ≈ 3.6 MB/s | ≈ 40 MB |
| HDV | ≈ 3.1 MB/s | ≈ 35 MB |
| DVCPRO HD | ≈ 12–14 MB/s | ≈ 132–154 MB |

Longest pre-roll per board (6 % of nominal RAM; the kernel reports MemTotal slightly below nominal, so real values are a little lower):

| Board | Cap | DV25 | HDV | DVCPRO HD (14 MB/s) |
| --- | --- | --- | --- | --- |
| 1 GB | ≈ 64 MB | ≈ 16 s | ≈ 19 s | ≈ 3.5 s |
| 2 GB | ≈ 129 MB | 30 s | 30 s | ≈ 8 s |
| 4 GB | ≈ 258 MB | 30 s | 30 s | ≈ 17 s |

So the 10 s default runs unclamped for DV and HDV on every board, and for DVCPRO HD on the 4 GB board.

When a recording starts, the buffered bytes are handed to the writer, not copied. Peak memory is the pre-roll plus whatever live backlog builds up in the recording queue while the pre-roll is written.

## Storage

`Equip1Daemon.start_recording` requires at least one minute of DV space plus the buffered pre-roll bytes (`StorageManager.has_recording_space(extra_bytes=...)`). The "minutes available" estimate in state does not change, because 10 s does not move a minutes figure.

## Interaction with camera-triggered recording

- Every start goes through `Equip1Daemon.start_recording`: the OLED button, the web dashboard, the [camera REC trigger](camera-rec-trigger.md) (DV Control RECORD) and [follow the camera's tape](follow-camera-tape.md) (tape entered record). So they all get pre-roll the same way, measured back from the moment `start_recording` was called. The lag between the camera's REC and the daemon acting on it (the trigger's FCP round trip, or tape follow's debounce, about 0.25–0.6 s when polling) is covered as long as it is shorter than N.
- The pre-roll is whatever the camera sent before REC: in camera mode that is the live picture during standby or record-pause, and with tape playback it is the tape just before.
- Clips started by the camera in quick REC/PAUSE succession never duplicate frames (the buffer only fills while not recording). A clip started less than N s after the previous one gets a shorter pre-roll.
- If camera triggering wants the file to start exactly at the camera's REC (no pre-roll), set `prerecord_seconds = 0`. A per-trigger override could later pass a different `seconds` to `PrerollBuffer.take`.

## Limits

- Timing uses the time each chunk reached the reader. dvgrab and pipe buffering delay pre-roll and live by the same amount, so the length is right but measured on the arrival clock.
- DV pre-roll is N s to N s + one frame (plus one read chunk). HDV pre-roll is N ± 0.25 s (half a GOP).
- A gap inside the pre-roll window (a stream stall shorter than N s) is kept as it is, so the file then holds less than N s of footage. Footage older than N s before REC is never written.
- Right after a camera connects, the pre-roll can only be as long as the stream has been flowing.
- The byte rate is measured again after every clear. During the first second the buffer is bounded only by the RAM cap.
- Pre-record does not run while the source is stopped (USB-C mass-storage mode, storage switching, no camera).

## Hardware test plan

On a ROCK 2F with the Firehat, for each board size available (1, 2, 4 GB):

1. **DV camera, default 10 s, MOV**: connect the camera and wait 15 s. Check that `state.prerecord.byte_rate` is ≈ 3.6 MB/s, `buffered_seconds` ≥ 10 and `clamped=false`. Press REC on the OLED, record 20 s, stop. `ffprobe` duration ≈ 30 s. The file opens in an editor (Resolve/Premiere/QuickTime) and plays from the first frame. Show a clock to the camera to check that the picture at file start is 10 s before the press.
2. **Same with `.dv` and `.avi`**. For `.dv`, the mtime is the datecode of the first frame (≈ 10 s before the filename's time when the clock is set).
3. **HDV camera** (e.g. HV20/HV30, FX1): same as step 1 with `.m2t`. The file opens in ffmpeg/VLC/an editor without "PMT not found" or broken leading frames. The first decoded frame is an I-frame. Duration ≈ 10 ± 0.3 + recorded.
4. **DVCPRO HD** (once that branch is in): `clamped=true` with the expected effective seconds on 1/2 GB boards (warning in the log, `3s!`-style label on the OLED). The file starts on a frame boundary.
5. **Back-to-back**: stop and restart within 3 s. The second file has ≈ 3 s of pre-roll and no frames repeated from the first.
6. **Stall**: stop the tape (VCR mode) for over 10 s, then play and press REC at once. The file does not start with stale footage from before the stop.
7. **Unplug / replug FireWire, switch storage, enter and leave USB-C disk mode**: after each, the pre-roll restarts from empty (`buffered_bytes` drops to 0).
8. **Load**: record 30 min with browser preview and HDMI preview active and the setting at 30 s. No dropped bytes (`dvsource-debug.log`), no watchdog errors, and the flush at start does not stall the writer on the slowest supported SD card and USB stick.
9. **RAM**: watch `free -m` and the daemon RSS during steps 1 and 8. RSS grows by about the buffer size and stays flat.
10. **Setting changes**: Off → 30 → 5 while idle and while recording. `limit_bytes` follows, and Off frees the buffer (RSS drops).
