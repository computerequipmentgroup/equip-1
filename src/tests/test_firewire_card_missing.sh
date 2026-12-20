#!/bin/sh
# No /dev/fw* at all means the FireWire card is missing (PCIe link down), which
# the UIs show instead of a plain "no camera".
set -eu
root="$(CDPATH= cd -- "$(dirname -- "$0")/../.." && pwd)"
tmp="$(mktemp -d)"; trap 'rm -rf "$tmp"' EXIT
PYTHONPATH="$root/src" python3 - "$tmp" <<'PY'
import sys
from pathlib import Path
from equip1d.camera import FireWireCameraDetector
d = Path(sys.argv[1])
probe = lambda: FireWireCameraDetector(str(d / "fw*")).probe()
p = probe(); assert (p.connected, p.firewire_card) == (False, False), p
(d / "fw0").touch()
p = probe(); assert (p.connected, p.firewire_card) == (False, True), p
(d / "fw1").touch()
p = probe(); assert p.connected and p.firewire_card and p.device.endswith("fw1"), p
PY
echo "ok - missing FireWire card is told apart from a missing camera"
