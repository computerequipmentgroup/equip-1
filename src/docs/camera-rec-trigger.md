# Camera-triggered recording (camera REC trigger)

Status: **implemented, not yet tested on a camera. Off by default.**

With "DV Control" turned on (Canon XH-A1s, and the similar REC-control modes on Sony and Panasonic cameras), the camera's REC button also controls an external FireWire recorder. The camera is the AV/C *controller*. It sends tape-recorder subunit commands (RECORD, record pause, WIND STOP) and status polls over FCP, and it does this even when it has no tape loaded.

With `[recording] camera_rec_trigger = true`, Equip-1 shows up as an AV/C tape recorder:

- **REC on the camera** starts a recording, the same way the web or OLED button does.
- **REC again** (record pause) or **STOP** stops it.
- **Status polls** get the truth: recording, record pause, or stopped.

It works the same way for DV and HDV streams, because the trigger only starts and stops the recorder. dvgrab still classifies the stream and picks `.mov`/`.dv`/`.avi` or `.m2t` as before.

## Turning it on

- **Web dashboard:** Settings → **Camera REC Trigger (beta)**. The switch is disabled while recording.
- **API:** `POST /api/settings/camera-rec-trigger` with `{"enabled": true}`. It returns 409 while recording.
- **INI:** `camera_rec_trigger = true` in the `[recording]` section of `/etc/equip1/equip-1.ini`, then restart the daemon. `EQUIP1_CAMERA_REC_TRIGGER` overrides it.

On the camera, turn on DV Control (XH-A1s) or the equivalent REC-control setting. The XH-A1s manual page is linked under Sources.

While the trigger is active, the OLED idle screen shows `cam REC on` under the timer (`cam REC+tape` when [follow the camera's tape](follow-camera-tape.md) is on too; that page also covers running both at once).

`/api/state` has a `camera_trigger` object with these fields:

| Field | Meaning |
| --- | --- |
| `enabled` | The saved setting |
| `active` | The config ROM unit is advertised and the listener is up |
| `status` | `off`, `starting`, `listening`, `waiting` or `error` |
| `local_node` | The local FireWire node |
| `controller` | GUID of the camera that sent the last command |
| `last_command`, `last_command_at` | The last command the camera sent, and when |
| `reported_state` | What a status poll would be answered right now |
| `error` | The last error, if any. A `/dev/fw*` that cannot be opened is named, for example `cannot open /dev/fw0: Permission denied`, and logged once as a warning |

`GET /api/camera-rec-trigger/frames` returns the last 64 AV/C frames, received (`rx`) and sent (`tx`), in hex. With `log_level = debug`, every frame is also written to the daemon log.

## What happens on the bus

1. **The unit is advertised.**
   - The daemon opens the local node's `/dev/fwN`, where GET_INFO reports `node_id == local_node_id`.
   - It allocates the FCP command register, `0xFFFFF0000B00`–`0xFFFFF0000CFF`. In juju this is the only region several clients can share, so dvgrab and dvcont keep working.
   - It then adds a config ROM unit directory with `FW_CDEV_IOC_ADD_DESCRIPTOR`:

     ```text
     key 0xD1000000 (unit directory), quadlets 0x00020000 0x1200A02D 0x13010001
     ```

     That is spec_id `0x00A02D` (1394TA) and sw_version `0x010001` (AV/C). The kernel adds the CRC, which gives the header `0x0002DD9E`.
   - Adding the directory forces a bus reset, and so does removing it. The kernel does not reset at once: `update_config_roms` hands the new ROM to firewire-ohci, which schedules the reset as delayed work, and `br_work` puts it off by another 2 s if the last reset was less than 2 s ago (likely at boot or right after a camera hotplug).
   - So every add and remove waits for its reset before returning. After ADD_DESCRIPTOR, the listener reads BUS_RESET events on the local fd until the generation is newer than the one GET_INFO gave just before the ioctl. After closing the local fd, it watches the same thing on a fresh client of the local node. Both give up after 4.5 s with a warning in the log.
   - Only three calls add or remove the unit: `start()`, `stop()` and `retry_setup()`. The daemon makes all three with its lock held and never while recording: at boot before the monitor loop spawns dvgrab, when the setting is toggled (refused while recording), from the monitor loop when a FireWire controller appears late or the local node was lost, and at shutdown after the capture is closed. A UI, OLED or camera REC therefore cannot start until the reset is over. The listener thread itself never adds or removes the unit; an unexpected error in its loop drops only the camera fds, which the next rescan reopens.
   - The unit directory belongs to that fd. If the listener stops, crashes or the daemon exits, the kernel removes it, so Equip-1 never advertises a recorder that nobody answers for.
2. **Commands arrive.**
   - Every write to FCP_COMMAND arrives as a `REQUEST2` event. The listener releases it with `SEND_RESPONSE`; for FCP, the kernel has already sent the 1394 write response.
   - The listener parses the frame and writes the AV/C response to the controller's `FCP_RESPONSE` register, `0xFFFFF0000D00`.
   - The response goes out with `SEND_REQUEST` on the controller's own `/dev/fwN`, using the request's generation. Requests from an older generation are dropped, because a bus reset discards them.
3. **The response is sent before anything is acted on.**
   - RECORD and STOP reach the daemon through `asyncio.run_coroutine_threadsafe(start_recording()/stop_recording())`, the same code a UI button press runs.
   - A start can take about 2 s while the stream is classified. For up to 3 s, status polls report the state the camera asked for, and after that the daemon's real state.
   - If the start fails (storage full, USB disk mode, a blocking MP4 conversion, no stream), the very next poll gets the truth. The error shows in `camera_trigger.error`.

All of this runs on one OS thread, `fw-avc-target`, with its own fds. It never touches `DvSource`, the dvgrab reader or the recording writer. The REC/STOP intent that the thread sets and the daemon's snapshot reads is one `(value, time)` tuple behind a small lock.

### Keeping dvgrab and dvcont on the camera

dvgrab 3.5, started without `-guid`, and dvcont both pick the *first* node whose ROM says AV/C and that answers SUBUNIT INFO with a tape recorder. Once Equip-1 advertises itself, it could win that search.

To prevent this, the responder answers every frame whose source is the local node with NOT IMPLEMENTED. The SUBUNIT INFO page data stays `FF`, so `avc1394_check_subunit_type()` returns 0 and the search moves on to the camera.

Do not add `-guid` to the dvgrab command. With a GUID set, dvgrab switches to a CMP point-to-point connection instead of today's broadcast channel 63.

`EQUIP1_CAMERA_REC_TRIGGER_ALLOW_LOCAL=1` turns the local refusal off. It is for the bench test below only. With it set and a camera on the bus, dvgrab may pick Equip-1 itself.

## Command table

Frame layout:

- **Byte 0:** `CTS<<4 | ctype`. A frame with CTS ≠ 0 is not AV/C and is ignored.
- **Byte 1:** `subunit_type<<3 | id`. The tape recorder is `0x20`; the unit is `0xFF`.
- **Byte 2:** opcode.
- **Byte 3 and up:** operands.

The ctype is CONTROL `0`, STATUS `1`, SPECIFIC INQUIRY `2`, NOTIFY `3` or GENERAL INQUIRY `4`. Values 5–7 are reserved and get no response.

The response code is NOT IMPLEMENTED `8`, ACCEPTED `9`, REJECTED `A`, STABLE/IMPLEMENTED `C`, CHANGED `D` or INTERIM `F`.

| Command (hex) | Equip-1 answer | Action |
| --- | --- | --- |
| UNIT INFO `01 FF 30 FF FF FF FF FF` | `0C FF 30 07 20 <OUI of local GUID>` | |
| SUBUNIT INFO page 0 `01 FF 31 07 FF FF FF FF` | `0C FF 31 07 20 FF FF FF` (one tape recorder) | |
| SUBUNIT INFO pages 1–7 | NOT IMPLEMENTED, echoed | |
| POWER status `01 FF B2 7F` | `0C FF B2 70` (on) | |
| POWER on / off `00 FF B2 70` / `60` | ACCEPTED / REJECTED | |
| PLUG INFO `01 FF 02 00 FF FF FF FF` | `0C FF 02 00 00 00 00 00` (no serial-bus plugs, see CMP below) | |
| INPUT PLUG SIGNAL FORMAT `01 FF 19 00 FF FF FF FF` | `80 00 00 00` DV 60 Hz, `80 80 00 00` DV 50 Hz, `80 <mode> 00 00` for a DVCPRO signal mode (`74`/`F4`, `70`/`F0`, or `78`/`F8` when the camera set it), `A0 00 00 00` MPEG-TS | |
| TRANSPORT STATE `01 20 D0 7F` | `0C 20 C2 75` recording, `0C 20 C2 7D` record pause, `0C 20 C4 60` stopped | |
| NOTIFY TRANSPORT STATE `03 20 D0 7F` | INTERIM `0F …` now, then one CHANGED `0D …` on the next change; dropped on a bus reset | |
| RECORD `00 20 C2 75` | `09 20 C2 75` | start recording (already recording: ACCEPTED, no action) |
| RECORD pause `00 20 C2 7D` | `09 20 C2 7D`; idle state becomes record pause | stop recording |
| WIND STOP `00 20 C4 60` | `09 20 C4 60`; idle state becomes stopped | stop recording |
| WIND rewind/FF `00 20 C4 45/65/75` | REJECTED (no tape) | |
| INPUT / OUTPUT SIGNAL MODE status `01 20 79 FF` / `78` | `0C 20 79 <mode>` | |
| INPUT SIGNAL MODE control `00 20 79 <mode>` | ACCEPTED; later status answers echo the camera's value | |
| RECORD when not ready (storage full, USB mode, mounting, blocking conversion) | REJECTED | |
| PLAY `C3`, LOAD MEDIUM `C1`, insert RECORD `30`–`43`, vendor-dependent `00`, anything else | NOT IMPLEMENTED | |
| GENERAL / SPECIFIC INQUIRY of an implemented command | IMPLEMENTED (`0C`) echo, never acted on | |
| A broadcast command that would be NOT IMPLEMENTED, a reserved ctype, CTS ≠ 0, or fewer than 3 bytes | no response | |

When the camera has not set a signal mode, the answer comes from the live stream:

| Stream | 60 Hz | 50 Hz |
| --- | --- | --- |
| DV (DV25, and DVCPRO25, see below) | SD525-60 `0x00` | SD625-50 `0x80` |
| DVCPRO50 (stream format `dv`, DIF profile `dvcpro50-*`) | `0x74` | `0xF4` |
| HDV | `0x10` (**guessed**) | `0x90` (**guessed**) |
| DVCPRO HD | `0x70` | `0xF0` |

- For DV, DVCPRO50 and DVCPRO HD, 50 Hz versus 60 Hz comes from the DIF profile, or the DSF bit of the first frame (header byte 3, bit 7) until the profile is known.
- DVCPRO50 shares the stream format `dv` with DV25, so `service.py` passes the DIF profile (`DvSource.dif_profile`) to `signal_mode_for_stream`. Its VS STYPE `0x04` picks `0x74`/`0xF4`. Until the profile is known, a `dv` stream is answered as SD.
- The DVCPRO codes are Apple's: `kAVCSignalModeDVCPro50_*` (`0x74`/`0xF4`) and `kAVCSignalModeDVCPro100_*` (`0x70`/`0xF0`) in `DVLib.c` (IOFWDVComponents), `kAVCSignalModeDVCPro525_60`/`625_50` (`0x78`/`0xF8`, DVCPRO25) in `IOFireWireAVCConsts.h`. DVLib also sends each code as the CIP FDF (`fHeader1 = 0x80740000` for DVCPRO50, `0x80700000` for HD, `0x80780000` for DVCPRO25), which matches the FDF `50/60 << 7 | STYPE << 2` with the CIP STYPEs in [DVCPRO HD](dvcpro-hd.md) (`0x1D` DVCPRO50, `0x1C` HD). Apple tells the types apart by `mode & 0x7C`, and so does `_plug_signal_format`: any DVCPRO code, ours or one the camera set, is answered with INPUT PLUG SIGNAL FORMAT `80 <mode> 00 00`.
- **DVCPRO25 is answered as SD (`0x00`/`0x80`).** It has the DV25 VS STYPE (`0x00`), so the DIF profiles do not tell it apart. Only the header APT (`001` for SMPTE 314M instead of `000`) would, and the classifier does not read it. A camera that sets CONTROL INPUT SIGNAL MODE `78`/`F8` itself gets that value echoed. Whether a DVCPRO25 camera minds the SD answer is open.
- For HDV, it comes from the MPEG-2 sequence header (`00 00 01 B3`, 1440×1080 or 1280×720): `frame_rate_code` 3 (25) or 6 (50) is 50 Hz, anything else 60 Hz. DvSource looks for it with `bytes.find` in at most the first 8 MiB after classification (a header starts every GOP, about every 0.5 s) and never changes the stream. Until it is found, the 60 Hz code is answered.
- Which code an HDV camera expects from a *recorder* is not documented in any source available to us. Apple's `IOFireWireAVCConsts.h` lists only the SD, SDL, HD and DVCPRO modes. dvgrab 3.5 (`ieee1394io.cc`) and FFmpeg treat `0x10/0x90/0x1A/0x9A` from OUTPUT SIGNAL MODE as HDV without naming them. A review suggested that `0x10/0x90` are HDV1 (720p) and `0x1A/0x9A` HDV2 (1080i) in Apple's header, but that header has no HDV names at all, so the guess stays at `0x10/0x90` until a camera answers. The camera's own CONTROL INPUT SIGNAL MODE always wins.

## Sources

- **Kernel:** `include/uapi/linux/firewire-cdev.h`, `drivers/firewire/core-cdev.c`, `core-transaction.c`, `core-card.c` and `core-device.c` at v6.1.
  - Bus reset timing: `fw_core_add_descriptor` / `fw_core_remove_descriptor` → `update_config_roms`; `fw_schedule_bus_reset` and `br_work`, which requeues by `2 * HZ` after a recent reset. Every client of a device gets a BUS_RESET event after a reset, through `fw_device_update` or, when the ROM changed, `fw_device_refresh` → `fw_device_cdev_update`.
  - These were compared with the Radxa `rk-6.1-rkr6.1` kernel. The ABI and FCP handling are identical. The only differences are a backported FCP frame-leak fix in core-cdev and gap-count and bus-reset fixes in core-card.
  - The FCP region is shared (`fw_core_add_address_handler`), handled by `handle_fcp_region_request`. ADD_DESCRIPTOR works only on the local node.
- **libavc1394 0.5.4:** `avc1394.h`, `avc1394_simple.c`, `avc1394_vcr.c`, `librom1394/rom1394_main.c` (the AV/C node type is `spec_id 0xA02D && sw_version & 0x010000`) and `test/dvcont.c`.
- **dvgrab 3.5:** `raw1394util.c` (`discoverAVC`), `ieee1394io.cc` (HDV signal-mode check) and `dvgrab.cc` (`-guid` switches to CMP).
- **libraw1394 2.1.2:** `src/fw.c`, the juju FCP listen region and request release.
- **Apple IOFireWireAVC:** `IOFireWireAVCTargetSpace.cpp` (UNIT INFO, SUBUNIT INFO, POWER, PLUG INFO and signal-format target answers) and `IOFireWireAVCConsts.h` (SD/SDL/HD/DVCPRO25 signal modes and plug signal formats; no HDV signal modes).
- **Apple IOFWDVComponents:** `DVLib.c` (the DVCPRO50/DVCPRO100 signal modes, the `0x7C` STYPE mask, and the CIP header each mode is sent with).
- **Specification:** 1394TA AV/C Digital Interface Command Set General Specification 4.0 (TA 1999026), §8.2–8.3: the 100 ms response deadline, NOT IMPLEMENTED rules, silent broadcast, "already in that state" is ACCEPTED, and a bus reset discards transactions. The Tape Recorder/Player Subunit specification (TA 1998002 / 2004005) could not be obtained; the tape opcodes and operands above come from libavc1394, Apple and dvgrab.
- **Canon XH-A1s manual, DV Control:** <https://www.manualslib.com/manual/24514/Canon-Xh-A1s.html?page=85>
- **Windows CE AV/C VCR documentation:** <https://learn.microsoft.com/en-us/previous-versions/windows/embedded/ms896128(v=msdn.10)>

## Known risks and open questions

- **Bus reset on toggle.** Adding or removing the unit directory resets the bus, which can briefly glitch a live stream. This is why toggling is refused while recording, why setup is retried only while not recording, and why each add or remove waits for its reset under the daemon lock (see above). If the reset takes longer than 4.5 s, the wait gives up and a recording could in theory start before it; the log then says `no bus reset within 4.5 s`.
- **CMP / PCR.** juju has no PCR registers, and capture relies on the camera's broadcast channel 63, so PLUG INFO reports no serial-bus plugs.
  - If a camera insists on connecting to an iPCR at `0xFFFFF0000984`, Equip-1 would need PCR emulation, an exclusive ALLOCATE of `0x900`–`0x9FF`.
  - A point-to-point connection could also move the stream off channel 63, which dvgrab listens to.
  - Treat this as a diagnostic follow-up, never a default.
- **UNIT INFO company_ID.** Equip-1 has no OUI of its own, so it reports the OUI of the FireWire controller's GUID. Canon's manual warns that "some non-Canon devices may not work properly".
- **The 100 ms deadline.** The dedicated thread answers before acting, but it shares the GIL with the DV reader's Python DIF loop. If a camera reports timeouts, a small subprocess helper is the stronger option.
- **The commanded state is reported for up to 3 s.** IN TRANSITION would be the spec-correct answer while a start is pending, but no camera has been tried with it.
- **The camera's STOP stops any recording,** including one started from the UI. That is the point of the feature, but it is worth knowing.

## What still needs a real camera

No camera or FireWire hardware was available while this was written. The tests (`src/tests/test_camera_rec_trigger.sh`) cover:

- the byte-level responder and libavc decoding of our answers;
- the cdev ABI and the config ROM;
- the listener loop against a scripted fake `/dev/fw*` backend on a simulated bus, where resets arrive late as in the kernel;
- the daemon end to end with the real listener on that fake bus, with only the recorder, camera probe, storage and dvgrab stubbed: REC reaches `start_recording`, polls report UI-started recordings, storage full is REJECTED, a failed start is reported at once, boot advertises before a REC can start, shutdown closes the capture first, late setup is retried only while idle, and a DVCPRO50 stream (DvSource set to `dv` with a DVCPRO50 profile, no ffmpeg needed) is answered `74`/`F4` in INPUT/OUTPUT SIGNAL MODE and `80 74`/`80 F4` in INPUT PLUG SIGNAL FORMAT;
- DV and HDV 50 Hz detection in DvSource, and the signal mode the daemon derives from DvSource for DV25, DVCPRO50 and DVCPRO HD frames;
- in `src/tests/test_simulated_camera.sh`, the whole daemon with ffmpeg-made DV25, DVCPRO50, HDV and DVCPRO HD clips, including the INPUT SIGNAL MODE and INPUT PLUG SIGNAL FORMAT answers for each.

They cannot answer these questions:

- **Does a Canon XH-A1s accept the ROM and the UNIT/SUBUNIT INFO answers at all?**
- **What exact command sequence does it send?** RECORD `7D` versus WIND `60` for stop, polling versus NOTIFY, and any MEDIUM INFO (`DA`), TIME CODE (`51`), signal-mode or vendor-dependent queries. These now get NOT IMPLEMENTED; add them from the frame log.
- **Which HDV signal-mode code does it expect,** and how does it behave with no tape?
- **Does a DVCPRO50 camera accept `74`/`F4`,** and does a DVCPRO25 camera accept the SD answer?
- **Does it try CMP** (PLUG INFO, iPCR lock)?
- **Do the juju and VT6315N local-loopback answers to dvgrab's own discovery queries work as described above?**
- **Does the stream survive the descriptor's bus reset,** and does the VT6315N deliver that reset within the 4.5 s wait? Look for `no bus reset within` in the log.
- **Is 50 Hz HDV detected** on a PAL XH-A1s? `INPUT SIGNAL MODE` status should answer `90` a second or so after the stream starts.
- **Does it work on an HV20/HV30?** These consumer models may not have DV Control at all.
- **Sony and Panasonic variants.**

## Hardware test plan

Before each run, set `log_level = debug`, turn the trigger on, and keep the frame log open: `curl http://<equip-1>/api/camera-rec-trigger/frames`.

### 1. Bench test without a camera

- **With a second Linux PC:**
  1. Connect a second Linux PC (juju, libavc1394-tools) to the Equip-1 FireWire port.
  2. On the PC, run `dvcont verbose status`. It should find Equip-1 as an AV/C device and print `Winding stopped`.
  3. Run `dvcont record`. Equip-1 should start recording, and the next `dvcont status` should print `Recording`.
  4. Run `dvcont stop`. The recording should stop.
- **Without a second PC:** restart the daemon with `EQUIP1_CAMERA_REC_TRIGGER_ALLOW_LOCAL=1` and no camera connected, then run the same `dvcont` commands on Equip-1 itself. This checks the local loopback path.
- **Check:** `/sys/bus/firewire/devices/fw0/units` should show `0x00a02d:0x010001` while the trigger is active, and it should disappear when the trigger is turned off.

### 2. Canon XH-A1s in DV mode

1. Turn on DV Control and connect the camera.
2. Confirm that dvgrab still logs the camera's GUID ("Found AV/C device with GUID …") and not Equip-1's.
3. Press REC with a tape loaded. A `.mov`/`.dv`/`.avi` capture should start.
4. Press REC again. The capture should stop.
5. Check the camera's external-device indicator in the viewfinder.
6. Repeat without a tape.
7. Unplug and replug the camera during idle. Commands should work again without restarting the daemon.
8. Toggle the setting while idle, and check that the stream continues.
9. Stop a camera-started recording from the web UI. Note what the camera shows afterwards: its next status poll reports stopped.
10. Save the frame log.

### 3. Canon XH-A1s in HDV mode

Repeat the DV steps; the capture should be `.m2t`. Note any INPUT SIGNAL MODE frames, so that the HDV signal-mode guess can be replaced with a verified value.

### 4. HV20/HV30, and a Sony with REC control (HVR-Z1/V1/Z7)

Run the same steps and save the frame logs. Extend the command table with whatever they send.

### Done when

Each camera's frame log is checked into the docs, the guessed values are confirmed or corrected, and the default can be reconsidered.
