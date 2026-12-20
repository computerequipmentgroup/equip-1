#!/usr/bin/env bash
# End to end with a real ffmpeg: DVCPRO HD clips made by ffmpeg's dvvideo
# encoder, with the header APT set to 4 as dvgrab writes it, go through
# DvSource._prepare_chunk in dvgrab-sized reads, the real MOV recording
# command, MJPEG preview, thumbnails and MP4 export. Skipped when
# ffmpeg/ffprobe are not installed.
set -euo pipefail

fail() { echo "FAIL: $*" >&2; exit 1; }

root="$(CDPATH= cd -- "$(dirname -- "$0")/../.." && pwd)"
cd "$root"

if ! command -v ffmpeg >/dev/null 2>&1 || ! command -v ffprobe >/dev/null 2>&1; then
    echo "skip - DVCPRO HD ffmpeg round trip: ffmpeg/ffprobe not installed"
    exit 0
fi

tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT

PYTHONPATH=src CLIP_DIR="$tmp" python3 - <<'PY' || fail "DVCPRO HD must classify, mux to MOV with the right tag, preview and export"
import json
import os
import subprocess
from pathlib import Path
from equip1d import dif
from equip1d.dvsource import DvSource, STREAM_FORMAT_DV, STREAM_FORMAT_DVCPROHD
from equip1d.preview import MjpegPreview
from equip1d.storage import StorageManager

tmp = Path(os.environ["CLIP_DIR"])

class Loop:
    def call_soon_threadsafe(self, callback, *args):
        callback(*args)

def encode(name, size, rate, audio, pix_fmt="yuv422p"):
    path = tmp / f"{name}.dif"
    command = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
               "-f", "lavfi", "-i", f"testsrc2=size={size}:rate={rate}"]
    if audio:
        command += ["-f", "lavfi", "-i", "sine=frequency=1000:sample_rate=48000", "-c:a", "pcm_s16le", "-ac", "2"]
    command += ["-t", "0.4", "-c:v", "dvvideo", "-pix_fmt", pix_fmt, "-f", "dv", str(path)]
    subprocess.run(command, check=True)
    return path.read_bytes()

def decoded_md5s(data):
    out = subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "dv", "-i", "pipe:0",
                          "-map", "0:v", "-f", "framemd5", "-"], input=data, capture_output=True, check=True).stdout
    return [line.split(b",")[-1].strip() for line in out.splitlines() if not line.startswith(b"#")]

def as_dvgrab_writes(data):
    # dvgrab forces APT 4 into every DVCPRO HD header block (ffmpeg writes 1).
    data = bytearray(data)
    for offset in range(0, len(data), 80):
        if data[offset] >> 5 == dif.SCT_HEADER:
            data[offset + 4] = (data[offset + 4] & 0xF8) | 4
    return bytes(data)

def probe(path):
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "stream=codec_type,codec_tag_string,width,height,r_frame_rate",
         "-of", "json", str(path)],
        check=True, capture_output=True, text=True,
    ).stdout
    return json.loads(out)["streams"]

cases = [
    ("i60", "1280x1080", "30000/1001", True, dif.DVCPROHD_1080I60, "dvh6", "30000/1001"),
    ("i50", "1440x1080", "25", True, dif.DVCPROHD_1080I50, "dvh5", "25/1"),
    ("p60", "960x720", "60000/1001", False, dif.DVCPROHD_720P60, "dvhp", "60000/1001"),
    ("p50", "960x720", "50", False, dif.DVCPROHD_720P50, "dvhq", "50/1"),
]
storage = StorageManager(tmp / "captures")
for name, size, rate, audio, profile, tag, frame_rate in cases:
    encoded = encode(name, size, rate, audio)
    assert encoded[4] & 0x07 == 1, (name, encoded[4])
    if not profile.progressive:
        # For 1080i ffmpeg writes the header ID1 dvgrab sets per channel.
        ids = [encoded[channel * profile.channel_bytes + 1] & 0x0F for channel in range(4)]
        assert ids == [0x07, 0x0F, 0x03, 0x0B], (name, ids)
    raw = as_dvgrab_writes(encoded)
    # ffmpeg ignores APT for DVCPRO HD: the same pictures either way.
    md5s = decoded_md5s(raw)
    assert md5s and md5s == decoded_md5s(encoded), name
    source = DvSource()
    loop = Loop()
    prepared = bytearray()
    for start in range(0, len(raw), 128 * 1024):
        prepared += source._prepare_chunk(raw[start:start + 128 * 1024], loop)
    assert source.stream_format == STREAM_FORMAT_DVCPROHD, (name, source.stream_format)
    assert source.dif_profile == profile, (name, source.dif_profile)
    # Only ID0 bytes may change (ffmpeg writes Arb nibble 6, the normalizer 7/F).
    assert len(prepared) == len(raw), name
    rest_prepared, rest_raw = bytearray(prepared), bytearray(raw)
    del rest_prepared[0::80], rest_raw[0::80]
    assert rest_prepared == rest_raw, name

    mov = tmp / "captures" / f"{name}.mov"
    command = source._recording_mux_command(mov, "ffmpeg")
    subprocess.run(command, input=bytes(prepared), check=True)
    streams = probe(mov)
    video = [s for s in streams if s["codec_type"] == "video"][0]
    assert video["codec_tag_string"] == tag, (name, video)
    assert (video["width"], video["height"]) == (profile.width, profile.height), (name, video)
    assert video["r_frame_rate"] == frame_rate, (name, video)
    if audio:
        assert any(s["codec_type"] == "audio" for s in streams), (name, streams)
    # The forced tag alone tells the profile back (rates, MP4 deinterlace).
    assert StorageManager.capture_dif_profile(mov) == profile, name

    # Raw capture keeps the bytes and is recognised from its header.
    raw_capture = tmp / "captures" / f"{name}.dv"
    raw_capture.write_bytes(prepared)
    assert StorageManager.capture_dif_profile(raw_capture) == profile

    # MJPEG preview decodes the HD stream.
    preview = MjpegPreview(source)._ffmpeg_stdin_command(stream_format=source.stream_format)
    jpeg = subprocess.run(preview, input=bytes(prepared), capture_output=True, check=True).stdout
    assert jpeg.startswith(b"\xff\xd8") and jpeg.count(b"\xff\xd9") >= 1, name

    # Thumbnails follow the 16:9 display aspect, not the stored pixels.
    thumbnail = storage.generate_thumbnail(mov, ffmpeg_bin="ffmpeg")
    assert thumbnail is not None, name
    dims = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=width,height", "-of", "csv=p=0",
                           str(thumbnail)], capture_output=True, text=True, check=True).stdout.strip()
    assert dims == "320,180", (name, dims)

# MP4 export works for 1080i (deinterlaced) and 720p (progressive, no
# deinterlacer) and keeps the display aspect, from raw .dv and from MOV (the
# default recording format).
for name, suffix in (("i50", ".dv"), ("p60", ".dv"), ("i60", ".mov"), ("p50", ".mov")):
    algorithms = []
    out = storage.convert_capture_to_mp4(tmp / "captures" / f"{name}{suffix}", ffmpeg_bin="ffmpeg",
                                         nnedi_weights=None, algorithm_callback=algorithms.append)
    assert out is not None and out.stat().st_size > 0, name
    assert algorithms == (["off"] if name.startswith("p") else ["yadif"]), (name, suffix, algorithms)
    dar = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v", "-show_entries", "stream=display_aspect_ratio",
                          "-of", "csv=p=0", str(out)], capture_output=True, text=True, check=True).stdout.strip()
    assert dar == "16:9", (name, dar)

# DVCPRO50 stays "dv" and ffmpeg's own dv5n tag is kept.
raw = encode("dv50", "720x480", "30000/1001", True)
source = DvSource()
prepared = bytearray()
for start in range(0, len(raw), 128 * 1024):
    prepared += source._prepare_chunk(raw[start:start + 128 * 1024], Loop())
assert source.stream_format == STREAM_FORMAT_DV and source.dif_profile == dif.DVCPRO50_525, source.dif_profile
mov = tmp / "captures" / "dv50.mov"
subprocess.run(source._recording_mux_command(mov, "ffmpeg"), input=bytes(prepared), check=True)
assert [s for s in probe(mov) if s["codec_type"] == "video"][0]["codec_tag_string"] == "dv5n"
assert StorageManager.capture_dif_profile(mov) == dif.DVCPRO50_525
PY

echo "ok - DVCPRO HD round trip through ffmpeg (MOV tags, preview, thumbnails, MP4)"
