# Equip-1 enclosure CAD — V0.1.8 (screen-cover pocket for the Batch 0 cover)

V0.1.8 is [V0.1.7](../V0.1.7/README.md) (PLA, M2.5 pilot holes) with the screen-cover pocket deepened for the Batch 0
cover as measured (user 2026-11-25: about 1.17 mm with its adhesive). It is built from the saved V0.1.7 file
(SHA256-pinned); everything not listed here is V0.1.7 unchanged (the verify predecessor check proves it part by part).

**CAD packaging only.** This is not physical fit, strength, electrical, thermal or manufacturing qualification.

## What changed from V0.1.7

- `WindowPocketDepth` 1.05 → **1.20** (6 layers at 0.2 mm): the 1.17 mm cover sits flush with 0.03 mm under it, instead of
  standing about 0.12 mm proud. The ledge under the cover is 0.5 mm (was 0.65).
- `CoverThickness` 1.00 → **1.17**: the cover with its 0.17 mm 3M adhesive (Batch 0 drawing: 40.82 × 29.10 mm, clear
  window 34.00 × 18.41 mm; wiki source `2026-11-25-screen-cover-drawing`). Panel to cover gap 0.78 mm.
- `MinWall` 0.60 → **0.50** for the ledge. Measured directly: 0.5 mm (z 20.0–20.5) on the left 0.3–1 mm in from the cover
  edge; the verify ray sampling (min 0.622 mm on `ShellTop`) does not hit that narrow strip.
- Only `ShellTop` and the `ScreenCover` reference body change.

## Printing (PLA)

Superseded for printing by [V0.1.9](../V0.1.9/README.md) (looser OLED fits, open jig corners, shorter jig pins); print from there.
Printed that way the ledge overhangs the cover pocket, so let the slicer support the pocket from the build plate.
The PLA notes in the V0.1.7 README still hold (heat, resin clearances, light PLA for the LED chamber).

## Checks

`FreeCADCmd scripts/build.py && FreeCADCmd scripts/export.py && FreeCADCmd scripts/verify.py`, against the final
Firehat Rev 5 board model: **321/321 pass**, 17/17 negative controls fail as expected (`reports/validation.md`).
