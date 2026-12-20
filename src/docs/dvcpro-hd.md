# DVCPRO HD over FireWire

Equip-1 can record DVCPRO HD (SMPTE 370M, 100 Mb/s DIF) from cameras such as the Panasonic AG-HVX200 or AG-HPX170 that send it on IEEE 1394. It uses the same path as DV and HDV: one long-lived `dvgrab -buffers 50 -format raw -` process, the shared `DvSource` reader, and the recording and preview consumers on top.

**Status:** the FireWire receive side comes from our dvgrab fork, whose DVCPRO50/DVCPRO HD path rpster debugged with real cameras, an AG-HVX200 among them. Equip-1's side is built and tested against synthetic frames and ffmpeg-made clips. Nothing has run on Equip-1's VT6315N / RK3528 with a real DVCPRO HD camera yet. See [verified vs unverified](#verified-by-rpster-vs-unverified-on-equip-1) and the [hardware test plan](#hardware-test-plan).

## dvgrab: computerequipmentgroup/dvgrab

Buildroot builds [computerequipmentgroup/dvgrab](https://github.com/computerequipmentgroup/dvgrab), our fork of [rpster/dvgrab](https://github.com/rpster/dvgrab). rpster's fork (Ramon Cuenco, February to June 2026) continues Dan Dennedy's dvgrab 3.5 from the Kino project (original authors Arne Schirmacher, Dan Dennedy and Dan Streetman). It added DVCPRO50/DVCPRO HD capture, the HDV fixes for firewire-core, `-record-start` and other changes. The credit for the receive side below goes to rpster.

`src/buildroot/external/package/dvgrab/dvgrab.mk`:

- `DVGRAB_SITE_METHOD = git`, `DVGRAB_VERSION` is the full commit SHA (`a1a77759da2c55dd7e1a8e753d96107506afde80`, 2026-06-28, version 3.7.0). To update, bump the SHA.
- License `GPL-2.0+` (the source headers say "or any later version"), file `COPYING` (GPL v2 text).
- The repository has no generated `configure`, so `DVGRAB_AUTORECONF = YES` (upstream CI runs `autoreconf -fi`). `autoreconf` passes with autoconf 2.72 and automake 1.18, with obsolete-macro warnings only.
- Dependencies are the same as for 3.5: libraw1394, libavc1394, libiec61883 (DV25 receive, CMP, HDV), libdv, host-pkgconf. libjpeg is still optional and detected by `configure`. libquicktime support is gone from the fork, and we never built it.
- There is no `dvgrab.hash`, like the other packages in our external tree. To add one, run `make dvgrab-source` on the build VM and put the sha256 of the generated tarball and of `COPYING` into it. A hash file without the tarball entry makes Buildroot fail the download.
- Our own dvgrab patch (`0001-dvcpro50-and-dvcpro-hd-frames.patch`) is gone. The fork sizes the frames itself (`DVFrame::GetFrameSize()` from APT, `IsComplete()` accepting every DV size, a bounds check in the reader). The `AV/C output signal mode` line our patch printed no longer exists, so equip1d no longer parses it.

### What the fork does with DVCPRO50/HD

From `ieee1394io.cc` at a1a7775, with rpster's commits:

1. At start (`iec61883Reader::StartReceive()`), it probes the negotiated isochronous channel for up to about 2.5 s, then sweeps the other channels for about 3.8 s, and reads DBS, FN and FDF from the first CIP header with data.
2. If FN > 0, it skips libiec61883's DV receiver and receives on its own raw1394 handle (`RawDvIsoHandler`, 1f89481, 40a0cbd). FN 1 is DVCPRO50 (960-byte payload, 240000/288000-byte frames). FN 2 is DVCPRO HD (1920 bytes, 480000/576000). The FDF 50/60 bit picks the frame size. FN 0, and a probe that saw no packets, use libiec61883 as before.
3. DIF alignment happens once, on the first frame's worth of data. DVCPRO50 aligns on an FSC 1→0 transition (channel 1 → channel 0). DVCPRO HD aligns on a DSN 9→0 transition, which is a channel boundary (2896a1c).
4. For DVCPRO HD, it puts the four 120000/144000-byte channels in order by the ID1 low nibble of their first block: `0x07`, `0x0F`, `0x03`, `0x0B` → channels 0-3 (40408b8, 77d689b, d9e60fa). It then rewrites every header block (SCT 0) with that nibble per channel position, and sets the header APT to 4 (bcb9e24, 0d5e5e0). The HVX200 sends APT 1. Other blocks are not touched. DVCPRO50 frames are not changed.
5. Complete frames go through the normal capture thread. DVCPRO HD frames (≥ 480000 bytes) skip the libdv checks (normal speed, record state, timecode; c545ec1) and are written to the file writer, and to stdout when `-` is given. The `.mxf` extension (e9dce7c) applies only to dvgrab's own files. Equip-1 writes stdout and names its captures itself.

So Equip-1's command line works unchanged for DV, HDV and DVCPRO HD. The stdout bytes are whole DIF frames, aligned on a channel boundary and with the channels in order. The `-buffers 50` option is unchanged; the fork's new default of 500 only applies without it. Each buffer is now 576000 bytes instead of 1 MiB. New harmless stderr lines (`Allocating 50 frame buffers ...`) end up in the debug log. equip1d parses no dvgrab stderr text. `EQUIP1_DVGRAB_DEBUG=1` adds `-debug all`, which prints the probe result (`Probe result: channel=.. DBS=.. FN=.. FDF=.. max_pkt=..`), `Using raw iso receive mode for DVCPRO-HD`, the alignment offset and a header dump of the first frame, all once.

For HDV on firewire-core, the fork sends AV/C Play, then waits for and locks onto the channel that actually carries data (5c45503, 9347320, 2da54aa). This fixes the "Capture Started but zero frames" case.

### libiec61883 patch: kept as the fallback receiver

`src/buildroot/external/package/libiec61883/0001-dv-receive-dvcpro50-and-dvcpro-hd.patch` stays. The fork bypasses libiec61883 only when its one-time start-up probe sees FN 1 or 2. It falls back to libiec61883's DV receiver in two cases. In the first, the probe saw no packets, because the camera was not streaming yet when dvgrab started. Equip-1 starts dvgrab as soon as a camera appears on the bus, and the fork's own wiki says to have the device streaming first. In the second, a camera sends FN 0 with multi-block packets. Unpatched, libiec61883 drops every 968/1928-byte packet, so nothing would arrive. The patch takes the block count from the packet size (never FN), frames on the channel-0 / sequence-0 header and places sequences by channel. Frames from this path keep the camera's header bytes: APT 1, the camera's ID1. ffmpeg handles that (see below). DV25 framing is byte-identical to the unpatched library (`test_libiec61883_dv_receive.sh`).

## Format notes

### Isochronous packets (IEC 61883-1/-2, SMPTE 396M)

- Each packet starts with a two-quadlet CIP header. DBS is `0x78` (120 quadlets, 480-byte data blocks) at every rate.
- **FN is not 0 at the higher rates.** rpster's captures show FN 1 on DVCPRO50 968-byte packets ("DBS=120 FN=1", rpster/dvgrab 1f89481) and FN 2 on DVCPRO HD 1928-byte packets (40a0cbd), from the HVX200. FN is the fraction number: the 960/1920-byte source packet is split into 2/4 data blocks of 480 bytes. Our earlier note said FN is 0 at every DV rate; that was wrong. The fork picks the format from FN. Our libiec61883 fallback ignores FN and counts blocks from the packet size, so it works either way. The synthetic packets in the tests now carry the camera values (`tests/dif_synth.py` `CAMERA_FN`).
- FDF is `50/60 << 7 | STYPE << 2 | TR`. The CIP STYPE values are `0x00` (SD), `0x1D` (DVCPRO50) and `0x1C` (DVCPRO HD). The fork uses only the 50/60 bit. Nobody has reported the real FDF values yet.
- 250 packets with data per frame at 60 Hz, 300 at 50 Hz, at every rate. 1928 bytes per cycle needs S200 or faster.

### DIF data (SMPTE 314M, 370M)

- A DIF block is 80 bytes. 150 blocks make a sequence (12000 bytes), and a channel has 10 sequences at 60 Hz or 12 at 50 Hz. DV25 has 1 channel, DVCPRO50 2 and DVCPRO HD 4, sent one channel after another.
- ID0 is `SCT << 5 | Res | Arb`. ID1 is `Dseq << 4 | FSC << 3 | FSP << 2 | 0b11`, and the channel number is `FSC | !FSP << 1`. So ID1 of sequence 0 is `0x07`, `0x0F`, `0x03` and `0x0B` for channels 0-3. rpster's channel table (40408b8) matches this. After the fork's rewrite, every DVCPRO HD header block carries the value for its position. ffmpeg's encoder writes the same for 1080i, and for 720p it writes each frame as channels 0-1.
- The VS pack (`0x60`) is in the third VAUX block of the first sequence, at byte `80*5 + 48`. Bits 0-4 of its PC3 byte hold the video STYPE: `0x00` DV25, `0x04` DVCPRO50, `0x14` 1080 lines, `0x15` 1035 lines, `0x18` 720p. The HVX200 sends `0x14` for 1080i and `0x18` for 720p (2cdb883, which also corrects the fork's own earlier guess in 4586b6c). Our profiles already used these values. ffmpeg reads STYPE at the same place.
- APT (header byte 4, bits 0-2) is 1 from the HVX200 and from ffmpeg's encoder for DVCPRO HD. The fork forces 4. ffmpeg picks DV profiles from DSF and STYPE and looks at APT only for 625/50 DV25 (`ff_dv_frame_profile()`), so both decode the same. `test_dvcprohd_ffmpeg.sh` checks this frame by frame with `framemd5`. equip1d never reads or writes APT.
- One DVCPRO HD DIF frame holds one 1080i frame, or two 720p frames: channels 0-1 are the first and channels 2-3 the second (ffmpeg splits it the same way, n_difchan 2; fork 4586b6c/d9e60fa). One timecode frame covers one DIF frame.

### Profiles (`src/equip1d/dif.py`)

| Profile | DIF frame (dvgrab) | ffmpeg unit | Size, SAR | MOV tag |
| --- | --- | --- | --- | --- |
| DV 525/60, 625/50 | 120000 / 144000 | same | 720x480 / 720x576 | ffmpeg default |
| DVCPRO50 525/60, 625/50 | 240000 / 288000 | same | 720x480 / 720x576 | ffmpeg default (`dv5n`/`dv5p`) |
| DVCPRO HD 1080i60 | 480000 | 480000 | 1280x1080, 3:2 | `dvh6` |
| DVCPRO HD 1080i50 | 576000 | 576000 | 1440x1080, 4:3 | `dvh5` |
| DVCPRO HD 720p60 | 480000 | 240000 | 960x720, 4:3 | `dvhp` |
| DVCPRO HD 720p50 | 576000 | 288000 | 960x720, 4:3 | `dvhq` |
| DVCPRO HD 1035i60 | 480000 | — | ffmpeg has no profile | raw `.dv` only |

## Known limits of the fork's DVCPRO HD receiver

Found by reading the code at a1a7775. They are not fixed in Equip-1, because they belong in the fork:

1. **50 Hz DVCPRO HD alignment.** The DSN 9→0 search never matches at 50 Hz, where a channel runs DSN 0-11. It then falls back to the first header block found, which can be any sequence. The 576000-byte frames then start mid-channel, and the header rewrite gives the wrong channel number to sequences from the next channel. 1080i50 and 720p50 are likely broken unless the first header found happens to be sequence 0. Fix in the fork: align on a header block with DSN 0 and the channel-0 ID1 (`0x07`). That is the real frame start at both rates.
2. **Channel boundary, not frame boundary (60 Hz).** DSN 9→0 marks the start of any channel. If the first one found is channel 1-3, the reorder puts channel 0 of the *next* camera frame first. Every frame then mixes channels of two camera frames. That cannot be seen on a still picture, but shows on motion. rpster's note that the channel order "varies per capture" (40408b8) fits this. The same fix as in 1 removes it. Hardware check: step 4 of the test plan.
3. **No resync.** Alignment happens once. The `dropped` count from the kernel is ignored, and after a buffer overflow the receiver just resets its offset. One lost packet shifts every later frame until dvgrab restarts. equip1d now notices this: its frame walker counts units that do not start with a header block and logs `DIF frames from dvgrab are no longer frame-aligned` once (warning, and in `dvsource-debug.log`). The bytes still go to the recording.
4. **Format from FN only, probed once.** A format change, or a camera that starts streaming after the probe, needs a dvgrab restart. In that case the libiec61883 fallback above takes the stream. rpster's history briefly assumed a P2 camera sending DVCPRO50 with FN ≥ 2 (9efdb70, reverted in 6151fd3). If a camera ever does that, the fork frames and rewrites it as DVCPRO HD. equip1d would see the DVCPRO50 STYPE.
5. **APT 4.** It makes no difference to ffmpeg, but it differs from what the camera and ffmpeg write. Whether Final Cut Pro, Premiere or Resolve care is untested.
6. The fork repository carries a stray prebuilt x86-64 binary (`dvgrab-fix4`). The build does not use it.

## What equip1d does

### Classification (`dvsource.py`, `dif.py`)

- DIF streams are checked before the MPEG-TS search. A frame start must show the full block order: header, 2 subcode, 3 VAUX, then an audio block, all with the same ID1, sequence 0, channel 0. The second 720p frame starts with channel 2 (`0x03`), so it is never taken for a frame start.
- A multi-channel profile is accepted only when the next channel's header (sequence 0, channel + 1) sits exactly where the profile puts it. That way a damaged STYPE byte in DV25 can never become DVCPRO HD. The same check (`dif.next_channel_present()`) is used by the classifier, the frame walker, the mid-stream profile tracker and the file sniffer in storage. It holds both for the fork's rewritten headers and for the camera's own headers (libiec61883 fallback).
- DVCPRO HD gets the stream format `dvcprohd`. DV25 and DVCPRO50 stay `dv`.
- The TS search checks up to 16 sync bytes per candidate. The fallback to DV applies only after about 1.16 MB with neither a frame start nor a TS run.
- Bytes before the first frame start are dropped. dvgrab normally writes whole frames, so this only happens after a misalignment.

### Normalizer

The ID0 Arb nibble rewrite, done as a C-speed slice translate with output byte-identical to the old loop. It runs for DVCPRO HD too. It changes ID0 only, never ID1 or APT, so it cannot undo the fork's header rewrite; a test checks that every non-ID0 byte stays the same.

### Recording, metadata, storage, preview

- **MOV:** `-f dv -i pipe:0 -map 0 -c copy -strict unofficial -tag:v <tag>`, because ffmpeg's movenc picks the 60 Hz tags for 50 Hz HD material. An `avi` setting records as `.mov` for DVCPRO50 and DVCPRO HD (AVI has only `dvsd`). 1035i records only as `.dv`. Raw `.dv` captures are the stdout bytes as they are. Equip-1 keeps `.dv` rather than the fork's `.mxf`; neither is an MXF container.
- **Mode changes:** the timecode scanner tracks the profile of every frame it walks. If 3 frames in a row show a different confirmed profile, the source switches its profile and stream format. An ffmpeg-muxed recording then fails with a clear error; a raw `.dv` recording keeps going.
- **Metadata:** timecode and recording date come from channel 0 of each ffmpeg-sized unit (channel 2 for the second 720p half). Short leftovers can never make the parsers read past the buffer.
- **Alignment check:** see limit 3.
- **Reader thread safety:** the normalizer and the scanners run inside `try/except`. If one raises, it is switched off for the rest of the stream with a warning, and the bytes pass unchanged.
- **Pipe:** the dvgrab pipe grows to at least 4 MiB once DVCPRO HD is detected (about 14.4 MB/s). dvgrab still drops a frame for stdout if the pipe is not writable within 20 ms, or once more than half of its 50 buffers are waiting. That cushion is about 0.8 s at DVCPRO HD rates.
- **Storage:** free minutes, capture durations and MP4 progress use 216 MiB per minute times the DIF channel count. The profile of a capture comes from the first DIF header of a raw `.dv`/`.dif`, or from the MOV sample description tag. 720p MP4 export skips the deinterlacer. Thumbnails scale by display aspect. 1035i captures get no thumbnail and no MP4.
- **Preview:** MJPEG and the MKV/HDMI stream use `-f dv` and work unchanged. For 1035i no ffmpeg is started.
- **State and web UI:** `camera.dif_profile` and `camera.capture_extension` are in the daemon state.

No new INI keys. One new environment variable, `EQUIP1_DVGRAB_DEBUG`.

## Verified by rpster vs unverified on Equip-1

| What | rpster/dvgrab, real cameras | Equip-1 (VT6315N on the Firehat, RK3528, Linux 6.1, firewire-core) |
| --- | --- | --- |
| CIP FN 1 / 2 for DVCPRO50 / HD, DBS 120 | seen (HVX200) | not yet; `EQUIP1_DVGRAB_DEBUG=1` shows it |
| 1928-byte packets received at S400 | yes (on their FireWire card) | not yet (VT6315N, RK3528 PCIe) |
| Raw iso receive on firewire-core | yes | not yet |
| DSN alignment, channel reorder, header rewrite, APT 4 decode in ffmpeg/VLC | 1080i and 720p at 60 Hz | 60 Hz not yet; 50 Hz probably broken (limit 1) |
| VS STYPE 0x14 1080i, 0x18 720p | seen (HVX200) | matches our profiles; not seen on Equip-1 |
| Sustained 100 Mb/s capture to disk | to slow USB/SD storage, with 500 buffers (0ad723d) | not yet; Equip-1 uses 50 buffers and its own queues |
| HDV zero frames on firewire-core fixed | yes | not yet |
| DV25 unchanged | yes | not yet, and the fork changed CMP setup (`CheckConsistency` skipped, oPCR forced) |
| Frames do not mix two camera frames (limit 2) | not checked | not yet |
| P2-only cameras without an AV/C tape subunit | not reported | not yet; `discoverAVC()` may refuse them |

## Verified without hardware

| What | How |
| --- | --- |
| The fork configures and all 18 objects compile on macOS (clang, gnu++17) against the real libraw1394 2.1.2, libavc1394 0.5.4, libiec61883 1.2.0 and libdv 1.0.0 headers, with small glibc shims; linking needs the Linux libraries | manual check |
| Classification of all DV25/DVCPRO50/HD profiles, mid-frame starts, split first reads, fake-HD STYPE, planted TS runs, 300 random 128 KiB reads; APT 4 (dvgrab) and APT 1 (camera) frames classify the same; the second 720p frame is never a frame start | `src/tests/test_dvcprohd_detection.sh` |
| Normalizer byte-identical to the old loop at random chunk boundaries; only ID0 ever changes | same |
| Lost-packet shift is detected and logged once; aligned streams never warn | same |
| dvgrab command line, with and without `EQUIP1_DVGRAB_DEBUG` | same |
| MOV command per profile, AVI refused, extension mapping, preview input format, timecode/date/profile tracking, mode change, storage rates and file sniffing, 1035i handling, reader-thread guards | same |
| Patched libiec61883 `dv.c` reassembles DV25 (identical to unpatched), DVCPRO50 and DVCPRO HD from synthetic CIP packets with the cameras' FN and with FN 0; lost packets give incomplete frames; a damaged block number does not overrun | `src/tests/test_libiec61883_dv_receive.sh` (set `EQUIP1_LIBIEC61883_TARBALL` to the 1.2.0 tarball) |
| ffmpeg-made 1080i60/1080i50/720p60/720p50 clips with the header APT set to 4 as dvgrab writes it decode to the same pictures as with APT 1; ffmpeg's 1080i header IDs equal the fork's; the clips go through `_prepare_chunk`, the real MOV command (tag, size, rate by ffprobe), MJPEG preview, 320x180 thumbnails and MP4 export | `src/tests/test_dvcprohd_ffmpeg.sh` (needs ffmpeg/ffprobe) |

On an Apple Silicon Mac, the reader thread (classification, normalizer, scanners) costs about 4 ms per second of 1080i60 and 6 ms per second of 720p60. Expect several times that on the RK3528's Cortex-A53.

## Hardware test plan

1. Build the image (Buildroot clones the fork at the pinned SHA). On the board, `dvgrab -v` must report 3.7.0.
2. Set `EQUIP1_DVGRAB_DEBUG=1` (or stop `S60equip1d` and run `dvgrab -debug all -format raw - 2>/data/dvgrab.log | head -c 5760000 > /data/probe.dif`). Connect the camera *streaming*. Check the log for `Probe result: ... DBS=120 FN=2 ... max_pkt=1928`, `Using raw iso receive mode for DVCPRO-HD`, the `DIF frame alignment` offset and the first-frame header dump. Note the FDF value. Repeat with the camera connected before it streams: it must still record (libiec61883 fallback), and the log then shows no raw iso line.
3. `ffprobe` the capture: profile, size, frame rate.
4. Frame mixing (limit 2): for a few frames of a raw capture, compare the subcode timecode of channel 0 and channel 3, for example `python3 -c "from equip1d import dvmetadata as m; d=open('/data/probe.dif','rb').read(); [print(m.read_timecode(d[f*480000:f*480000+120000]), m.read_timecode(d[f*480000+360000:f*480000+480000])) for f in range(5)]"` (PYTHONPATH=/opt/equip1). They must match in every frame. Pan the camera and look for ghosting.
5. Record 10 minutes per mode (1080i60, 720p60, then 1080i50 and 720p50, expected to fail per limit 1) to MOV and to DV. Count dvgrab `frame dropped`, `damaged frame` and `buffer underrun` lines and the `no longer frame-aligned` warning in `/var/log/equip1/dvsource-debug.log`. Watch the recording-queue depth. Storage must sustain more than 15 MB/s: USB storage or a U3/V30 card.
6. Repeat with DV25 and DVCPRO50 sources, and with an HDV camera (the fork changed CMP setup and HDV channel detection).
7. Check the MOV tags with `ffprobe`, and open the MOV and DV files in Final Cut Pro, Premiere and Resolve (APT 4, limit 5).
8. Measure preview and HDMI CPU use with `top`, idle and while recording. HD decoding costs about 3.7 times DV25 on a Mac. If it is too slow, `-lowres 2` or dropping DIF frames on the preview path are the next steps.
9. Switch the camera mode while recording. 1080i60 ↔ 720p60 keeps the 480000-byte frames: MOV must fail cleanly and DV must keep going. A change of data rate (HD ↔ DVCPRO50/DV25) needs a dvgrab restart (limit 4), and equip1d does not restart dvgrab while the camera stays connected; check what happens.
10. Unplug and replug while recording.
11. MP4 export speed on the board.

## Sources

- [computerequipmentgroup/dvgrab](https://github.com/computerequipmentgroup/dvgrab) at a1a7775 and [rpster/dvgrab](https://github.com/rpster/dvgrab): `ieee1394io.cc` (`StartReceive`, `RawDvIsoHandler`), `dvgrab.cc` (`captureThreadRun`), `dvframe.cc`, the commit messages cited above, and `wiki/Advanced-Features.md`, `wiki/Troubleshooting.md`.
- [SMPTE 396M-2003](https://pub.smpte.org/pub/st396/st0396-2003.pdf): DV-based streams over IEEE 1394 (CIP, FN, FDF/STYPE).
- [SMPTE 370M-2006](https://pub.smpte.org/doc/st370/20060418-pub/s370m-2006.pdf): DVCPRO HD data structure.
- [EN 61883-2](https://standards.iteh.ai/catalog/standards/clc/b76fc83b-1a1c-4bf7-98c0-89b06ac9afa7/en-61883-2-2005): SD-DVCR transmission.
- Apple [IOFWDVComponents](https://github.com/apple-oss-distributions/IOFWDVComponents) DVLib.c, and AVCVideoServices, for mode bytes and frame-start detection.
- ffmpeg n6.1: `libavcodec/dv_profile.c` (`ff_dv_frame_profile`), `dv_internal.h` (720p half-frame displacement), `dvenc.c` (APT and ID1 written), `libavformat/dv.c`, `movenc.c`, `isom_tags.c`.
- The tarballs Buildroot pins: libiec61883 1.2.0, libraw1394 2.1.2, libavc1394 0.5.4, libdv 1.0.0.
