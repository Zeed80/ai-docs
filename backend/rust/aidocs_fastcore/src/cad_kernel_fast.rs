//! High-performance Rust CAD geometry, nominal chain snapping, and 2D constraint
//! solver / Jacobian rank DoF analyzer (`Package R5-CAD`).
//!
//! Uses only Rust `std`, `serde`, and `serde_json` so Docker builds require zero
//! extra crates and stay deterministic across Linux/Python targets.

use serde::{Deserialize, Serialize};
use std::collections::{HashMap, HashSet};

// ── 1. Nominal Dimension-Chain Snapping (cad_views/nominals.py) ─────────────

#[inline]
fn round_to(v: f64, decimals: i32) -> f64 {
    let factor = 10_f64.powi(decimals);
    (v * factor).round() / factor
}

#[inline]
fn sort_unique_f64(mut xs: Vec<f64>) -> Vec<f64> {
    xs.retain(|v| v.is_finite());
    xs.sort_by(|a, b| a.total_cmp(b));
    let mut out: Vec<f64> = Vec::with_capacity(xs.len());
    for v in xs {
        if out.last().map_or(true, |last| *last != v) {
            out.push(v);
        }
    }
    out
}

/// Deterministic Rust port of `cad_views/nominals.py:snap_axis`.
pub fn snap_nominal_axis(
    values: &[f64],
    labels: &[f64],
    tolerance: f64,
    overall: Option<f64>,
    chain: bool,
) -> Vec<(f64, f64)> {
    let min_label = 3.0 * tolerance;
    let positive = sort_unique_f64(
        labels
            .iter()
            .copied()
            .filter(|v| v.is_finite() && *v >= min_label)
            .collect(),
    );
    let pending = sort_unique_f64(
        values
            .iter()
            .copied()
            .filter(|v| v.is_finite())
            .map(|v| round_to(v, 6))
            .collect(),
    );

    let mut snapped: HashMap<u64, f64> = HashMap::new();
    let mut known: Vec<f64> = vec![0.0];

    let key_of = |v: f64| -> u64 {
        let norm = if v == 0.0 { 0.0 } else { v };
        norm.to_bits()
    };

    for &value in &pending {
        if value.abs() <= tolerance {
            snapped.insert(key_of(value), 0.0);
        }
    }

    if let Some(ov) = overall {
        if !pending.is_empty() {
            // Match Python `max(pending, key=abs)`: first element achieving max abs.
            let mut far = pending[0];
            let mut far_abs = far.abs();
            for &v in &pending[1..] {
                let a = v.abs();
                if a > far_abs {
                    far = v;
                    far_abs = a;
                }
            }
            if (far.abs() - ov).abs() <= tolerance {
                let target = if far > 0.0 { ov } else { -ov };
                snapped.insert(key_of(far), target);
                known.push(target);
            }
        }
    }

    let mut changed = true;
    while chain && changed {
        changed = false;
        let mut best_pair: Option<(f64, f64, f64, f64)> = None;
        for &value in &pending {
            if snapped.contains_key(&key_of(value)) {
                continue;
            }
            let mut max_lower: Option<f64> = None;
            let mut min_upper: Option<f64> = None;
            for &k in &known {
                if k <= value && max_lower.map_or(true, |cur| k > cur) {
                    max_lower = Some(k);
                }
                if k >= value && min_upper.map_or(true, |cur| k < cur) {
                    min_upper = Some(k);
                }
            }
            let mut bases = [0.0_f64; 2];
            let mut nb = 0usize;
            if let Some(l) = max_lower {
                bases[nb] = l;
                nb += 1;
            }
            if let Some(u) = min_upper {
                bases[nb] = u;
                nb += 1;
            }
            for &base in &bases[..nb] {
                let reach = (value - base).abs();
                if reach <= tolerance {
                    let pair = (reach, 0.0, value, base);
                    if best_pair.map_or(true, |bp| pair < bp) {
                        best_pair = Some(pair);
                    }
                }
                for &label in &positive {
                    for candidate in [base + label, base - label] {
                        let gap = (candidate - value).abs();
                        if gap <= tolerance {
                            let pair = (reach, gap, value, candidate);
                            if best_pair.map_or(true, |bp| pair < bp) {
                                best_pair = Some(pair);
                            }
                        }
                    }
                }
            }
        }
        if let Some((_reach, _gap, value, candidate)) = best_pair {
            let rounded = round_to(candidate, 4);
            snapped.insert(key_of(value), rounded);
            known.push(rounded);
            changed = true;
        }
    }

    changed = true;
    while changed {
        changed = false;
        for &value in &pending {
            if snapped.contains_key(&key_of(value)) {
                continue;
            }
            let mut best: Option<(f64, f64)> = None;
            for &base in &known {
                for &label in &positive {
                    for candidate in [base + label, base - label] {
                        let gap = (candidate - value).abs();
                        if gap <= tolerance && best.map_or(true, |b| gap < b.0) {
                            best = Some((gap, candidate));
                        }
                    }
                }
            }
            if let Some((_gap, candidate)) = best {
                let rounded = round_to(candidate, 4);
                snapped.insert(key_of(value), rounded);
                known.push(rounded);
                changed = true;
            }
        }
    }

    pending
        .into_iter()
        .filter_map(|v| snapped.get(&key_of(v)).map(|&s| (v, s)))
        .collect()
}

/// Deterministic Rust port of `cad_views/nominals.py:snap_diameter`.
pub fn snap_nominal_diameter(value: f64, diameters: &[f64], share: f64) -> f64 {
    let near: Vec<f64> = diameters
        .iter()
        .copied()
        .filter(|&d| d.is_finite() && (d - value).abs() <= share * d)
        .collect();
    if near.is_empty() {
        return value;
    }
    let whole: Vec<f64> = near
        .iter()
        .copied()
        .filter(|&d| d >= 10.0 && (d - d.round()).abs() <= 1e-6)
        .collect();
    let pool = if !whole.is_empty() && whole.len() < near.len() {
        &whole
    } else {
        &near
    };
    let mut best = pool[0];
    let mut best_gap = (best - value).abs();
    for &d in &pool[1..] {
        let gap = (d - value).abs();
        if gap < best_gap {
            best = d;
            best_gap = gap;
        }
    }
    best
}

// ── 2. Sketch Contour Metrics (closure, signed area, perimeter, self-intersect)

#[derive(Deserialize)]
struct SketchSegmentIn {
    #[serde(default)]
    kind: Option<String>,
    to: serde_json::Value,
    #[serde(default)]
    center: Option<serde_json::Value>,
    #[serde(default)]
    clockwise: Option<bool>,
}

fn parse_point2(val: &serde_json::Value) -> Result<(f64, f64), String> {
    let arr = val
        .as_array()
        .ok_or_else(|| "point must be a 2-element array".to_string())?;
    if arr.len() != 2 {
        return Err("point must have exactly 2 coordinates".to_string());
    }
    let x = arr[0]
        .as_f64()
        .ok_or_else(|| "point[0] must be numeric".to_string())?;
    let y = arr[1]
        .as_f64()
        .ok_or_else(|| "point[1] must be numeric".to_string())?;
    if !x.is_finite() || !y.is_finite() {
        return Err("point coordinates must be finite".to_string());
    }
    Ok((x, y))
}

fn segments_properly_intersect(
    a1: (f64, f64),
    a2: (f64, f64),
    b1: (f64, f64),
    b2: (f64, f64),
) -> bool {
    let cross = |o: (f64, f64), p: (f64, f64), q: (f64, f64)| -> f64 {
        (p.0 - o.0) * (q.1 - o.1) - (p.1 - o.1) * (q.0 - o.0)
    };
    let eps = 1e-7;
    if a1.0.max(a2.0) < b1.0.min(b2.0) - eps
        || b1.0.max(b2.0) < a1.0.min(a2.0) - eps
        || a1.1.max(a2.1) < b1.1.min(b2.1) - eps
        || b1.1.max(b2.1) < a1.1.min(a2.1) - eps
    {
        return false;
    }
    let d1 = cross(a1, a2, b1);
    let d2 = cross(a1, a2, b2);
    let d3 = cross(b1, b2, a1);
    let d4 = cross(b1, b2, a2);
    ((d1 > eps && d2 < -eps) || (d1 < -eps && d2 > eps))
        && ((d3 > eps && d4 < -eps) || (d3 < -eps && d4 > eps))
}

/// Computes `(closure_error_mm, signed_area_mm2, perimeter_mm, has_self_intersection)`.
pub fn sketch_contour_metrics(sketch_json: &str) -> Result<(f64, f64, f64, bool), String> {
    let segs: Vec<SketchSegmentIn> =
        serde_json::from_str(sketch_json).map_err(|e| format!("invalid sketch json: {e}"))?;

    let mut x = 0.0_f64;
    let mut y = 0.0_f64;
    let mut signed_area2 = 0.0_f64;
    let mut perimeter = 0.0_f64;
    let mut chords: Vec<((f64, f64), (f64, f64))> = Vec::with_capacity(segs.len());

    for seg in &segs {
        let (nx, ny) = parse_point2(&seg.to)?;
        signed_area2 += x * ny - nx * y;

        let is_arc = seg.kind.as_deref() == Some("arc");
        let mut step_len = (nx - x).hypot(ny - y);
        if is_arc {
            if let Some(ref c_val) = seg.center {
                if let Ok((cx, cy)) = parse_point2(c_val) {
                    let r = (x - cx).hypot(y - cy);
                    if r > 1e-9 {
                        let a0 = (y - cy).atan2(x - cx);
                        let a1 = (ny - cy).atan2(nx - cx);
                        let cw = seg.clockwise.unwrap_or(false);
                        let mut sweep = if cw { a0 - a1 } else { a1 - a0 };
                        while sweep <= 1e-9 {
                            sweep += std::f64::consts::TAU;
                        }
                        if sweep > std::f64::consts::TAU {
                            sweep = std::f64::consts::TAU;
                        }
                        step_len = r * sweep;
                    }
                }
            }
        }
        perimeter += step_len;
        chords.push(((x, y), (nx, ny)));
        x = nx;
        y = ny;
    }

    let closure_error = x.hypot(y);
    let mut has_self_intersection = false;
    let n = chords.len();
    'outer: for i in 0..n {
        for j in (i + 2)..n {
            // Skip closing edge touching first edge at origin
            if i == 0 && j + 1 == n && closure_error < 1e-3 {
                continue;
            }
            if segments_properly_intersect(chords[i].0, chords[i].1, chords[j].0, chords[j].1) {
                has_self_intersection = true;
                break 'outer;
            }
        }
    }

    Ok((closure_error, 0.5 * signed_area2, perimeter, has_self_intersection))
}

// ── 3. 2D Sketch Constraint Solver (LM) & Jacobian Rank DoF Analyzer ────────

#[derive(Deserialize, Serialize, Clone)]
struct PointIn {
    x: f64,
    y: f64,
}

#[derive(Deserialize, Clone)]
struct EntityIn {
    id: String,
    #[serde(rename = "type")]
    kind: String,
    #[serde(default)]
    p1: Option<PointIn>,
    #[serde(default)]
    p2: Option<PointIn>,
    #[serde(default)]
    center: Option<PointIn>,
    #[serde(default)]
    radius: Option<f64>,
}

#[derive(Deserialize, Clone)]
struct RefIn {
    entity_id: String,
    point: String,
}

#[derive(Deserialize, Clone)]
struct ConstraintIn {
    #[allow(dead_code)]
    id: String,
    kind: String,
    #[serde(default)]
    refs: Vec<RefIn>,
    #[serde(default)]
    entity_ids: Vec<String>,
    #[serde(default)]
    value: Option<f64>,
    #[serde(default)]
    parameter: Option<String>,
    #[serde(default = "default_tol")]
    tolerance: f64,
    #[serde(default = "default_true")]
    enabled: bool,
    #[serde(default)]
    driven: bool,
}

fn default_tol() -> f64 {
    1e-4
}
fn default_true() -> bool {
    true
}

#[derive(Deserialize, Clone)]
struct ParamIn {
    name: String,
    value: f64,
}

#[derive(Serialize)]
struct EntityUpdateOut {
    id: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    p1: Option<PointIn>,
    #[serde(skip_serializing_if = "Option::is_none")]
    p2: Option<PointIn>,
    #[serde(skip_serializing_if = "Option::is_none")]
    center: Option<PointIn>,
    #[serde(skip_serializing_if = "Option::is_none")]
    radius: Option<f64>,
}

#[derive(Serialize)]
struct SolveOut {
    success: bool,
    residual: f64,
    iterations: usize,
    message: String,
    updates: Vec<EntityUpdateOut>,
}

#[derive(Serialize)]
struct DofOut {
    unknowns: usize,
    equations: usize,
    rank: usize,
    dof: usize,
    state: String,
    redundant: bool,
    conflict: bool,
}

enum CompiledConstraint {
    Coincident {
        ax: usize,
        ay: usize,
        bx: usize,
        by: usize,
    },
    Horizontal {
        y1: usize,
        y2: usize,
    },
    Vertical {
        x1: usize,
        x2: usize,
    },
    Parallel {
        a: [usize; 4],
        b: [usize; 4],
    },
    Perpendicular {
        a: [usize; 4],
        b: [usize; 4],
    },
    Angle {
        a: [usize; 4],
        b: [usize; 4],
        wanted: f64,
    },
    Concentric {
        ax: usize,
        ay: usize,
        bx: usize,
        by: usize,
    },
    EqualSeg {
        a: [usize; 4],
        b: [usize; 4],
    },
    EqualCirc {
        ra: usize,
        rb: usize,
    },
    Distance {
        ax: usize,
        ay: usize,
        bx: usize,
        by: usize,
        wanted: f64,
    },
    Radius {
        r: usize,
        wanted: f64,
    },
    Diameter {
        r: usize,
        wanted: f64,
    },
    Malformed,
}

struct VarSystem {
    vars: Vec<(String, String)>,
    values: Vec<f64>,
    compiled: Vec<CompiledConstraint>,
    num_residuals: usize,
}

fn equation_count(kind: &str) -> usize {
    match kind {
        "coincident" | "concentric" => 2,
        _ => 1,
    }
}

fn build_var_system(
    entities: &[EntityIn],
    active: &[&ConstraintIn],
    params: &HashMap<String, f64>,
    only: Option<&HashSet<String>>,
) -> VarSystem {
    let mut vars: Vec<(String, String)> = Vec::new();
    let mut values: Vec<f64> = Vec::new();
    let mut index: HashMap<(String, String), usize> = HashMap::new();

    for e in entities {
        if let Some(filter) = only {
            if !filter.contains(&e.id) {
                continue;
            }
        }
        if e.kind == "segment" {
            if let (Some(p1), Some(p2)) = (&e.p1, &e.p2) {
                let entries = [
                    ("p1.x", p1.x),
                    ("p1.y", p1.y),
                    ("p2.x", p2.x),
                    ("p2.y", p2.y),
                ];
                for (name, val) in entries {
                    let idx = vars.len();
                    vars.push((e.id.clone(), name.to_string()));
                    values.push(val);
                    index.insert((e.id.clone(), name.to_string()), idx);
                }
            }
        } else if e.kind == "circle" || e.kind == "arc" {
            if let (Some(c), Some(r)) = (&e.center, e.radius) {
                let entries = [("center.x", c.x), ("center.y", c.y), ("radius", r)];
                for (name, val) in entries {
                    let idx = vars.len();
                    vars.push((e.id.clone(), name.to_string()));
                    values.push(val);
                    index.insert((e.id.clone(), name.to_string()), idx);
                }
            }
        }
    }

    let get_coord = |eid: &str, name: &str| -> Option<usize> {
        index.get(&(eid.to_string(), name.to_string())).copied()
    };
    let get_pt = |r: &RefIn| -> Option<(usize, usize)> {
        let x = get_coord(&r.entity_id, &format!("{}.x", r.point))?;
        let y = get_coord(&r.entity_id, &format!("{}.y", r.point))?;
        Some((x, y))
    };
    let get_seg = |eid: &str| -> Option<[usize; 4]> {
        Some([
            get_coord(eid, "p1.x")?,
            get_coord(eid, "p1.y")?,
            get_coord(eid, "p2.x")?,
            get_coord(eid, "p2.y")?,
        ])
    };
    let get_circ = |eid: &str| -> Option<[usize; 3]> {
        Some([
            get_coord(eid, "center.x")?,
            get_coord(eid, "center.y")?,
            get_coord(eid, "radius")?,
        ])
    };
    let target_of = |c: &ConstraintIn| -> Option<f64> {
        if let Some(ref p) = c.parameter {
            params.get(p).copied()
        } else {
            c.value
        }
    };

    let mut compiled = Vec::with_capacity(active.len());
    let mut num_residuals = 0usize;

    for c in active {
        let cc = match c.kind.as_str() {
            "coincident" if c.refs.len() == 2 => {
                if let (Some((ax, ay)), Some((bx, by))) = (get_pt(&c.refs[0]), get_pt(&c.refs[1])) {
                    num_residuals += 2;
                    CompiledConstraint::Coincident { ax, ay, bx, by }
                } else {
                    num_residuals += 1;
                    CompiledConstraint::Malformed
                }
            }
            "horizontal" if c.entity_ids.len() == 1 => {
                if let Some(s) = get_seg(&c.entity_ids[0]) {
                    num_residuals += 1;
                    CompiledConstraint::Horizontal { y1: s[1], y2: s[3] }
                } else {
                    num_residuals += 1;
                    CompiledConstraint::Malformed
                }
            }
            "vertical" if c.entity_ids.len() == 1 => {
                if let Some(s) = get_seg(&c.entity_ids[0]) {
                    num_residuals += 1;
                    CompiledConstraint::Vertical { x1: s[0], x2: s[2] }
                } else {
                    num_residuals += 1;
                    CompiledConstraint::Malformed
                }
            }
            "parallel" if c.entity_ids.len() == 2 => {
                if let (Some(a), Some(b)) = (get_seg(&c.entity_ids[0]), get_seg(&c.entity_ids[1])) {
                    num_residuals += 1;
                    CompiledConstraint::Parallel { a, b }
                } else {
                    num_residuals += 1;
                    CompiledConstraint::Malformed
                }
            }
            "perpendicular" if c.entity_ids.len() == 2 => {
                if let (Some(a), Some(b)) = (get_seg(&c.entity_ids[0]), get_seg(&c.entity_ids[1])) {
                    num_residuals += 1;
                    CompiledConstraint::Perpendicular { a, b }
                } else {
                    num_residuals += 1;
                    CompiledConstraint::Malformed
                }
            }
            "angle" if c.entity_ids.len() == 2 => {
                if let (Some(a), Some(b), Some(wanted)) = (
                    get_seg(&c.entity_ids[0]),
                    get_seg(&c.entity_ids[1]),
                    target_of(c),
                ) {
                    num_residuals += 1;
                    CompiledConstraint::Angle { a, b, wanted }
                } else {
                    num_residuals += 1;
                    CompiledConstraint::Malformed
                }
            }
            "concentric" if c.entity_ids.len() == 2 => {
                if let (Some(a), Some(b)) = (get_circ(&c.entity_ids[0]), get_circ(&c.entity_ids[1]))
                {
                    num_residuals += 2;
                    CompiledConstraint::Concentric {
                        ax: a[0],
                        ay: a[1],
                        bx: b[0],
                        by: b[1],
                    }
                } else {
                    num_residuals += 1;
                    CompiledConstraint::Malformed
                }
            }
            "equal" if c.entity_ids.len() == 2 => {
                if let (Some(a), Some(b)) = (get_seg(&c.entity_ids[0]), get_seg(&c.entity_ids[1])) {
                    num_residuals += 1;
                    CompiledConstraint::EqualSeg { a, b }
                } else if let (Some(a), Some(b)) =
                    (get_circ(&c.entity_ids[0]), get_circ(&c.entity_ids[1]))
                {
                    num_residuals += 1;
                    CompiledConstraint::EqualCirc { ra: a[2], rb: b[2] }
                } else {
                    num_residuals += 1;
                    CompiledConstraint::Malformed
                }
            }
            "distance" if c.refs.len() == 2 => {
                if let (Some((ax, ay)), Some((bx, by)), Some(wanted)) =
                    (get_pt(&c.refs[0]), get_pt(&c.refs[1]), target_of(c))
                {
                    num_residuals += 1;
                    CompiledConstraint::Distance {
                        ax,
                        ay,
                        bx,
                        by,
                        wanted,
                    }
                } else {
                    num_residuals += 1;
                    CompiledConstraint::Malformed
                }
            }
            "radius" if c.entity_ids.len() == 1 => {
                if let (Some(circ), Some(wanted)) = (get_circ(&c.entity_ids[0]), target_of(c)) {
                    num_residuals += 1;
                    CompiledConstraint::Radius { r: circ[2], wanted }
                } else {
                    num_residuals += 1;
                    CompiledConstraint::Malformed
                }
            }
            "diameter" if c.entity_ids.len() == 1 => {
                if let (Some(circ), Some(wanted)) = (get_circ(&c.entity_ids[0]), target_of(c)) {
                    num_residuals += 1;
                    CompiledConstraint::Diameter { r: circ[2], wanted }
                } else {
                    num_residuals += 1;
                    CompiledConstraint::Malformed
                }
            }
            _ => {
                num_residuals += 1;
                CompiledConstraint::Malformed
            }
        };
        compiled.push(cc);
    }

    if num_residuals == 0 {
        num_residuals = 1;
    }

    VarSystem {
        vars,
        values,
        compiled,
        num_residuals,
    }
}

fn eval_residuals(sys: &VarSystem, x: &[f64], out: &mut [f64]) {
    let mut k = 0usize;
    for cc in &sys.compiled {
        match *cc {
            CompiledConstraint::Coincident { ax, ay, bx, by } => {
                out[k] = x[ax] - x[bx];
                out[k + 1] = x[ay] - x[by];
                k += 2;
            }
            CompiledConstraint::Horizontal { y1, y2 } => {
                out[k] = x[y2] - x[y1];
                k += 1;
            }
            CompiledConstraint::Vertical { x1, x2 } => {
                out[k] = x[x2] - x[x1];
                k += 1;
            }
            CompiledConstraint::Parallel { a, b } => {
                let ax = x[a[2]] - x[a[0]];
                let ay = x[a[3]] - x[a[1]];
                let bx = x[b[2]] - x[b[0]];
                let by = x[b[3]] - x[b[1]];
                let scale = (ax.hypot(ay) * bx.hypot(by)).max(1e-9);
                out[k] = (ax * by - ay * bx) / scale;
                k += 1;
            }
            CompiledConstraint::Perpendicular { a, b } => {
                let ax = x[a[2]] - x[a[0]];
                let ay = x[a[3]] - x[a[1]];
                let bx = x[b[2]] - x[b[0]];
                let by = x[b[3]] - x[b[1]];
                let scale = (ax.hypot(ay) * bx.hypot(by)).max(1e-9);
                out[k] = (ax * bx + ay * by) / scale;
                k += 1;
            }
            CompiledConstraint::Angle { a, b, wanted } => {
                let ax = x[a[2]] - x[a[0]];
                let ay = x[a[3]] - x[a[1]];
                let bx = x[b[2]] - x[b[0]];
                let by = x[b[3]] - x[b[1]];
                let angle = (ax * by - ay * bx).atan2(ax * bx + ay * by).to_degrees();
                out[k] = (angle - wanted) / 10.0;
                k += 1;
            }
            CompiledConstraint::Concentric { ax, ay, bx, by } => {
                out[k] = x[ax] - x[bx];
                out[k + 1] = x[ay] - x[by];
                k += 2;
            }
            CompiledConstraint::EqualSeg { a, b } => {
                let la = (x[a[2]] - x[a[0]]).hypot(x[a[3]] - x[a[1]]);
                let lb = (x[b[2]] - x[b[0]]).hypot(x[b[3]] - x[b[1]]);
                out[k] = la - lb;
                k += 1;
            }
            CompiledConstraint::EqualCirc { ra, rb } => {
                out[k] = x[ra] - x[rb];
                k += 1;
            }
            CompiledConstraint::Distance {
                ax,
                ay,
                bx,
                by,
                wanted,
            } => {
                out[k] = (x[ax] - x[bx]).hypot(x[ay] - x[by]) - wanted;
                k += 1;
            }
            CompiledConstraint::Radius { r, wanted } => {
                out[k] = x[r] - wanted;
                k += 1;
            }
            CompiledConstraint::Diameter { r, wanted } => {
                out[k] = x[r] * 2.0 - wanted;
                k += 1;
            }
            CompiledConstraint::Malformed => {
                out[k] = 1e6;
                k += 1;
            }
        }
    }
    if k == 0 && !out.is_empty() {
        out[0] = 0.0;
    }
}

/// Solve dense symmetric positive-definite linear system `A * dx = b` using
/// Cholesky / Gaussian elimination with partial pivoting.
fn solve_linear_system(mut a: Vec<f64>, mut b: Vec<f64>, n: usize) -> Option<Vec<f64>> {
    for col in 0..n {
        let mut pivot_row = col;
        let mut pivot_val = a[col * n + col].abs();
        for row in (col + 1)..n {
            let v = a[row * n + col].abs();
            if v > pivot_val {
                pivot_val = v;
                pivot_row = row;
            }
        }
        if !pivot_val.is_finite() || pivot_val < 1e-18 {
            return None;
        }
        if pivot_row != col {
            for k in col..n {
                a.swap(col * n + k, pivot_row * n + k);
            }
            b.swap(col, pivot_row);
        }
        let diag = a[col * n + col];
        for row in (col + 1)..n {
            let factor = a[row * n + col] / diag;
            if factor == 0.0 {
                continue;
            }
            for k in (col + 1)..n {
                a[row * n + k] -= factor * a[col * n + k];
            }
            b[row] -= factor * b[col];
        }
    }
    let mut x = vec![0.0_f64; n];
    for i in (0..n).rev() {
        let mut sum = b[i];
        for k in (i + 1)..n {
            sum -= a[i * n + k] * x[k];
        }
        let diag = a[i * n + i];
        if !diag.is_finite() || diag.abs() < 1e-18 {
            return None;
        }
        x[i] = sum / diag;
    }
    Some(x)
}

/// Compute numerical matrix rank via Gaussian elimination with complete pivoting.
/// Calibrated to match `numpy.linalg.matrix_rank(jac, tol=1e-6)`.
fn matrix_rank_complete_pivot(mut mat: Vec<f64>, rows: usize, cols: usize, tol: f64) -> usize {
    if rows == 0 || cols == 0 {
        return 0;
    }
    let k_max = rows.min(cols);
    let mut rank = 0usize;
    for k in 0..k_max {
        let mut max_val = 0.0_f64;
        let mut piv_r = k;
        let mut piv_c = k;
        for r in k..rows {
            for c in k..cols {
                let v = mat[r * cols + c].abs();
                if v > max_val {
                    max_val = v;
                    piv_r = r;
                    piv_c = c;
                }
            }
        }
        if !max_val.is_finite() || max_val <= tol {
            break;
        }
        if piv_r != k {
            for c in k..cols {
                mat.swap(k * cols + c, piv_r * cols + c);
            }
        }
        if piv_c != k {
            for r in k..rows {
                mat.swap(r * cols + k, r * cols + piv_c);
            }
        }
        let diag = mat[k * cols + k];
        for r in (k + 1)..rows {
            let factor = mat[r * cols + k] / diag;
            if factor == 0.0 {
                continue;
            }
            for c in (k + 1)..cols {
                mat[r * cols + c] -= factor * mat[k * cols + c];
            }
        }
        rank += 1;
    }
    rank
}

/// Evaluate whether any enabled, non-driven constraint is currently violated.
fn has_constraint_conflict(
    entities: &[EntityIn],
    constraints: &[ConstraintIn],
    params: &HashMap<String, f64>,
) -> bool {
    let by_id: HashMap<&str, &EntityIn> = entities.iter().map(|e| (e.id.as_str(), e)).collect();
    let get_pt = |r: &RefIn| -> Option<(f64, f64)> {
        let e = by_id.get(r.entity_id.as_str())?;
        match r.point.as_str() {
            "p1" => e.p1.as_ref().map(|p| (p.x, p.y)),
            "p2" => e.p2.as_ref().map(|p| (p.x, p.y)),
            "center" => e.center.as_ref().map(|p| (p.x, p.y)),
            _ => None,
        }
    };
    let seg_len = |e: &EntityIn| -> Option<(f64, f64, f64)> {
        if e.kind != "segment" {
            return None;
        }
        let (p1, p2) = (e.p1.as_ref()?, e.p2.as_ref()?);
        let dx = p2.x - p1.x;
        let dy = p2.y - p1.y;
        Some((dx, dy, dx.hypot(dy)))
    };
    for c in constraints {
        if !c.enabled || c.driven {
            continue;
        }
        let target = if let Some(ref p) = c.parameter {
            match params.get(p) {
                Some(&v) => Some(v),
                None => return true,
            }
        } else {
            c.value
        };
        let residual: Option<f64> = match c.kind.as_str() {
            "coincident" if c.refs.len() == 2 => {
                match (get_pt(&c.refs[0]), get_pt(&c.refs[1])) {
                    (Some(a), Some(b)) => Some((a.0 - b.0).hypot(a.1 - b.1)),
                    _ => None,
                }
            }
            "horizontal" | "vertical" if c.entity_ids.len() == 1 => {
                by_id.get(c.entity_ids[0].as_str()).and_then(|e| {
                    let (dx, dy, _) = seg_len(e)?;
                    Some(if c.kind == "horizontal" {
                        dy.abs()
                    } else {
                        dx.abs()
                    })
                })
            }
            "parallel" | "perpendicular" if c.entity_ids.len() == 2 => {
                match (
                    by_id.get(c.entity_ids[0].as_str()).and_then(|e| seg_len(e)),
                    by_id.get(c.entity_ids[1].as_str()).and_then(|e| seg_len(e)),
                ) {
                    (Some((ax, ay, la)), Some((bx, by, lb))) => {
                        let denom = (la * lb).max(1e-12);
                        let val = if c.kind == "parallel" {
                            ((ax * by - ay * bx) / denom).abs()
                        } else {
                            ((ax * bx + ay * by) / denom).abs()
                        };
                        Some(val)
                    }
                    _ => None,
                }
            }
            "concentric" if c.entity_ids.len() == 2 => {
                match (
                    by_id.get(c.entity_ids[0].as_str()),
                    by_id.get(c.entity_ids[1].as_str()),
                ) {
                    (Some(a), Some(b))
                        if (a.kind == "circle" || a.kind == "arc")
                            && (b.kind == "circle" || b.kind == "arc") =>
                    {
                        match (&a.center, &b.center) {
                            (Some(ca), Some(cb)) => Some((ca.x - cb.x).hypot(ca.y - cb.y)),
                            _ => None,
                        }
                    }
                    _ => None,
                }
            }
            "equal" if c.entity_ids.len() == 2 => {
                match (
                    by_id.get(c.entity_ids[0].as_str()),
                    by_id.get(c.entity_ids[1].as_str()),
                ) {
                    (Some(a), Some(b)) if a.kind == "segment" && b.kind == "segment" => {
                        match (seg_len(a), seg_len(b)) {
                            (Some((_, _, la)), Some((_, _, lb))) => Some((la - lb).abs()),
                            _ => None,
                        }
                    }
                    (Some(a), Some(b))
                        if (a.kind == "circle" || a.kind == "arc")
                            && (b.kind == "circle" || b.kind == "arc") =>
                    {
                        match (a.radius, b.radius) {
                            (Some(ra), Some(rb)) => Some((ra - rb).abs()),
                            _ => None,
                        }
                    }
                    _ => None,
                }
            }
            "distance" if c.refs.len() == 2 => match (get_pt(&c.refs[0]), get_pt(&c.refs[1]), target)
            {
                (Some(a), Some(b), Some(t)) => Some(((a.0 - b.0).hypot(a.1 - b.1) - t).abs()),
                _ => None,
            },
            "radius" | "diameter" if c.entity_ids.len() == 1 => {
                match (by_id.get(c.entity_ids[0].as_str()), target) {
                    (Some(e), Some(t)) if e.kind == "circle" || e.kind == "arc" => {
                        e.radius.map(|r| {
                            let actual = if c.kind == "radius" { r } else { r * 2.0 };
                            (actual - t).abs()
                        })
                    }
                    _ => None,
                }
            }
            "angle" if c.entity_ids.len() == 2 => {
                match (
                    by_id.get(c.entity_ids[0].as_str()).and_then(|e| seg_len(e)),
                    by_id.get(c.entity_ids[1].as_str()).and_then(|e| seg_len(e)),
                    target,
                ) {
                    (Some((ax, ay, _)), Some((bx, by, _)), Some(t)) => {
                        let ang = (ax * by - ay * bx)
                            .atan2(ax * bx + ay * by)
                            .to_degrees()
                            .abs();
                        Some((ang - t).abs())
                    }
                    _ => None,
                }
            }
            _ => None,
        };
        match residual {
            Some(r) if r <= c.tolerance => {}
            _ => return true,
        }
    }
    false
}

/// Fast Rust Levenberg-Marquardt 2D sketch constraint solver.
pub fn solve_sketch_constraints_json(
    entities_json: &str,
    constraints_json: &str,
    parameters_json: &str,
    max_nfev: usize,
) -> Result<String, String> {
    let entities: Vec<EntityIn> =
        serde_json::from_str(entities_json).map_err(|e| format!("entities json: {e}"))?;
    let constraints: Vec<ConstraintIn> =
        serde_json::from_str(constraints_json).map_err(|e| format!("constraints json: {e}"))?;
    let params_list: Vec<ParamIn> =
        serde_json::from_str(parameters_json).map_err(|e| format!("parameters json: {e}"))?;
    let params: HashMap<String, f64> = params_list.into_iter().map(|p| (p.name, p.value)).collect();

    let active: Vec<&ConstraintIn> = constraints
        .iter()
        .filter(|c| c.enabled && !c.driven)
        .collect();
    if active.is_empty() {
        let out = SolveOut {
            success: true,
            residual: 0.0,
            iterations: 0,
            message: "Ограничения отсутствуют".to_string(),
            updates: Vec::new(),
        };
        return serde_json::to_string(&out).map_err(|e| e.to_string());
    }

    let sys = build_var_system(&entities, &active, &params, None);
    let n = sys.values.len();
    let m = sys.num_residuals;
    if n == 0 {
        let out = SolveOut {
            success: false,
            residual: f64::INFINITY,
            iterations: 0,
            message: "Нет редактируемой геометрии для ограничений".to_string(),
            updates: Vec::new(),
        };
        return serde_json::to_string(&out).map_err(|e| e.to_string());
    }

    let mut x = sys.values.clone();
    let mut r = vec![0.0_f64; m];
    eval_residuals(&sys, &x, &mut r);
    let mut cost: f64 = 0.5 * r.iter().map(|v| v * v).sum::<f64>();
    let mut nfev = 1usize;
    let mut lambda = 1e-3_f64;
    let mut jac = vec![0.0_f64; m * n];
    let mut r_tmp = vec![0.0_f64; m];
    let mut x_trial = vec![0.0_f64; n];
    let mut converged = cost < 1e-20;

    let max_iters = max_nfev.max(1);
    for _iter in 0..max_iters {
        if nfev >= max_nfev {
            break;
        }
        let max_r = r.iter().map(|v| v.abs()).fold(0.0_f64, f64::max);
        if max_r <= 1e-10 {
            converged = true;
            break;
        }

        // Finite-difference Jacobian
        for j in 0..n {
            let h = 1e-7 * x[j].abs().max(1.0);
            let orig = x[j];
            x[j] = orig + h;
            eval_residuals(&sys, &x, &mut r_tmp);
            x[j] = orig;
            for i in 0..m {
                jac[i * n + j] = (r_tmp[i] - r[i]) / h;
            }
        }
        nfev += 1;

        // Normal equations: A = J^T J, g = -J^T r
        let mut jtj = vec![0.0_f64; n * n];
        let mut g = vec![0.0_f64; n];
        for i in 0..m {
            let row = &jac[i * n..(i + 1) * n];
            let ri = r[i];
            for j in 0..n {
                let jij = row[j];
                if jij == 0.0 {
                    continue;
                }
                g[j] -= jij * ri;
                for k in j..n {
                    jtj[j * n + k] += jij * row[k];
                }
            }
        }
        for j in 0..n {
            for k in 0..j {
                jtj[j * n + k] = jtj[k * n + j];
            }
        }

        let g_inf = g.iter().map(|v| v.abs()).fold(0.0_f64, f64::max);
        if g_inf <= 1e-12 {
            converged = true;
            break;
        }

        let mut accepted = false;
        for _attempt in 0..10 {
            let mut a = jtj.clone();
            for j in 0..n {
                let d = a[j * n + j].max(1.0);
                a[j * n + j] += lambda * d;
            }
            if let Some(dx) = solve_linear_system(a, g.clone(), n) {
                let step_norm = dx.iter().map(|v| v.abs()).fold(0.0_f64, f64::max);
                for j in 0..n {
                    x_trial[j] = x[j] + dx[j];
                }
                eval_residuals(&sys, &x_trial, &mut r_tmp);
                nfev += 1;
                let trial_cost = 0.5 * r_tmp.iter().map(|v| v * v).sum::<f64>();
                if trial_cost.is_finite() && trial_cost < cost {
                    let rel_improve = (cost - trial_cost) / cost.max(1e-15);
                    x.copy_from_slice(&x_trial);
                    r.copy_from_slice(&r_tmp);
                    cost = trial_cost;
                    lambda = (lambda * 0.3).max(1e-12);
                    accepted = true;
                    if step_norm <= 1e-10 || rel_improve <= 1e-12 {
                        converged = true;
                    }
                    break;
                }
            }
            lambda = (lambda * 5.0).min(1e12);
            if nfev >= max_nfev {
                break;
            }
        }

        if converged || !accepted {
            break;
        }
    }

    // Assemble per-entity updates
    let mut entity_map: HashMap<String, EntityUpdateOut> = HashMap::new();
    for ((eid, var_name), &val) in sys.vars.iter().zip(x.iter()) {
        let entry = entity_map.entry(eid.clone()).or_insert_with(|| EntityUpdateOut {
            id: eid.clone(),
            p1: None,
            p2: None,
            center: None,
            radius: None,
        });
        match var_name.as_str() {
            "p1.x" => entry.p1.get_or_insert(PointIn { x: 0.0, y: 0.0 }).x = val,
            "p1.y" => entry.p1.get_or_insert(PointIn { x: 0.0, y: 0.0 }).y = val,
            "p2.x" => entry.p2.get_or_insert(PointIn { x: 0.0, y: 0.0 }).x = val,
            "p2.y" => entry.p2.get_or_insert(PointIn { x: 0.0, y: 0.0 }).y = val,
            "center.x" => entry.center.get_or_insert(PointIn { x: 0.0, y: 0.0 }).x = val,
            "center.y" => entry.center.get_or_insert(PointIn { x: 0.0, y: 0.0 }).y = val,
            "radius" => entry.radius = Some(val.max(1e-9)),
            _ => {}
        }
    }

    let max_res = r.iter().map(|v| v.abs()).fold(0.0_f64, f64::max);
    let out = SolveOut {
        success: converged || max_res <= 1e-6,
        residual: max_res,
        iterations: nfev,
        message: if converged || max_res <= 1e-6 {
            "rust-lm: converged".to_string()
        } else {
            "rust-lm: max iterations reached".to_string()
        },
        updates: entity_map.into_values().collect(),
    };
    serde_json::to_string(&out).map_err(|e| e.to_string())
}

/// Fast Rust Jacobian-rank DoF analyzer (`cad_ir/constraints.py:analyze_constraints`).
pub fn analyze_sketch_constraints_json(
    entities_json: &str,
    constraints_json: &str,
    parameters_json: &str,
) -> Result<String, String> {
    let entities: Vec<EntityIn> =
        serde_json::from_str(entities_json).map_err(|e| format!("entities json: {e}"))?;
    let constraints: Vec<ConstraintIn> =
        serde_json::from_str(constraints_json).map_err(|e| format!("constraints json: {e}"))?;
    let params_list: Vec<ParamIn> =
        serde_json::from_str(parameters_json).map_err(|e| format!("parameters json: {e}"))?;
    let params: HashMap<String, f64> = params_list.into_iter().map(|p| (p.name, p.value)).collect();

    let active: Vec<&ConstraintIn> = constraints
        .iter()
        .filter(|c| c.enabled && !c.driven)
        .collect();
    let mut involved: HashSet<String> = HashSet::new();
    for c in &active {
        for eid in &c.entity_ids {
            involved.insert(eid.clone());
        }
        for r in &c.refs {
            involved.insert(r.entity_id.clone());
        }
    }
    if active.is_empty() || involved.is_empty() {
        let out = DofOut {
            unknowns: 0,
            equations: 0,
            rank: 0,
            dof: 0,
            state: "unconstrained".to_string(),
            redundant: false,
            conflict: false,
        };
        return serde_json::to_string(&out).map_err(|e| e.to_string());
    }

    let sys = build_var_system(&entities, &active, &params, Some(&involved));
    let unknowns = sys.values.len();
    let equations: usize = active.iter().map(|c| equation_count(&c.kind)).sum();
    let conflict = has_constraint_conflict(&entities, &constraints, &params);

    let rank = if unknowns > 0 {
        let m = sys.num_residuals;
        let mut x = sys.values.clone();
        let mut r0 = vec![0.0_f64; m];
        let mut rp = vec![0.0_f64; m];
        eval_residuals(&sys, &x, &mut r0);
        let eps = 1e-6_f64;
        let mut jac = vec![0.0_f64; m * unknowns];
        for j in 0..unknowns {
            let orig = x[j];
            x[j] = orig + eps;
            eval_residuals(&sys, &x, &mut rp);
            x[j] = orig;
            for i in 0..m {
                jac[i * unknowns + j] = (rp[i] - r0[i]) / eps;
            }
        }
        matrix_rank_complete_pivot(jac, m, unknowns, 1e-6)
    } else {
        0
    };

    let dof = unknowns.saturating_sub(rank);
    let redundant = rank < equations;
    let state = if dof > 0 {
        "under_constrained"
    } else if redundant {
        "over_constrained"
    } else {
        "well_constrained"
    };

    let out = DofOut {
        unknowns,
        equations,
        rank,
        dof,
        state: state.to_string(),
        redundant,
        conflict,
    };
    serde_json::to_string(&out).map_err(|e| e.to_string())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_snap_nominal_axis_chain_and_diameter() {
        let snapped = snap_nominal_axis(
            &[0.1, 20.2, 50.15, 114.9],
            &[20.0, 30.0, 65.0, 115.0],
            0.5,
            Some(115.0),
            true,
        );
        let map: HashMap<i64, f64> = snapped
            .into_iter()
            .map(|(k, v)| ((k * 100.0).round() as i64, v))
            .collect();
        assert_eq!(map.get(&10), Some(&0.0));
        assert_eq!(map.get(&2020), Some(&20.0));
        assert_eq!(map.get(&5015), Some(&50.0));
        assert_eq!(map.get(&11490), Some(&115.0));

        // Whole-mm GOST 6636 preference over groove bottom 49.5
        assert_eq!(snap_nominal_diameter(49.8, &[49.5, 50.0], 0.03), 50.0);
        assert_eq!(snap_nominal_diameter(24.6, &[24.5, 25.0], 0.03), 25.0);
    }

    #[test]
    fn test_sketch_contour_metrics() {
        let rect = r#"[{"kind":"line","to":[100,0]},{"kind":"line","to":[100,50]},{"kind":"line","to":[0,50]},{"kind":"line","to":[0,0]}]"#;
        let (closure, area, perim, self_x) = sketch_contour_metrics(rect).unwrap();
        assert!(closure < 1e-9);
        assert!((area - 5000.0).abs() < 1e-6);
        assert!((perim - 300.0).abs() < 1e-6);
        assert!(!self_x);

        let bowtie = r#"[{"kind":"line","to":[10,0]},{"kind":"line","to":[0,10]},{"kind":"line","to":[10,10]},{"kind":"line","to":[0,0]}]"#;
        let (_, _, _, bowtie_x) = sketch_contour_metrics(bowtie).unwrap();
        assert!(bowtie_x);
    }

    #[test]
    fn test_solve_and_analyze_constraints() {
        let entities = r#"[
            {"id":"s1","type":"segment","p1":{"x":0,"y":0},"p2":{"x":98.5,"y":2.0}},
            {"id":"c1","type":"circle","center":{"x":50,"y":50},"radius":11.3}
        ]"#;
        let constraints = r#"[
            {"id":"k1","kind":"horizontal","entity_ids":["s1"],"tolerance":0.001,"enabled":true},
            {"id":"k2","kind":"distance","refs":[{"entity_id":"s1","point":"p1"},{"entity_id":"s1","point":"p2"}],"value":100.0,"tolerance":0.001,"enabled":true},
            {"id":"k3","kind":"diameter","entity_ids":["c1"],"value":24.0,"tolerance":0.001,"enabled":true}
        ]"#;
        let solved_str = solve_sketch_constraints_json(entities, constraints, "[]", 200).unwrap();
        let solved: serde_json::Value = serde_json::from_str(&solved_str).unwrap();
        assert_eq!(solved["success"].as_bool(), Some(true));
        assert!(solved["residual"].as_f64().unwrap() < 1e-6);

        let dof_str = analyze_sketch_constraints_json(entities, constraints, "[]").unwrap();
        let dof: serde_json::Value = serde_json::from_str(&dof_str).unwrap();
        assert_eq!(dof["unknowns"].as_u64(), Some(7));
        assert_eq!(dof["equations"].as_u64(), Some(3));
        assert_eq!(dof["rank"].as_u64(), Some(3));
        assert_eq!(dof["dof"].as_u64(), Some(4));
        assert_eq!(dof["state"].as_str(), Some("under_constrained"));
    }
}
