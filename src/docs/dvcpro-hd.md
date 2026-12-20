# DVCPRO HD over FireWire

Equip-1 can record DVCPRO HD (SMPTE 370M, 100 Mb/s DIF) from cameras such as the Panasonic AG-HVX200 or AG-HPX170 that send it on IEEE 1394. It uses the same path as DV and HDV: one long-lived `dvgrab -format raw -` process, the shared `DvSource` reader, and the recording and preview consumers on top.

**Status:** everything that can run without a camera is built and tested against synthetic packets, synthetic DIF frames and ffmpeg-made clips. Nothing has been tested with a real DVCPRO HD camera yet. The [hardware test plan](#hardware-test-plan) lists what still needs one.

## Before this change

Checked against the pinned sources (dvgrab 3.5, libiec61883 1.2.0, libavc1394 0.5.4, ffmpeg 6.1.5 from Buildroot, Linux 6.1 `drivers/firewire`):

| Stage | What happened with DVCPRO HD |
| --- | --- |
| AV/C | `AVC::isHDV()` only treats `0x10/0x90/0x1A/0x9A` as HDV. A DVCPRO HD camera answers `0x70` (60 Hz) or `0xF0` (50 Hz), so dvgrab takes its DV path. That part is correct. |
| libiec61883 receive | The receive buffer held 488-byte packets, and `dv_recv_handler` accepted only packets of exactly 488 bytes. DVCPRO HD packets are 1928 bytes (DVCPRO50: 968), so every packet was dropped. |
| libiec61883 framer | The frame buffer was 144000 bytes, sized by DSF only, and blocks were placed by sequence number without the channel number. |
| dvgrab | `DVFrame::GetFrameSize()` returned only 120000 or 144000, so larger frames never counted as complete. The reader appended frames without a bounds check and would have run past its 1 MiB buffer. |
| equip1d | No bytes arrived, so record and preview failed with "Could not determine DV/HDV stream format". |
| MOV mux | ffmpeg tags 1080i50 as `dvh6` and 720p50 as `dvhp`, which are the 60 Hz tags. A plain `-tag:v` is ignored at normal strictness. |
| AVI mux | ffmpeg writes the DV25 tag `dvsd` for DVCPRO HD and for DVCPRO50. |
| Storage estimate | 216 MiB per minute, so the free minutes shown were 4 times too high. |
| Thumbnails | `scale=320:-1` ignored the non-square pixels, so HD thumbnails came out 4:3. |

There was also a bug that affected all DV: the HDV test (three `0x47` bytes 188 bytes apart) matched about 0.5% of high-entropy 128 KiB DIF reads, which would have sent DV down the HDV path.

## Format notes

### Isochronous packets (IEC 61883-1/-2, SMPTE 396M)

- Each packet starts with a two-quadlet CIP header. DBS is `0x78` (120 quadlets, so one data block is 480 bytes) at every DV rate.
- FN is the IEC 61883-1 fraction number: how many data blocks one source packet is split into. DV-family streams send whole 480-byte source packets, so FN is expected to be 0 at every rate. The faster rates carry more data blocks per cycle instead: 1, 2 or 4 blocks of 480 bytes, so packets are 488, 968 or 1928 bytes. Empty packets carry only the 8-byte CIP header.
- The block count therefore comes from the payload length divided by `DBS * 4`, never from FN. `dif.parse_cip()` and the libiec61883 patch both work that way, so a camera that sets FN differently still works.
- FDF is `50/60 << 7 | STYPE << 2 | TR`. The CIP STYPE values are `0x00` (SD), `0x1D` (DVCPRO50) and `0x1C` (DVCPRO HD), so DVCPRO HD has FDF `0x70` (60 Hz) or `0xF0` (50 Hz). The AV/C OUTPUT SIGNAL MODE byte uses the same values.
- Packets per frame are the same at every rate: 250 at 60 Hz, 300 at 50 Hz. The frame size therefore scales with the blocks per packet, which is why the patched receiver takes the channel count from the packet size.
- 1928 bytes per cycle needs S200 or faster, because the S100 isochronous limit is 1024 bytes.

### DIF data (SMPTE 314M, 370M)

- A DIF block is 80 bytes. 150 blocks make a sequence (12000 bytes), and a channel has 10 sequences at 60 Hz or 12 at 50 Hz.
- DV25 has 1 channel, DVCPRO50 has 2 and DVCPRO HD has 4, sent one channel after another.
- ID0 is `SCT << 5 | Res | Arb`. ID1 is `Dseq << 4 | FSC << 3 | FSP << 2 | 0b11`, and the channel number is `FSC | !FSP << 1`. So the ID1 values for sequence 0 are `0x07`, `0x0F`, `0x03` and `0x0B` for channels 0 to 3.
- The VS pack (`0x60`) is in the third VAUX block of the first sequence, at byte `80*5 + 48`. Bits 0–4 of its PC3 byte hold the video STYPE: `0x00` DV25, `0x04` DVCPRO50, `0x14` 1080 lines, `0x15` 1035 lines, `0x18` 720p. ffmpeg reads STYPE at the same place.
- One DVCPRO HD DIF frame holds one 1080i frame, or two 720p frames: channels 0–1 are the first and channels 2–3 the second. One timecode frame covers one DIF frame.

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

## What changed

### Receive (Buildroot patches)

- `src/buildroot/external/package/libiec61883/0001-dv-receive-dvcpro50-and-dvcpro-hd.patch`:
  - The receive buffer now fits 4 data blocks per packet.
  - Packets with 1, 2 or 4 blocks are accepted, and each 480-byte block goes to the framer.
  - The framer places each sequence by channel and emits frames of `channels × 10/12 × 12000` bytes. The channel count follows the blocks per packet, so 25 Mb/s DV keeps channel 0 and is framed exactly as before.
  - The frame buffer is 576000 bytes, and writes past its end (from damaged block numbers) are refused.
  - This also fixes DVCPRO50, which was dropped the same way.
- `src/buildroot/external/package/dvgrab/0001-dvcpro50-and-dvcpro-hd-frames.patch`:
  - `GetFrameSize()` counts channels from the VS STYPE (`0x04` → 2; `0x14`, `0x15`, `0x18` → 4).
  - The iec61883 reader never copies past its buffer and passes on every DV frame, so a size mismatch shows up as "frame dropped" in the log instead of the stream going silent.
  - dvgrab prints `AV/C output signal mode 0x%02x` at startup. equip1d logs that line with a description and keeps the value in `DvSource.avc_signal_mode`.

Buildroot applies both patches automatically (`000N-*.patch` in the package directory).

### equip1d

- **Classification** (`dvsource.py`, `dif.py`):
  - DIF streams are now checked before the MPEG-TS search. A frame start must show the full block order: header, 2 subcode, 3 VAUX, then an audio block, all with the same ID1.
  - A multi-channel profile is accepted only when the next channel's header (sequence 0, channel + 1) sits exactly where the profile puts it, so a damaged STYPE byte in DV25 can never become DVCPRO HD. The same check (`dif.next_channel_present()`) is used by the classifier, the frame walker that sizes units for the scanners, the mid-stream profile tracker and the file sniffer in storage.
  - DVCPRO HD gets the stream format `dvcprohd`. DV25 and DVCPRO50 stay `dv`.
  - The TS search now checks up to 16 sync bytes per candidate.
  - The old fallback to DV still applies, but only after about 1.16 MB with neither a frame start nor a TS run.
  - Bytes before the first frame start are dropped, because dvgrab normally writes whole frames.
- **Normalizer:** the same ID0 rewrite, now done as a C-speed slice translate with byte-identical output. It runs for DVCPRO HD too.
- **Recording:**
  - MOV uses `-f dv -i pipe:0 -map 0 -c copy -strict unofficial -tag:v <tag>`.
  - An `avi` setting records as `.mov` for DVCPRO50 and DVCPRO HD.
  - 1035i records only as `.dv`, because ffmpeg has no profile for it.
  - Raw `.dv` captures are unchanged.
- **Mode changes:** the timecode scanner tracks the profile of every frame it walks. If 3 frames in a row show a different confirmed profile (for example the camera switches from 1080i to 720p), the source switches its profile and stream format. An ffmpeg-muxed recording then fails with a clear error, while a raw `.dv` recording keeps going. A frame whose multi-channel STYPE is not backed by the next channel's header counts as no evidence.
- **Metadata:** timecode and recording-date scanning reads each ffmpeg-sized unit and takes the packs from channel 0, or channel 2 for the second 720p half. A unit is sized from its VS pack only once all three VAUX blocks are in the buffer, and from the DSF bit before that, so a short leftover can never make the parsers read past the buffer.
- **Reader thread safety:** the normalizer and the scanners run inside `try/except` on the reader thread. If one ever raises, it is switched off for the rest of the stream with a warning, and the bytes go to the recording and preview unchanged.
- **Pipe:** the dvgrab pipe grows to at least 4 MiB once DVCPRO HD is detected, either at classification or later by the frame walker (for a stream first taken as DV by the fallback). DVCPRO HD is about 14.4 MB/s.
- **Storage:**
  - Free minutes, capture durations and MP4 progress use 216 MiB per minute times the DIF channel count.
  - The capture profile comes from the first DIF header of a raw `.dv`/`.dif`, or from the sample description tag of a MOV (`dv5n`/`dv5p`, `dvh5`/`dvh6`, `dvhp`/`dvhq`; equip1d forces these tags when it records).
  - 720p MP4 export skips the field deinterlacer, for raw and MOV captures.
  - Thumbnails scale by display aspect.
  - 1035i captures get no thumbnail and no MP4: auto conversion and "convert all" skip them with a log line, and an explicit conversion fails at once with "not supported for DVCPRO HD 1035i60".
- **Preview:** MJPEG and the MKV/HDMI stream already use `-f dv` and work unchanged. For 1035i no ffmpeg is started and the stream ends empty.
- **State and web UI:** `camera.dif_profile` (profile name) and `camera.capture_extension` (the extension a recording started now would get, from `_recording_extension`) are in the daemon state. The web UI's mock recorder uses `capture_extension` instead of re-deriving the container rules.

No new INI keys were needed.

## Verified without hardware

| What | How |
| --- | --- |
| Classification of all 8 DV25/DVCPRO50/HD profiles, mid-frame starts, split first reads, fake-HD STYPE, planted TS runs, 300 random 128 KiB reads | `src/tests/test_dvcprohd_detection.sh` |
| Fake-HD STYPE in DV25 fed as 40 frames through `_prepare_chunk` stays `dv` with a MOV mux running; HD found after the DV fallback grows the pipe | same |
| Every head length 0-1199 bytes (VS pack present, moved, missing) through the parsers and scanners without an exception; the 452-476 byte leftover case from review through `_prepare_chunk`; a raising scanner or normalizer is switched off and bytes pass through | same |
| 1035i: no preview ffmpeg, no thumbnail, MP4 refused | same |
| Normalizer byte-identical to the old loop at random chunk boundaries; ID1 never changed | same |
| MOV command per profile, AVI refused, extension mapping, preview input format | same |
| Timecode, date and profile tracking on synthetic HD frames; mode change fails a muxed recording | same |
| Storage rates, file profile sniffing (fake-HD DV25 stays DV25), MOV tag to profile | same |
| CIP header parsing and the dvgrab mode line | same |
| Patched libiec61883 `dv.c` reassembles DV25 (identical to unpatched), DVCPRO50 and DVCPRO HD frames from synthetic CIP packets with empty packets; lost packets give incomplete frames; a damaged block number does not overrun | `src/tests/test_libiec61883_dv_receive.sh` (needs the libiec61883 tarball, set `EQUIP1_LIBIEC61883_TARBALL`) |
| ffmpeg-made 1080i60/1080i50/720p60/720p50 clips through `_prepare_chunk`, the real MOV command (codec tag, size, rate checked by ffprobe), MJPEG preview, 320x180 thumbnails and MP4 export from `.dv` and `.mov` (720p without a deinterlacer, 1080i with yadif); DVCPRO50 keeps `dv5n` | `src/tests/test_dvcprohd_ffmpeg.sh` (needs ffmpeg/ffprobe) |
| dvgrab patch applies to dvgrab 3.5, and the changed files pass a syntax check against the real libraw1394/libavc1394 headers | manual check only; no unit test because of the libdv/C++ coupling |

The reader-thread cost (classification, normalizer, scanners) measured on an Apple Silicon Mac is about 4 ms per second of 1080i60 and 6 ms per second of 720p60. The RK3528's Cortex-A53 is slower, so expect several times that.

## Needs a real camera

- The real CIP values (DBS, FN, FDF, TR, the empty-packet pattern), and that the VT6315N on the Firehat receives 1928-byte packets at S400. FN is expected to be 0; nothing depends on it.
- Whether the camera exposes an AV/C tape subunit. dvgrab's `discoverAVC()` insists on one, so a P2-only camera without it may fail with "no camera exists". No fallback has been added yet.
- The OUTPUT SIGNAL MODE answer.
- Real DIF bytes: the Arb nibbles, APT, whether the VS pack sits where ffmpeg reads it, the header byte 3, the audio channels, the 720p channel numbering and frame rate, and the timecode and date packs.
- Sustained capture with no dropped frames through dvgrab's 20 ms stdout gate, the Python reader, the recording queue and the storage. The card or disk must sustain more than 15 MB/s, so USB storage or a U3/V30 card.
- CPU use of the MJPEG preview and the HDMI fbdev preview, which decode HD at full size. On a Mac, HD decoding costs about 3.7 times DV25. If it is too slow, `-lowres 2` or dropping DIF frames on the preview path only are the next steps.
- MP4 export speed on the board.
- Whether Final Cut Pro, Premiere and Resolve open the MOV files.

## Hardware test plan

1. Build the image with both patches. On the board, run `dvgrab -format raw - | head -c 5760000 > /data/probe.dif` and note the `AV/C output signal mode` line.
2. Run `ffprobe /data/probe.dif` and check the profile, size and frame rate. With `firewire-ohci` debug enabled (or a bus analyser), check the packet sizes (1928) and that DBC steps by 4, and record the actual DBS, FN, QPC, SPH and FDF of the CIP header.
3. Record 10 minutes per mode (1080i60, 1080i50, 720p60, 720p50) to MOV and to DV. Count dvgrab "frame dropped" and "damaged frame" lines in `/var/log/equip1/dvsource-debug.log`, and watch the recording-queue depth.
4. Repeat with DV25 and DVCPRO50 sources to check for regressions.
5. Check the MOV tags with `ffprobe`, and open the files in Final Cut Pro, Premiere and Resolve.
6. Measure preview and HDMI CPU use with `top`, idle and while recording.
7. Switch the camera mode while recording: MOV must fail cleanly and DV must keep going.
8. Unplug and replug while recording.
9. Run the same sequence with an HDV camera and a DV25 camera.

## Sources

- [SMPTE 396M-2003](https://pub.smpte.org/pub/st396/st0396-2003.pdf): DV-based streams over IEEE 1394 (CIP, FN, FDF/STYPE).
- [SMPTE 370M-2006](https://pub.smpte.org/doc/st370/20060418-pub/s370m-2006.pdf): DVCPRO HD data structure.
- [EN 61883-2](https://standards.iteh.ai/catalog/standards/clc/b76fc83b-1a1c-4bf7-98c0-89b06ac9afa7/en-61883-2-2005): SD-DVCR transmission.
- Apple [IOFWDVComponents](https://github.com/apple-oss-distributions/IOFWDVComponents) DVLib.c, and AVCVideoServices (`FireWireDV.cpp` `dvFormats[]`, `DVReceiver.cpp`) for mode bytes and frame-start detection.
- ffmpeg n6.1.5: `libavcodec/dv_profile.c`, `libavformat/dv.c`, `libavformat/movenc.c`, `libavformat/isom_tags.c`.
- Linux v6.1: `drivers/firewire/ohci.c`, `core-transaction.c`, `include/uapi/linux/firewire-cdev.h`.
- The tarballs Buildroot pins: dvgrab 3.5, libiec61883 1.2.0, libraw1394 2.1.2, libavc1394 0.5.4.
