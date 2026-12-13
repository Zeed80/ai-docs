//! Browser-side 2D CAD spatial index, O(1) snapping, box-selection, frustum culling,
//! and adaptive arc/circle/segment tessellation compiled to `wasm32-unknown-unknown`.
//!
//! Zero external crate dependencies and zero JSON serialization on pointer-move /
//! viewport-render hot paths: JS communicates via flat linear-memory typed arrays.

use std::cell::RefCell;
use std::collections::HashMap;
use std::f64::consts::PI;

#[derive(Clone, Copy)]
struct EntityBox {
    entity_idx: u32,
    layer_id: u8,
    x0: f64,
    y0: f64,
    x1: f64,
    y1: f64,
}

#[derive(Clone, Copy)]
struct Segment {
    entity_idx: u32,
    layer_id: u8,
    x1: f64,
    y1: f64,
    x2: f64,
    y2: f64,
}

#[derive(Clone, Copy)]
struct CircleArc {
    entity_idx: u32,
    layer_id: u8,
    cx: f64,
    cy: f64,
    r: f64,
    start_rad: f64,
    end_rad: f64,
    is_arc: bool,
}

#[derive(Clone, Copy)]
struct SnapVertex {
    x: f64,
    y: f64,
    /// 1 = endpoint/vertex, 2 = midpoint, 3 = center
    kind: u8,
}

struct CadScene {
    entities: Vec<EntityBox>,
    segments: Vec<Segment>,
    circles: Vec<CircleArc>,
    vertices: Vec<SnapVertex>,

    cell_size: f64,
    min_x: f64,
    min_y: f64,
    max_x: f64,
    max_y: f64,

    // Uniform spatial hash buckets keyed by packed (cx: i32, cy: i32)
    entity_grid: HashMap<i64, Vec<u32>>,
    segment_grid: HashMap<i64, Vec<u32>>,
    vertex_grid: HashMap<i64, Vec<u32>>,

    // Reusable generation stamp buffers (zero per-query heap churn)
    entity_stamp: Vec<u32>,
    segment_stamp: Vec<u32>,
    generation: u32,

    // Reusable output buffers read directly by JS TypedArray views
    out_f64: [f64; 4],
    out_u32: Vec<u32>,
    out_f32: Vec<f32>,
    local_seg_scratch: Vec<u32>,
}

impl CadScene {
    fn new() -> Self {
        Self {
            entities: Vec::new(),
            segments: Vec::new(),
            circles: Vec::new(),
            vertices: Vec::new(),
            cell_size: 64.0,
            min_x: 0.0,
            min_y: 0.0,
            max_x: 0.0,
            max_y: 0.0,
            entity_grid: HashMap::new(),
            segment_grid: HashMap::new(),
            vertex_grid: HashMap::new(),
            entity_stamp: Vec::new(),
            segment_stamp: Vec::new(),
            generation: 1,
            out_f64: [0.0; 4],
            out_u32: Vec::new(),
            out_f32: Vec::new(),
            local_seg_scratch: Vec::new(),
        }
    }

    fn clear(&mut self) {
        self.entities.clear();
        self.segments.clear();
        self.circles.clear();
        self.vertices.clear();
        self.entity_grid.clear();
        self.segment_grid.clear();
        self.vertex_grid.clear();
        self.out_u32.clear();
        self.out_f32.clear();
    }

    fn reserve(&mut self, n: usize) {
        self.entities.reserve(n);
        self.segments.reserve(n);
        self.vertices.reserve(n * 2);
    }

    #[inline]
    fn next_gen(&mut self) -> u32 {
        self.generation = self.generation.wrapping_add(1);
        if self.generation == 0 {
            self.entity_stamp.fill(0);
            self.segment_stamp.fill(0);
            self.generation = 1;
        }
        self.generation
    }

    #[inline]
    fn pack_cell(cx: i32, cy: i32) -> i64 {
        ((cx as i64) << 32) | ((cy as u32) as i64)
    }

    #[inline]
    fn coord_to_cell(&self, v: f64) -> i32 {
        (v / self.cell_size).floor().clamp(-1_000_000.0, 1_000_000.0) as i32
    }

    fn finalize(&mut self) -> u32 {
        self.entity_grid.clear();
        self.segment_grid.clear();
        self.vertex_grid.clear();

        if self.entities.is_empty() {
            self.min_x = 0.0;
            self.min_y = 0.0;
            self.max_x = 0.0;
            self.max_y = 0.0;
            self.cell_size = 64.0;
            return 0;
        }

        let mut min_x = f64::INFINITY;
        let mut min_y = f64::INFINITY;
        let mut max_x = f64::NEG_INFINITY;
        let mut max_y = f64::NEG_INFINITY;
        for e in &self.entities {
            if e.x0 < min_x {
                min_x = e.x0;
            }
            if e.y0 < min_y {
                min_y = e.y0;
            }
            if e.x1 > max_x {
                max_x = e.x1;
            }
            if e.y1 > max_y {
                max_y = e.y1;
            }
        }
        self.min_x = min_x;
        self.min_y = min_y;
        self.max_x = max_x;
        self.max_y = max_y;

        let span = (max_x - min_x).hypot(max_y - min_y).max(64.0);
        let target_cells = (self.entities.len() as f64).sqrt().clamp(8.0, 128.0);
        self.cell_size = (span / target_cells).clamp(24.0, 512.0);

        let max_entity_idx = self
            .entities
            .iter()
            .map(|e| e.entity_idx as usize)
            .max()
            .unwrap_or(0);
        if self.entity_stamp.len() <= max_entity_idx {
            self.entity_stamp.resize(max_entity_idx + 1, 0);
        }
        if self.segment_stamp.len() < self.segments.len() {
            self.segment_stamp.resize(self.segments.len(), 0);
        }

        // Index entity AABBs
        for (i, e) in self.entities.iter().enumerate() {
            let cx0 = self.coord_to_cell(e.x0);
            let cy0 = self.coord_to_cell(e.y0);
            let cx1 = self.coord_to_cell(e.x1);
            let cy1 = self.coord_to_cell(e.y1);
            // Guard huge entities spanning thousands of cells
            let span_cells = ((cx1 - cx0 + 1) as i64) * ((cy1 - cy0 + 1) as i64);
            if span_cells <= 256 {
                for cy in cy0..=cy1 {
                    for cx in cx0..=cx1 {
                        self.entity_grid
                            .entry(Self::pack_cell(cx, cy))
                            .or_default()
                            .push(i as u32);
                    }
                }
            } else {
                // Clamp insertion to coarse perimeter cells; fallback scan handles giant entities
                self.entity_grid
                    .entry(Self::pack_cell(cx0, cy0))
                    .or_default()
                    .push(i as u32);
            }
        }

        // Index segments into grid for O(1) local intersection lookup
        for (i, s) in self.segments.iter().enumerate() {
            let cx0 = self.coord_to_cell(s.x1.min(s.x2));
            let cy0 = self.coord_to_cell(s.y1.min(s.y2));
            let cx1 = self.coord_to_cell(s.x1.max(s.x2));
            let cy1 = self.coord_to_cell(s.y1.max(s.y2));
            let span_cells = ((cx1 - cx0 + 1) as i64) * ((cy1 - cy0 + 1) as i64);
            if span_cells <= 256 {
                for cy in cy0..=cy1 {
                    for cx in cx0..=cx1 {
                        self.segment_grid
                            .entry(Self::pack_cell(cx, cy))
                            .or_default()
                            .push(i as u32);
                    }
                }
            }
        }

        // Index snap vertices
        for (i, v) in self.vertices.iter().enumerate() {
            let cx = self.coord_to_cell(v.x);
            let cy = self.coord_to_cell(v.y);
            self.vertex_grid
                .entry(Self::pack_cell(cx, cy))
                .or_default()
                .push(i as u32);
        }

        self.entities.len() as u32
    }

    fn snap(
        &mut self,
        raw_x: f64,
        raw_y: f64,
        anchor_x: f64,
        anchor_y: f64,
        has_anchor: bool,
        tol_px: f64,
        osnap: bool,
        ortho: bool,
    ) -> u32 {
        let mut x = raw_x;
        let mut y = raw_y;
        let mut hard_ortho_horiz = false;
        if ortho && has_anchor {
            if (x - anchor_x).abs() >= (y - anchor_y).abs() {
                y = anchor_y;
                hard_ortho_horiz = true;
            } else {
                x = anchor_x;
            }
        }

        let mut best_x = x;
        let mut best_y = y;
        let mut best_d = tol_px;
        let mut best_kind: u8 = 0;

        if osnap {
            let cx0 = self.coord_to_cell(x - tol_px);
            let cy0 = self.coord_to_cell(y - tol_px);
            let cx1 = self.coord_to_cell(x + tol_px);
            let cy1 = self.coord_to_cell(y + tol_px);

            // 1. Local vertices (endpoints, midpoints, circle/arc centers)
            for cy in cy0..=cy1 {
                for cx in cx0..=cx1 {
                    if let Some(bucket) = self.vertex_grid.get(&Self::pack_cell(cx, cy)) {
                        for &v_idx in bucket {
                            let v = self.vertices[v_idx as usize];
                            let d = (v.x - x).hypot(v.y - y);
                            if d < best_d {
                                best_d = d;
                                best_x = v.x;
                                best_y = v.y;
                                best_kind = v.kind;
                            }
                        }
                    }
                }
            }

            // 2. Local segment-segment intersections (O(k^2) inside cursor neighborhood, NOT O(N^2))
            let gen = self.next_gen();
            self.local_seg_scratch.clear();
            for cy in cy0..=cy1 {
                for cx in cx0..=cx1 {
                    if let Some(bucket) = self.segment_grid.get(&Self::pack_cell(cx, cy)) {
                        for &s_idx in bucket {
                            let idx = s_idx as usize;
                            if self.segment_stamp[idx] != gen {
                                self.segment_stamp[idx] = gen;
                                self.local_seg_scratch.push(s_idx);
                            }
                        }
                    }
                }
            }
            let local_n = self.local_seg_scratch.len().min(64);
            for i in 0..local_n {
                let a = self.segments[self.local_seg_scratch[i] as usize];
                for j in (i + 1)..local_n {
                    let b = self.segments[self.local_seg_scratch[j] as usize];
                    if let Some((ix, iy)) =
                        segment_intersection(a.x1, a.y1, a.x2, a.y2, b.x1, b.y1, b.x2, b.y2)
                    {
                        let d = (ix - x).hypot(iy - y);
                        if d < best_d {
                            best_d = d;
                            best_x = ix;
                            best_y = iy;
                            best_kind = 4; // intersection
                        }
                    }
                }
            }

            // 3. External tangent points from anchor to circles/arcs
            if has_anchor {
                for c in &self.circles {
                    if c.r <= 0.0 {
                        continue;
                    }
                    // Quick bounding reject: cursor must be within r + tol_px of center
                    let dc = (c.cx - x).hypot(c.cy - y);
                    if (dc - c.r).abs() > tol_px {
                        continue;
                    }
                    let dx = anchor_x - c.cx;
                    let dy = anchor_y - c.cy;
                    let d = dx.hypot(dy);
                    if d <= c.r + 1e-6 {
                        continue;
                    }
                    let alpha = dy.atan2(dx);
                    let phi = (c.r / d).clamp(-1.0, 1.0).acos();
                    for sign in [1.0_f64, -1.0_f64] {
                        let tx = c.cx + c.r * (alpha + sign * phi).cos();
                        let ty = c.cy + c.r * (alpha + sign * phi).sin();
                        let td = (tx - x).hypot(ty - y);
                        if td < best_d {
                            best_d = td;
                            best_x = tx;
                            best_y = ty;
                            best_kind = 5; // tangent
                        }
                    }
                }
            }
        }

        if best_kind != 0 {
            if ortho && has_anchor {
                if hard_ortho_horiz {
                    best_y = anchor_y;
                } else {
                    best_x = anchor_x;
                }
            }
            self.out_f64[0] = best_x;
            self.out_f64[1] = best_y;
            self.out_f64[2] = best_kind as f64;
            return best_kind as u32;
        }

        // 4. Soft ortho snap (~4 deg) when not in hard ortho
        if has_anchor && !ortho {
            let dx = x - anchor_x;
            let dy = y - anchor_y;
            if dx.abs() > 8.0 && dy.atan2(dx).abs() < 0.07 {
                self.out_f64[0] = x;
                self.out_f64[1] = anchor_y;
                self.out_f64[2] = 6.0;
                return 6;
            }
            if dy.abs() > 8.0 && dx.atan2(dy).abs() < 0.07 {
                self.out_f64[0] = anchor_x;
                self.out_f64[1] = y;
                self.out_f64[2] = 6.0;
                return 6;
            }
        }

        self.out_f64[0] = x;
        self.out_f64[1] = y;
        self.out_f64[2] = if ortho && has_anchor { 6.0 } else { 0.0 };
        if ortho && has_anchor { 6 } else { 0 }
    }

    fn select_rect(&mut self, x0: f64, y0: f64, x1: f64, y1: f64, crossing: bool) -> u32 {
        let rx0 = x0.min(x1);
        let ry0 = y0.min(y1);
        let rx1 = x0.max(x1);
        let ry1 = y0.max(y1);
        self.out_u32.clear();

        let cx0 = self.coord_to_cell(rx0);
        let cy0 = self.coord_to_cell(ry0);
        let cx1 = self.coord_to_cell(rx1);
        let cy1 = self.coord_to_cell(ry1);
        let cell_count = ((cx1 - cx0 + 1) as i64) * ((cy1 - cy0 + 1) as i64);

        if cell_count > 512 || self.entities.len() < 128 {
            for e in &self.entities {
                let inside = e.x0 >= rx0 && e.x1 <= rx1 && e.y0 >= ry0 && e.y1 <= ry1;
                let intersects = e.x1 >= rx0 && e.x0 <= rx1 && e.y1 >= ry0 && e.y0 <= ry1;
                if inside || (crossing && intersects) {
                    self.out_u32.push(e.entity_idx);
                }
            }
            return self.out_u32.len() as u32;
        }

        let gen = self.next_gen();
        for cy in cy0..=cy1 {
            for cx in cx0..=cx1 {
                if let Some(bucket) = self.entity_grid.get(&Self::pack_cell(cx, cy)) {
                    for &slot in bucket {
                        let e = self.entities[slot as usize];
                        let idx = e.entity_idx as usize;
                        if self.entity_stamp[idx] == gen {
                            continue;
                        }
                        self.entity_stamp[idx] = gen;
                        let inside = e.x0 >= rx0 && e.x1 <= rx1 && e.y0 >= ry0 && e.y1 <= ry1;
                        let intersects =
                            e.x1 >= rx0 && e.x0 <= rx1 && e.y1 >= ry0 && e.y0 <= ry1;
                        if inside || (crossing && intersects) {
                            self.out_u32.push(e.entity_idx);
                        }
                    }
                }
            }
        }
        self.out_u32.sort_unstable();
        self.out_u32.len() as u32
    }

    fn cull_viewport(
        &mut self,
        vx0: f64,
        vy0: f64,
        vx1: f64,
        vy1: f64,
        min_extent_world: f64,
    ) -> u32 {
        let rx0 = vx0.min(vx1);
        let ry0 = vy0.min(vy1);
        let rx1 = vx0.max(vx1);
        let ry1 = vy0.max(vy1);
        self.out_u32.clear();

        for e in &self.entities {
            if e.x1 < rx0 || e.x0 > rx1 || e.y1 < ry0 || e.y0 > ry1 {
                continue;
            }
            if min_extent_world > 0.0 {
                let w = e.x1 - e.x0;
                let h = e.y1 - e.y0;
                if w < min_extent_world && h < min_extent_world {
                    continue;
                }
            }
            self.out_u32.push(e.entity_idx);
        }
        self.out_u32.len() as u32
    }

    /// Tessellate visible segments, circles, and arcs into packed `[x1, y1, x2, y2, layer_id]`
    /// `f32` quintuples for single-pass `<canvas>` batch rendering. Returns number of segments.
    fn tessellate_visible(
        &mut self,
        vx0: f64,
        vy0: f64,
        vx1: f64,
        vy1: f64,
        px_per_unit: f64,
        layer_mask: u32,
    ) -> u32 {
        let rx0 = vx0.min(vx1);
        let ry0 = vy0.min(vy1);
        let rx1 = vx0.max(vx1);
        let ry1 = vy0.max(vy1);
        self.out_f32.clear();

        let min_len = if px_per_unit > 0.0 {
            0.5 / px_per_unit
        } else {
            0.0
        };

        for s in &self.segments {
            if (layer_mask & (1u32 << (s.layer_id & 31))) == 0 {
                continue;
            }
            let sx0 = s.x1.min(s.x2);
            let sy0 = s.y1.min(s.y2);
            let sx1 = s.x1.max(s.x2);
            let sy1 = s.y1.max(s.y2);
            if sx1 < rx0 || sx0 > rx1 || sy1 < ry0 || sy0 > ry1 {
                continue;
            }
            if (sx1 - sx0) < min_len && (sy1 - sy0) < min_len {
                continue;
            }
            self.out_f32.push(s.x1 as f32);
            self.out_f32.push(s.y1 as f32);
            self.out_f32.push(s.x2 as f32);
            self.out_f32.push(s.y2 as f32);
            self.out_f32.push(s.layer_id as f32);
        }

        for c in &self.circles {
            if c.r <= 0.0 || (layer_mask & (1u32 << (c.layer_id & 31))) == 0 {
                continue;
            }
            if c.cx + c.r < rx0 || c.cx - c.r > rx1 || c.cy + c.r < ry0 || c.cy - c.r > ry1 {
                continue;
            }
            let px_r = c.r * px_per_unit.max(0.05);
            if px_r < 0.4 {
                continue;
            }
            let span = if c.is_arc {
                let d = c.end_rad - c.start_rad;
                if d.abs() < 1e-6 {
                    2.0 * PI
                } else {
                    d
                }
            } else {
                2.0 * PI
            };
            let steps = ((px_r * span.abs() / 4.5).ceil() as usize).clamp(12, 96);
            let step = span / (steps as f64);
            let mut prev_x = c.cx + c.r * c.start_rad.cos();
            let mut prev_y = c.cy + c.r * c.start_rad.sin();
            for i in 1..=steps {
                let ang = c.start_rad + step * (i as f64);
                let nx = c.cx + c.r * ang.cos();
                let ny = c.cy + c.r * ang.sin();
                self.out_f32.push(prev_x as f32);
                self.out_f32.push(prev_y as f32);
                self.out_f32.push(nx as f32);
                self.out_f32.push(ny as f32);
                self.out_f32.push(c.layer_id as f32);
                prev_x = nx;
                prev_y = ny;
            }
        }

        (self.out_f32.len() / 5) as u32
    }
}

#[inline]
fn segment_intersection(
    a1x: f64,
    a1y: f64,
    a2x: f64,
    a2y: f64,
    b1x: f64,
    b1y: f64,
    b2x: f64,
    b2y: f64,
) -> Option<(f64, f64)> {
    let d1x = a2x - a1x;
    let d1y = a2y - a1y;
    let d2x = b2x - b1x;
    let d2y = b2y - b1y;
    let denom = d1x * d2y - d1y * d2x;
    if denom.abs() < 1e-9 {
        return None;
    }
    let t = ((b1x - a1x) * d2y - (b1y - a1y) * d2x) / denom;
    let u = ((b1x - a1x) * d1y - (b1y - a1y) * d1x) / denom;
    if !(-0.01..=1.01).contains(&t) || !(-0.01..=1.01).contains(&u) {
        return None;
    }
    Some((a1x + t * d1x, a1y + t * d1y))
}

thread_local! {
    static SCENE: RefCell<CadScene> = RefCell::new(CadScene::new());
}

#[no_mangle]
pub extern "C" fn scene_clear() {
    SCENE.with(|s| s.borrow_mut().clear());
}

#[no_mangle]
pub extern "C" fn scene_reserve(n: u32) {
    SCENE.with(|s| s.borrow_mut().reserve(n as usize));
}

#[no_mangle]
pub extern "C" fn scene_push_aabb(
    entity_idx: u32,
    layer_id: u32,
    x0: f64,
    y0: f64,
    x1: f64,
    y1: f64,
) {
    SCENE.with(|s| {
        s.borrow_mut().entities.push(EntityBox {
            entity_idx,
            layer_id: (layer_id & 31) as u8,
            x0: x0.min(x1),
            y0: y0.min(y1),
            x1: x0.max(x1),
            y1: y0.max(y1),
        });
    });
}

#[no_mangle]
pub extern "C" fn scene_push_segment(
    entity_idx: u32,
    layer_id: u32,
    x1: f64,
    y1: f64,
    x2: f64,
    y2: f64,
) {
    SCENE.with(|s| {
        let mut sc = s.borrow_mut();
        sc.segments.push(Segment {
            entity_idx,
            layer_id: (layer_id & 31) as u8,
            x1,
            y1,
            x2,
            y2,
        });
        sc.vertices.push(SnapVertex { x: x1, y: y1, kind: 1 });
        sc.vertices.push(SnapVertex { x: x2, y: y2, kind: 1 });
        sc.vertices.push(SnapVertex {
            x: (x1 + x2) * 0.5,
            y: (y1 + y2) * 0.5,
            kind: 2,
        });
    });
}

#[no_mangle]
pub extern "C" fn scene_push_circle(entity_idx: u32, layer_id: u32, cx: f64, cy: f64, r: f64) {
    SCENE.with(|s| {
        let mut sc = s.borrow_mut();
        sc.circles.push(CircleArc {
            entity_idx,
            layer_id: (layer_id & 31) as u8,
            cx,
            cy,
            r,
            start_rad: 0.0,
            end_rad: 2.0 * PI,
            is_arc: false,
        });
        sc.vertices.push(SnapVertex { x: cx, y: cy, kind: 3 });
    });
}

#[no_mangle]
pub extern "C" fn scene_push_arc(
    entity_idx: u32,
    layer_id: u32,
    cx: f64,
    cy: f64,
    r: f64,
    start_deg: f64,
    end_deg: f64,
) {
    let start_rad = start_deg * PI / 180.0;
    let end_rad = end_deg * PI / 180.0;
    SCENE.with(|s| {
        let mut sc = s.borrow_mut();
        sc.circles.push(CircleArc {
            entity_idx,
            layer_id: (layer_id & 31) as u8,
            cx,
            cy,
            r,
            start_rad,
            end_rad,
            is_arc: true,
        });
        sc.vertices.push(SnapVertex { x: cx, y: cy, kind: 3 });
        sc.vertices.push(SnapVertex {
            x: cx + r * start_rad.cos(),
            y: cy + r * start_rad.sin(),
            kind: 1,
        });
        sc.vertices.push(SnapVertex {
            x: cx + r * end_rad.cos(),
            y: cy + r * end_rad.sin(),
            kind: 1,
        });
    });
}

#[no_mangle]
pub extern "C" fn scene_push_vertex(x: f64, y: f64, kind: u32) {
    SCENE.with(|s| {
        s.borrow_mut().vertices.push(SnapVertex {
            x,
            y,
            kind: (kind.min(3)) as u8,
        });
    });
}

#[no_mangle]
pub extern "C" fn scene_finalize() -> u32 {
    SCENE.with(|s| s.borrow_mut().finalize())
}

#[no_mangle]
pub extern "C" fn scene_snap(
    x: f64,
    y: f64,
    anchor_x: f64,
    anchor_y: f64,
    has_anchor: u32,
    tol_px: f64,
    osnap: u32,
    ortho: u32,
) -> u32 {
    SCENE.with(|s| {
        s.borrow_mut().snap(
            x,
            y,
            anchor_x,
            anchor_y,
            has_anchor != 0,
            tol_px,
            osnap != 0,
            ortho != 0,
        )
    })
}

#[no_mangle]
pub extern "C" fn scene_select_rect(x0: f64, y0: f64, x1: f64, y1: f64, crossing: u32) -> u32 {
    SCENE.with(|s| s.borrow_mut().select_rect(x0, y0, x1, y1, crossing != 0))
}

#[no_mangle]
pub extern "C" fn scene_cull_viewport(
    vx0: f64,
    vy0: f64,
    vx1: f64,
    vy1: f64,
    min_extent_world: f64,
) -> u32 {
    SCENE.with(|s| {
        s.borrow_mut()
            .cull_viewport(vx0, vy0, vx1, vy1, min_extent_world)
    })
}

#[no_mangle]
pub extern "C" fn scene_tessellate_visible(
    vx0: f64,
    vy0: f64,
    vx1: f64,
    vy1: f64,
    px_per_unit: f64,
    layer_mask: u32,
) -> u32 {
    SCENE.with(|s| {
        s.borrow_mut()
            .tessellate_visible(vx0, vy0, vx1, vy1, px_per_unit, layer_mask)
    })
}

#[no_mangle]
pub extern "C" fn result_f64_ptr() -> *const f64 {
    SCENE.with(|s| s.borrow().out_f64.as_ptr())
}

#[no_mangle]
pub extern "C" fn result_u32_ptr() -> *const u32 {
    SCENE.with(|s| s.borrow().out_u32.as_ptr())
}

#[no_mangle]
pub extern "C" fn result_f32_ptr() -> *const f32 {
    SCENE.with(|s| s.borrow().out_f32.as_ptr())
}

// ── 3D Exact B-Rep Tessellation Clearance & Mass Properties (R5-Web3D) ──────

#[derive(Clone, Copy)]
struct Vec3 {
    x: f64,
    y: f64,
    z: f64,
}

impl Vec3 {
    #[inline]
    fn new(x: f64, y: f64, z: f64) -> Self {
        Self { x, y, z }
    }
    #[inline]
    fn sub(self, o: Self) -> Self {
        Self::new(self.x - o.x, self.y - o.y, self.z - o.z)
    }
    #[inline]
    fn add(self, o: Self) -> Self {
        Self::new(self.x + o.x, self.y + o.y, self.z + o.z)
    }
    #[inline]
    fn scale(self, s: f64) -> Self {
        Self::new(self.x * s, self.y * s, self.z * s)
    }
    #[inline]
    fn dot(self, o: Self) -> f64 {
        self.x * o.x + self.y * o.y + self.z * o.z
    }
    #[inline]
    fn cross(self, o: Self) -> Self {
        Self::new(
            self.y * o.z - self.z * o.y,
            self.z * o.x - self.x * o.z,
            self.x * o.y - self.y * o.x,
        )
    }
    #[inline]
    fn len_sq(self) -> f64 {
        self.dot(self)
    }
}

#[derive(Clone, Copy)]
struct Tri3 {
    a: Vec3,
    b: Vec3,
    c: Vec3,
    min: [f64; 3],
    max: [f64; 3],
}

impl Tri3 {
    fn new(a: Vec3, b: Vec3, c: Vec3) -> Self {
        Self {
            a,
            b,
            c,
            min: [
                a.x.min(b.x).min(c.x),
                a.y.min(b.y).min(c.y),
                a.z.min(b.z).min(c.z),
            ],
            max: [
                a.x.max(b.x).max(c.x),
                a.y.max(b.y).max(c.y),
                a.z.max(b.z).max(c.z),
            ],
        }
    }
}

#[derive(Clone, Copy)]
struct Seg3 {
    a: Vec3,
    b: Vec3,
    min: [f64; 3],
    max: [f64; 3],
}

impl Seg3 {
    fn new(a: Vec3, b: Vec3) -> Self {
        Self {
            a,
            b,
            min: [a.x.min(b.x), a.y.min(b.y), a.z.min(b.z)],
            max: [a.x.max(b.x), a.y.max(b.y), a.z.max(b.z)],
        }
    }
}

#[inline]
fn aabb_dist_sq(min_a: &[f64; 3], max_a: &[f64; 3], min_b: &[f64; 3], max_b: &[f64; 3]) -> f64 {
    let mut d2 = 0.0;
    for i in 0..3 {
        if max_a[i] < min_b[i] {
            let d = min_b[i] - max_a[i];
            d2 += d * d;
        } else if max_b[i] < min_a[i] {
            let d = min_a[i] - max_b[i];
            d2 += d * d;
        }
    }
    d2
}

/// Exact closest point on triangle (a, b, c) to point p (Christer Ericson Voronoi regions).
fn closest_pt_point_triangle(p: Vec3, a: Vec3, b: Vec3, c: Vec3) -> Vec3 {
    let ab = b.sub(a);
    let ac = c.sub(a);
    let ap = p.sub(a);
    let d1 = ab.dot(ap);
    let d2 = ac.dot(ap);
    if d1 <= 0.0 && d2 <= 0.0 {
        return a;
    }

    let bp = p.sub(b);
    let d3 = ab.dot(bp);
    let d4 = ac.dot(bp);
    if d3 >= 0.0 && d4 <= d3 {
        return b;
    }

    let vc = d1 * d4 - d3 * d2;
    if vc <= 0.0 && d1 >= 0.0 && d3 <= 0.0 {
        let v = d1 / (d1 - d3);
        return a.add(ab.scale(v));
    }

    let cp = p.sub(c);
    let d5 = ab.dot(cp);
    let d6 = ac.dot(cp);
    if d6 >= 0.0 && d5 <= d6 {
        return c;
    }

    let vb = d5 * d2 - d1 * d6;
    if vb <= 0.0 && d2 >= 0.0 && d6 <= 0.0 {
        let w = d2 / (d2 - d6);
        return a.add(ac.scale(w));
    }

    let va = d3 * d6 - d5 * d4;
    if va <= 0.0 && (d4 - d3) >= 0.0 && (d5 - d6) >= 0.0 {
        let w = (d4 - d3) / ((d4 - d3) + (d5 - d6));
        return b.add(c.sub(b).scale(w));
    }

    let denom = 1.0 / (va + vb + vc);
    let v = vb * denom;
    let w = vc * denom;
    a.add(ab.scale(v)).add(ac.scale(w))
}

/// Exact closest points between two 3D line segments (p1..q1) and (p2..q2).
fn closest_pts_seg_seg(p1: Vec3, q1: Vec3, p2: Vec3, q2: Vec3) -> (Vec3, Vec3, f64) {
    let d1 = q1.sub(p1);
    let d2 = q2.sub(p2);
    let r = p1.sub(p2);
    let a = d1.dot(d1);
    let e = d2.dot(d2);
    let f = d2.dot(r);
    let eps = 1e-12;
    let (s, t) = if a <= eps && e <= eps {
        (0.0, 0.0)
    } else if a <= eps {
        (0.0, (f / e).clamp(0.0, 1.0))
    } else {
        let c = d1.dot(r);
        if e <= eps {
            ((-c / a).clamp(0.0, 1.0), 0.0)
        } else {
            let b = d1.dot(d2);
            let denom = a * e - b * b;
            let mut s_val = if denom != 0.0 {
                ((b * f - c * e) / denom).clamp(0.0, 1.0)
            } else {
                0.0
            };
            let mut t_val = (b * s_val + f) / e;
            if t_val < 0.0 {
                t_val = 0.0;
                s_val = (-c / a).clamp(0.0, 1.0);
            } else if t_val > 1.0 {
                t_val = 1.0;
                s_val = ((b - c) / a).clamp(0.0, 1.0);
            }
            (s_val, t_val)
        }
    };
    let c1 = p1.add(d1.scale(s));
    let c2 = p2.add(d2.scale(t));
    (c1, c2, c1.sub(c2).len_sq())
}

fn closest_pts_seg_tri(seg: &Seg3, tri: &Tri3) -> (Vec3, Vec3, f64) {
    let mut best_a = seg.a;
    let mut best_b = closest_pt_point_triangle(seg.a, tri.a, tri.b, tri.c);
    let mut best_d2 = best_a.sub(best_b).len_sq();

    let cb = closest_pt_point_triangle(seg.b, tri.a, tri.b, tri.c);
    let db2 = seg.b.sub(cb).len_sq();
    if db2 < best_d2 {
        best_d2 = db2;
        best_a = seg.b;
        best_b = cb;
    }

    // Check segment intersection with triangle plane
    let ab = tri.b.sub(tri.a);
    let ac = tri.c.sub(tri.a);
    let n = ab.cross(ac);
    let dir = seg.b.sub(seg.a);
    let denom = n.dot(dir);
    if denom.abs() > 1e-12 {
        let t = n.dot(tri.a.sub(seg.a)) / denom;
        if (0.0..=1.0).contains(&t) {
            let p = seg.a.add(dir.scale(t));
            let q = closest_pt_point_triangle(p, tri.a, tri.b, tri.c);
            let d2 = p.sub(q).len_sq();
            if d2 < best_d2 {
                best_d2 = d2;
                best_a = p;
                best_b = q;
            }
        }
    }

    // Check segment vs each of the 3 triangle edges
    let edges = [(tri.a, tri.b), (tri.b, tri.c), (tri.c, tri.a)];
    for &(ea, eb) in &edges {
        let (pa, pb, d2) = closest_pts_seg_seg(seg.a, seg.b, ea, eb);
        if d2 < best_d2 {
            best_d2 = d2;
            best_a = pa;
            best_b = pb;
        }
    }
    (best_a, best_b, best_d2)
}

fn closest_pts_tri_tri(t1: &Tri3, t2: &Tri3) -> (Vec3, Vec3, f64) {
    let mut best_a = t1.a;
    let mut best_b = t2.a;
    let mut best_d2 = f64::INFINITY;

    // 1. Vertices of t1 onto t2 and vertices of t2 onto t1
    for &p in &[t1.a, t1.b, t1.c] {
        let q = closest_pt_point_triangle(p, t2.a, t2.b, t2.c);
        let d2 = p.sub(q).len_sq();
        if d2 < best_d2 {
            best_d2 = d2;
            best_a = p;
            best_b = q;
        }
    }
    for &q in &[t2.a, t2.b, t2.c] {
        let p = closest_pt_point_triangle(q, t1.a, t1.b, t1.c);
        let d2 = p.sub(q).len_sq();
        if d2 < best_d2 {
            best_d2 = d2;
            best_a = p;
            best_b = q;
        }
    }
    if best_d2 <= 1e-18 {
        return (best_a, best_b, 0.0);
    }

    // 2. All 9 edge-edge pairs (and edge-pierce checks)
    let e1 = [(t1.a, t1.b), (t1.b, t1.c), (t1.c, t1.a)];
    let e2 = [(t2.a, t2.b), (t2.b, t2.c), (t2.c, t2.a)];
    for &(a0, a1) in &e1 {
        let s1 = Seg3::new(a0, a1);
        let (pa, pb, d2) = closest_pts_seg_tri(&s1, t2);
        if d2 < best_d2 {
            best_d2 = d2;
            best_a = pa;
            best_b = pb;
            if best_d2 <= 1e-18 {
                return (best_a, best_b, 0.0);
            }
        }
    }
    for &(b0, b1) in &e2 {
        let s2 = Seg3::new(b0, b1);
        let (pb, pa, d2) = closest_pts_seg_tri(&s2, t1);
        if d2 < best_d2 {
            best_d2 = d2;
            best_a = pa;
            best_b = pb;
            if best_d2 <= 1e-18 {
                return (best_a, best_b, 0.0);
            }
        }
    }
    (best_a, best_b, best_d2)
}

struct Mesh3dWorkspace {
    tris_a: Vec<Tri3>,
    tris_b: Vec<Tri3>,
    segs_a: Vec<Seg3>,
    segs_b: Vec<Seg3>,
    out_3d: [f64; 8],
}

impl Mesh3dWorkspace {
    fn new() -> Self {
        Self {
            tris_a: Vec::new(),
            tris_b: Vec::new(),
            segs_a: Vec::new(),
            segs_b: Vec::new(),
            out_3d: [0.0; 8],
        }
    }

    fn clear(&mut self) {
        self.tris_a.clear();
        self.tris_b.clear();
        self.segs_a.clear();
        self.segs_b.clear();
        self.out_3d = [0.0; 8];
    }

    fn min_distance(&mut self) -> f64 {
        let mut best_d2 = f64::INFINITY;
        let mut best_a = Vec3::new(0.0, 0.0, 0.0);
        let mut best_b = Vec3::new(0.0, 0.0, 0.0);

        if !self.tris_a.is_empty() && !self.tris_b.is_empty() {
            for ta in &self.tris_a {
                for tb in &self.tris_b {
                    if aabb_dist_sq(&ta.min, &ta.max, &tb.min, &tb.max) >= best_d2 {
                        continue;
                    }
                    let (pa, pb, d2) = closest_pts_tri_tri(ta, tb);
                    if d2 < best_d2 {
                        best_d2 = d2;
                        best_a = pa;
                        best_b = pb;
                        if best_d2 <= 1e-16 {
                            break;
                        }
                    }
                }
                if best_d2 <= 1e-16 {
                    break;
                }
            }
        }
        if !self.segs_a.is_empty() && !self.tris_b.is_empty() {
            for sa in &self.segs_a {
                for tb in &self.tris_b {
                    if aabb_dist_sq(&sa.min, &sa.max, &tb.min, &tb.max) >= best_d2 {
                        continue;
                    }
                    let (pa, pb, d2) = closest_pts_seg_tri(sa, tb);
                    if d2 < best_d2 {
                        best_d2 = d2;
                        best_a = pa;
                        best_b = pb;
                    }
                }
            }
        }
        if !self.tris_a.is_empty() && !self.segs_b.is_empty() {
            for sb in &self.segs_b {
                for ta in &self.tris_a {
                    if aabb_dist_sq(&ta.min, &ta.max, &sb.min, &sb.max) >= best_d2 {
                        continue;
                    }
                    let (pb, pa, d2) = closest_pts_seg_tri(sb, ta);
                    if d2 < best_d2 {
                        best_d2 = d2;
                        best_a = pa;
                        best_b = pb;
                    }
                }
            }
        }
        if !self.segs_a.is_empty() && !self.segs_b.is_empty() {
            for sa in &self.segs_a {
                for sb in &self.segs_b {
                    if aabb_dist_sq(&sa.min, &sa.max, &sb.min, &sb.max) >= best_d2 {
                        continue;
                    }
                    let (pa, pb, d2) = closest_pts_seg_seg(sa.a, sa.b, sb.a, sb.b);
                    if d2 < best_d2 {
                        best_d2 = d2;
                        best_a = pa;
                        best_b = pb;
                    }
                }
            }
        }

        if !best_d2.is_finite() {
            self.out_3d = [-1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0];
            return -1.0;
        }
        let dist = best_d2.sqrt();
        self.out_3d = [
            dist, best_a.x, best_a.y, best_a.z, best_b.x, best_b.y, best_b.z, 1.0,
        ];
        dist
    }

    fn volume_area(&mut self) -> u32 {
        let mut vol6 = 0.0_f64;
        let mut area = 0.0_f64;
        let mut cx = 0.0_f64;
        let mut cy = 0.0_f64;
        let mut cz = 0.0_f64;
        for t in &self.tris_a {
            let ab = t.b.sub(t.a);
            let ac = t.c.sub(t.a);
            let cr = ab.cross(ac);
            let tri_area = 0.5 * cr.len_sq().sqrt();
            area += tri_area;
            let signed_v6 = t.a.dot(t.b.cross(t.c));
            vol6 += signed_v6;
            cx += tri_area * (t.a.x + t.b.x + t.c.x) / 3.0;
            cy += tri_area * (t.a.y + t.b.y + t.c.y) / 3.0;
            cz += tri_area * (t.a.z + t.b.z + t.c.z) / 3.0;
        }
        let inv_area = if area > 1e-12 { 1.0 / area } else { 0.0 };
        self.out_3d = [
            (vol6 / 6.0).abs(),
            area,
            cx * inv_area,
            cy * inv_area,
            cz * inv_area,
            0.0,
            0.0,
            1.0,
        ];
        self.tris_a.len() as u32
    }
}

// ── Client-Side 0 ms 2D Sketch Constraint Evaluator & DoF Rank Analyzer ─────

#[derive(Clone, Copy)]
enum SketchEntity {
    Seg { x1: f64, y1: f64, x2: f64, y2: f64 },
    Circ { cx: f64, cy: f64, r: f64 },
}

#[derive(Clone, Copy)]
struct SketchConstraintItem {
    /// 1=coincident, 2=horizontal, 3=vertical, 4=parallel, 5=perpendicular,
    /// 6=concentric, 7=equal, 8=distance, 9=radius, 10=diameter, 11=angle
    kind: u32,
    e1: u32,
    /// 0=none, 1=p1, 2=p2, 3=center
    pt1: u32,
    e2: u32,
    pt2: u32,
    target: f64,
    has_target: bool,
    tol: f64,
    driven: bool,
}

struct SketchWorkspace {
    entities: HashMap<u32, SketchEntity>,
    entity_order: Vec<u32>,
    constraints: Vec<SketchConstraintItem>,
    out_check_f32: Vec<f32>,
}

impl SketchWorkspace {
    fn new() -> Self {
        Self {
            entities: HashMap::new(),
            entity_order: Vec::new(),
            constraints: Vec::new(),
            out_check_f32: Vec::new(),
        }
    }

    fn clear(&mut self) {
        self.entities.clear();
        self.entity_order.clear();
        self.constraints.clear();
        self.out_check_f32.clear();
    }

    fn evaluate(&mut self, out_summary: &mut [f64; 8]) -> u32 {
        self.out_check_f32.clear();
        let mut violated = 0u32;

        let get_pt = |ents: &HashMap<u32, SketchEntity>, eid: u32, pt: u32| -> Option<(f64, f64)> {
            match (ents.get(&eid)?, pt) {
                (SketchEntity::Seg { x1, y1, .. }, 1) => Some((*x1, *y1)),
                (SketchEntity::Seg { x2, y2, .. }, 2) => Some((*x2, *y2)),
                (SketchEntity::Circ { cx, cy, .. }, 3) => Some((*cx, *cy)),
                _ => None,
            }
        };

        for c in &self.constraints {
            if c.driven {
                self.out_check_f32.push(1.0);
                self.out_check_f32.push(0.0);
                continue;
            }
            let res: Option<f64> = match c.kind {
                1 => match (
                    get_pt(&self.entities, c.e1, c.pt1),
                    get_pt(&self.entities, c.e2, c.pt2),
                ) {
                    (Some(a), Some(b)) => Some((a.0 - b.0).hypot(a.1 - b.1)),
                    _ => None,
                },
                2 | 3 => match self.entities.get(&c.e1) {
                    Some(SketchEntity::Seg { x1, y1, x2, y2 }) => Some(if c.kind == 2 {
                        (y2 - y1).abs()
                    } else {
                        (x2 - x1).abs()
                    }),
                    _ => None,
                },
                4 | 5 => match (self.entities.get(&c.e1), self.entities.get(&c.e2)) {
                    (
                        Some(SketchEntity::Seg {
                            x1: ax1,
                            y1: ay1,
                            x2: ax2,
                            y2: ay2,
                        }),
                        Some(SketchEntity::Seg {
                            x1: bx1,
                            y1: by1,
                            x2: bx2,
                            y2: by2,
                        }),
                    ) => {
                        let ax = ax2 - ax1;
                        let ay = ay2 - ay1;
                        let bx = bx2 - bx1;
                        let by = by2 - by1;
                        let denom = (ax.hypot(ay) * bx.hypot(by)).max(1e-12);
                        Some(if c.kind == 4 {
                            ((ax * by - ay * bx) / denom).abs()
                        } else {
                            ((ax * bx + ay * by) / denom).abs()
                        })
                    }
                    _ => None,
                },
                6 => match (self.entities.get(&c.e1), self.entities.get(&c.e2)) {
                    (
                        Some(SketchEntity::Circ { cx: ax, cy: ay, .. }),
                        Some(SketchEntity::Circ { cx: bx, cy: by, .. }),
                    ) => Some((ax - bx).hypot(ay - by)),
                    _ => None,
                },
                7 => match (self.entities.get(&c.e1), self.entities.get(&c.e2)) {
                    (
                        Some(SketchEntity::Seg {
                            x1: ax1,
                            y1: ay1,
                            x2: ax2,
                            y2: ay2,
                        }),
                        Some(SketchEntity::Seg {
                            x1: bx1,
                            y1: by1,
                            x2: bx2,
                            y2: by2,
                        }),
                    ) => Some(((ax2 - ax1).hypot(ay2 - ay1) - (bx2 - bx1).hypot(by2 - by1)).abs()),
                    (
                        Some(SketchEntity::Circ { r: ra, .. }),
                        Some(SketchEntity::Circ { r: rb, .. }),
                    ) => Some((ra - rb).abs()),
                    _ => None,
                },
                8 if c.has_target => match (
                    get_pt(&self.entities, c.e1, c.pt1),
                    get_pt(&self.entities, c.e2, c.pt2),
                ) {
                    (Some(a), Some(b)) => Some(((a.0 - b.0).hypot(a.1 - b.1) - c.target).abs()),
                    _ => None,
                },
                9 | 10 if c.has_target => match self.entities.get(&c.e1) {
                    Some(SketchEntity::Circ { r, .. }) => {
                        let actual = if c.kind == 9 { *r } else { *r * 2.0 };
                        Some((actual - c.target).abs())
                    }
                    _ => None,
                },
                11 if c.has_target => match (self.entities.get(&c.e1), self.entities.get(&c.e2)) {
                    (
                        Some(SketchEntity::Seg {
                            x1: ax1,
                            y1: ay1,
                            x2: ax2,
                            y2: ay2,
                        }),
                        Some(SketchEntity::Seg {
                            x1: bx1,
                            y1: by1,
                            x2: bx2,
                            y2: by2,
                        }),
                    ) => {
                        let ax = ax2 - ax1;
                        let ay = ay2 - ay1;
                        let bx = bx2 - bx1;
                        let by = by2 - by1;
                        let deg = (ax * by - ay * bx).atan2(ax * bx + ay * by).to_degrees().abs();
                        Some((deg - c.target).abs())
                    }
                    _ => None,
                },
                _ => None,
            };

            match res {
                Some(r) if r.is_finite() => {
                    let ok = r <= c.tol;
                    if !ok {
                        violated += 1;
                    }
                    self.out_check_f32.push(if ok { 1.0 } else { 0.0 });
                    self.out_check_f32.push(r as f32);
                }
                _ => {
                    violated += 1;
                    self.out_check_f32.push(0.0);
                    self.out_check_f32.push(-1.0);
                }
            }
        }

        // Build DoF system over active (non-driven) constraints and involved entities
        let active: Vec<SketchConstraintItem> = self
            .constraints
            .iter()
            .copied()
            .filter(|c| !c.driven)
            .collect();
        if active.is_empty() {
            *out_summary = [0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, violated as f64];
            return self.constraints.len() as u32;
        }

        let mut involved: Vec<u32> = Vec::new();
        for c in &active {
            if c.e1 != u32::MAX && !involved.contains(&c.e1) {
                involved.push(c.e1);
            }
            if c.e2 != u32::MAX && !involved.contains(&c.e2) {
                involved.push(c.e2);
            }
        }

        let mut var_offsets: HashMap<u32, usize> = HashMap::new();
        let mut x: Vec<f64> = Vec::new();
        for &eid in &self.entity_order {
            if !involved.contains(&eid) {
                continue;
            }
            if let Some(ent) = self.entities.get(&eid) {
                var_offsets.insert(eid, x.len());
                match *ent {
                    SketchEntity::Seg { x1, y1, x2, y2 } => {
                        x.extend_from_slice(&[x1, y1, x2, y2]);
                    }
                    SketchEntity::Circ { cx, cy, r } => {
                        x.extend_from_slice(&[cx, cy, r]);
                    }
                }
            }
        }

        let unknowns = x.len();
        let equations: usize = active
            .iter()
            .map(|c| if c.kind == 1 || c.kind == 6 { 2 } else { 1 })
            .sum();

        let eval_sys = |xv: &[f64], out: &mut Vec<f64>| {
            out.clear();
            let pt_v = |eid: u32, pt: u32| -> Option<(f64, f64)> {
                let off = *var_offsets.get(&eid)?;
                match (self.entities.get(&eid)?, pt) {
                    (SketchEntity::Seg { .. }, 1) => Some((xv[off], xv[off + 1])),
                    (SketchEntity::Seg { .. }, 2) => Some((xv[off + 2], xv[off + 3])),
                    (SketchEntity::Circ { .. }, 3) => Some((xv[off], xv[off + 1])),
                    _ => None,
                }
            };
            let seg_v = |eid: u32| -> Option<[f64; 4]> {
                let off = *var_offsets.get(&eid)?;
                match self.entities.get(&eid)? {
                    SketchEntity::Seg { .. } => {
                        Some([xv[off], xv[off + 1], xv[off + 2], xv[off + 3]])
                    }
                    _ => None,
                }
            };
            let circ_v = |eid: u32| -> Option<[f64; 3]> {
                let off = *var_offsets.get(&eid)?;
                match self.entities.get(&eid)? {
                    SketchEntity::Circ { .. } => Some([xv[off], xv[off + 1], xv[off + 2]]),
                    _ => None,
                }
            };
            for c in &active {
                match c.kind {
                    1 => {
                        if let (Some(a), Some(b)) = (pt_v(c.e1, c.pt1), pt_v(c.e2, c.pt2)) {
                            out.push(a.0 - b.0);
                            out.push(a.1 - b.1);
                        } else {
                            out.push(1e6);
                        }
                    }
                    2 => {
                        if let Some(s) = seg_v(c.e1) {
                            out.push(s[3] - s[1]);
                        } else {
                            out.push(1e6);
                        }
                    }
                    3 => {
                        if let Some(s) = seg_v(c.e1) {
                            out.push(s[2] - s[0]);
                        } else {
                            out.push(1e6);
                        }
                    }
                    4 | 5 | 11 => {
                        if let (Some(a), Some(b)) = (seg_v(c.e1), seg_v(c.e2)) {
                            let ax = a[2] - a[0];
                            let ay = a[3] - a[1];
                            let bx = b[2] - b[0];
                            let by = b[3] - b[1];
                            let scale = (ax.hypot(ay) * bx.hypot(by)).max(1e-9);
                            if c.kind == 4 {
                                out.push((ax * by - ay * bx) / scale);
                            } else if c.kind == 5 {
                                out.push((ax * bx + ay * by) / scale);
                            } else if c.has_target {
                                let deg = (ax * by - ay * bx).atan2(ax * bx + ay * by).to_degrees();
                                out.push((deg - c.target) / 10.0);
                            } else {
                                out.push(1e6);
                            }
                        } else {
                            out.push(1e6);
                        }
                    }
                    6 => {
                        if let (Some(a), Some(b)) = (circ_v(c.e1), circ_v(c.e2)) {
                            out.push(a[0] - b[0]);
                            out.push(a[1] - b[1]);
                        } else {
                            out.push(1e6);
                        }
                    }
                    7 => {
                        if let (Some(a), Some(b)) = (seg_v(c.e1), seg_v(c.e2)) {
                            out.push(
                                (a[2] - a[0]).hypot(a[3] - a[1])
                                    - (b[2] - b[0]).hypot(b[3] - b[1]),
                            );
                        } else if let (Some(a), Some(b)) = (circ_v(c.e1), circ_v(c.e2)) {
                            out.push(a[2] - b[2]);
                        } else {
                            out.push(1e6);
                        }
                    }
                    8 if c.has_target => {
                        if let (Some(a), Some(b)) = (pt_v(c.e1, c.pt1), pt_v(c.e2, c.pt2)) {
                            out.push((a.0 - b.0).hypot(a.1 - b.1) - c.target);
                        } else {
                            out.push(1e6);
                        }
                    }
                    9 | 10 if c.has_target => {
                        if let Some(ci) = circ_v(c.e1) {
                            out.push((if c.kind == 9 { ci[2] } else { ci[2] * 2.0 }) - c.target);
                        } else {
                            out.push(1e6);
                        }
                    }
                    _ => out.push(1e6),
                }
            }
        };

        let rank = if unknowns > 0 {
            let mut r0 = Vec::new();
            let mut rp = Vec::new();
            eval_sys(&x, &mut r0);
            let m = r0.len();
            let mut jac = vec![0.0_f64; m * unknowns];
            let eps = 1e-6;
            for j in 0..unknowns {
                let orig = x[j];
                x[j] = orig + eps;
                eval_sys(&x, &mut rp);
                x[j] = orig;
                for i in 0..m {
                    jac[i * unknowns + j] = (rp[i] - r0[i]) / eps;
                }
            }
            // Complete-pivoting Gaussian rank
            let k_max = m.min(unknowns);
            let mut rk = 0usize;
            for k in 0..k_max {
                let mut max_v = 0.0_f64;
                let mut pr = k;
                let mut pc = k;
                for r in k..m {
                    for c in k..unknowns {
                        let v = jac[r * unknowns + c].abs();
                        if v > max_v {
                            max_v = v;
                            pr = r;
                            pc = c;
                        }
                    }
                }
                if !max_v.is_finite() || max_v <= 1e-6 {
                    break;
                }
                if pr != k {
                    for c in k..unknowns {
                        jac.swap(k * unknowns + c, pr * unknowns + c);
                    }
                }
                if pc != k {
                    for r in k..m {
                        jac.swap(r * unknowns + k, r * unknowns + pc);
                    }
                }
                let diag = jac[k * unknowns + k];
                for r in (k + 1)..m {
                    let f = jac[r * unknowns + k] / diag;
                    if f == 0.0 {
                        continue;
                    }
                    for c in (k + 1)..unknowns {
                        jac[r * unknowns + c] -= f * jac[k * unknowns + c];
                    }
                }
                rk += 1;
            }
            rk
        } else {
            0
        };

        let dof = unknowns.saturating_sub(rank);
        let redundant = rank < equations;
        // 0=unconstrained, 1=under_constrained, 2=well_constrained, 3=over_constrained
        let state_code = if dof > 0 {
            1.0
        } else if redundant {
            3.0
        } else {
            2.0
        };
        *out_summary = [
            unknowns as f64,
            equations as f64,
            rank as f64,
            dof as f64,
            state_code,
            if redundant { 1.0 } else { 0.0 },
            if violated > 0 { 1.0 } else { 0.0 },
            violated as f64,
        ];
        self.constraints.len() as u32
    }
}

thread_local! {
    static MESH3D: RefCell<Mesh3dWorkspace> = RefCell::new(Mesh3dWorkspace::new());
    static SKETCH: RefCell<SketchWorkspace> = RefCell::new(SketchWorkspace::new());
}

#[no_mangle]
pub extern "C" fn mesh3d_clear() {
    MESH3D.with(|m| m.borrow_mut().clear());
}

#[no_mangle]
pub extern "C" fn mesh3d_push_tri(
    group: u32,
    x0: f64,
    y0: f64,
    z0: f64,
    x1: f64,
    y1: f64,
    z1: f64,
    x2: f64,
    y2: f64,
    z2: f64,
) {
    let t = Tri3::new(Vec3::new(x0, y0, z0), Vec3::new(x1, y1, z1), Vec3::new(x2, y2, z2));
    MESH3D.with(|m| {
        let mut ws = m.borrow_mut();
        if group == 0 {
            ws.tris_a.push(t);
        } else {
            ws.tris_b.push(t);
        }
    });
}

#[no_mangle]
pub extern "C" fn mesh3d_push_seg(
    group: u32,
    x0: f64,
    y0: f64,
    z0: f64,
    x1: f64,
    y1: f64,
    z1: f64,
) {
    let s = Seg3::new(Vec3::new(x0, y0, z0), Vec3::new(x1, y1, z1));
    MESH3D.with(|m| {
        let mut ws = m.borrow_mut();
        if group == 0 {
            ws.segs_a.push(s);
        } else {
            ws.segs_b.push(s);
        }
    });
}

#[no_mangle]
pub extern "C" fn mesh3d_min_distance() -> f64 {
    MESH3D.with(|m| m.borrow_mut().min_distance())
}

#[no_mangle]
pub extern "C" fn mesh3d_volume_area() -> u32 {
    MESH3D.with(|m| m.borrow_mut().volume_area())
}

#[no_mangle]
pub extern "C" fn result_3d_f64_ptr() -> *const f64 {
    MESH3D.with(|m| m.borrow().out_3d.as_ptr())
}

#[no_mangle]
pub extern "C" fn sketch_clear() {
    SKETCH.with(|s| s.borrow_mut().clear());
}

#[no_mangle]
pub extern "C" fn sketch_push_segment(id: u32, x1: f64, y1: f64, x2: f64, y2: f64) {
    SKETCH.with(|s| {
        let mut ws = s.borrow_mut();
        if !ws.entities.contains_key(&id) {
            ws.entity_order.push(id);
        }
        ws.entities.insert(id, SketchEntity::Seg { x1, y1, x2, y2 });
    });
}

#[no_mangle]
pub extern "C" fn sketch_push_circle(id: u32, cx: f64, cy: f64, r: f64) {
    SKETCH.with(|s| {
        let mut ws = s.borrow_mut();
        if !ws.entities.contains_key(&id) {
            ws.entity_order.push(id);
        }
        ws.entities.insert(id, SketchEntity::Circ { cx, cy, r });
    });
}

#[no_mangle]
pub extern "C" fn sketch_push_constraint(
    kind: u32,
    e1: u32,
    pt1: u32,
    e2: u32,
    pt2: u32,
    target: f64,
    has_target: u32,
    tol: f64,
    driven: u32,
) {
    SKETCH.with(|s| {
        s.borrow_mut().constraints.push(SketchConstraintItem {
            kind,
            e1,
            pt1,
            e2,
            pt2,
            target,
            has_target: has_target != 0,
            tol,
            driven: driven != 0,
        });
    });
}

#[no_mangle]
pub extern "C" fn sketch_evaluate() -> u32 {
    let mut summary = [0.0_f64; 8];
    let count = SKETCH.with(|s| s.borrow_mut().evaluate(&mut summary));
    MESH3D.with(|m| {
        m.borrow_mut().out_3d = summary;
    });
    count
}

#[no_mangle]
pub extern "C" fn sketch_checks_f32_ptr() -> *const f32 {
    SKETCH.with(|s| s.borrow().out_check_f32.as_ptr())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn snap_endpoint_midpoint_intersection_and_tangent() {
        let mut sc = CadScene::new();
        // Crossing segments: (0,0)-(100,100) and (0,100)-(100,0) -> intersect at (50,50)
        sc.entities.push(EntityBox {
            entity_idx: 0,
            layer_id: 0,
            x0: 0.0,
            y0: 0.0,
            x1: 100.0,
            y1: 100.0,
        });
        sc.segments.push(Segment {
            entity_idx: 0,
            layer_id: 0,
            x1: 0.0,
            y1: 0.0,
            x2: 100.0,
            y2: 100.0,
        });
        sc.vertices.push(SnapVertex { x: 0.0, y: 0.0, kind: 1 });
        sc.vertices.push(SnapVertex { x: 100.0, y: 100.0, kind: 1 });

        sc.entities.push(EntityBox {
            entity_idx: 1,
            layer_id: 0,
            x0: 0.0,
            y0: 0.0,
            x1: 100.0,
            y1: 100.0,
        });
        sc.segments.push(Segment {
            entity_idx: 1,
            layer_id: 0,
            x1: 0.0,
            y1: 100.0,
            x2: 100.0,
            y2: 0.0,
        });

        sc.entities.push(EntityBox {
            entity_idx: 2,
            layer_id: 1,
            x0: 190.0,
            y0: 90.0,
            x1: 210.0,
            y1: 110.0,
        });
        sc.circles.push(CircleArc {
            entity_idx: 2,
            layer_id: 1,
            cx: 200.0,
            cy: 100.0,
            r: 10.0,
            start_rad: 0.0,
            end_rad: 2.0 * PI,
            is_arc: false,
        });
        sc.vertices.push(SnapVertex { x: 200.0, y: 100.0, kind: 3 });

        assert_eq!(sc.finalize(), 3);

        // Endpoint
        let k_end = sc.snap(1.5, 2.0, 0.0, 0.0, false, 10.0, true, false);
        assert_eq!(k_end, 1);
        assert!((sc.out_f64[0] - 0.0).abs() < 1e-6);

        // Intersection
        let k_int = sc.snap(51.0, 49.0, 0.0, 0.0, false, 10.0, true, false);
        assert_eq!(k_int, 4);
        assert!((sc.out_f64[0] - 50.0).abs() < 1e-6);
        assert!((sc.out_f64[1] - 50.0).abs() < 1e-6);

        // Window vs crossing selection
        assert_eq!(sc.select_rect(185.0, 85.0, 215.0, 115.0, false), 1);
        assert_eq!(sc.out_u32, vec![2]);
        assert_eq!(sc.select_rect(90.0, 90.0, 195.0, 105.0, true), 3);

        // Tessellation
        let segs = sc.tessellate_visible(-10.0, -10.0, 250.0, 250.0, 1.0, u32::MAX);
        assert!(segs >= 14); // 2 lines + >=12 circle chords
    }

    #[test]
    fn mesh3d_clearance_and_volume_area() {
        let mut ws = Mesh3dWorkspace::new();
        // Two parallel squares in z=0 and z=12.5 -> exact clearance = 12.5
        ws.tris_a.push(Tri3::new(
            Vec3::new(0.0, 0.0, 0.0),
            Vec3::new(10.0, 0.0, 0.0),
            Vec3::new(10.0, 10.0, 0.0),
        ));
        ws.tris_b.push(Tri3::new(
            Vec3::new(2.0, 2.0, 12.5),
            Vec3::new(8.0, 2.0, 12.5),
            Vec3::new(8.0, 8.0, 12.5),
        ));
        let d = ws.min_distance();
        assert!((d - 12.5).abs() < 1e-6);

        // 10 x 20 x 30 box -> volume 6000, surface area 2200
        ws.clear();
        let (x, y, z) = (10.0, 20.0, 30.0);
        let p = [
            Vec3::new(0.0, 0.0, 0.0),
            Vec3::new(x, 0.0, 0.0),
            Vec3::new(x, y, 0.0),
            Vec3::new(0.0, y, 0.0),
            Vec3::new(0.0, 0.0, z),
            Vec3::new(x, 0.0, z),
            Vec3::new(x, y, z),
            Vec3::new(0.0, y, z),
        ];
        let faces = [
            (0, 2, 1), (0, 3, 2), // bottom
            (4, 5, 6), (4, 6, 7), // top
            (0, 1, 5), (0, 5, 4), // front
            (2, 3, 7), (2, 7, 6), // back
            (0, 4, 7), (0, 7, 3), // left
            (1, 2, 6), (1, 6, 5), // right
        ];
        for (a, b, c) in faces {
            ws.tris_a.push(Tri3::new(p[a], p[b], p[c]));
        }
        assert_eq!(ws.volume_area(), 12);
        assert!((ws.out_3d[0] - 6000.0).abs() < 1e-6);
        assert!((ws.out_3d[1] - 2200.0).abs() < 1e-6);
    }

    #[test]
    fn sketch_wasm_evaluate_and_dof() {
        let mut sw = SketchWorkspace::new();
        sw.entity_order.push(1);
        sw.entities.insert(
            1,
            SketchEntity::Seg {
                x1: 0.0,
                y1: 0.0,
                x2: 100.0,
                y2: 0.0,
            },
        );
        sw.constraints.push(SketchConstraintItem {
            kind: 2, // horizontal
            e1: 1,
            pt1: 0,
            e2: u32::MAX,
            pt2: 0,
            target: 0.0,
            has_target: false,
            tol: 1e-3,
            driven: false,
        });
        sw.constraints.push(SketchConstraintItem {
            kind: 8, // distance
            e1: 1,
            pt1: 1,
            e2: 1,
            pt2: 2,
            target: 100.0,
            has_target: true,
            tol: 1e-3,
            driven: false,
        });
        let mut summary = [0.0_f64; 8];
        assert_eq!(sw.evaluate(&mut summary), 2);
        assert_eq!(summary[0] as usize, 4); // unknowns
        assert_eq!(summary[1] as usize, 2); // equations
        assert_eq!(summary[2] as usize, 2); // rank
        assert_eq!(summary[3] as usize, 2); // dof
        assert_eq!(summary[6] as usize, 0); // no conflict
    }
}
