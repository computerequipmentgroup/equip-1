# Equip-1 enclosure CAD — V0.1.10 (seam lip all round)

V0.1.10 is [V0.1.9](../V0.1.9/README.md) with the seam lip (the locating rail on the bottom shell that the lid skin slides over)
run as far round as the wall openings allow (user 2026-11-25: rails missing; make the top/bottom fit professional). It is built
from the saved V0.1.9 file (SHA256-pinned); only `ShellTop` and `ShellBottom` change (the verify predecessor check proves the rest).

**CAD packaging only.** This is not physical fit, strength, electrical, thermal or manufacturing qualification.

## What changed from V0.1.9

- **Low-seam lip** (new): the lip band follows the front-left low seam, so it runs down the FireWire tab's front flank on the
  left wall, round the front-left corner at the USB-C centre line and along the front to `LipPortMargin` before the USB-C. Before,
  about 35 mm there had no lip. The lid gets the matching groove (2.0 mm above the seam, the lateral clearance past the lip end),
  and the bottom-shell notch keeps the band.
- **Front lip ends** at `LipPortMargin` 1.0 mm (new) from the openings: HDMI and audio jack by expression (were 2.1–2.3 and
  1.0–2.0 mm), and just right of the USB-C split flare (`LipGapFront1X1` −3.60, was −2.73).
- **PLA clearance:** `LipInset` 1.00 → 1.05, so the lip has 0.25 mm to the 0.8 mm lid skin (was 0.2); the lip is 0.95 mm thick.
  The lip top keeps 0.4 mm to the groove roof, and the outer split faces still mate exactly (0 gap).
- Where the lip stops now: over the USB-C, HDMI, audio jack, both USB-A ports and the FireWire tab's flat top, with
  `LipPortMargin` either side. `reports/seam-map.png` shows both shells round the whole perimeter at three depths into the wall.

## Printing (PLA)

Superseded for printing by [V0.1.11](../V0.1.11/README.md) (rounded seam steps, seam chamfer); print from there.

## Checks

`FreeCADCmd scripts/build.py && FreeCADCmd scripts/export.py && FreeCADCmd scripts/verify.py`, against the final
Firehat Rev 5 board model: **323/323 pass**, 17/17 negative controls fail as expected. The lip ↔ groove check measures exactly
0.25 mm (every lip above 0.3 mm over the seam, the new low lip included), and `ShellTop` × `ShellBottom` has no common volume.
