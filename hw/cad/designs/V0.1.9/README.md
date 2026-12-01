# Equip-1 enclosure CAD — V0.1.9 (after the first PLA test print)

V0.1.9 is [V0.1.8](../V0.1.8/README.md) after the first PLA test print (user 2026-11-25): the OLED did not fit, the glass
jig pins needed a lot of force to pull out, and the glass could not be moved in the jig pocket. It is built from the
saved V0.1.8 file (SHA256-pinned); only `ShellTop` and `GlassJig` change (the verify predecessor check proves the rest).

**CAD packaging only.** This is not physical fit, strength, electrical, thermal or manufacturing qualification.

## What changed from V0.1.8

PLA prints holes and gaps about 0.1 mm smaller, so the OLED fits get 0.1 mm more per side:

- `PanelLocatorGap` 0.20 → **0.30**: the six locator posts in the top shell sit 0.3 mm from the glass edges.
- `PanelStopOverlap` 0.35 → **0.25**: the stop ring rests 0.25 mm onto the glass edge, 0.25 mm from the polarizer.
- `JigPocketGap` 0.20 → **0.30**, `JigWall` 1.20 → **1.10**: the jig pocket is looser and its outside stays where it was.

Glass jig handling:

- **Open corners** (`JigCornerOpen` 4.0, new): all four pocket corners are open through the walls and the plate, 4 mm along
  each glass edge, to push the glass around in the pocket. They replace the 0.5 mm corner reliefs.
- `JigPinLength` 1.4 → **0.8**: shorter pins (same Ø2.6) so the jig comes off the Firehat without much force.

## Printing (PLA)

Superseded for printing by [V0.1.10](../V0.1.10/README.md) (seam lip all round); print from there.

## Checks

`FreeCADCmd scripts/build.py && FreeCADCmd scripts/export.py && FreeCADCmd scripts/verify.py`, against the final
Firehat Rev 5 board model: **322/322 pass** (one cut check per jig corner opening), 17/17 negative controls fail as expected.
