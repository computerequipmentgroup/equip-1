#!/usr/bin/env bash
set -euo pipefail

fail() { echo "FAIL: $*" >&2; exit 1; }

root="$(CDPATH= cd -- "$(dirname -- "$0")/../.." && pwd)"
cd "$root"

PYTHONPATH=src:src/tests python3 - <<'PY' || fail "DIF profiles must classify DV25/DVCPRO50/DVCPRO HD exactly"
from dif_synth import build_frame, build_stream
from equip1d import dif
from equip1d.dvsource import DvSource, STREAM_FORMAT_DV, STREAM_FORMAT_DVCPROHD, STREAM_FORMAT_HDV, STREAM_FORMAT_UNKNOWN

expected = {
    dif.DV25_525: STREAM_FORMAT_DV,
    dif.DV25_625: STREAM_FORMAT_DV,
    dif.DVCPRO50_525: STREAM_FORMAT_DV,
    dif.DVCPRO50_625: STREAM_FORMAT_DV,
    dif.DVCPROHD_1080I60: STREAM_FORMAT_DVCPROHD,
    dif.DVCPROHD_1080I50: STREAM_FORMAT_DVCPROHD,
    dif.DVCPROHD_720P60: STREAM_FORMAT_DVCPROHD,
    dif.DVCPROHD_720P50: STREAM_FORMAT_DVCPROHD,
}
sizes = {
    "dv25-525": 120000, "dv25-625": 144000, "dvcpro50-525": 240000, "dvcpro50-625": 288000,
    "dvcprohd-1080i60": 480000, "dvcprohd-1080i50": 576000, "dvcprohd-720p60": 480000, "dvcprohd-720p50": 576000,
}
for profile, stream_format in expected.items():
    assert profile.frame_bytes == sizes[profile.name], (profile.name, profile.frame_bytes)
    stream = build_stream(profile, 2)
    detected, found, offset = DvSource._classify_stream_at(stream, allow_dv_default=False)
    assert (detected, found, offset) == (stream_format, profile, 0), (profile.name, detected, found, offset)
    # Starting mid-frame, the classifier finds the next frame start.
    detected, found, offset = DvSource._classify_stream_at(stream[1000:], allow_dv_default=False)
    assert (detected, found, offset) == (stream_format, profile, profile.frame_bytes - 1000), (profile.name, offset)

# DVCPRO25 625/50 (APT=1, STYPE 0) is still DV25.
detected, found, _ = DvSource._classify_stream_at(build_frame(dif.DV25_625, apt=1), allow_dv_default=False)
assert (detected, found) == (STREAM_FORMAT_DV, dif.DV25_625), (detected, found)

# Non-standard ID0 nibbles (what the normalizer fixes) classify the same.
detected, found, _ = DvSource._classify_stream_at(build_stream(dif.DVCPROHD_1080I60, 1, arb=0), allow_dv_default=False)
assert (detected, found) == (STREAM_FORMAT_DVCPROHD, dif.DVCPROHD_1080I60), (detected, found)

# A DV25 frame whose VS byte claims HD has no channel-1 header and must never
# become DVCPRO HD; with the fallback allowed it is plain DV.
fake_hd = build_stream(dif.DV25_525, 6, vs_pc3=0xD4)
assert dif.classify_dif(fake_hd) == (None, -1)
assert DvSource._detect_stream_format(fake_hd, allow_dv_default=False) == STREAM_FORMAT_UNKNOWN
assert DvSource._detect_stream_format(fake_hd, allow_dv_default=True) == STREAM_FORMAT_DV

# Planted MPEG-TS sync runs inside DIF data must not turn DV/HD into HDV.
for profile in (dif.DV25_525, dif.DVCPROHD_1080I60):
    stream = bytearray(build_stream(profile, 2))
    for start in (5000, 200000):
        for packet in range(3):
            stream[start + 188 * packet] = 0x47
    assert DvSource._detect_stream_format(bytes(stream), allow_dv_default=False) == expected[profile]
    # Even a read that holds no frame start (DVCPRO HD reads often don't).
    middle = bytes(stream[150000:150000 + 128 * 1024])
    assert dif.find_dif_frame_start(middle) == -1
    assert DvSource._detect_stream_format(middle, allow_dv_default=False) == STREAM_FORMAT_UNKNOWN

# High-entropy reads: the old 3-packet test hit about 0.5% of 128 KiB reads.
import random
rng = random.Random(1)
for trial in range(300):
    data = rng.randbytes(128 * 1024)
    assert DvSource._find_ts_packet_run(data) == -1, trial
    assert DvSource._detect_stream_format(data, allow_dv_default=False) == STREAM_FORMAT_UNKNOWN

# Real TS still wins quickly.
ts = b"".join(bytes([0x47]) + bytes([index & 0xFF]) * 187 for index in range(20))
assert DvSource._detect_stream_format(ts, allow_dv_default=False) == STREAM_FORMAT_HDV
PY

PYTHONPATH=src:src/tests python3 - <<'PY' || fail "split DVCPRO HD first reads must stay unknown and then replay the probed bytes"
from dif_synth import build_stream
from equip1d import dif
from equip1d.dvsource import DvSource, STREAM_FORMAT_DVCPROHD, STREAM_FORMAT_UNKNOWN

class Loop:
    def call_soon_threadsafe(self, callback, *args):
        callback(*args)

loop = Loop()
for profile in (dif.DVCPROHD_1080I50, dif.DVCPROHD_720P60):
    stream = build_stream(profile, 4)
    for skip in (0, 200000):
        source = DvSource()
        source._normalize_dif_headers = False
        read = 128 * 1024
        out = bytearray()
        states = []
        for start in range(skip, len(stream), read):
            out += source._prepare_chunk(stream[start:start + read], loop)
            states.append(source.stream_format)
        if skip or profile.channel_bytes + 3 > read:
            # Channel 1 (or the first frame start) is not in the first read yet.
            assert states[0] == STREAM_FORMAT_UNKNOWN, (profile.name, skip, states)
        assert source.stream_format == STREAM_FORMAT_DVCPROHD, (profile.name, skip, states)
        assert source.dif_profile == profile
        # Exactly the bytes from the first whole frame on, nothing lost or doubled.
        first = 0 if skip == 0 else profile.frame_bytes
        assert bytes(out) == stream[first:], (profile.name, skip, len(out))
PY

PYTHONPATH=src:src/tests python3 - <<'PY' || fail "DIF normalizer must stay byte-identical to the old loop and never touch ID1"
import random
from dif_synth import build_stream
from equip1d import dif
from equip1d.dvsource import DvSource

def old_normalize(data: bytes, stream_offset: int) -> bytes:
    data = bytearray(data)
    for offset in range((80 - stream_offset) % 80, len(data), 80):
        section = data[offset] & 0xF0
        if section in (0x10, 0x30):
            data[offset] = section | 0x0F
        elif section in (0x50, 0x70, 0x90):
            data[offset] = section | 0x07
    return bytes(data)

rng = random.Random(7)
for stream in (rng.randbytes(700000), build_stream(dif.DVCPROHD_720P50, 1, arb=0), build_stream(dif.DV25_525, 3, arb=3)):
    source = DvSource()
    position = 0
    new = bytearray()
    while position < len(stream):
        size = rng.choice((1, 79, 80, 81, 4096, 131072, 200001))
        new += source._normalize_dif_chunk(stream[position:position + size])
        position += size
    assert bytes(new) == old_normalize(stream, 0)
    # ID1 (sequence/channel) bytes are never modified.
    assert new[1::80] == stream[1::80]

# Standard ID0 bytes come back untouched without a copy.
clean = build_stream(dif.DVCPROHD_1080I60, 1)
assert dif.normalize_dif_ids(clean, 0) == (clean, 0)
assert dif.normalize_dif_ids(clean, 0)[0] is clean
PY

PYTHONPATH=src:src/tests python3 - <<'PY' || fail "DVCPRO HD must mux to MOV with the right codec tag and never to AVI"
from pathlib import Path
from types import SimpleNamespace
from equip1d import dif
from equip1d.dvsource import DvSource, STREAM_FORMAT_DV, STREAM_FORMAT_DVCPROHD, STREAM_FORMAT_HDV
from equip1d.preview import MjpegPreview
from equip1d.service import Equip1Daemon

tags = {
    dif.DVCPROHD_1080I60: "dvh6",
    dif.DVCPROHD_1080I50: "dvh5",
    dif.DVCPROHD_720P60: "dvhp",
    dif.DVCPROHD_720P50: "dvhq",
}
for profile, tag in tags.items():
    source = DvSource()
    source._stream_format = STREAM_FORMAT_DVCPROHD
    source._dif_profile = profile
    command = source._recording_mux_command(Path("/data/captures/a.mov"), "ffmpeg")
    assert command[-5:] == ["-strict", "unofficial", "-tag:v", tag, "/data/captures/a.mov"], command
    assert command[command.index("-f") + 1] == "dv"
    try:
        source._recording_mux_command(Path("/data/captures/a.avi"), "ffmpeg")
    except RuntimeError as exc:
        assert "not available" in str(exc)
    else:
        raise AssertionError("AVI must be refused for DVCPRO HD")
    preview = MjpegPreview(source)._ffmpeg_stdin_command(stream_format=source.stream_format)
    assert preview[preview.index("-f") + 1] == "dv", preview
    mkv = MjpegPreview(source)._ffmpeg_stdin_command(mkv=True, stream_format=source.stream_format)
    assert mkv[mkv.index("-f") + 1] == "dv" and "matroska" in mkv, mkv

# 1035i has no ffmpeg profile: no MOV.
source = DvSource()
source._stream_format = STREAM_FORMAT_DVCPROHD
source._dif_profile = dif.DVCPROHD_1035I60
try:
    source._recording_mux_command(Path("a.mov"), "ffmpeg")
except RuntimeError as exc:
    assert "raw .dv" in str(exc)
else:
    raise AssertionError("1035i must be refused for MOV")

# DVCPRO50 in AVI would get the DV25 'dvsd' tag as well.
source = DvSource()
source._stream_format = STREAM_FORMAT_DV
source._dif_profile = dif.DVCPRO50_625
try:
    source._recording_mux_command(Path("a.avi"), "ffmpeg")
except RuntimeError:
    pass
else:
    raise AssertionError("AVI must be refused for DVCPRO50")
assert "-strict" not in source._recording_mux_command(Path("a.mov"), "ffmpeg")

# DV25 keeps the old command exactly (ffmpeg's own tag is right).
for profile in (dif.DV25_525, dif.DV25_625, None):
    source = DvSource()
    source._stream_format = STREAM_FORMAT_DV
    source._dif_profile = profile
    command = source._recording_mux_command(Path("a.avi"), "ffmpeg")
    assert command == ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-f", "dv", "-i", "pipe:0",
                       "-map", "0", "-c", "copy", "a.avi"], command

def extension(stream_format, recording_format, profile=None):
    daemon = SimpleNamespace(
        dv=SimpleNamespace(stream_format=stream_format, dif_profile=profile),
        recording_format=recording_format,
    )
    return Equip1Daemon._recording_extension(daemon)

assert extension(STREAM_FORMAT_HDV, "mov") == ".m2t"
assert extension(STREAM_FORMAT_DV, "avi") == ".avi"
assert extension(STREAM_FORMAT_DV, "avi", dif.DV25_625) == ".avi"
assert extension(STREAM_FORMAT_DV, "avi", dif.DVCPRO50_525) == ".mov"
assert extension(STREAM_FORMAT_DVCPROHD, "avi", dif.DVCPROHD_1080I60) == ".mov"
assert extension(STREAM_FORMAT_DVCPROHD, "mov", dif.DVCPROHD_720P50) == ".mov"
assert extension(STREAM_FORMAT_DVCPROHD, "dv", dif.DVCPROHD_1080I50) == ".dv"
assert extension(STREAM_FORMAT_DVCPROHD, "mov", dif.DVCPROHD_1035I60) == ".dv"
PY

PYTHONPATH=src:src/tests python3 - <<'PY' || fail "timecode/date scanners must read DVCPRO HD frames"
from datetime import datetime, timezone
from dif_synth import build_frame
from equip1d import dif
from equip1d.dvmetadata import DvRecordingDateScanner, DvTimecodeScanner, dv_frame_size, read_first_recording_datetime

for profile in (dif.DVCPROHD_1080I60, dif.DVCPROHD_1080I50, dif.DVCPROHD_720P60, dif.DVCPROHD_720P50,
                dif.DVCPRO50_525, dif.DV25_625):
    stream = b"".join(
        build_frame(profile, seed=index, timecode=(1, 2, 3, index), recorded=(2026, 12, 19, 10, 20, 30))
        for index in range(4)
    )
    assert dv_frame_size(stream) == profile.unit_bytes, (profile.name, dv_frame_size(stream))
    timecodes = DvTimecodeScanner()
    dates = DvRecordingDateScanner()
    seen = []
    for start in range(0, len(stream), 100000):
        found = timecodes.feed(stream[start:start + 100000])
        if found is not None:
            seen.append(str(found))
        dates.feed(stream[start:start + 100000])
    assert str(timecodes.latest) == "01:02:03:03", (profile.name, timecodes.latest)
    assert dates.latest == datetime(2026, 12, 19, 10, 20, 30, tzinfo=timezone.utc), (profile.name, dates.latest)
    assert timecodes.profile == profile, (profile.name, timecodes.profile)

import tempfile, os
with tempfile.TemporaryDirectory() as tmp:
    path = os.path.join(tmp, "a.dv")
    with open(path, "wb") as handle:
        handle.write(build_frame(dif.DVCPROHD_1080I50, recorded=None, timecode=None) * 2)
        handle.write(build_frame(dif.DVCPROHD_1080I50, recorded=(2025, 1, 2, 3, 4, 5)))
    assert read_first_recording_datetime(path) == datetime(2025, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
PY

PYTHONPATH=src:src/tests python3 - <<'PY' || fail "a mid-stream DIF mode change must fail an ffmpeg-muxed recording"
import queue
from dif_synth import build_stream
from equip1d import dif
from equip1d.dvsource import DvSource, STREAM_FORMAT_DV, STREAM_FORMAT_DVCPROHD

class Loop:
    def call_soon_threadsafe(self, callback, *args):
        callback(*args)

loop = Loop()
source = DvSource()
source._prepare_chunk(build_stream(dif.DVCPROHD_1080I60, 4), loop)
assert source.stream_format == STREAM_FORMAT_DVCPROHD and source.dif_profile == dif.DVCPROHD_1080I60
# Pretend a MOV recording is running (queue + ffmpeg process present).
source._rec_queue = queue.Queue()
source._rec_proc = object()
# One damaged frame with an odd STYPE is not a mode change...
source._prepare_chunk(build_stream(dif.DVCPRO50_525, 1, seed=50), loop)
source._prepare_chunk(build_stream(dif.DVCPROHD_1080I60, 2, seed=60), loop)
assert source.recording_error is None, source.recording_error
# ...three consecutive 720p frames are.
source._prepare_chunk(build_stream(dif.DVCPROHD_720P60, 2, seed=70), loop)
assert source.dif_profile == dif.DVCPROHD_720P60
assert source.recording_error and "720p60" in source.recording_error, source.recording_error

# A raw .dv capture (no ffmpeg muxer) just keeps going; switching to DV25
# also switches the stream format back to dv.
source = DvSource()
source._prepare_chunk(build_stream(dif.DVCPROHD_1080I50, 2), loop)
source._rec_queue = queue.Queue()
source._prepare_chunk(build_stream(dif.DV25_625, 4, seed=9), loop)
assert source.stream_format == STREAM_FORMAT_DV and source.dif_profile == dif.DV25_625
assert source.recording_error is None
PY

PYTHONPATH=src:src/tests python3 - <<'PY' || fail "storage estimates must follow the DIF profile"
import os, tempfile
from pathlib import Path
from dif_synth import build_frame
from equip1d import dif
from equip1d.storage import DV_BYTES_PER_MINUTE, StorageManager, THUMBNAIL_FILTER, dif_bytes_per_minute

assert dif_bytes_per_minute(None) == DV_BYTES_PER_MINUTE
assert dif_bytes_per_minute(dif.DVCPRO50_525) == 2 * DV_BYTES_PER_MINUTE
assert dif_bytes_per_minute(dif.DVCPROHD_720P50) == 4 * DV_BYTES_PER_MINUTE
# 4x DV25 is a slight overestimate of the real DVCPRO HD rate, as for DV25.
assert dif_bytes_per_minute(dif.DVCPROHD_1080I50) >= dif.DVCPROHD_1080I50.bytes_per_second * 60
assert "dar" in THUMBNAIL_FILTER and "setsar=1" in THUMBNAIL_FILTER

with tempfile.TemporaryDirectory() as tmp:
    storage = StorageManager(tmp)
    hd = Path(tmp) / "hd.dv"
    sd = Path(tmp) / "sd.dv"
    for path, profile in ((hd, dif.DVCPROHD_1080I60), (sd, dif.DV25_525)):
        with path.open("wb") as handle:
            handle.write(build_frame(profile))
            handle.truncate(2_000_000_000)  # sparse: only the size matters
    assert StorageManager.capture_dif_profile(hd) == dif.DVCPROHD_1080I60
    assert StorageManager.capture_dif_profile(sd) == dif.DV25_525
    # Same byte count, a quarter of the duration.
    hd_seconds = StorageManager._estimate_capture_duration_seconds(hd)
    sd_seconds = StorageManager._estimate_capture_duration_seconds(sd)
    assert abs(hd_seconds * 4 - sd_seconds) < 0.01, (hd_seconds, sd_seconds)
    free_dv = storage.snapshot().recording_minutes_available
    storage.recording_bytes_per_minute = dif_bytes_per_minute(dif.DVCPROHD_1080I60)
    free_hd = storage.snapshot().recording_minutes_available
    assert free_hd <= free_dv // 4 + 1, (free_dv, free_hd)
    # MOV: the codec tag in moov (written after mdat) gives the rate.
    mov = Path(tmp) / "hd.mov"
    mdat = b"\x00" * 1000
    stsd = b"\x00\x00\x00\x10stsd" + b"\x00" * 4 + b"dvh5"
    moov = (8 + len(stsd)).to_bytes(4, "big") + b"moov" + stsd
    mov.write_bytes(b"\x00\x00\x00\x14ftypqt  \x00\x00\x02\x00qt  " + (8 + len(mdat)).to_bytes(4, "big") + b"mdat" + mdat + moov)
    assert StorageManager._mov_dif_channels(mov) == 4
    assert StorageManager._capture_bytes_per_minute(mov) == 4 * DV_BYTES_PER_MINUTE
PY

PYTHONPATH=src python3 - <<'PY' || fail "CIP header parsing and dvgrab mode lines"
from equip1d import dif

for blocks, fn, fdf, channels in ((1, 0, 0x00, 1), (2, 1, 0x74, 2), (4, 2, 0x70, 4), (4, 2, 0xF0, 4)):
    packet = dif.build_cip(dbc=12, fdf=fdf, fn=fn, sid=3) + b"\x00" * (480 * blocks)
    header = dif.parse_cip(packet)
    assert len(packet) == 8 + 480 * blocks
    assert (header.sid, header.dbs, header.fn, header.dbc, header.fdf) == (3, 0x78, fn, 12, fdf), header
    assert header.data_blocks == blocks and header.dif_channels == channels
    assert header.fifty_hz == bool(fdf & 0x80)
assert dif.parse_cip(dif.build_cip(0, 0x70, 2)).empty
assert dif.parse_cip(b"\x00" * 4) is None
assert dif.parse_cip(dif.build_cip(0, 0x70, 2)).stype == 0x1C
assert dif.CIP_STYPE_NAMES[dif.parse_cip(dif.build_cip(0, 0xF4, 1)).stype].startswith("DVCPRO50")

assert dif.parse_dvgrab_signal_mode("AV/C output signal mode 0x70 (response 0x0c207870)") == 0x70
assert dif.parse_dvgrab_signal_mode("Capture Started") is None
assert dif.describe_signal_mode(0x70) == "DVCPRO HD (100 Mb/s) 60 Hz"
assert dif.describe_signal_mode(0xF0) == "DVCPRO HD (100 Mb/s) 50 Hz"
assert dif.describe_signal_mode(0x90) == "HDV (MPEG-2 TS)"
assert dif.describe_signal_mode(0x00) == "SD (DV25) 60 Hz"
PY

echo "ok - DVCPRO HD detection, normalizer, mux, scanners and storage"
