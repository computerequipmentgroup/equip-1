# Equip-1 enclosure CAD — V0.2.2 (wider OLED panel opening)

V0.2.2 is [V0.2.1](../V0.2.1/README.md) with a wider opening for the OLED glass (user 2026-11-30: the glass glued to the
Firehat does not slide into the opening in the lid; the lid lies on top of it). Built from the saved V0.2.1 file
(SHA256-pinned); only `ShellTop` changes.

**CAD packaging only.** This is not physical fit, strength, electrical, thermal or manufacturing qualification.

## What changed from V0.2.1

- **Panel opening** (`PanelClearance` 0.3 → 0.6): the opening in the 0.5 mm ledge under the screen-cover pocket is now the
  glass plus 0.6 mm per side (35.7 × 24.2 mm), like the locator posts. 0.3 (about 0.2 printed) was less than the jig's
  0.3 mm placing slack plus the ±0.2 mm glass size. In CAD the glass sits 0.25 mm under the ceiling; on the print it sits
  higher (glue) and has to enter the opening. It can rise 0.78 mm before it touches the screen cover.

Lid vs V0.2.1: only the ledge ring round the opening is cut back (17.8 mm³ removed); nothing is added.

## Printing (PLA)

STLs in `print-mockup/stl/` (as V0.2.0). **Reprint only `ShellTop`**; everything else matches a V0.2.0/V0.2.1 print.

## Checks

`FreeCADCmd scripts/build.py && FreeCADCmd scripts/export.py && FreeCADCmd scripts/verify.py`: **321/321 pass**, every negative control fails as expected. The first run gave 320/321; the one FAIL was the check, not the lid: `OledPanel ↔ ShellTop` expected the opening edge (0.75 mm) as nearest, but with the wider opening it is now the locator posts (0.60 mm). `verify.py` now expects the smaller of the two.
