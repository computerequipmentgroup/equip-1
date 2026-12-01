# Equip-1 enclosure CAD — V0.2.1 (looser OLED glass fit)

> Superseded by [V0.2.2](../V0.2.2/README.md) (wider OLED panel opening); its STLs were removed.

V0.2.1 is [V0.2.0](../V0.2.0/README.md) with more room round the OLED glass (user 2026-11-30: with the OLED glued to the
Firehat, the lid does not go down over the glass; it binds sideways). Built from the saved V0.2.0 file (SHA256-pinned); only
`ShellTop` changes.

**CAD packaging only.** This is not physical fit, strength, electrical, thermal or manufacturing qualification.

## What changed from V0.2.0

- **Locator posts** (`PanelLocatorGap` 0.3 → 0.6): the six posts round the glass sit 0.6 mm off its edges, about 0.5 mm
  printed. 0.3 (0.2 printed) was less than the jig's 0.3 mm placing slack plus the ±0.2 mm glass size. The posts now hang
  from the ceiling.
- **Stop ring removed** (`PanelStopOverlap`, `PanelStopWidth` gone): the glass is glued to the board and the board is screwed
  to the lid, so the ring only over-constrained the glass, and with the looser posts it could land on the polarizer (0.5 mm
  margin, ±0.5 mm placement). The ceiling stays 0.25 mm above the polarizer as a backstop.
- `verify.py`: the locator check now also requires that nothing of the lid sits on the glass margin.

Lid vs V0.2.0: only the ring (81 mm³) is gone and the six posts moved 0.3 mm out; nothing else differs.

## Printing (PLA)

STLs in `print-mockup/stl/` (as V0.2.0). **Reprint only `ShellTop`**; everything else matches a V0.2.0 print.

## Checks

`FreeCADCmd scripts/build.py && FreeCADCmd scripts/export.py && FreeCADCmd scripts/verify.py`: **321/321 pass**, every negative control fails as expected (`reports/validation.md`). `verify.py` changes: the OLED locator check also requires nothing of the lid on the glass margin; `OledPanel ↔ ShellTop` now expects the panel-opening edge, hypot(`PanelClearance`, `PanelToCeilingGap` + `PolarizerThickness`) = 0.54 mm, not the old ring contact; the min-wall check allows 1e-3 mm for the screen-cover ledge, designed at exactly `MinWall`.
