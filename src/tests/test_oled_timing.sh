#!/usr/bin/env bash
set -euo pipefail

fail() { echo "FAIL: $*" >&2; exit 1; }

root="$(CDPATH= cd -- "$(dirname -- "$0")/../.." && pwd)"
cd "$root"

grep -q 'oled_fps = settings.get_float("ui", "oled_fps", 8.0' src/uis/oled/app.py || fail "OLED app default FPS must be 8"
grep -q 'equip1_ini_default EQUIP1_OLED_FPS ui oled_fps 8' src/buildroot/overlay/etc/init.d/S61equip1-oled || fail "OLED init script INI default must be 8 FPS"
grep -q 'export EQUIP1_OLED_FPS="${EQUIP1_OLED_FPS:-8}"' src/buildroot/overlay/etc/init.d/S61equip1-oled || fail "OLED init script fallback must be 8 FPS"
grep -q 'oled_fps = 8' src/buildroot/overlay/etc/equip1/equip-1.ini || fail "shipped INI must set 8 FPS"
grep -q '_state_for_render' src/uis/oled/app.py || fail "OLED app must synthesize render state"
grep -q 'OLED display reinitialized after I2C error' src/uis/oled/display.py || fail "OLED display must recover from transient I2C errors"
grep -q 'OLED display reinit failed: .*backing off' src/uis/oled/display.py || fail "OLED display recovery must back off after repeated I2C failures"
grep -q 'equip1_ini_default EQUIP1_OLED_SETTLE_DELAY ui oled_settle_delay 0' src/buildroot/overlay/etc/init.d/S61equip1-oled || fail "OLED init script must expose settle delay"
grep -q 'equip1_ini_default EQUIP1_OLED_RECOVER_BASE_DELAY ui oled_recover_base_delay 1.0' src/buildroot/overlay/etc/init.d/S61equip1-oled || fail "OLED init script must expose recovery base delay"

PYTHONPATH=src python3 - <<'PY'
import time
from uis.oled.app import OledApp

app = object.__new__(OledApp)
app.state = {
    "mode": "recording",
    "recording": {"active": True, "frames": 250, "timecode_fps": 25},
}
app._recording_frames_base = 250
app._recording_fps = 25
app._recording_elapsed_base_at = time.monotonic() - 0.5

render_state = app._state_for_render({"mode": "offline"})
frames = render_state["recording"]["frames"]
if not 260 <= frames <= 264:
    raise SystemExit(f"expected ~0.5 s of frames counted on from 250, got {frames}")
if app.state["recording"]["frames"] != 250:
    raise SystemExit("render-time frame estimation must not mutate cached API state")

# No new frames from the daemon: the count stops after the lead time.
app._recording_elapsed_base_at = time.monotonic() - 30
frames = app._state_for_render({"mode": "offline"})["recording"]["frames"]
if frames != 250 + int(1.5 * 25):
    raise SystemExit(f"timecode must stop {1.5}s after the last frames, got {frames}")

app.state = {"mode": "idle", "recording": {"elapsed_seconds": 10}}
if app._state_for_render({"mode": "offline"}) is not app.state:
    raise SystemExit("non-recording state should pass through unchanged")
PY

echo "ok - OLED timing defaults and elapsed display are stable"
