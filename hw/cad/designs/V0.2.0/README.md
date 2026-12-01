# Equip-1 enclosure CAD — V0.2.0 (seam without steps)

> Superseded by [V0.2.1](../V0.2.1/README.md) (looser OLED glass fit); its STLs were removed.

V0.2.0 is [V0.1.11](../V0.1.11/README.md) with a seam that has no steps (user 2026-11-25: "never this step… fall around the
corner… super smooth"; printed in PLA, 0.4 mm nozzle, 0.2 mm layers). It is built from the saved V0.1.11 file (SHA256-pinned);
only `ShellTop`, `ShellBottom` and `ShoeMount` change (the verify predecessor check proves the rest). The minor version goes up
because the seam is built a new way: the old step pieces (low seam, FireWire tab, USB-C flare, their rounds) are gone.

**CAD packaging only.** This is not physical fit, strength, electrical, thermal or manufacturing qualification.

## The seam

One continuous surface, level across the wall, whose height eases along the outline with a quintic smootherstep (zero slope
and curvature where each rise starts and ends):

- at `UsbSplitZ` (6.38) through the USB-C, easing up to `SeamZ` (7.5) by `SeamInsetMargin` before mount inset 1;
- level at `SeamZ` along the front, right and back;
- from `SeamFlowBackX` on the back wall, up round the back-left corner to `FwSplitZ` (11.9), level by `FwSeamMargin` behind
  the FireWire opening;
- level across the FireWire, then down the left wall and round the front-left corner, back to `UsbSplitZ` at the USB-C.

Steepest slopes: 24° beside the USB-C, 21° at the back-left, 13° at the front-left. On 0.2 mm layers a slope prints as a fine
layer staircase, not a step.

The seam surface is planar facets (0.25 mm on the USB-C rise, 0.5 mm on the other rises and the corners, 2 mm elsewhere):
a B-spline seam made OCC return invalid shapes where two copies of it met in one boolean. The lip, groove and both chamfers
are z-translated copies of the same `SeamRegion`, so they follow the seam exactly. The lip (rail) and groove now run all the
way round, broken only at the openings (front 1–3, USB-A A/B, FireWire, each widened by `LipPortMargin`).

The seam chamfer (`SeamChamfer` 0.25, two half steps) is unchanged and runs round the whole seam on both shells.

Parameters: removed `SeamStepR`, `LowSeamY`, `LipGapLeftY1`, `FwLipBack` and the USB/FireWire tab set; added `SeamFlowBackX`,
`FwSeamMargin`, `SeamInsetMargin`; `LipGapFront1X0/X1` now follow the USB-C by expression, `LedWin1X0` −0.22.

## Printing (PLA)

STLs, one per printed part, are in `print-mockup/stl/`: `ShellTop` and `GlassJig` lie upside down on their flat top faces;
support the screen-cover pocket from the build plate. **Reprint `ShellTop`, `ShellBottom` and `ShoeMount`**; the rest are the
same as a V0.1.11 print.

## Checks

`FreeCADCmd scripts/build.py && FreeCADCmd scripts/export.py && FreeCADCmd scripts/verify.py`, against the final Firehat Rev 5
board model: **321/321 pass**, every negative control fails as expected (the 0.3 mm skin control still trips the min-wall check). A rim probe (365 points round the seam, both shells) finds the chamfer at full depth
everywhere; `reports/seam-map.png` shows both shells round the perimeter at three insets; `reports/seam-left-front.png` is the seam from the front-left.

`verify.py` changes: the min-wall check skips thin samples within `EDGE_MARGIN` (0.05 mm) of their face's edge. On the sloped
corners the planar facets tilt the chamfer steps ~3° off square, and a normal ray started at a step's very edge grazed out of
the 0.25 mm chamfer and read 0.01–0.07 mm. Radial sections there show the full 2 mm wall; the true minimum is 0.55 mm.
`EXPORT_REL` is 3e-5: the extra facets raise the STEP read-back volume noise to 2.7e-5 with an empty boolean difference.

The `.FCStd` was re-saved from the FreeCAD window on 2026-11-27 (display state only), so its SHA256 is now
`4ed0125f817c5b95b474213e704bc105f3dafe06c6b1516a6dbbe252c336dda7`, not the one in `reports/validation.md`; all 17 part shapes
still match the exports exactly. V0.2.1 pins the new hash.
