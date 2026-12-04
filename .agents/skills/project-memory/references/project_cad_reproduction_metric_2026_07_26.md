---
name: project-cad-reproduction-metric-2026-07-26
description: "Ink-reproduction metric (no ground truth needed) exposed a tracer bug worth 0.52→0.99; entity F1 stays ~0.12 and part of that gap is metric artifact, not lost geometry"
metadata: 
  node_type: memory
  type: project
  originSessionId: 181516dd-5fc6-444e-9c00-b38fe4f522d5
  modified: 2026-07-26T10:12:47.442Z
---

CAD digitization, 2026-07-26. Prompt iteration on the reader had stalled, so
the effort moved to measuring reproduction: rasterize the recognized entities
back onto the sheet and compare with the source ink. **Needs no ground truth**,
so every drawing in the repo is data — this is the loop that breaks the old
"нет данных" deadlock. Script: `backend/scripts/eval_reconstruction.py`
(per-tile recall + red/blue diff image; judge it by eye).

**The big find:** `_order_path` in `drawing_vectorize.py` walked ONE greedy
chain per skeleton component and silently dropped every pixel the walk did not
reach — 39 368 of 97 098 on a dense sheet. Its docstring called that "the rare
leftover branch pixel ... harmless". It was half the drawing (all the thin
extension/dimension/centre lines). Fixed by walking to exhaustion
(`_order_path_chains`). detal_126 reproduction **0.5241 → 0.9973**, precision
→ 1.0000; every sheet incl. photos ≥0.96.

**Two benchmark artifacts found, both of the same kind** — the harness was
measuring something unachievable or absent:
- `rasterize_entities` skips text by design, so the DWG ground-truth sheet was
  rendered with NO lettering and the reader was scored for not finding 310
  TEXT entities. Fixed with `render_ir_to_png(draw_text=True)` (PIL+DejaVu;
  Hershey has no Cyrillic). Keep it OFF for the coverage verifier.
- Arcs were compared by centre/radius/angles. For a real 286 px arc spanning
  33°, dR/d(sagitta) = 24 px/px → matching the radius needs the sagitta of a
  2 px stroke to 0.19 px. Now compared by the drawn curve.

**Tesseract is useless on a full technical sheet** (2 of 15 labels, strings
like 'AL SS'). Cause is layout analysis competing with linework, not the
character recognizer. `text_preserve.isolate_glyphs` keeps glyph-sized
connected components and drops long ones → 'План на отм', 'Электрощитовая',
'8000' at 83-96 conf. Opt-in via `detect_text_regions(glyphs_only=True)`;
the studio caller needs only boxes and must stay unchanged. Also dedup the
90° pass or every label ships twice.

**Arcs remain UNSOLVED and honestly so:** 0 of 80 matched on the golden set,
false arcs 355→378. Kåsa→Taubin was a real fix (Kåsa biases short arcs
inward); porting it broke twice — `Mzz` is mean(z²) NOT the central moment,
and r = sqrt(cx²+cy²+Mz) with no extra term. Existing tests caught both.
Chain fitting was all-or-nothing (a 33° arc's chain carried 170° of turn
because it grew through the tangential degree-2 node); now maximal sub-runs
are fitted.

**Where the 0.99-vs-0.12 gap actually is, and the next honest step:** segment
753 matched / 6057 FP / 5388 FN dominates. Before chasing entity F1 further,
**measure fragmentation directly** (our entities per truth entity) to separate
"geometry lost" from "geometry described differently" — twice in one session
the low score turned out to be a metric artifact.

Gotchas: celery-* have their own build context (rebuild them, not just
backend); `COMPOSE_PROFILES=embedded-vllm,embedded-llamacpp` in `infra/.env`
means a bare `up -d` starts llama-server/vllm-server and eats VRAM — stop them
after. Pre-existing failures: `test_agent_max_steps`,
`test_read_sheet_text_entities` (verify against a clean checkout before
blaming your change).

See [[project_digitize_consolidation_2026_07_25]],
[[project_cad_3d_first_2026_07_25]],
[[project_digitize_accuracy_contract_2026_07_20]].
