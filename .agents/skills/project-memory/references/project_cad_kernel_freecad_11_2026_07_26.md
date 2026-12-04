---
name: project-cad-kernel-freecad-11-2026-07-26
description: cad-kernel upgraded 0.19 → 1.1.1 (pinned, Debian sid); 1.0 is unusable headless; TechDraw builds sheets with sections, hatching and measured dimensions
metadata:
  type: project
---

`infra/cad-kernel` runs **FreeCAD 1.1.1**, pinned from `debian:sid`
(`freecad-python3=1.1.1+dfsg-3+b2`). Upgraded 2026-07-26 from 0.19
(Ubuntu 22.04's package).

**Do NOT "upgrade" to Debian stable's 1.0.0** — measured: headless it computes
NO view geometry at all (zero edges from a view 0.19 and 1.1.1 both project),
and `KeepUpdated` / forced recompute do not help. No changelog mentions this.

**Gotchas that cost real time, all invisible in release notes:**
- `DrawViewPart.ScaleType` defaults to `"Page"`; a view left on it **silently
  ignores `Scale`** (a 470 mm shaft came back full size on a 1:2 sheet). Set
  `ScaleType = "Custom"` before `Scale`.
- The legacy `Drawing` module is **deleted in 1.x**, and its replacement
  `TechDraw.projectEx` **segfaults** when called directly on a shape. Both
  `/project` and `/drawing` are built on `TechDraw::DrawViewPart` objects
  instead — the only path that works headless.
- A section needs `XDirection` set explicitly or it comes out **mirrored**
  against its base view.
- `TechDrawGui` cannot load in a console app; `getArrowPositions()` returns
  zeros headless (arrows are GUI-side). `writeDXFPage` DOES emit DIMENSION and
  TEXT, but **never HATCH**.

**Kernel endpoints:** `/compile`, `/project`, `/interference`, and `/drawing`
(TechDraw page → per-view visible/hidden edges, already scaled and bounded,
plus `hatch` = closed outlines of the cut MATERIAL, bore excluded).

**Hatch outlines**: computed as `shape.common(plane)` at the plane's own normal
coordinate (**Y**, not the section depth), centred on the shape like TechDraw
centres its views, and sampled along `wire.OrderedEdges` **with per-edge
direction checked** — consecutive edges keep their own parameterisation and
sampling them raw gives a bow-tie.

**Baseline for "is it the drafter?"**:
`backend/tests/fixtures/detal_126_reference_spec.json` — hand-written spec for
the spindle. The parametric drafter reproduces it 9/9 sections within 0.02 mm,
so a wrong digitized sheet is the reader or the contract, never the drafter.
The contract (`SpecSection` = diameter + length) cannot express taper, thread,
keyway, cross-hole or chamfer — that is the real ceiling on detal_126.

See [[project_cad_reproduction_metric_2026_07_26]],
[[feedback_no_standalone_tracing]], [[project_cad_3d_first_2026_07_25]].
