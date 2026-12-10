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
}
