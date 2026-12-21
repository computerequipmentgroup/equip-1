#!/usr/bin/env bash
# The recording timecode counts frames from the stream: HDV pictures (frame or
# field coded) in the TS, DIF frames from bytes; no frames, no time.
set -euo pipefail
root="$(CDPATH= cd -- "$(dirname -- "$0")/../.." && pwd)"
cd "$root/src"
python3 - <<'PY'
from equip1d import dif
from equip1d.dvsource import DvSource, HdvFrameCounter, format_timecode, STREAM_FORMAT_DV
from uis.oled.formatting import recording_timecode

VIDEO_PID, AUDIO_PID = 0x810, 0x814

def packets(pid, payload, adaptation=b""):
    out, first = [], True
    while payload:
        room = 184 - (len(adaptation) + 1 if adaptation else 0)
        body, payload = payload[:room], payload[room:]
        body = body.ljust(room, b"\xff")
        afc = 0x30 if adaptation else 0x10
        head = bytes([0x47, (0x40 if first else 0) | pid >> 8, pid & 0xFF, afc])
        out.append(head + (bytes([len(adaptation)]) + adaptation if adaptation else b"") + body)
        first = False
    return out

def picture(structure):
    # picture start code, then a picture coding extension (id 8)
    return (b"\x00\x00\x01\x00\x00\x08" + b"\x00\x00\x01\xb5"
            + bytes([0x8f, 0xff, 0xf0 | structure, 0x80]) + b"\x55" * 300)

pes = b"\x00\x00\x01\xe0\x00\x00\x80\x00\x00"
frames_es = pes + b"".join(picture(3) for _ in range(30))
fields_es = b"".join(picture(1) + picture(2) for _ in range(10))
audio = b"\x00\x00\x01\xc0\x00\x00" + (b"\x00\x00\x01\xb5\x8f\xff\xf3" * 50)
stream = packets(AUDIO_PID, audio) + packets(VIDEO_PID, frames_es, b"\x00\x00") + packets(VIDEO_PID, fields_es)
data = b"".join(stream)

for split in (1, 97, 188, 4096, len(data)):
    c = HdvFrameCounter()
    for i in range(0, len(data), split):
        c.feed(data[i:i + split])
    assert c.frames == 40, (split, c.frame_pictures, c.field_pictures)

c = HdvFrameCounter()            # recording starts mid-packet
c.feed(b"\x47\x01" + data[50:])
assert c.frames in (39, 40), c.frames

src = DvSource()
src._stream_format = STREAM_FORMAT_DV
src._dv_dsf_50 = True
src._rec_bytes_written = 250 * dif.DV25_625.frame_bytes + 7
assert src._frames_written_unlocked() == 250 and src.timecode_fps == 25
src._dv_dsf_50 = False
src._rec_bytes_written = 0
assert src._frames_written_unlocked() == 0 and src.timecode_fps == 30

assert format_timecode(25 * 3661 + 7, 25) == "01:01:01:07"
assert recording_timecode(25 * 61 + 3, 25) == "01:01:03"
assert recording_timecode(25 * 3600, 25) == "1:00:00:00"
print("ok - recording timecode counts stream frames")
PY
