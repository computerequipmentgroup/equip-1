#!/usr/bin/env bash
set -euo pipefail

fail() { echo "FAIL: $*" >&2; exit 1; }

root="$(CDPATH= cd -- "$(dirname -- "$0")/../.." && pwd)"
cd "$root"

FFMPEG="${FFMPEG:-$(command -v /opt/homebrew/bin/ffmpeg || command -v ffmpeg || true)}"
FFPROBE="${FFPROBE:-$(command -v /opt/homebrew/bin/ffprobe || command -v ffprobe || true)}"
[ -n "$FFMPEG" ] && [ -n "$FFPROBE" ] || fail "ffmpeg/ffprobe are required to generate DV/HDV test clips"
export FFMPEG FFPROBE

work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
export PRE_WORK="$work"

# Real test clips from the local ffmpeg: PAL DV, NTSC DV and HDV-like MPEG-2 TS
# (1440x1080, 25 Mbit/s CBR, open GOP of 12 with B-frames, MP2 audio).
"$FFMPEG" -v error -y -f lavfi -i testsrc=size=720x576:rate=25 -f lavfi -i sine=r=48000 \
  -t 10 -target pal-dv -f dv "$work/pal.dv"
"$FFMPEG" -v error -y -f lavfi -i testsrc=size=720x480:rate=30000/1001 -f lavfi -i sine=r=48000 \
  -t 3 -target ntsc-dv -f dv "$work/ntsc.dv"
"$FFMPEG" -v error -y -f lavfi -i testsrc=size=1440x1080:rate=25 -f lavfi -i sine=r=48000 \
  -t 10 -c:v mpeg2video -pix_fmt yuv420p -b:v 25M -minrate 25M -maxrate 25M -bufsize 9781248 \
  -g 12 -bf 2 -c:a mp2 -b:a 384k -f mpegts "$work/hdv.m2t"

# A stand-in for `dvgrab -format raw -`: streams a clip to stdout in real time.
cat >"$work/fake-dvgrab" <<'PY'
#!/usr/bin/env python3
import os, sys, time
clip = open(os.environ["FAKE_DVGRAB_CLIP"], "rb").read()
rate = float(os.environ["FAKE_DVGRAB_BYTES_PER_SECOND"])
unit = int(os.environ.get("FAKE_DVGRAB_UNIT", "144000"))
out = sys.stdout.buffer
start = time.monotonic()
sent = 0
try:
    while sent < len(clip):
        piece = clip[sent : sent + unit]
        delay = start + sent / rate - time.monotonic()
        if delay > 0:
            time.sleep(delay)
        out.write(piece)
        out.flush()
        sent += len(piece)
    while True:  # a live camera never ends the stream on its own
        time.sleep(1)
except (KeyboardInterrupt, BrokenPipeError):
    pass
PY
chmod +x "$work/fake-dvgrab"
export FAKE_DVGRAB="$work/fake-dvgrab"

cat >"$work/helpers.py" <<'PY'
import json, os, random, subprocess
from pathlib import Path

WORK = os.environ["PRE_WORK"]

def clip(name):
    with open(os.path.join(WORK, name), "rb") as handle:
        return handle.read()

def chunked(data, start, rng, low=1000, high=140000):
    pieces, pos = [], start
    while pos < len(data):
        size = rng.randrange(low, high)
        pieces.append(data[pos : pos + size])
        pos += size
    return pieces

def joined(pieces):
    return b"".join(bytes(piece) for piece in pieces)

def ts_packets(data):
    for pos in range(0, len(data) - 187, 188):
        packet = data[pos : pos + 188]
        yield pos, ((packet[1] & 0x1F) << 8) | packet[2], bool(packet[1] & 0x40), packet

def ffprobe_duration(path):
    out = subprocess.run(
        [os.environ["FFPROBE"], "-v", "error", "-show_entries", "format=duration", "-of", "json", path],
        check=True, capture_output=True, text=True,
    ).stdout
    return float(json.loads(out)["format"]["duration"])

def first_video_frame(path):
    out = subprocess.run(
        [os.environ["FFPROBE"], "-v", "error", "-select_streams", "v:0", "-read_intervals", "%+#1",
         "-show_entries", "frame=key_frame,pict_type", "-of", "json", path],
        check=True, capture_output=True, text=True,
    ).stdout
    return json.loads(out)["frames"][0]

def decode_errors(path):
    result = subprocess.run(
        [os.environ["FFMPEG"], "-v", "error", "-i", path, "-f", "null", "-"],
        capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stderr
    return result.stderr.strip()

def write_meminfo(path, total_kb, available_kb):
    with open(path, "w") as handle:
        handle.write(f"MemTotal:       {total_kb} kB\nMemFree:        1000 kB\nMemAvailable:   {available_kb} kB\n")
PY
export PYTHONPATH="src:$work"

PYTHONPATH="$PYTHONPATH" python3 - <<'PY' || fail "DV pre-roll must start on a DIF frame header (PAL, NTSC, DVCPRO HD sized)"
import random
from helpers import clip, chunked, joined
from equip1d.prerecord import align_dv, find_dv_frame_start

rng = random.Random(7)
for name, frame_size in (("pal.dv", 144000), ("ntsc.dv", 120000)):
    data = clip(name)
    assert find_dv_frame_start(data) == 0
    for _ in range(12):
        start = rng.randrange(0, 3 * frame_size)
        out = joined(align_dv(chunked(data, start, rng)))
        offset = len(data) - len(out)
        assert offset >= start and offset % frame_size == 0, (name, start, offset)
        assert offset - start < frame_size, (name, start, offset)
        assert data[offset:] == out, name

# DVCPRO HD-style frames: 4 channels (FSC/FSP) x 10 DIF sequences x 150 blocks.
# Channel 1 (FSC=1) and channel 2 (FSP=0) also have sequence-0 header blocks;
# only channel 0 sequence 0 starts a frame. No fixed frame size is assumed.
def dif_block(sct_byte, seq, fsc, fsp, dbn):
    block = bytearray(80)
    block[0] = sct_byte
    block[1] = (seq << 4) | (fsc << 3) | (fsp << 2) | 3
    block[2] = dbn
    block[3:] = bytes([0x80 | (dbn & 0x7F)]) * 77  # payload that never looks like an ID
    return bytes(block)

def hd_frame(index):
    out = bytearray()
    for channel in range(4):
        fsc, fsp = channel & 1, 1 - (channel >> 1)
        for seq in range(10):
            out += dif_block(0x1F, seq, fsc, fsp, 0)
            out += dif_block(0x3F, seq, fsc, fsp, 0) + dif_block(0x3F, seq, fsc, fsp, 1)
            out += b"".join(dif_block(0x56, seq, fsc, fsp, n) for n in range(3))
            for n in range(144):
                out += dif_block(0x76 if n % 16 == 0 else 0x96, seq, fsc, fsp, n % 135)
    return bytes(out)

hd = b"".join(hd_frame(i) for i in range(4))
hd_size = len(hd) // 4
assert hd_size == 4 * 10 * 150 * 80 == 480000
for start in (1, 80 * 151, hd_size // 2, 2 * 12000 * 10 + 5):  # inside channel 0, channel 2, ...
    out = joined(align_dv(chunked(hd, start, rng)))
    offset = len(hd) - len(out)
    assert offset == hd_size, (start, offset)
PY

PYTHONPATH="$PYTHONPATH" python3 - <<'PY' || fail "HDV pre-roll must start at PAT/PMT + a sequence-header packet and decode cleanly"
import os, random
from helpers import WORK, clip, chunked, joined, ts_packets, first_video_frame, decode_errors, ffprobe_duration
from equip1d.prerecord import align_ts

data = clip("hdv.m2t")
pmt_pid = video_pid = None
gop_starts = []
for pos, pid, pusi, packet in ts_packets(data):
    if pusi and pid == 0x100 and b"\x00\x00\x01\xb3" in packet:
        gop_starts.append(pos)
assert len(gop_starts) > 10, gop_starts

rng = random.Random(11)
for trial in range(8):
    start = rng.randrange(1, gop_starts[3])
    out = joined(align_ts(chunked(data, start, rng)))
    assert len(out) % 188 == 0
    packets = list(ts_packets(out))
    assert packets[0][1] == 0 and packets[0][2], "first packet must be PAT"
    pmt_pid = ((packets[0][3][15] & 0x1F) << 8) | packets[0][3][16]
    assert packets[1][1] == pmt_pid and packets[1][2], "second packet must be PMT"
    third = packets[2][3]
    assert packets[2][1] == 0x100 and packets[2][2] and b"\x00\x00\x01\xb3" in third, "third packet must open a GOP"
    body = out[376:]
    offset = len(data) - len(body)
    assert offset in gop_starts and offset >= start, (start, offset)
    assert offset == min(g for g in gop_starts if g >= start), (start, offset)
    # Only the GOP header's broken_link bit may differ from the source.
    diffs = [i for i in range(188) if body[i] != data[offset + i]]
    assert len(diffs) <= 1 and body[188:] == data[offset + 188:], diffs
    gop = body.find(b"\x00\x00\x01\xb8", 0, 188)
    assert gop > 0 and body[gop + 7] & 0x20, "open GOP must be marked broken_link"

path = os.path.join(WORK, "aligned.m2t")
with open(path, "wb") as handle:
    handle.write(out)
frame = first_video_frame(path)
assert frame["key_frame"] == 1 and frame["pict_type"] == "I", frame
assert decode_errors(path) == "", decode_errors(path)
assert ffprobe_duration(path) > 5
PY

PYTHONPATH="$PYTHONPATH" python3 - <<'PY' || fail "hand-over buffer->live must be byte-exact under a concurrent producer"
import os, random, threading, time
from helpers import WORK, Path, clip
from equip1d.dvsource import DvSource

class Loop:
    def call_soon_threadsafe(self, callback, *args):
        pass

base = clip("pal.dv")
frames = [bytearray(base[i : i + 144000]) for i in range(0, len(base), 144000)]
FRAME = 144000
TAG = 80 * 7 + 20  # inside a video DIF block: does not disturb DIF structure

def tagged(index):
    frame = frames[index % len(frames)]
    frame[TAG : TAG + 4] = index.to_bytes(4, "big")
    return bytes(frame)

os.environ["EQUIP1_DV_NORMALIZE_DIF"] = "0"  # compare raw bytes 1:1 with the producer
source = DvSource(read_size=64 * 1024)
source.configure_prerecord(0.3)
read_fd, write_fd = os.pipe()
reader = threading.Thread(target=source._reader_run, args=(read_fd, Loop()), daemon=True)
reader.start()

produced = []
stop = threading.Event()
def producer():
    index = 0
    with os.fdopen(write_fd, "wb", buffering=0) as pipe:
        while not stop.is_set():
            frame = tagged(index)
            produced.append(frame)
            # Odd write sizes so chunk boundaries never match frame boundaries.
            for cut in range(0, FRAME, 47000):
                pipe.write(frame[cut : cut + 47000])
            index += 1
            time.sleep(0.004)

thread = threading.Thread(target=producer, daemon=True)
thread.start()
time.sleep(0.8)
rng = random.Random(5)
with_preroll = 0
for cycle in range(25):
    path = Path(WORK) / f"handover_{cycle}.dv"
    source.start_recording(path)
    time.sleep(rng.uniform(0.0, 0.05))
    source.stop_recording()
    out = open(path, "rb").read()
    assert len(out) >= FRAME, (cycle, len(out))
    first = int.from_bytes(out[TAG : TAG + 4], "big")
    stream = b"".join(produced[first : first + len(out) // FRAME + 2])
    assert out == stream[: len(out)], f"cycle {cycle}: recording is not one contiguous slice of the stream"
    assert source._prerecord_last is not None
    if source._prerecord_last["bytes"] > 0:
        with_preroll += 1
    time.sleep(rng.uniform(0.35, 0.5))  # let the buffer refill
stop.set()
assert with_preroll >= 20, with_preroll
PY

PYTHONPATH="$PYTHONPATH" python3 - <<'PY' || fail "pre-roll buffer must be capped by measured bytes and by RAM"
import os
from helpers import WORK, write_meminfo
from equip1d.prerecord import PrerollBuffer, memory_budget, PRERECORD_RAM_TOTAL_FRACTION
from equip1d.dvsource import DvSource

# Byte cap from the measured rate: 10 s at 1 MB/s => 11 MB + one read.
buf = PrerollBuffer(10, ram_cap_bytes=10**9, read_size=100_000)
chunks = []
now = 0.0
for i in range(400):  # 40 s at 1 MB/s in 100 kB chunks
    chunk = bytes([i % 256]) * 100_000
    chunks.append(chunk)
    buf.append(chunk, "dv", now=now)
    now += 0.1
    assert buf.buffered_bytes <= max(buf.limit_bytes, 100_000)
assert 0.99e6 <= buf.byte_rate <= 1.01e6, buf.byte_rate
assert buf.limit_bytes == int(buf.byte_rate * 11) + 100_000, buf.limit_bytes
assert buf.buffered_bytes >= int(buf.byte_rate * 11), buf.buffered_bytes
# Whole oldest chunks are dropped, the kept ones are the same objects (no copy).
kept = [chunk for _, chunk in buf._chunks]
assert all(a is b for a, b in zip(kept, chunks[-len(kept):]))
assert not buf.clamped and buf.effective_seconds == 10

# The rate is measured, not assumed: a slower stream gets a smaller buffer.
for i in range(100):
    buf.append(b"x" * 50_000, "dv", now=now)
    now += 0.1
assert 0.49e6 <= buf.byte_rate <= 0.51e6, buf.byte_rate
assert buf.buffered_bytes <= buf.limit_bytes < 6_000_000

# RAM cap: 1 GB board, DVCPRO HD-like 14 MB/s, 10 s requested => clamped.
meminfo = os.path.join(WORK, "meminfo")
write_meminfo(meminfo, 1024 * 1024, 700 * 1024)
budget = memory_budget(meminfo)
assert budget.cap_bytes == int(1024**3 * PRERECORD_RAM_TOTAL_FRACTION), budget
source = DvSource(read_size=128 * 1024)
source.configure_prerecord(10, meminfo_path=meminfo)
pre = source._preroll
now = 0.0
for i in range(300):  # 3 s at 14 MB/s
    pre.append(b"h" * 140_000, "dv", now=now)
    now += 0.01
    assert pre.buffered_bytes <= budget.cap_bytes
status = source.prerecord_status()
assert status["clamped"] is True, status
assert status["limit_bytes"] == budget.cap_bytes, status
assert 0 < status["effective_seconds"] < 10, status
assert status["ram_cap_bytes"] == budget.cap_bytes and status["mem_total_bytes"] == 1024**3

# MemAvailable bounds it too (a busy 4 GB board with only 100 MB available).
write_meminfo(meminfo, 4 * 1024 * 1024, 100 * 1024)
assert memory_budget(meminfo).cap_bytes == 25 * 1024 * 1024
# 1/2/4 GB boards keep a full 10 s of DV (3.6 MB/s) and HDV (3.1 MB/s).
for gb in (1, 2, 4):
    write_meminfo(meminfo, gb * 1024 * 1024, gb * 900 * 1024)
    for rate in (3_600_000, 3_125_000):
        buf = PrerollBuffer(10, ram_cap_bytes=memory_budget(meminfo).cap_bytes)
        for i in range(30):
            buf.append(b"d" * (rate // 10), "dv", now=i * 0.1)
        assert not buf.clamped, (gb, rate, buf.limit_bytes)
PY

PYTHONPATH="$PYTHONPATH" python3 - <<'PY' || fail "pre-record off must not buffer anything"
import os, threading, time
from helpers import WORK, Path, clip
from equip1d.dvsource import DvSource

class Loop:
    def call_soon_threadsafe(self, callback, *args):
        pass

os.environ["EQUIP1_DV_NORMALIZE_DIF"] = "0"
source = DvSource()
source.configure_prerecord(10)
source.configure_prerecord(0)
assert source._preroll is None
assert source.prerecord_status()["buffered_bytes"] == 0
data = clip("pal.dv")[: 144000 * 20]
read_fd, write_fd = os.pipe()
reader = threading.Thread(target=source._reader_run, args=(read_fd, Loop()), daemon=True)
reader.start()
os.write(write_fd, data[: 144000 * 10])
time.sleep(0.3)
path = Path(WORK) / "off.dv"
source.start_recording(path)
os.write(write_fd, data[144000 * 10 :])
time.sleep(0.3)
source.stop_recording()
os.close(write_fd)
assert open(path, "rb").read() == data[144000 * 10 :]
assert source._prerecord_last is None
PY

PYTHONPATH="$PYTHONPATH" python3 - <<'PY' || fail "pre-roll must be cleared on disconnect, format change, storage switch and USB mode"
import asyncio, os, tempfile, time, types
from helpers import WORK, Path, clip
from equip1d.prerecord import PrerollBuffer
from equip1d.dvsource import DvSource

buf = PrerollBuffer(5, ram_cap_bytes=10**8)
buf.append(b"d" * 1000, "dv", now=0.0)
buf.append(b"h" * 1880, "hdv", now=0.1)
assert buf.buffered_bytes == 1880 and len(buf._chunks) == 1, "format change must drop old units"

source = DvSource()
source.configure_prerecord(5)
source._preroll.append(b"d" * 1000, "dv")
source._on_reader_eof()  # camera unplugged / dvgrab exited
assert source.prerecord_buffered_bytes() == 0

source._preroll.append(b"d" * 1000, "dv")
asyncio.run(source.stop())  # explicit stop (camera gone, storage switch, USB mode)
assert source.prerecord_buffered_bytes() == 0

# Stale footage (stream stalled longer than N) is never flushed.
source._preroll.append(clip("pal.dv")[:144000 * 3], "dv", now=time.monotonic() - 60)
path = Path(WORK) / "stale.dv"
source.start_recording(path)
source.stop_recording()
assert open(path, "rb").read() == b"" and source._prerecord_last["bytes"] == 0

# Daemon: storage switch and USB mass-storage mode stop the source, which clears.
os.environ["EQUIP1_SETTINGS_FILE"] = os.path.join(WORK, "clear.ini")
os.environ["EQUIP1_DAEMON_DEBUG_LOG"] = os.path.join(WORK, "daemon.log")
from equip1d.service import Equip1Daemon
assert Equip1Daemon(capture_dir=tempfile.mkdtemp(dir=WORK)).prerecord_seconds == 0, "pre-record is off by default"
Path(os.environ["EQUIP1_SETTINGS_FILE"]).write_text("[recording]\nprerecord_seconds = 10\n")
daemon = Equip1Daemon(capture_dir=tempfile.mkdtemp(dir=WORK), dvgrab_bin=os.environ["FAKE_DVGRAB"])
assert daemon.prerecord_seconds == 10 and daemon.dv._preroll is not None
daemon.dv._preroll.append(b"d" * 1000, "dv")
asyncio.run(daemon._prepare_storage_switch(publish_pre_state=False))
assert daemon.dv.prerecord_buffered_bytes() == 0

async def usb_mode():
    os.environ["FAKE_DVGRAB_CLIP"] = os.path.join(WORK, "pal.dv")
    os.environ["FAKE_DVGRAB_BYTES_PER_SECOND"] = "3600000"
    await daemon.dv.ensure_running(True)
    await asyncio.sleep(1.0)
    assert daemon.dv.prerecord_buffered_bytes() > 0
    await daemon.dv.ensure_running(False)  # what the monitor loop does in usb_transfer mode
    assert daemon.dv.prerecord_buffered_bytes() == 0
asyncio.run(usb_mode())
PY

PYTHONPATH="$PYTHONPATH" python3 - <<'PY' || fail "setting must be persisted, clamped and exposed in state"
import asyncio, os, tempfile
from helpers import WORK
os.environ["EQUIP1_SETTINGS_FILE"] = os.path.join(WORK, "setting.ini")
from equip1d.settings import Equip1Settings, normalize_prerecord_seconds, PRERECORD_SECONDS_DEFAULT, PRERECORD_SECONDS_MAX
from equip1d.service import Equip1Daemon
from equip1d.storage import StorageManager

assert PRERECORD_SECONDS_DEFAULT == 0 and PRERECORD_SECONDS_MAX == 30
assert normalize_prerecord_seconds("off") == 0 and normalize_prerecord_seconds("99") == 30
assert normalize_prerecord_seconds("-4") == 0 and normalize_prerecord_seconds("junk") == 0

daemon = Equip1Daemon(capture_dir=tempfile.mkdtemp(dir=WORK))
state = asyncio.run(daemon.set_prerecord_seconds(0))
assert state["settings"]["prerecord_seconds"] == 0 and daemon.dv._preroll is None
assert state["prerecord"]["requested_seconds"] == 0
assert Equip1Settings().load_prerecord_seconds() == 0
state = asyncio.run(daemon.set_prerecord_seconds(20))
assert state["settings"]["prerecord_seconds"] == 20 and state["prerecord"]["requested_seconds"] == 20
assert "recording" in open(os.environ["EQUIP1_SETTINGS_FILE"]).read()
assert Equip1Settings().load_prerecord_seconds() == 20

# Free-space check accounts for the pre-roll written at start.
storage = StorageManager(tempfile.mkdtemp(dir=WORK))
free = storage.snapshot().free_bytes
minute = 216 * 1024 * 1024
assert storage.has_recording_space(1, extra_bytes=0) == (free >= minute)
assert not storage.has_recording_space(1, extra_bytes=free - minute + 1)
PY

PYTHONPATH="$PYTHONPATH" python3 - <<'PY' || fail "daemon recording must contain pre-roll + live and open cleanly"
import asyncio, glob, os, tempfile, time, types
from helpers import WORK, clip, ffprobe_duration, first_video_frame, decode_errors

N = 3
LIVE = 2.0
os.environ["EQUIP1_SETTINGS_FILE"] = os.path.join(WORK, "daemon.ini")
os.environ["EQUIP1_DAEMON_DEBUG_LOG"] = os.path.join(WORK, "daemon.log")
os.environ["EQUIP1_DVSOURCE_DEBUG_LOG"] = os.path.join(WORK, "dvsource.log")
with open(os.environ["EQUIP1_SETTINGS_FILE"], "w") as handle:
    handle.write(f"[recording]\nprerecord_seconds = {N}\nauto_convert_mp4_mode = off\nauto_convert_mp4 = false\n")

from equip1d.dvsource import DvSource
from equip1d.service import Equip1Daemon

async def record(clip_name, rate, unit, recording_format):
    os.environ["FAKE_DVGRAB_CLIP"] = os.path.join(WORK, clip_name)
    os.environ["FAKE_DVGRAB_BYTES_PER_SECOND"] = str(rate)
    os.environ["FAKE_DVGRAB_UNIT"] = str(unit)
    capture_dir = tempfile.mkdtemp(dir=WORK)
    daemon = Equip1Daemon(
        capture_dir=capture_dir,
        dvgrab_bin=os.environ["FAKE_DVGRAB"],
        ffmpeg_bin=os.environ["FFMPEG"],
    )
    daemon.recording_format = recording_format
    daemon.camera.probe = lambda: types.SimpleNamespace(connected=True, name="Fake DV", device="fw0")
    assert daemon.prerecord_seconds == N
    await daemon.dv.ensure_running(True)
    await asyncio.sleep(N + 1.8)
    state = await daemon.snapshot()
    assert state["prerecord"]["byte_rate"] and abs(state["prerecord"]["byte_rate"] - rate) < rate * 0.2, state["prerecord"]
    assert state["prerecord"]["buffered_seconds"] >= N, state["prerecord"]
    started = time.monotonic()
    state = await daemon.start_recording()
    assert state["recording"]["active"], state
    filename = state["recording"]["filename"]
    await asyncio.sleep(LIVE)
    state = await daemon.stop_recording()
    live = time.monotonic() - started
    pre = daemon.dv.prerecord_status()
    await asyncio.sleep(0.5)
    for task in asyncio.all_tasks() - {asyncio.current_task()}:
        task.cancel()
    await daemon.dv.stop()
    return os.path.join(capture_dir, filename), live, pre

for clip_name, rate, unit, fmt, ext in (
    ("pal.dv", 3_600_000, 144000, "mov", ".mov"),
    ("pal.dv", 3_600_000, 144000, "dv", ".dv"),
    ("hdv.m2t", os.path.getsize(os.path.join(WORK, "hdv.m2t")) / 10.0, 188 * 64, "mov", ".m2t"),
):
    path, live, pre = asyncio.run(record(clip_name, rate, unit, fmt))
    assert path.endswith(ext), path
    duration = ffprobe_duration(path)
    assert abs(duration - (N + live)) < 0.6, (path, duration, N, live)
    assert pre["last_seconds"] is not None and abs(pre["last_seconds"] - N) < 0.6, pre
    frame = first_video_frame(path)
    assert frame["key_frame"] == 1 and frame["pict_type"] == "I", (path, frame)
    assert decode_errors(path) == "", (path, decode_errors(path))
    if ext == ".dv":
        # The live path normalises DIF IDs; compare with the normalised clip.
        data, source = open(path, "rb").read(), DvSource()._normalize_dif_chunk(clip("pal.dv"))
        offset = source.find(data[:144000])
        assert offset >= 0 and offset % 144000 == 0 and source[offset : offset + len(data)] == data, offset
    print(f"  {os.path.basename(path)}: {duration:.2f}s = pre-roll {pre['last_seconds']}s + live {live:.2f}s")
PY

grep -q 'prerecord_seconds = 0' src/buildroot/overlay/etc/equip1/equip-1.ini || fail "default INI must set prerecord_seconds"
grep -q '/api/settings/prerecord' src/equip1d/api.py || fail "REST API must expose the pre-record setting"
grep -q 'setPrerecordSeconds' src/uis/web/composables/useEquip1State.ts || fail "web composable must expose pre-record setter"
grep -q '>Pre-record<' src/uis/web/pages/index.vue || fail "web UI must expose the pre-record setting"
grep -q 'PRE-REC' src/uis/oled/screens.py || fail "OLED settings must expose pre-record"
grep -q 'prerecord_seconds' src/docs/runtime-settings.md || fail "runtime settings doc must list prerecord_seconds"

echo "ok - pre-record buffer aligns, hands over byte-exactly, is capped, and records pre-roll + live"
