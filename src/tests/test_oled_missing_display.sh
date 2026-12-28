#!/usr/bin/env bash
# A missing OLED must not block the buttons and buzzer (they start after it).
set -euo pipefail
root="$(CDPATH= cd -- "$(dirname -- "$0")/../.." && pwd)"
cd "$root/src"
python3 - . <<'PY'
# The OLED init must not raise when the panel is missing.
import sys, types
sys.path.insert(0, sys.argv[1])
calls = []
resets = []
class GPIO:
    def __init__(self, chip, line, direction): resets.append((chip, line, direction))
    def write(self, value): resets.append(value)
def ssd1306(serial):
    calls.append("ssd1306")
    raise OSError(6, "No such device or address")
def sh1106(serial):
    calls.append("sh1106")
    raise OSError(6, "No such device or address")
class _Font:
    def getbbox(self, *a, **k): return (0, 0, 7, 16)
    def getlength(self, *a, **k): return 7
_font = lambda *a, **k: _Font()
for name, attrs in {"PIL": {}, "PIL.ImageFont": {"truetype": _font, "load": _font, "load_default": _font},
                    "PIL.Image": {"new": lambda *a, **k: None},
                    "luma": {}, "luma.core": {}, "luma.core.interface": {},
                    "luma.core.interface.serial": {"i2c": lambda **kw: None},
                    "luma.oled": {}, "luma.oled.device": {"ssd1306": ssd1306, "sh1106": sh1106},
                    "periphery": {"GPIO": GPIO}}.items():
    if name.startswith("PIL") and name in sys.modules: continue
    mod = types.ModuleType(name); mod.__dict__.update(attrs); sys.modules[name] = mod
sys.modules["PIL"].ImageFont = sys.modules["PIL.ImageFont"]
sys.modules["PIL"].Image = sys.modules["PIL.Image"]
from uis.oled.config import get_board_config
from uis.oled.display import make_display
d = make_display(get_board_config("rock2f"))
assert d.device is None and calls == ["sh1106"]
# RES# (header pin 7) is pulsed low, then held high, before the panel init.
assert resets == [("/dev/gpiochip4", 6, "out"), False, True], resets
d.render(lambda *a: None, {})   # inside backoff: no retry, no raise
d.clear()
assert calls == ["sh1106"]
# The Firehat Rev 5 FPC panel is an SSD1306: `[ui] oled_driver = ssd1306`.
import os, tempfile
ini = tempfile.NamedTemporaryFile("w", suffix=".ini", delete=False)
ini.write("[ui]\noled_driver = ssd1306\n"); ini.close()
os.environ["EQUIP1_SETTINGS_FILE"] = ini.name
make_display(get_board_config("rock2f"))
assert calls == ["sh1106", "ssd1306"], calls
print("ok - missing OLED does not block the UI; RES# pulsed on header pin 7")
PY
