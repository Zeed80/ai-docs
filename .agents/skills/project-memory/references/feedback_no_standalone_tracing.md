---
name: feedback-no-standalone-tracing
description: Do not develop the CAD tracing path as its own goal — work on it only when it serves «перечертить по чертежу»
metadata: 
  node_type: memory
  type: feedback
  originSessionId: 181516dd-5fc6-444e-9c00-b38fe4f522d5
  modified: 2026-07-26T16:32:24.762Z
---

Trace («Трассировка (вспомогательная)») is not a product line. Do not improve
it for its own sake, and do not let a metric that happens to measure trace
output set the agenda. Work on tracing only when it feeds the production
digitize mode, «Перечертить по чертежу» (`vectorize_method="spec"`).

**Why:** stated by the user 2026-07-26 after a session where three consecutive
commits (skeleton-walk fix, arcs, glyph isolation) landed in the trace path.
Each was a real fix — sheet reproduction went 0.5241 → 0.9973 — and none of it
reaches the user, because the spec branch in `backend/app/tasks/cad_trace.py`
returns before every trace stage. The two pipelines do not touch. Measured over
the preceding 10 days the balance was 31 spec commits to 9 trace ones, so this
was a drift inside one session, not the standing direction.

The drift started innocently: the reproduction metric
(`backend/scripts/eval_reconstruction.py`) measures the TRACE output, a large
bug surfaced there immediately, and each following step was a reasonable
continuation of the last measurement. Watch for that shape — a measurement that
is easy to run pulling effort toward the pipeline it happens to measure.

**How to apply:** before starting CAD geometry work, state which mode consumes
it. If the answer is «трассировка», either connect it to spec first or pick
different work. Trace geometry is worth reviving specifically as a measured
source of dimensions the reader failed to read — geometry by measurement,
labels by reading — but that bridge does not exist yet and is blocked on
telling part strokes from sheet furniture (line weight, silhouette extent and
hatch all failed on detal_126; see
[[project_cad_reproduction_metric_2026_07_26]]).

Related: [[project_digitize_consolidation_2026_07_25]],
[[project_cad_3d_first_2026_07_25]].
