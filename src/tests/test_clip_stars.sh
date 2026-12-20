#!/usr/bin/env bash
set -euo pipefail

fail() { echo "FAIL: $*" >&2; exit 1; }

root="$(CDPATH= cd -- "$(dirname -- "$0")/../.." && pwd)"
cd "$root"

grep -q '"/api/captures/{capture_name}/star"' src/equip1d/api.py || fail "REST API must expose the star endpoint"
grep -q '/api/commands/toggle-star' src/equip1d/api.py || fail "REST API must expose the device toggle-star command"
grep -q 'setStarred' src/uis/web/composables/useEquip1State.ts || fail "web composable must expose setStarred"
grep -q 'starredOnly' src/uis/web/pages/index.vue || fail "web UI must offer a starred-only filter"
grep -q 'capture-star' src/uis/web/pages/index.vue || fail "web UI must render a star toggle per clip"
grep -q 'PUT /api/captures/{name}/star' src/docs/daemon-api.md || fail "daemon API docs must document the star endpoint"
[ -f src/docs/clip-stars.md ] || fail "clip star design doc missing"

export EQUIP1_DAEMON_DEBUG_LOG="${TMPDIR:-/tmp}/equip1-test-clip-stars-debug.log"

# --- storage + daemon behaviour --------------------------------------------
PYTHONPATH=src python3 - <<'PY'
import asyncio
import os
import stat
import time
from pathlib import Path
from tempfile import TemporaryDirectory

import equip1d.storage as storage_module
from equip1d.recorder import RecordingTracker
from equip1d.service import CaptureNotFoundError, CommandError, Equip1Daemon
from equip1d.settings import Equip1Settings
from equip1d.storage import StorageManager


def names(rows, starred=None):
    return sorted(r["name"] for r in rows if starred is None or r["starred"] == starred)


def daemon_for(root: Path) -> Equip1Daemon:
    return Equip1Daemon(capture_dir=root / "captures", settings=Equip1Settings(root / "settings.ini"))


with TemporaryDirectory() as tmp:
    root = Path(tmp)
    cap = root / "captures"
    cap.mkdir()
    for stem in ("a", "b", "c"):
        (cap / f"{stem}.mov").write_bytes(b"dv")
        (cap / f"{stem}.jpg").write_bytes(b"jpg")
    store = StorageManager(cap)

    # star / unstar, idempotent, unknown names rejected
    assert names(store.list_captures(), True) == []
    assert store.set_starred("a.mov", True) is True
    assert store.set_starred("a.mov", True) is True
    assert (cap / "a.star").is_file(), "star mark must be a visible <stem>.star file"
    assert names(store.list_captures(), True) == ["a.mov"]
    assert store.set_starred("a.mov", False) is False
    assert not (cap / "a.star").exists()
    assert store.set_starred("a.mov", False) is False
    assert store.set_starred("nope.mov", True) is None
    assert store.set_starred("../a.mov", True) is None
    assert store.set_starred("a.jpg", True) is None, "thumbnails are not captures"
    assert not any(p.name.endswith(".tmp") for p in cap.iterdir())

    # persistence across a daemon restart (new process state, same drive)
    async def restart_check():
        d1 = daemon_for(root)
        result = await d1.set_capture_starred("b.mov", True)
        assert result == {"name": "b.mov", "starred": True}, result
        del d1
        d2 = daemon_for(root)
        rows = await d2.list_captures()
        assert names(rows, True) == ["b.mov"], rows
        try:
            await d2.set_capture_starred("missing.mov", True)
        except CaptureNotFoundError:
            pass
        else:
            raise AssertionError("starring a missing capture must raise CaptureNotFoundError")
        await d2.set_capture_starred("b.mov", "false")
        assert names(await d2.list_captures(), True) == []
    asyncio.run(restart_check())

    # crash between write and rename: old state survives, leftover is inert
    real_replace = storage_module.os.replace

    def crash(*args, **kwargs):
        raise OSError("simulated power loss before rename")

    storage_module.os.replace = crash
    try:
        try:
            store.set_starred("c.mov", True)
        except OSError:
            pass
        else:
            raise AssertionError("simulated crash did not trigger")
    finally:
        storage_module.os.replace = real_replace
    assert (cap / "c.star.tmp").exists(), "crash simulation should leave the temp file behind"
    assert not (cap / "c.star").exists()
    rows = store.list_captures()
    assert names(rows, True) == [], "a half-written star must not count"
    assert names(rows) == ["a.mov", "b.mov", "c.mov"], "temp star file must not show up as a capture"
    assert store.set_starred("c.mov", True) is True
    assert not (cap / "c.star.tmp").exists(), "retry must clear the leftover temp file"
    assert (cap / "c.star").read_bytes().startswith(b"Starred on Equip-1")
    # a truncated mark (power cut after rename but before data hit the disk)
    # still counts: presence is the state, content is only a note for humans
    (cap / "c.star").write_bytes(b"")
    assert names(store.list_captures(), True) == ["c.mov"]

    # unstar crash (unlink never happened) leaves it starred, never corrupt
    real_unlink = Path.unlink

    def crash_unlink(self, *a, **k):
        if self.name == "c.star":
            raise OSError("simulated power loss before unlink")
        return real_unlink(self, *a, **k)

    Path.unlink = crash_unlink
    try:
        try:
            store.set_starred("c.mov", False)
        except OSError:
            pass
    finally:
        Path.unlink = real_unlink
    assert names(store.list_captures(), True) == ["c.mov"]
    store.set_starred("c.mov", False)

with TemporaryDirectory() as tmp:
    cap = Path(tmp)
    store = StorageManager(cap)

    # MP4 export of a starred clip is starred too (same take, same stem)
    (cap / "take.mov").write_bytes(b"x" * 4096)
    store.set_starred("take.mov", True)
    fake_ffmpeg = cap.parent / f"{cap.name}-fake-ffmpeg"
    fake_ffmpeg.write_text('#!/bin/sh\nfor a; do last="$a"; done\nprintf mp4 > "$last"\n')
    fake_ffmpeg.chmod(fake_ffmpeg.stat().st_mode | stat.S_IXUSR)
    try:
        converted = store.convert_capture_to_mp4(cap / "take.mov", ffmpeg_bin=str(fake_ffmpeg), deinterlace=False)
    finally:
        fake_ffmpeg.unlink()
    assert converted == cap / "take.mp4", converted
    rows = {r["name"]: r for r in store.list_captures()}
    assert rows["take.mp4"]["starred"] and rows["take.mov"]["starred"], rows
    # unstarring from the MP4 row unstars the take
    store.set_starred("take.mp4", False)
    assert names(store.list_captures(), True) == []
    store.set_starred("take.mp4", True)

    # deleting only the MP4 keeps the original starred
    assert store.delete_capture("take.mp4")
    assert names(store.list_captures(), True) == ["take.mov"]
    # deleting the take removes the mark
    (cap / "take.mp4").write_bytes(b"mp4")
    assert store.delete_capture("take.mov", include_related=True)
    assert not (cap / "take.star").exists(), "deleting the take must remove its star"
    assert names(store.list_captures()) == []

    # renamed on a computer: renaming the clip and its .star keeps the mark;
    # renaming only the clip drops it, and the orphan .star is never
    # inherited by a new recording that would reuse the old name
    (cap / "old.mov").write_bytes(b"x")
    store.set_starred("old.mov", True)
    (cap / "old.mov").rename(cap / "kickflip.mov")
    (cap / "old.star").rename(cap / "kickflip.star")
    assert names(store.list_captures(), True) == ["kickflip.mov"]
    (cap / "kickflip.mov").rename(cap / "heelflip.mov")
    assert names(store.list_captures(), True) == []

    class Source:
        capture_extension = ".mov"

    tracker = RecordingTracker(cap, source=Source())
    assert tracker.unique_capture_path("kickflip", ".mov").name == "kickflip-001.mov", \
        "a new recording must not reuse a stem that still has a .star mark"
    assert tracker.unique_capture_path("fresh", ".mov").name == "fresh.mov"

# daemon: toggle from the device button, cache patching, filter, state
with TemporaryDirectory() as tmp:
    root = Path(tmp)
    cap = root / "captures"
    cap.mkdir()
    for i in range(5):
        (cap / f"clip{i}.mov").write_bytes(b"x")

    async def daemon_checks():
        d = daemon_for(root)
        events = []

        real_publish = d.events.publish

        async def publish(event):
            events.append(event)
            await real_publish(event)

        d.events.publish = publish

        # nothing recorded yet: toggle is a harmless no-op that returns state
        state = await d.toggle_current_star()
        assert state["recording"]["last_filename"] is None and not state["recording"]["last_starred"]
        assert not any(p.suffix == ".star" for p in cap.iterdir())

        # the clip being recorded
        d.recorder.state.active = True
        d.recorder.state.filename = "clip4.mov"
        state = await d.toggle_current_star()
        assert state["recording"]["starred"] is True, state["recording"]
        assert (cap / "clip4.star").exists()
        # simulate stop: the daemon remembers it as the last clip
        d.recorder.state.active = False
        d.recorder.state.filename = None
        d._last_capture_name = "clip4.mov"
        state = await d.snapshot()
        assert state["recording"]["last_filename"] == "clip4.mov"
        assert state["recording"]["last_starred"] is True
        assert state["recording"]["starred"] is False
        state = await d.toggle_current_star()
        assert state["recording"]["last_starred"] is False

        # starring patches the cached list instead of rescanning the folder
        await d.list_captures()
        scans = []
        real_list = d.storage.list_captures
        d.storage.list_captures = lambda: scans.append(1) or real_list()
        events.clear()
        await d.set_capture_starred("clip1.mov", True)
        assert scans == [], "starring must not rescan the captures folder"
        pushed = [e for e in events if e["type"] == "captures"]
        assert pushed and names(pushed[-1]["captures"], True) == ["clip1.mov"], pushed
        assert names(await d.list_captures(), True) == ["clip1.mov"]
        d.storage.list_captures = real_list

        # deleting the last clip clears the OLED's "last clip"
        d._last_capture_name = "clip1.mov"
        await d.delete_capture("clip1.mov")
        assert d._last_capture_name is None
        assert not (cap / "clip1.star").exists()

        # refused while the drive belongs to USB mass-storage or is mounting
        d._transient_mode = "mounting"
        for call in (d.set_capture_starred("clip2.mov", True), d.toggle_current_star()):
            try:
                await call
            except CommandError as exc:
                assert "mounting" in str(exc).lower()
            else:
                raise AssertionError("starring must be refused while storage is mounting")
        d._transient_mode = None
        d._usb_storage_task = asyncio.get_running_loop().create_future()  # USB disk mode starting
        try:
            await d.set_capture_starred("clip2.mov", True)
        except CommandError as exc:
            assert "usb" in str(exc).lower()
        else:
            raise AssertionError("starring must be refused while USB disk mode is active")
        d._usb_storage_task = None
        assert not (cap / "clip2.star").exists()

    asyncio.run(daemon_checks())

# list performance with ~2000 clips: one stat per clip, nothing per star
with TemporaryDirectory() as tmp:
    cap = Path(tmp)
    for i in range(2000):
        (cap / f"clip_{i:04d}.mov").write_bytes(b"")
        (cap / f"clip_{i:04d}.jpg").write_bytes(b"")
        if i % 10 == 0:
            (cap / f"clip_{i:04d}.star").write_bytes(b"")
    store = StorageManager(cap)
    store.list_captures()  # warm the dentry cache
    stats = {"n": 0}
    real_stat = Path.stat

    def counting_stat(self, *a, **k):
        stats["n"] += 1
        return real_stat(self, *a, **k)

    Path.stat = counting_stat
    try:
        started = time.perf_counter()
        rows = store.list_captures()
        elapsed = time.perf_counter() - started
    finally:
        Path.stat = real_stat
    assert len(rows) == 2000
    assert sum(r["starred"] for r in rows) == 200
    # one stat per capture in the scan + one in the duration estimate;
    # thumbnails and stars cost none
    assert stats["n"] <= 2 * 2000, f"too many stat() calls listing 2000 clips: {stats['n']}"
    assert elapsed < 2.0, f"listing 2000 clips took {elapsed:.2f}s"
    print(f"   list_captures 2000 clips/200 stars: {elapsed * 1000:.0f} ms, {stats['n']} stat() calls")
PY

# --- OLED: up/down star while recording, navigation unchanged otherwise -----
PYTHONPATH=src python3 - <<'PY'
import threading
from uis.oled.app import OledApp
from uis.oled.api_client import ApiResult
from uis.oled.input import ButtonEvents
from uis.oled.screens import RecordingScreen, NetworkScreen, _draw_star


class Buzzer:
    def __init__(self):
        self.beeps = 0

    def beep(self, *a, **k):
        self.beeps += 1


class Api:
    def __init__(self):
        self.calls = []

    def command(self, name):
        self.calls.append(name)
        return ApiResult(ok=True, data={"mode": "recording", "recording": {"active": True, "starred": True}})


class Buttons:
    def __init__(self):
        self.next = ButtonEvents()

    def poll(self):
        events, self.next = self.next, ButtonEvents()
        return events


def make_app(mode):
    app = object.__new__(OledApp)
    app.state = {"mode": mode, "recording": {"active": mode == "recording"}, "settings": {}}
    app.oled_rotate_180 = False
    app.buzzer = Buzzer()
    app.api = Api()
    app.buttons = Buttons()
    app._api_lock = threading.Lock()
    app._game_unlock_started_at = None
    app._game_unlock_triggered = False
    app.game_screen_active = False
    app.screens = [RecordingScreen(), NetworkScreen()]
    app.current_screen_idx = 0
    app._command_thread = None
    app._pending_command = None
    app._stop_recording_requested_at = None
    app._last_network_mode = None
    app._last_network_ip = None
    app._recording_elapsed_base_seconds = 0
    app._recording_elapsed_base_at = None
    return app


def press(app, **events):
    app.buttons.next = ButtonEvents(**events)
    app.poll_buttons()
    for thread in threading.enumerate():
        if thread.name == "oled-toggle-star":
            thread.join(2)


app = make_app("recording")
press(app, up=True)
assert app.api.calls == ["toggle-star"], app.api.calls
assert app.buzzer.beeps == 1, f"one click per press, got {app.buzzer.beeps}"
assert app.current_screen_idx == 0
assert app.state["recording"]["starred"] is True
press(app, down=True)
assert app.api.calls == ["toggle-star", "toggle-star"]
press(app, up=True, down=True)
assert app.api.calls == ["toggle-star"] * 3, "both edges in one poll must toggle once"

# select still stops the recording, even right after a star press
stops = []
app.command_async = lambda name: stops.append(name) or True
press(app, select=True)
assert stops == ["stop-recording"], stops

# idle: up/down still navigate and never star
app = make_app("idle")
press(app, up=True)
assert app.api.calls == [], app.api.calls
assert app.current_screen_idx == 1, "up/down must keep navigating screens when not recording"


class Draw:
    def __init__(self):
        self.polygons = []

    def polygon(self, points, fill=255):
        self.polygons.append(points)

    def text(self, *a, **k):
        pass

    def ellipse(self, *a, **k):
        pass

    def rectangle(self, *a, **k):
        pass

    def textbbox(self, xy, text, font=None):
        return (xy[0], xy[1], xy[0] + 8 * len(text), xy[1] + 12)


class Fonts:
    font_medium = font_big = font_small = None


def render(state):
    draw = Draw()
    RecordingScreen().render(draw, 128, 64, {"state": state, "fonts": Fonts()})
    return draw.polygons


assert render({"mode": "recording", "recording": {"starred": True, "elapsed_seconds": 3}})
assert not render({"mode": "recording", "recording": {"starred": False, "elapsed_seconds": 3}})
stars = render({"mode": "idle", "recording": {"last_starred": True}})
assert stars and all(0 <= x < 128 and 0 <= y < 64 for x, y in stars[0])
assert max(x for x, _ in stars[0]) < 64, "idle star must stay clear of the right-aligned MP4 progress label"
assert not render({"mode": "idle", "recording": {"last_starred": False}})
assert len(stars[0]) == 10
PY

# --- REST API through FastAPI ----------------------------------------------
if command -v uv >/dev/null 2>&1; then
  api_tmp="$(mktemp -d)"
  trap 'rm -rf "$api_tmp"' EXIT
  mkdir -p "$api_tmp/captures"
  printf x > "$api_tmp/captures/one.mov"
  printf x > "$api_tmp/captures/two.mov"
  EQUIP1_CAPTURE_DIR="$api_tmp/captures" EQUIP1_SETTINGS_FILE="$api_tmp/settings.ini" EQUIP1_WEB_DIR="$api_tmp/web" \
    PYTHONPATH=src uv run --quiet --no-project --with fastapi --with uvicorn --with httpx python - <<'PY'
from fastapi.testclient import TestClient
from equip1d.api import app

client = TestClient(app)
r = client.put("/api/captures/one.mov/star")
assert r.status_code == 200 and r.json() == {"name": "one.mov", "starred": True}, r.text
rows = {c["name"]: c for c in client.get("/api/captures").json()}
assert rows["one.mov"]["starred"] is True and rows["two.mov"]["starred"] is False, rows
assert [c["name"] for c in client.get("/api/captures?starred=true").json()] == ["one.mov"]
assert client.put("/api/captures/missing.mov/star").status_code == 404
r = client.delete("/api/captures/one.mov/star")
assert r.status_code == 200 and r.json()["starred"] is False, r.text
assert client.get("/api/captures?starred=true").json() == []
state = client.post("/api/commands/toggle-star").json()
assert "recording" in state and state["recording"]["last_starred"] is False, state
assert "starred" in client.get("/api/state").json()["recording"]
PY
else
  echo "   uv not found; REST API route test skipped (daemon methods are tested above)"
fi

PYTHONPATH=src python3 - <<'PY' || fail "MP4-only delete must keep the original's thumbnail; macOS ._ files must not list"
import tempfile
from pathlib import Path
from equip1d.storage import StorageManager

d = Path(tempfile.mkdtemp())
for name in ("take.mov", "take.mp4", "take.jpg", "._take.mov", "._take.jpg", "._other.star", "x[1].mov", "x[1].mp4"):
    (d / name).write_bytes(b"x")
s = StorageManager(d)
names = {c["name"] for c in s.list_captures()}
assert names == {"take.mov", "take.mp4", "x[1].mov", "x[1].mp4"}, names
assert s.capture_path("._take.mov") is None
assert s.delete_capture("take.mp4")
assert (d / "take.mov").exists() and (d / "take.jpg").exists(), "thumbnail of the remaining original was deleted"
assert s.delete_capture("take.mov")
assert not (d / "take.jpg").exists(), "thumbnail must go with the last file of the take"
assert s.delete_capture("x[1].mov", include_related=True)
assert not (d / "x[1].mp4").exists(), "related MP4 of a name with glob characters must be deleted too"
PY

echo "ok - clip stars: storage, crash safety, MP4/delete/rename, OLED buttons, API"
