#!/usr/bin/env bash
# Simulated camera, end to end: the real Equip1Daemon (DvSource, recorder,
# MOV muxer, watchdog, storage, MP4 export, CameraRecTrigger with its AV/C
# responder) runs on macOS or Linux with only the hardware edges stubbed:
#
# - dvgrab: src/tests/sim/fake_dvgrab.py streams ffmpeg-made clips in real
#   time (DV25 525/625, DVCPRO50 525/625, HDV 1080i 60/50 as 188-byte
#   MPEG-2 TS, DVCPRO HD 1080i50 and 720p60, plus a synthetic 1035i stream
#   ffmpeg cannot make);
# - /dev/fw*: the scripted backend in src/tests/fwfakes.py, driven by a
#   virtual Canon XH-A1s (src/tests/sim/virtual_camera.py) that also answers
#   the camera probe and, for tape follow, its tape's TRANSPORT STATE;
# - storage: the capture dir is a temp dir; "full" is a patched snapshot.
# With uv, the FastAPI app is served too and /api/state and the REC/STOP
# commands go over HTTP.
#
# NOT covered, still to be checked on the board (docs/camera-rec-trigger.md,
# docs/dvcpro-hd.md): the real kernel firewire-cdev ioctls and config ROM
# bus resets; the VT6315N/OHCI controller, isochronous reception and
# libiec61883/dvgrab themselves; what a real camera sends over AV/C and how
# it reacts to our answers (the sequence here is a guess); and real-time load
# on the RK3528 (CPU, pipe and SD write throughput at DVCPRO HD rates).
set -euo pipefail

fail() { echo "FAIL: $*" >&2; exit 1; }

root="$(CDPATH= cd -- "$(dirname -- "$0")/../.." && pwd)"
cd "$root"

if ! command -v ffmpeg >/dev/null 2>&1 || ! command -v ffprobe >/dev/null 2>&1; then
    echo "skip - simulated camera: ffmpeg/ffprobe not installed"
    exit 0
fi

tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT

py=(python3)
if command -v uv >/dev/null 2>&1 && uv run --no-project --with fastapi --with uvicorn python -c 'import fastapi, uvicorn' >/dev/null 2>&1; then
    py=(uv run --no-project --with fastapi --with uvicorn python)
else
    echo "note - simulated camera: no uv with fastapi/uvicorn, skipping the HTTP part"
fi

PYTHONPATH=src:src/tests:src/tests/sim SIM_DIR="$tmp" "${py[@]}" - <<'PY' || fail "simulated camera must record every format end to end"
import asyncio
import json
import os
import socket
import subprocess
import time
import urllib.request
from dataclasses import replace
from pathlib import Path

tmp = Path(os.environ["SIM_DIR"])
os.environ.update(
    EQUIP1_SETTINGS_FILE=str(tmp / "equip-1.ini"),
    EQUIP1_CAPTURE_DIR=str(tmp / "captures"),
    EQUIP1_DVGRAB_BIN=str(Path("src/tests/sim/fake_dvgrab.py").resolve()),
    EQUIP1_SIM_FEED=str(tmp / "feed"),
    EQUIP1_CAMERA_REC_TRIGGER="1",
    EQUIP1_RECORDING_FORMAT="mov",
    EQUIP1_AUTO_CONVERT_MP4_MODE="off",
    EQUIP1_MP4_QUALITY="small",
    EQUIP1_AUTO_STORAGE_SWITCH="0",
    EQUIP1_DAEMON_DEBUG_LOG=str(tmp / "daemon-debug.log"),
    EQUIP1_DVSOURCE_DEBUG_LOG=str(tmp / "dvsource-debug.log"),
    EQUIP1_PREVIEW_DEBUG_LOG=str(tmp / "preview-debug.log"),
)

from dif_synth import build_stream
from equip1d import dif
from equip1d.camera_trigger import CameraRecTrigger
from equip1d.service import Equip1Daemon
from equip1d.storage import StorageManager
from equip1d.tape_follow import TapeWatcher
from virtual_camera import (
    INPUT_PLUG_SIGNAL_FORMAT,
    INPUT_SIGNAL_MODE,
    RECORD,
    TAPE_RECORD,
    TAPE_RECORD_PAUSE,
    TRANSPORT_STATE,
    WIND_STOP,
    TapeBackend,
    VirtualCanon,
)

try:
    import uvicorn
    from equip1d import api
except ImportError:
    api = None

clips = tmp / "clips"
clips.mkdir()
NTSC, PAL = 30000 / 1001, 25.0
ANSWER_RECORDING, ANSWER_STOPPED = "0C 20 C2 75", "0C 20 C4 60"


def ffmpeg(*args):
    subprocess.run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", *args], check=True)


def probe(path):
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=format_name,duration:stream=codec_type,codec_name,codec_tag_string,width,height",
         "-of", "json", str(path)],
        check=True, capture_output=True, text=True,
    ).stdout
    return json.loads(out)


def dif_clip(name, size, rate, pix_fmt, audio=True):
    path = clips / f"{name}.dif"
    source = ["-f", "lavfi", "-i", f"testsrc2=size={size}:rate={rate}"]
    if audio:
        source += ["-f", "lavfi", "-i", "sine=frequency=1000:sample_rate=48000", "-c:a", "pcm_s16le", "-ac", "2"]
    ffmpeg(*source, "-t", "2", "-c:v", "dvvideo", "-pix_fmt", pix_fmt, "-f", "dv", str(path))
    return path


def hdv_clip(name, rate, gop):
    # HDV 1080i as the camera sends it: 1440x1080 interlaced MPEG-2 MP@H-14
    # at 25 Mbit/s CBR with MPEG-1 Layer II audio in a 188-byte TS. A real
    # camera's PIDs, PSI and private aux streams are not reproduced.
    path = clips / f"{name}.m2t"
    ffmpeg("-f", "lavfi", "-i", f"testsrc2=size=1440x1080:rate={rate}",
           "-f", "lavfi", "-i", "sine=frequency=1000:sample_rate=48000", "-t", "2",
           "-c:v", "mpeg2video", "-pix_fmt", "yuv420p", "-flags", "+ilme+ildct", "-top", "1", "-aspect", "16:9",
           "-g", str(gop), "-bf", "2", "-b:v", "25M", "-minrate", "25M", "-maxrate", "25M", "-bufsize", "9781248",
           "-c:a", "mp2", "-b:a", "384k", "-ac", "2", "-f", "mpegts", str(path))
    return path


def dif_feed(path, profile):
    return path, profile.frame_bytes, PAL if profile.fifty_hz else NTSC, profile


def ts_feed(path):
    duration = float(probe(path)["format"]["duration"])
    unit = 188 * 16
    return path, unit, path.stat().st_size / duration / unit, None


synthetic_1035i = clips / "dvcprohd-1035i60.dif"
synthetic_1035i.write_bytes(build_stream(dif.DVCPROHD_1035I60, 20))

# name, feed (clip, unit bytes, units/s, DIF profile or None for HDV),
# stream format, 50 Hz, AV/C signal mode, extension, ffprobe
# (container, codec, tag, width, height) or None, MP4 export expected
CASES = [
    ("dv25-ntsc", dif_feed(dif_clip("dv25-ntsc", "720x480", "30000/1001", "yuv411p"), dif.DV25_525),
     "dv", False, 0x00, ".mov", ("mov", "dvvideo", "dvc ", 720, 480), True),
    ("dv25-pal", dif_feed(dif_clip("dv25-pal", "720x576", "25", "yuv420p"), dif.DV25_625),
     "dv", True, 0x80, ".mov", ("mov", "dvvideo", "dvcp", 720, 576), True),
    # ffmpeg's dvvideo encoder makes DVCPRO50 from 4:2:2 at SD sizes. It is
    # still stream format "dv"; only the DIF profile gives the 0x74/0xF4 mode.
    ("dvcpro50-ntsc", dif_feed(dif_clip("dvcpro50-ntsc", "720x480", "30000/1001", "yuv422p"), dif.DVCPRO50_525),
     "dv", False, 0x74, ".mov", ("mov", "dvvideo", "dv5n", 720, 480), True),
    ("dvcpro50-pal", dif_feed(dif_clip("dvcpro50-pal", "720x576", "25", "yuv422p"), dif.DVCPRO50_625),
     "dv", True, 0xF4, ".mov", ("mov", "dvvideo", "dv5p", 720, 576), True),
    ("hdv-1080i60", ts_feed(hdv_clip("hdv-1080i60", "30000/1001", 15)),
     "hdv", False, 0x10, ".m2t", ("mpegts", "mpeg2video", None, 1440, 1080), True),
    ("hdv-1080i50", ts_feed(hdv_clip("hdv-1080i50", "25", 12)),
     "hdv", True, 0x90, ".m2t", ("mpegts", "mpeg2video", None, 1440, 1080), True),
    ("dvcprohd-1080i50", dif_feed(dif_clip("dvcprohd-1080i50", "1440x1080", "25", "yuv422p"), dif.DVCPROHD_1080I50),
     "dvcprohd", True, 0xF0, ".mov", ("mov", "dvvideo", "dvh5", 1440, 1080), True),
    ("dvcprohd-720p60", dif_feed(dif_clip("dvcprohd-720p60", "960x720", "60000/1001", "yuv422p", audio=False), dif.DVCPROHD_720P60),
     "dvcprohd", False, 0x70, ".mov", ("mov", "dvvideo", "dvhp", 960, 720), True),
    ("dvcprohd-1035i60", dif_feed(synthetic_1035i, dif.DVCPROHD_1035I60),
     "dvcprohd", False, 0x70, ".dv", None, False),
]


class SimClock:
    """time.monotonic for the trigger, with a skip past its REC grace window
    (the commanded state is reported for ~3 s whatever the daemon does)."""

    skew = 0.0

    def __call__(self):
        return time.monotonic() + self.skew


async def until(condition, what, timeout=5.0):
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError(f"timed out waiting for {what}")
        await asyncio.sleep(0.02)


async def watch_growth(path, started, seconds=1.0):
    """Sample the capture size: seconds to the first bytes on disk, and the
    longest time it then went without growing (over ``seconds``)."""

    first = last_growth = None
    size = longest = 0
    while first is None or time.monotonic() - first < seconds:
        now = time.monotonic()
        current = path.stat().st_size if path.exists() else 0
        if current > size:
            if first is None:
                first = now
            elif now - last_growth > longest:
                longest = now - last_growth
            size, last_growth = current, now
        elif first is None and now - started > 10:
            raise AssertionError(f"{path.name} never got any bytes")
        await asyncio.sleep(0.02)
    return first - started, max(longest, time.monotonic() - last_growth)


async def main():
    camera = VirtualCanon()
    clock = SimClock()
    daemon = api.daemon if api is not None else Equip1Daemon.from_env()
    daemon.camera.probe = camera.probe
    daemon.camera_trigger = CameraRecTrigger(daemon._on_camera_trigger_command, backend=camera.backend, clock=clock)
    daemon.tape_watcher = TapeWatcher(daemon._on_tape_sample, backend=TapeBackend(camera), idle_backoff=0.05)
    storage_full = False
    real_storage_snapshot = daemon.storage.snapshot

    def storage_snapshot():
        snap = real_storage_snapshot()
        return replace(snap, free_bytes=0, recording_minutes_available=0) if storage_full else snap

    daemon.storage.snapshot = storage_snapshot
    daemon._storage_snapshot_ttl = -1

    server = None
    if api is not None:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(api.app, host="127.0.0.1", port=port, log_level="warning"))
        server_task = asyncio.create_task(server.serve())
        await until(lambda: server.started, "uvicorn")

        def http(method, path):
            request = urllib.request.Request(f"http://127.0.0.1:{port}{path}", method=method)
            with urllib.request.urlopen(request, timeout=10) as response:
                return json.load(response)

        get_state = lambda: asyncio.to_thread(http, "GET", "/api/state")
        api_start = lambda: asyncio.to_thread(http, "POST", "/api/commands/start-recording")
        api_stop = lambda: asyncio.to_thread(http, "POST", "/api/commands/stop-recording")
    else:
        await daemon.start_monitor()
        get_state, api_start, api_stop = daemon.snapshot, daemon.start_recording, daemon.stop_recording

    async def ask(frame):
        await daemon.snapshot()  # hand the trigger the daemon's current state
        return await asyncio.to_thread(camera.send, frame)

    async def plug(feed, first_unit):
        path, unit, rate, _ = feed
        (tmp / "feed").write_text(f"{path} {unit} {rate} {first_unit}\n", encoding="utf-8")
        camera.plugged = True
        await until(lambda: daemon.dv.stream_format != "unknown", "stream classification")

    async def unplug():
        camera.plugged = False
        await until(lambda: not daemon.dv.running, "dvgrab to stop")

    # Boot: the unit directory is advertised (one bus reset) before any
    # dvgrab; then the camera finds a stopped tape recorder.
    await until(lambda: daemon.camera_trigger.running, "camera REC trigger")
    assert camera.bus.resets[:2] == [("scheduled", "add /dev/fw0"), ("reset", 1)], camera.bus.resets
    unit_info, subunit_info, plug_format, transport, _ = await asyncio.to_thread(camera.discover)
    assert unit_info.startswith("0C FF 30 07 20"), unit_info  # tape recorder unit
    assert subunit_info.startswith("0C FF 31 07 20"), subunit_info
    assert plug_format.startswith("0C FF 19 00 80"), plug_format
    assert transport == ANSWER_STOPPED, transport

    for index, (name, feed, stream_format, fifty_hz, signal_mode, extension, expected, mp4) in enumerate(CASES):
        # Join the camera's stream mid-clip, like a camera that is already playing.
        await plug(feed, first_unit=7 + index)
        if stream_format == "hdv":
            await until(lambda: daemon.dv.stream_is_50hz is not None, "HDV frame rate")
        assert daemon.dv.stream_format == stream_format, (name, daemon.dv.stream_format)
        assert daemon.dv.stream_is_50hz is fifty_hz, (name, daemon.dv.stream_is_50hz)
        assert daemon.dv.dif_profile == feed[3], (name, daemon.dv.dif_profile)
        state = await get_state()
        assert state["camera"]["connected"] and state["camera"]["format"] == stream_format, (name, state["camera"])
        assert state["camera"]["capture_extension"] == extension.lstrip("."), (name, state["camera"])
        assert state["camera_trigger"]["status"] == "listening", (name, state["camera_trigger"])
        answer = await ask(INPUT_SIGNAL_MODE)
        assert answer == f"0C 20 79 {signal_mode:02X}", (name, answer)
        plug_format = "A0 00" if stream_format == "hdv" else f"80 {signal_mode:02X}"
        answer = await ask(INPUT_PLUG_SIGNAL_FORMAT)
        assert answer == f"0C FF 19 00 {plug_format} 00 00", (name, answer)

        # Storage full: REC is rejected and nothing records.
        storage_full = True
        assert (await get_state())["mode"] == "storage_full", name
        assert await ask(RECORD) == "0A 20 C2 75", name
        await asyncio.sleep(0.2)
        assert not daemon.recorder.state.active, name
        storage_full = False

        # Camera REC: a growing capture; polls answer recording, also once the
        # grace window for the camera's own command is over.
        assert await ask(RECORD) == "09 20 C2 75", name
        await until(lambda: daemon.recorder.state.active, f"{name}: camera REC to start recording")
        capture = tmp / "captures" / daemon.recorder.state.filename
        assert capture.suffix == extension, (name, capture)
        first_bytes, longest_gap = await watch_growth(capture, daemon.recorder.state.started_at_monotonic)
        # Well inside the write watchdog's limits (first bytes, stalls).
        assert first_bytes < daemon.dv._recording_first_bytes_timeout / 2, (name, first_bytes)
        assert longest_gap < daemon.dv._recording_stall_timeout / 4, (name, longest_gap)
        clock.skew += 5.0
        assert await ask(TRANSPORT_STATE) == ANSWER_RECORDING, name
        state = await get_state()
        assert state["mode"] == "recording" and state["recording"]["active"], (name, state["mode"])
        assert state["camera_trigger"]["last_command"] == "record", (name, state["camera_trigger"])
        assert state["camera_trigger"]["reported_state"] == "recording", (name, state["camera_trigger"])

        # WIND STOP from the camera stops it.
        assert await ask(WIND_STOP) == "09 20 C4 60", name
        await until(lambda: not daemon.recorder.state.active, f"{name}: WIND STOP to stop recording")
        clock.skew += 5.0
        assert await ask(TRANSPORT_STATE) == ANSWER_STOPPED, name
        state = await get_state()
        # The write watchdog stayed quiet through a normal recording.
        assert state["error"] is None and daemon.dv.recording_error is None, (name, state["error"], daemon.dv.recording_error)
        assert state["mode"] == "idle", (name, state["mode"])

        if expected is not None:
            container, codec, tag, width, height = expected
            info = probe(capture)
            video = [s for s in info["streams"] if s["codec_type"] == "video"][0]
            assert container in info["format"]["format_name"], (name, info["format"])
            assert video["codec_name"] == codec and (video["width"], video["height"]) == (width, height), (name, video)
            assert tag is None or video["codec_tag_string"] == tag, (name, video)
            assert float(info["format"]["duration"]) > 0.8, (name, info["format"])
        else:
            assert StorageManager.capture_dif_profile(capture) == dif.DVCPROHD_1035I60, name

        # A recording started from the daemon API is reported to the camera.
        await api_start()
        assert await ask(TRANSPORT_STATE) == ANSWER_RECORDING, name
        await asyncio.sleep(0.4)
        await api_stop()
        assert await ask(TRANSPORT_STATE) == ANSWER_STOPPED, name
        assert (await get_state())["error"] is None, name

        await unplug()

        # MP4 export of the camera-triggered capture (refused for 1035i).
        await daemon.convert_capture_to_mp4(capture.name)
        await until(lambda: not daemon._conversion_active, f"{name}: MP4 export", timeout=30)
        conversion = (await get_state())["conversion"]
        if mp4:
            assert conversion["last_error"] is None, (name, conversion)
            video = [s for s in probe(capture.with_suffix(".mp4"))["streams"] if s["codec_type"] == "video"][0]
            assert video["codec_name"] == "h264", (name, video)
        else:
            assert "not supported" in (conversion["last_error"] or ""), (name, conversion)
            assert not capture.with_suffix(".mp4").exists(), name
        print(f"ok - {name}: {stream_format} {'50' if fifty_hz else '60'} Hz, {capture.suffix}, "
              f"first bytes on disk after {first_bytes:.2f}s, longest write gap {longest_gap:.2f}s")

    # Follow the camera's tape, with the REC trigger still on (a Canon with a
    # tape in DV Control sends RECORD and reports its tape as recording): tape
    # REC starts one capture that begins with the pre-roll, STBY ends it.
    name, feed = CASES[0][:2]
    await plug(feed, first_unit=3)
    await daemon.set_prerecord_seconds(10)  # off by default
    await daemon.set_follow_camera_tape(True)
    await until(lambda: daemon.tape_watcher.snapshot().status == "notify", "tape follow NOTIFY armed")
    await until(lambda: daemon.dv.prerecord_status()["buffered_seconds"] >= 1.5, "pre-record buffer to fill")
    movs_before = set((tmp / "captures").glob("*.mov"))
    camera.set_tape(TAPE_RECORD)
    await until(lambda: daemon.recorder.state.active, "tape REC to start recording")
    capture = tmp / "captures" / daemon.recorder.state.filename
    state = await get_state()
    assert state["tape_follow"]["following"] and state["tape_follow"]["tape_state"] == "record", state["tape_follow"]
    assert await ask(RECORD) == "09 20 C2 75"  # DV Control too: accepted, no second capture
    await asyncio.sleep(1.0)
    camera.set_tape(TAPE_RECORD_PAUSE)
    await until(lambda: not daemon.recorder.state.active, "tape record pause to stop recording")
    state = await get_state()
    assert state["error"] is None and not state["tape_follow"]["following"], (state["error"], state["tape_follow"])
    assert set((tmp / "captures").glob("*.mov")) - movs_before == {capture}, "one capture per tape take"
    preroll = state["prerecord"]["last_seconds"]
    assert preroll is not None and preroll >= 1.0, state["prerecord"]
    duration = float(probe(capture)["format"]["duration"])
    assert duration >= preroll + 0.8, (duration, preroll)
    await daemon.set_follow_camera_tape(False)
    await unplug()
    print(f"ok - follow camera tape: tape REC/STBY recorded {capture.name}, {duration:.1f}s with {preroll:.1f}s pre-roll")

    if server is not None:
        server.should_exit = True
        await server_task
    else:
        await daemon.shutdown()
    assert not daemon.camera_trigger.running and camera.local.closed


started = time.monotonic()
asyncio.run(main())
print(f"simulation took {time.monotonic() - started:.1f}s")
PY

echo "ok - simulated camera records DV, DVCPRO50, HDV and DVCPRO HD end to end through the daemon and the REC trigger, and follows its tape with pre-record"
