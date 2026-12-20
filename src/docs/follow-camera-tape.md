# Follow the camera's tape

With `[recording] follow_camera_tape = true` (web: Toggles → **Follow Camera Tape**), Equip-1 records whenever the camera's tape records. Press REC on the camcorder and Equip-1 starts a capture. Press STBY/record pause or stop the tape and that capture ends. The setting is off by default.

Cameras such as the Sony VX2000 never send a record command over FireWire. Every AV/C camcorder with a tape transport does answer the tape subunit's **TRANSPORT STATE** query, so Equip-1 asks the camera what its tape is doing and follows the answer.

Code: `src/equip1d/tape_follow.py` (AV/C frames, `TapeFollower` state machine, `TapeWatcher` thread), `src/equip1d/fwcdev.py` (firewire-cdev ioctls, shared with the camera REC trigger), and the daemon wiring in `src/equip1d/service.py`. Tests: `src/tests/test_follow_camera_tape.sh`, and the end-to-end run in `src/tests/test_simulated_camera.sh` (virtual camera tape REC/STBY with the REC trigger on, the capture starting with its pre-roll).

## How it works

### What goes over the bus

The only frames Equip-1 sends are two 4-byte AV/C status-type queries to the camera's tape recorder subunit (`0x20`). Each is one asynchronous FCP write to the camera's FCP_COMMAND register (`0xFFFFF0000B00`). The camera answers with one write into Equip-1's FCP_RESPONSE register (`0xFFFFF0000D00`).

| Frame | Bytes | Meaning |
| --- | --- | --- |
| NOTIFY TRANSPORT STATE | `03 20 D0 7F` | "Tell me when the transport mode changes" |
| STATUS TRANSPORT STATE | `01 20 D0 7F` | "What is the transport mode now?" |

The answer's opcode and operand carry the mode. The first byte is the response code: `0C` STABLE for STATUS, and `0F` INTERIM then `0D` CHANGED for NOTIFY.

| Answer | Tape state | Effect |
| --- | --- | --- |
| `C2 75` RECORD | `record` | start |
| `C2 7D` RECORD, record pause | `record_pause` | stop |
| `C3 xx` PLAY | `play` | stop |
| `C4 60` WIND, stop | `stop` | stop |
| `C4 xx` WIND, rewind/ff | `wind` | stop |
| `C1 xx` LOAD MEDIUM | `load_medium` | stop |
| no camera on the bus | `no_camera` | stop |
| no answer, NOT IMPLEMENTED `08`, REJECTED `0A`, IN TRANSITION `0B` | `unknown` | nothing |

As in libavc1394 and dvgrab `-record-start`, every RECORD operand except `7D` counts as recording.

Equip-1 never sends a CONTROL command, never changes the camera's mode and never touches isochronous resources. dvgrab keeps streaming on its own, so preview and the recording write path are unaffected. A start or stop goes through `start_recording` / `stop_recording`, the same as a UI button.

### NOTIFY first, polling as fallback

`TapeWatcher` runs on one OS thread (`tape-follow`). It keeps one `/dev/fwN` fd open on the camera for as long as the camera is connected, and it sleeps in `poll()` on that fd plus a wake pipe. It never busy-waits.

1. **Find the camera:** the first `/dev/fw*` whose sysfs `units` lists an AV/C unit (`0x00a02d`) and which is not the local node (GET_INFO `node_id != local_node_id`). Equip-1 then allocates its share of the FCP_RESPONSE register on that fd. juju lets dvgrab, dvcont and the DV Control trigger share the FCP registers. With no camera, the watcher looks again every 1 s.
2. **NOTIFY mode (default):** Equip-1 sends NOTIFY. The camera answers INTERIM with the current mode and later CHANGED once the mode changes. Equip-1 then re-arms at once, and the new INTERIM doubles as the debounce's second answer. While the tape does nothing, nothing is sent except one STATUS check after 2 s of quiet. That check catches cameras that accept NOTIFY but never send CHANGED. A bus reset cancels pending NOTIFYs, so the watcher re-arms after one.
3. **Fallback to polling:** the watcher switches to a STATUS poll every `follow_camera_tape_poll_seconds` (default 0.25 s) in any of these cases:
   - the camera answers NOTIFY with NOT IMPLEMENTED or REJECTED;
   - it answers with STABLE instead of INTERIM;
   - it answers twice not at all;
   - the quiet-time STATUS check catches a missed transport change twice before any CHANGED arrives.

   The fallback reason is in `state.tape_follow.detail`. `follow_camera_tape_notify = false` forces polling.
4. **Errors:** a lost answer or a failed write (ack/rcode error) is `unknown`. In poll mode the watcher backs off to 1 s. After 3 failures in a row it closes and reopens the fd. An unplug (`ENODEV`) closes the fd at once, and the watcher goes back to looking every 1 s. A camera whose STATUS answer is NOT IMPLEMENTED shows `status = unsupported` and is asked again every 1 s.

Frames meant for others are ignored. These include answers to dvcont's deck commands (ACCEPTED/REJECTED to CONTROL), frames from other nodes and writes to other registers. Answers are matched by response code and opcode. Every inbound request is released back to the kernel.

### Start/stop decisions (`TapeFollower`)

`TapeFollower` is pure and has no I/O. It runs on the event loop, fed by one queue consumer, so a slow start (the stream format check can take up to 2 s) finishes before the next answer is judged.

- **Debounce:** a new tape state counts after `follow_camera_tape_debounce` (default 2) agreeing definite answers. `unknown` answers neither count nor reset the count. One stray answer cannot flap the recording, and a lost answer never stops a take.
- **Edge-triggered:** only the tape *entering* record starts a recording. If a tape-started capture ends some other way while the tape keeps recording, it is not restarted. Ways it can end: the UI stops it, a write fails, or storage fills up. A new capture starts only after the tape leaves record and comes back. This is the re-arm lesson from dvgrab `-record-start`, whose re-arm waits for record stop because cameras can "bounce" back into record.
- **Ownership:** only a recording that tape follow started is stopped by the tape. `stop_recording(only_filename=…)` checks the file name under the daemon lock, so a recording started from the UI/OLED is never stopped. That includes a recording swapped in between, and one that was already running when the tape entered record.
- If the start is refused, nothing is owned and nothing is retried until the next record edge. "Storage full" or "No camera" end up in `state.tape_follow.detail`. "Already recording", when the UI or DV Control was first, is ignored quietly.
- Turning the setting off during a tape-started take leaves that take running; it just stops following.

## Transport choice

| Option | Why not / why |
| --- | --- |
| `dvcont status` per poll | One process per poll, and every run rescans all config ROMs and sends SUBUNIT INFO before the one query. It prints "Unknown" for NOT IMPLEMENTED and for no answer alike, and it cannot hold a NOTIFY open. A similar once-per-second dvcont deck probe used to run inside the state snapshot (see `service.py`) and was removed. |
| libavc1394 through ctypes | `avc1394_transaction` waits for one answer with a fixed poll timeout and loops over INTERIM, so it cannot keep a NOTIFY armed while doing anything else. It would also mean new C bindings. |
| **firewire-cdev on a persistent fd** (chosen) | One SEND_REQUEST ioctl per query, and answers arrive as fd events. NOTIFY works naturally, and bus resets and unplugs show up as events/errors on the same fd. No new dependency: `fwcdev.py` is the same ABI layer the DV Control REC trigger uses, and the AV/C byte values come from the trigger's `avc.py`. |

## Cost

- **Bus:** async FCP only, no isochronous bandwidth. Each query is one 4-byte write to the camera plus the camera's 4-byte write back, with acks. NOTIFY mode sends one query per transport change, plus one STATUS per 2 s while quiet: under one query per second. Poll mode at 4 Hz sends 4 queries per second. A DV stream is about 3.6 MB/s of isochronous data, so both are negligible.
- **CPU:**
  - The watcher logic costs about 7 µs of Python per query on the dev Mac (fake bus, no syscalls).
  - End to end with thread wakeups, the dev Mac measured 0.10% of a core at 4 Hz polling, 0.02% in NOTIFY mode and 0.4% at 20 Hz.
  - Estimate for the RK3528 (Cortex-A53, roughly 5–10× slower per Python op): about 0.1–0.3% of one core at 4 Hz, and effectively 0 in NOTIFY mode. That is well under 1%.
  - To measure on hardware, read the `transactions` growth in `state.tape_follow` over 60 s, and the `tape-follow` thread's CPU in `top -H -p $(pidof python3)`. The thread name shows on Python 3.14 and later; on older versions, compare per-thread CPU with the setting off.
- **Event loop:** the watcher never blocks it. Answers reach the loop with `call_soon_threadsafe`. Turning the setting off joins the thread via `asyncio.to_thread` and wakes it through the pipe at once.

## Which cameras should work, and why

Anything that implements the AV/C tape recorder/player subunit should work: every DV/HDV camcorder or deck that iMovie, Final Cut, dvgrab or dvcont can remote-control (play/stop/rewind). TRANSPORT STATE status is that subunit's basic status command; dvcont `status` and dvgrab `-record-start` (8 Hz STATUS polling) rely on it. Expected to work:

- **Sony** DCR-VX1000, VX2000, VX2100, DSR-PD150, PD170, TRV series, HDV HVR-Z1/HDR-FX1. These are the target cameras for this feature: no DV Control, but deck control works.
- **Canon** XL1/XL1s/XL2, GL1/GL2, XM1/XM2, Optura, and the HV20/HV30 and XH A1 with a tape inside.
- **Panasonic** AG-DVX100(A/B), AG-DVC30/DVC60, NV-GS/PV-GS consumer models, and DVCPRO decks.
- **JVC** GY-DV300/DV500 and consumer GR-D models.

Unknown until tested:

- Whether a model supports NOTIFY. The fallback covers it either way.
- What a camera reports in **camera mode**. The expectation is RECORD+record pause in STBY and RECORD while recording, but some models may report WIND STOP or refuse the query in camera mode. Consumer models that turn off DV output in camera mode cannot be recorded from at all.

## Limits

- **Needs a tape transport that records.** No tape, or a tapeless camera (P2, XF, SD/HDD models), never reports RECORD. A camera recording to a card shows `unsupported` or simply never starts. For those, use the camera's DV Control/REC-control mode with the [camera REC trigger](camera-rec-trigger.md).
- **Start lag:**
  - NOTIFY mode: a few milliseconds plus the re-arm round trip.
  - Poll mode: up to debounce × interval plus one query, about 0.25–0.6 s at the defaults.
  - Both add `start_recording`'s stream check, usually instant on the live stream.
  - The camera itself needs about 0.5 s from REC to rolling tape, so Equip-1 usually starts no later than the tape's first frames.
  - It cannot start before the camera reports RECORD.
- **Stop lag:** the same; the file ends a fraction of a second after the tape stops.
- Playing a tape (VCR mode) never records. Recording onto the camera's tape from its DV input (VCR mode REC, dubbing) does trigger.
- Errors and lost answers never stop a take. Unplugging the camera, or powering it off so it leaves the bus, stops a tape-started take after two no-camera checks (about 1–2 s).
- One camera: the first non-local AV/C node on the bus is followed.
- Deck buttons (dvcont) share the FCP registers. A deck command and a poll can overlap; answers are told apart by response code and opcode. At worst one query times out, which counts as `unknown`.
- DVCPRO HD and format changes: dvgrab's fork learned that sending AV/C PAUSE to prime a DVCPRO HD camera breaks its output, and that the stream format must settle after record start. Tape follow sends no CONTROL command, and the shared DV source classifies the stream continuously, so neither applies. Decisions depend only on the transport state, never on frame contents (speed flags, timecode), which is dvgrab's "DVCPRO HD bypasses VCR checks" lesson.

## Together with the DV Control REC trigger

The [camera REC trigger](camera-rec-trigger.md) (`camera_rec_trigger`) goes the other way: Equip-1 acts as an AV/C recorder, and a Canon in DV Control mode sends it RECORD/STOP. Both features can be on:

- **No double start.** A Canon with a tape in DV Control both sends RECORD to Equip-1 and reports its own tape as RECORD. Both paths call `start_recording`, which runs under the daemon lock, so only one starts a capture. The other gets "Already recording", which both features ignore.
- **Who stops it:**
  - If DV Control started the capture, tape follow does not own it and never stops it; the camera's STOP command does.
  - If tape follow won the race, the camera's DV Control STOP also stops the capture (`stop_recording` is idempotent). Tape follow then sees the recording gone and drops ownership, and its own stop finds nothing to stop.
- **No feedback loop.** Neither feature ever sends a command to the camera: the trigger only answers, and tape follow only asks STATUS/NOTIFY. Tape follow never asks Equip-1's own AV/C unit (it skips the local node, and the trigger answers local frames with NOT IMPLEMENTED anyway), so the RECORD state the trigger reports cannot start a recording by itself.
- **No interference on the bus.** The trigger listens on Equip-1's FCP_COMMAND register and tape follow on its FCP_RESPONSE register, and juju shares both. The trigger adds an AV/C unit to Equip-1's own config ROM, which is why tape follow skips the local node explicitly. The trigger's config ROM bus reset cancels tape follow's NOTIFY, which re-arms.
- **Recommendation:** use DV Control on Canons that have it, since it also works tapeless. Use tape follow for cameras without DV Control: Sony VX/PD, most Panasonic and JVC. Both on is safe.

## Hardware test plan

Setup: Equip-1 with a known-good image, a camera with a blank tape, the dashboard open, and in a shell:

```sh
watch -n 0.5 'curl -s http://10.42.0.1/api/state | jq -c ".mode, .recording.filename, .tape_follow"'
```

Turn on **Follow Camera Tape**. Then for each camera:

1. **Mode:** note `tape_follow.status` (`notify` or `poll`) and `detail` (the fallback reason).
2. **Camera mode REC → start:** filming a stopwatch, press REC. Equip-1 should record within the stated lag, and `following` should be `true`.
3. **STBY → stop:** the capture closes, a thumbnail appears, and `tape_state` is `record_pause`.
4. **Several takes in a row:** one capture per take, no merged or missing takes.
5. **VCR mode:** play, ff and rewind start nothing. Stop gives `tape_state = stop`.
6. **UI recording:** start from the dashboard with the tape stopped, then press REC/STBY on the camera. The UI capture must keep running until stopped from the UI.
7. **UI stop mid-take:** stop from the dashboard while the tape records. Nothing restarts until the next REC on the camera.
8. **Unplug the FireWire cable, and separately power off the camera, mid-take:** the take closes cleanly within about 2 s. Replug: `status` comes back.
9. **Bus reset mid-idle:** plug in a second FireWire device. `status` stays `notify`/`poll`, and the next REC still starts.
10. **No tape inserted:** note what the camera reports; nothing should start.
11. **Cost:** with the tape idle for 60 s, note the `transactions` delta (NOTIFY: about 30 or fewer; poll: about 240) and the `tape-follow` thread CPU (`top -H`). Compare the dvgrab dropped-frame count during a 5-minute take with the setting on and off.
12. **Forced poll:** set `follow_camera_tape_notify = false`, restart the daemon, and repeat steps 2–3. Note the lag.

| Camera | Expected | Check especially |
| --- | --- | --- |
| Sony VX2000 / VX2100 / DSR-PD150 | Follows in camera mode | NOTIFY support; STBY reported as record pause |
| Canon (XL2/GL2, or XH A1/HV20 with tape) | Follows | With DV Control and the trigger branch also on: one capture per take, stopped exactly once |
| Panasonic DV (AG-DVX100 or NV-GS) | Follows | Camera-mode transport answers; consumer models' DV output in camera mode |

Record the results (model, mode, lag, anomalies) in this file.
