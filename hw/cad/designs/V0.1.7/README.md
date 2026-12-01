# Equip-1 enclosure CAD — V0.1.7 (PLA, M2.5 pilot holes)

V0.1.7 is [V0.1.6](../V0.1.6/README.md) for a **PLA print with the Batch 0 M2.5 screws**, without heat-set inserts
(user 2026-11-25). It is built from the saved V0.1.6 file (SHA256-pinned); everything not listed here is V0.1.6
unchanged (the verify predecessor check proves it part by part).

**CAD packaging only.** This is not physical fit, strength, electrical, thermal or manufacturing qualification.

## What changed from V0.1.6

- `InsertHoleR` 2.2 → **1.1**: the four top-tower holes are Ø2.2 × 2.8 mm pilot holes, and the M2.5 screws cut their own
  thread in them (FDM holes print about 0.1–0.2 mm under size). Only `ShellTop` changes (+127.7 mm³, the filled insert annulus).
- Screw length: the head sits on the counterbore floor (z 2.2) and the pilot hole ends at z 20.8, so a screw is at most
  **18.6 mm** under the head and needs more than 15.8 mm to reach the tower. M2.5 × 18 bites 2.2 mm.

## PLA notes

- PLA softens at about 55–60 °C; the V0.1.5 thermal estimate puts the SoC at about 80 °C with the heat spreader in the floor.
  Fine for fit tests; use PETG or ASA for units that run for hours.
- The clearances are still the resin values (seam lip/groove 0.2, screen cover 0.2, button caps 0.15), and the walls are 0.6 mm at least.
- The LED light chamber's 0.65 mm skin only glows through light PLA, not black.
- Screen cover: the Batch 0 cover (40.82 × 29.10 × 1.00 mm) is the same part as the CAD's. The pocket is 1.05 mm deep, so if its
  0.17 mm adhesive comes on top of the 1.0 mm, the cover stands about 0.12 mm proud (the Batch 0 pocket was 1.3 mm deep).

## Checks

`FreeCADCmd scripts/build.py && FreeCADCmd scripts/export.py && FreeCADCmd scripts/verify.py`, against the final
Firehat Rev 5 board model: **321/321 pass**, 17/17 negative controls fail as expected (`reports/validation.md`).

Superseded for printing by [V0.1.8](../V0.1.8/README.md) (screen-cover pocket for the 1.17 mm Batch 0 cover); print from there.
