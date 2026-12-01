# Equip-1 enclosure CAD — V0.1.11 (smooth seam: rounded steps, seam chamfer)

> Superseded by [V0.2.0](../V0.2.0/README.md) (seam without steps); its STLs were removed.

V0.1.11 is [V0.1.10](../V0.1.10/README.md) with a smoother seam (user 2026-11-25: sharp edges at the seam steps and the shell
rims; "more straight or smooth"). It is built from the saved V0.1.10 file (SHA256-pinned); only `ShellTop`, `ShellBottom` and
`ShoeMount` change (the verify predecessor check proves the rest).

**CAD packaging only.** This is not physical fit, strength, electrical, thermal or manufacturing qualification.

## What changed from V0.1.10

- **Rounded seam steps** (`SeamStepR` 0.7, new): the top of the USB-C split flare and both ends of the FireWire tab's back flank
  are rounded in the outer skin (to `GrooveInset`, in front of the lip and groove). Each round moves the corner from the shell
  whose convex corner it is to the other one, so the split faces still mate exactly. Not at the flare foot: 0.6 mm from the
  USB-C opening it would leave a 0.15 mm sliver of lid; the chamfer softens it there.
- **Seam chamfer** (`SeamChamfer` 0.25, new): both shells along the whole outer seam, steps and low seam included, as two half
  steps (0.25 deep over the first 0.125 mm from the seam, 0.125 deep over the next). On a 0.2 mm-layer print that is the same as
  a 45° chamfer; closed, the seam reads as a fine V line. The lid skin keeps 0.55 mm at the rim.
- **Mount insets**: `LedWinZ1` 6.85 → 6.70 and `LedWinR` 0.85 → 0.80, so 0.55 mm stays between the insets and the bottom chamfer;
  the shoe-mount fingers follow by expression (the mount is 0.15 mm lower at the front).
- Build: the lid chamfer is cut with the other lid cutters; the bottom one is cut from the plain outer body before the shell is
  hollowed, because every OCC cut of it from the bottom shell (finished or raw) left it out somewhere without an error.
  `scripts/verify.py` checks both bottom cuts and allows the shoe mount's designed 0.1 mm gap within `CLEAR_TOL`.

## Printing (PLA)

STLs, one per printed part, are in `print-mockup/stl/`: `ShellTop` and `GlassJig` lie upside down on their flat top faces;
support the screen-cover pocket from the build plate. `ShellTop`, `ShellBottom` and `ShoeMount` differ from a V0.1.10 print.

## Checks

`FreeCADCmd scripts/build.py && FreeCADCmd scripts/export.py && FreeCADCmd scripts/verify.py`, against the final
Firehat Rev 5 board model: **329/329 pass**, 17/17 negative controls fail as expected. A separate rim probe (365 points round
the seam, both shells) finds the chamfer at its full depth everywhere, and an edge scan finds no edge on either shell's outside
with a material angle under 80° (one 78.8° inner corner on the FireWire lip).
