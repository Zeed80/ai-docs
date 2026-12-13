/**
 * Client-side Rust -> WebAssembly 2D CAD spatial & tessellation accelerator (`R4-Web`).
 *
 * Loads `/wasm/aidocs_cad_wasm.wasm` lazily once per browser tab and provides:
 * - O(1) spatial-grid object snapping (endpoints, midpoints, centers, local
 *   segment intersections, circle/arc tangents, hard/soft ortho) instead of O(N^2) JS;
 * - spatial window/crossing box-selection (`selectRect`);
 * - viewport frustum culling + sub-pixel LOD (`cullViewport`);
 * - adaptive chordal arc/circle/segment batch tessellation onto `<canvas>`.
 *
 * Falls back transparently to pure TypeScript (`geometry.ts`) when WASM is
 * still loading or unavailable (SSR / jsdom).
 */

import { CadIr, IrCadParameter, IrConstraint, IrEntity, IrLineClass } from "@/lib/studio-api";
import type { SketchConstraintCheck, SketchDofReport } from "@/lib/cad-sketch-api";
import { entityBBox, Rect, selectByRect, snapPoint } from "@/components/cad/geometry";

interface CadWasmExports {
  memory: WebAssembly.Memory;
  scene_clear(): void;
  scene_reserve(n: number): void;
  scene_push_aabb(
    entityIdx: number,
    layerId: number,
    x0: number,
    y0: number,
    x1: number,
    y1: number,
  ): void;
  scene_push_segment(
    entityIdx: number,
    layerId: number,
    x1: number,
    y1: number,
    x2: number,
    y2: number,
  ): void;
  scene_push_circle(
    entityIdx: number,
    layerId: number,
    cx: number,
    cy: number,
    r: number,
  ): void;
  scene_push_arc(
    entityIdx: number,
    layerId: number,
    cx: number,
    cy: number,
    r: number,
    startDeg: number,
    endDeg: number,
  ): void;
  scene_push_vertex(x: number, y: number, kind: number): void;
  scene_finalize(): number;
  scene_snap(
    x: number,
    y: number,
    anchorX: number,
    anchorY: number,
    hasAnchor: number,
    tolPx: number,
    osnap: number,
    ortho: number,
  ): number;
  scene_select_rect(
    x0: number,
    y0: number,
    x1: number,
    y1: number,
    crossing: number,
  ): number;
  scene_cull_viewport(
    vx0: number,
    vy0: number,
    vx1: number,
    vy1: number,
    minExtentWorld: number,
  ): number;
  scene_tessellate_visible(
    vx0: number,
    vy0: number,
    vx1: number,
    vy1: number,
    pxPerUnit: number,
    layerMask: number,
  ): number;
  result_f64_ptr(): number;
  result_u32_ptr(): number;
  result_f32_ptr(): number;
  // R5-Web3D: exact 3D B-Rep tessellation clearance & mass properties
  mesh3d_clear?: () => void;
  mesh3d_push_tri?: (
    group: number,
    x0: number,
    y0: number,
    z0: number,
    x1: number,
    y1: number,
    z1: number,
    x2: number,
    y2: number,
    z2: number,
  ) => void;
  mesh3d_push_seg?: (
    group: number,
    x0: number,
    y0: number,
    z0: number,
    x1: number,
    y1: number,
    z1: number,
  ) => void;
  mesh3d_min_distance?: () => number;
  mesh3d_volume_area?: () => number;
  result_3d_f64_ptr?: () => number;
  // R5-Web2D: 0 ms in-browser 2D sketch constraint evaluator & DoF analyzer
  sketch_clear?: () => void;
  sketch_push_segment?: (id: number, x1: number, y1: number, x2: number, y2: number) => void;
  sketch_push_circle?: (id: number, cx: number, cy: number, r: number) => void;
  sketch_push_constraint?: (
    kind: number,
    e1: number,
    pt1: number,
    e2: number,
    pt2: number,
    target: number,
    hasTarget: number,
    tol: number,
    driven: number,
  ) => void;
  sketch_evaluate?: () => number;
  sketch_checks_f32_ptr?: () => number;
}

export const LAYER_TO_ID: Record<IrLineClass, number> = {
  contour: 0,
  thin: 1,
  axis: 2,
  hidden: 3,
  dim: 4,
  hatch: 5,
};

export const ID_TO_LAYER: readonly IrLineClass[] = [
  "contour",
  "thin",
  "axis",
  "hidden",
  "dim",
  "hatch",
];

export type SnapKind =
  | "none"
  | "endpoint"
  | "midpoint"
  | "center"
  | "intersection"
  | "tangent"
  | "ortho";

const KIND_MAP: readonly SnapKind[] = [
  "none",
  "endpoint",
  "midpoint",
  "center",
  "intersection",
  "tangent",
  "ortho",
];

export interface SnapResult {
  x: number;
  y: number;
  kind: SnapKind;
  elapsedUs: number;
  backend: "wasm" | "js";
}

let wasmExports: CadWasmExports | null = null;
let wasmInitPromise: Promise<boolean> | null = null;

/** Instantiate the CAD WASM module directly from raw bytes (used in Vitest / Node). */
export async function initCadWasmFromBytes(bytes: BufferSource): Promise<boolean> {
  if (wasmExports) return true;
  try {
    const inst = await WebAssembly.instantiate(bytes, {});
    wasmExports = inst.instance.exports as unknown as CadWasmExports;
    return true;
  } catch {
    return false;
  }
}

/** Lazily load `/wasm/aidocs_cad_wasm.wasm` once in the browser. */
export function initCadWasm(): Promise<boolean> {
  if (wasmExports) return Promise.resolve(true);
  if (typeof window === "undefined" || typeof WebAssembly === "undefined") {
    return Promise.resolve(false);
  }
  if (!wasmInitPromise) {
    wasmInitPromise = (async () => {
      try {
        const res = await fetch("/wasm/aidocs_cad_wasm.wasm", {
          credentials: "same-origin",
        });
        if (!res.ok) return false;
        let instance: WebAssembly.Instance;
        if (typeof WebAssembly.instantiateStreaming === "function") {
          try {
            const streamed = await WebAssembly.instantiateStreaming(res.clone(), {});
            instance = streamed.instance;
          } catch {
            const buf = await res.arrayBuffer();
            instance = (await WebAssembly.instantiate(buf, {})).instance;
          }
        } else {
          const buf = await res.arrayBuffer();
          instance = (await WebAssembly.instantiate(buf, {})).instance;
        }
        wasmExports = instance.exports as unknown as CadWasmExports;
        return true;
      } catch {
        return false;
      }
    })();
  }
  return wasmInitPromise;
}

export function isCadWasmReady(): boolean {
  return wasmExports !== null;
}

export class CadSpatialAccelerator {
  private indexedEntities: readonly IrEntity[] = [];
  private builtWithWasm = false;
  public lastBuildMs = 0;

  /** Upload `entities` into the Rust/WASM uniform spatial hash grid. */
  rebuild(entities: readonly IrEntity[]): boolean {
    this.indexedEntities = entities;
    const mod = wasmExports;
    if (!mod) {
      this.builtWithWasm = false;
      return false;
    }

    const t0 = performance.now();
    mod.scene_clear();
    mod.scene_reserve(entities.length);

    for (let i = 0; i < entities.length; i++) {
      const e = entities[i];
      const layerId = LAYER_TO_ID[e.line_class] ?? 0;
      const bb = entityBBox(e);
      if (bb) {
        mod.scene_push_aabb(i, layerId, bb.x0, bb.y0, bb.x1, bb.y1);
      }

      if (e.type === "segment" && e.p1 && e.p2) {
        mod.scene_push_segment(i, layerId, e.p1.x, e.p1.y, e.p2.x, e.p2.y);
      } else if (e.type === "circle" && e.center && e.radius && e.radius > 0) {
        mod.scene_push_circle(i, layerId, e.center.x, e.center.y, e.radius);
      } else if (e.type === "arc" && e.center && e.radius && e.radius > 0) {
        mod.scene_push_arc(
          i,
          layerId,
          e.center.x,
          e.center.y,
          e.radius,
          e.start_angle ?? 0,
          e.end_angle ?? 360,
        );
      } else if (e.type === "polyline" && e.points && e.points.length >= 2) {
        for (let k = 0; k < e.points.length - 1; k++) {
          const a = e.points[k];
          const b = e.points[k + 1];
          mod.scene_push_segment(i, layerId, a.x, a.y, b.x, b.y);
        }
        if (e.closed && e.points.length >= 3) {
          const last = e.points[e.points.length - 1];
          const first = e.points[0];
          mod.scene_push_segment(i, layerId, last.x, last.y, first.x, first.y);
        }
      } else {
        if (e.p1) mod.scene_push_vertex(e.p1.x, e.p1.y, 1);
        if (e.p2) mod.scene_push_vertex(e.p2.x, e.p2.y, 1);
        if (e.center) mod.scene_push_vertex(e.center.x, e.center.y, 3);
        if (e.points) {
          for (const pt of e.points) mod.scene_push_vertex(pt.x, pt.y, 1);
        }
      }
    }

    mod.scene_finalize();
    this.lastBuildMs = performance.now() - t0;
    this.builtWithWasm = true;
    return true;
  }

  /** Ensure WASM scene matches `entities` (handles late WASM load cleanly). */
  ensureSynced(entities: readonly IrEntity[]): void {
    if (wasmExports && (!this.builtWithWasm || this.indexedEntities !== entities)) {
      this.rebuild(entities);
    }
  }

  snap(
    ir: CadIr,
    x: number,
    y: number,
    anchor: { x: number; y: number } | null,
    tolPx: number,
    opts: { osnap?: boolean; ortho?: boolean } = {},
  ): SnapResult {
    const t0 = performance.now();
    const mod = wasmExports;
    if (mod && this.builtWithWasm) {
      const kindIdx = mod.scene_snap(
        x,
        y,
        anchor?.x ?? 0,
        anchor?.y ?? 0,
        anchor ? 1 : 0,
        tolPx,
        opts.osnap === false ? 0 : 1,
        opts.ortho ? 1 : 0,
      );
      const ptr = mod.result_f64_ptr();
      const view = new Float64Array(mod.memory.buffer, ptr, 3);
      return {
        x: view[0],
        y: view[1],
        kind: KIND_MAP[kindIdx] ?? "none",
        elapsedUs: Math.round((performance.now() - t0) * 1000),
        backend: "wasm",
      };
    }

    const pt = snapPoint(ir, x, y, anchor, tolPx, opts);
    const moved = Math.hypot(pt.x - x, pt.y - y) > 1e-6;
    return {
      x: pt.x,
      y: pt.y,
      kind: moved ? "endpoint" : "none",
      elapsedUs: Math.round((performance.now() - t0) * 1000),
      backend: "js",
    };
  }

  selectRect(entities: IrEntity[], rect: Rect, crossing: boolean): string[] {
    const mod = wasmExports;
    if (mod && this.builtWithWasm && this.indexedEntities === entities) {
      const count = mod.scene_select_rect(
        rect.x0,
        rect.y0,
        rect.x1,
        rect.y1,
        crossing ? 1 : 0,
      );
      if (count === 0) return [];
      const ptr = mod.result_u32_ptr();
      const view = new Uint32Array(mod.memory.buffer, ptr, count);
      const out: string[] = [];
      for (let i = 0; i < count; i++) {
        const ent = entities[view[i]];
        if (ent) out.push(ent.id);
      }
      return out;
    }
    return selectByRect(entities, rect, crossing);
  }

  /** Frustum-cull entities outside `viewport` while always preserving `alwaysKeepIds`. */
  cullViewport(
    entities: IrEntity[],
    viewport: Rect,
    zoom: number,
    alwaysKeepIds?: ReadonlySet<string>,
  ): IrEntity[] {
    const mod = wasmExports;
    if (!mod || !this.builtWithWasm || this.indexedEntities !== entities) {
      return entities;
    }
    const minWorld = zoom > 0 ? 0.65 / zoom : 0;
    const count = mod.scene_cull_viewport(
      viewport.x0,
      viewport.y0,
      viewport.x1,
      viewport.y1,
      minWorld,
    );
    const ptr = mod.result_u32_ptr();
    const view = new Uint32Array(mod.memory.buffer, ptr, count);
    const kept = new Uint8Array(entities.length);
    const result: IrEntity[] = [];
    for (let i = 0; i < count; i++) {
      const idx = view[i];
      if (idx < entities.length && kept[idx] === 0) {
        kept[idx] = 1;
        result.push(entities[idx]);
      }
    }
    if (alwaysKeepIds && alwaysKeepIds.size > 0) {
      for (let i = 0; i < entities.length; i++) {
        if (kept[i] === 0 && alwaysKeepIds.has(entities[i].id)) {
          result.push(entities[i]);
        }
      }
    }
    return result;
  }

  /**
   * Tessellate visible segments/circles/arcs in Rust/WASM and batch-stroke them onto
   * a 2D `<canvas>` grouped by `IrLineClass`. Returns the number of drawn segments.
   */
  tessellateToCanvas(
    ctx: CanvasRenderingContext2D,
    viewport: Rect,
    zoom: number,
    pan: { x: number; y: number },
    layerColors: Record<IrLineClass, string>,
    hiddenLayers: ReadonlySet<IrLineClass>,
    dpr = 1,
  ): number {
    const mod = wasmExports;
    if (!mod || !this.builtWithWasm) return 0;

    let layerMask = 0;
    for (let id = 0; id < ID_TO_LAYER.length; id++) {
      if (!hiddenLayers.has(ID_TO_LAYER[id])) {
        layerMask |= 1 << id;
      }
    }
    const segCount = mod.scene_tessellate_visible(
      viewport.x0,
      viewport.y0,
      viewport.x1,
      viewport.y1,
      zoom,
      layerMask >>> 0,
    );
    if (segCount === 0) return 0;

    const ptr = mod.result_f32_ptr();
    const verts = new Float32Array(mod.memory.buffer, ptr, segCount * 5);

    ctx.save();
    ctx.setTransform(dpr * zoom, 0, 0, dpr * zoom, dpr * pan.x, dpr * pan.y);
    ctx.lineCap = "round";

    for (let layerId = 0; layerId < ID_TO_LAYER.length; layerId++) {
      if ((layerMask & (1 << layerId)) === 0) continue;
      const cls = ID_TO_LAYER[layerId];
      ctx.beginPath();
      let hasAny = false;
      for (let i = 0; i < segCount; i++) {
        const base = i * 5;
        if ((verts[base + 4] | 0) !== layerId) continue;
        ctx.moveTo(verts[base], verts[base + 1]);
        ctx.lineTo(verts[base + 2], verts[base + 3]);
        hasAny = true;
      }
      if (!hasAny) continue;
      ctx.strokeStyle = layerColors[cls] ?? "#a1a1aa";
      ctx.lineWidth = (cls === "contour" ? 2.0 : 1.25) / Math.max(0.25, zoom);
      if (cls === "axis") {
        ctx.setLineDash([12 / zoom, 3 / zoom, 3 / zoom, 3 / zoom]);
      } else if (cls === "hidden") {
        ctx.setLineDash([8 / zoom, 4 / zoom]);
      } else {
        ctx.setLineDash([]);
      }
      ctx.stroke();
    }

    ctx.restore();
    return segCount;
  }
}

// ── R5-Web3D: Exact 3D Clearance & Mass Properties ──────────────────────────

export interface Mesh3dEntityInput {
  vertices?: [number, number, number][];
  triangles?: [number, number, number][];
  points?: [number, number, number][];
}

export interface Exact3dClearanceResult {
  minDistanceMm: number;
  pointA: { x: number; y: number; z: number };
  pointB: { x: number; y: number; z: number };
  dx: number;
  dy: number;
  dz: number;
  backend: "wasm" | "js";
}

function pushMesh3dEntity(
  mod: CadWasmExports,
  group: 0 | 1,
  entity: Mesh3dEntityInput,
): boolean {
  let pushed = false;
  if (entity.vertices && entity.triangles && mod.mesh3d_push_tri) {
    const verts = entity.vertices;
    for (const [i0, i1, i2] of entity.triangles) {
      const a = verts[i0];
      const b = verts[i1];
      const c = verts[i2];
      if (!a || !b || !c) continue;
      mod.mesh3d_push_tri(group, a[0], a[1], a[2], b[0], b[1], b[2], c[0], c[1], c[2]);
      pushed = true;
    }
  }
  if (entity.points && entity.points.length >= 2 && mod.mesh3d_push_seg) {
    const pts = entity.points;
    for (let i = 0; i + 1 < pts.length; i++) {
      const a = pts[i];
      const b = pts[i + 1];
      mod.mesh3d_push_seg(group, a[0], a[1], a[2], b[0], b[1], b[2]);
      pushed = true;
    }
  }
  return pushed;
}

/**
 * Compute exact minimum 3D Euclidean clearance distance between two B-Rep
 * face meshes and/or edge polylines using Rust/WASM (`aidocs_cad_wasm`).
 */
export function measureExact3dClearance(
  entityA: Mesh3dEntityInput,
  entityB: Mesh3dEntityInput,
): Exact3dClearanceResult | null {
  const mod = wasmExports;
  if (
    mod &&
    mod.mesh3d_clear &&
    mod.mesh3d_min_distance &&
    mod.result_3d_f64_ptr
  ) {
    mod.mesh3d_clear();
    const okA = pushMesh3dEntity(mod, 0, entityA);
    const okB = pushMesh3dEntity(mod, 1, entityB);
    if (okA && okB) {
      const dist = mod.mesh3d_min_distance();
      if (Number.isFinite(dist) && dist >= 0) {
        const ptr = mod.result_3d_f64_ptr();
        const out = new Float64Array(mod.memory.buffer, ptr, 8);
        const pointA = { x: out[1], y: out[2], z: out[3] };
        const pointB = { x: out[4], y: out[5], z: out[6] };
        return {
          minDistanceMm: out[0],
          pointA,
          pointB,
          dx: pointB.x - pointA.x,
          dy: pointB.y - pointA.y,
          dz: pointB.z - pointA.z,
          backend: "wasm",
        };
      }
    }
  }

  // Pure-TS vertex-to-vertex fallback when WASM is not yet instantiated
  const ptsA = entityA.vertices ?? entityA.points ?? [];
  const ptsB = entityB.vertices ?? entityB.points ?? [];
  if (!ptsA.length || !ptsB.length) return null;
  let bestD2 = Infinity;
  let bestA = ptsA[0];
  let bestB = ptsB[0];
  const stepA = Math.max(1, Math.floor(ptsA.length / 256));
  const stepB = Math.max(1, Math.floor(ptsB.length / 256));
  for (let i = 0; i < ptsA.length; i += stepA) {
    const a = ptsA[i];
    for (let j = 0; j < ptsB.length; j += stepB) {
      const b = ptsB[j];
      const dx = b[0] - a[0];
      const dy = b[1] - a[1];
      const dz = b[2] - a[2];
      const d2 = dx * dx + dy * dy + dz * dz;
      if (d2 < bestD2) {
        bestD2 = d2;
        bestA = a;
        bestB = b;
      }
    }
  }
  if (!Number.isFinite(bestD2)) return null;
  return {
    minDistanceMm: Math.sqrt(bestD2),
    pointA: { x: bestA[0], y: bestA[1], z: bestA[2] },
    pointB: { x: bestB[0], y: bestB[1], z: bestB[2] },
    dx: bestB[0] - bestA[0],
    dy: bestB[1] - bestA[1],
    dz: bestB[2] - bestA[2],
    backend: "js",
  };
}

export interface Mesh3dMassProperties {
  volumeMm3: number;
  areaMm2: number;
  centroid: { x: number; y: number; z: number };
  backend: "wasm" | "js";
}

/**
 * Compute exact divergence-theorem volume, surface area, and area-weighted
 * centroid of a closed 3D face mesh collection via Rust/WASM.
 */
export function computeMesh3dMassProperties(
  faces: Array<{
    vertices: [number, number, number][];
    triangles: [number, number, number][];
  }>,
): Mesh3dMassProperties | null {
  const mod = wasmExports;
  if (
    mod &&
    mod.mesh3d_clear &&
    mod.mesh3d_push_tri &&
    mod.mesh3d_volume_area &&
    mod.result_3d_f64_ptr
  ) {
    mod.mesh3d_clear();
    let count = 0;
    for (const face of faces) {
      const verts = face.vertices;
      for (const [i0, i1, i2] of face.triangles) {
        const a = verts[i0];
        const b = verts[i1];
        const c = verts[i2];
        if (!a || !b || !c) continue;
        mod.mesh3d_push_tri(0, a[0], a[1], a[2], b[0], b[1], b[2], c[0], c[1], c[2]);
        count++;
      }
    }
    if (count === 0) return null;
    mod.mesh3d_volume_area();
    const ptr = mod.result_3d_f64_ptr();
    const out = new Float64Array(mod.memory.buffer, ptr, 8);
    return {
      volumeMm3: out[0],
      areaMm2: out[1],
      centroid: { x: out[2], y: out[3], z: out[4] },
      backend: "wasm",
    };
  }
  return null;
}

// ── R5-Web2D: 0 ms In-Browser Sketch Constraint Evaluator & DoF Analyzer ────

const CONSTRAINT_KIND_CODE: Record<string, number> = {
  coincident: 1,
  horizontal: 2,
  vertical: 3,
  parallel: 4,
  perpendicular: 5,
  concentric: 6,
  equal: 7,
  distance: 8,
  radius: 9,
  diameter: 10,
  angle: 11,
};

const POINT_CODE: Record<string, number> = {
  p1: 1,
  p2: 2,
  center: 3,
};

const DOF_STATE_MAP: readonly SketchDofReport["state"][] = [
  "unconstrained",
  "under_constrained",
  "well_constrained",
  "over_constrained",
];

/**
 * Evaluate 2D sketch constraints and Jacobian-rank DoF locally in Rust/WASM
 * with zero network latency. Returns `null` if WASM is not yet loaded so the
 * caller can fall back to `/api/cad-sketch/evaluate`.
 */
export function evaluateSketchLocalWasm(
  entities: IrEntity[],
  constraints: IrConstraint[],
  parameters: IrCadParameter[] = [],
): {
  checks: SketchConstraintCheck[];
  violated: number;
  dof: SketchDofReport;
} | null {
  const mod = wasmExports;
  if (
    !mod ||
    !mod.sketch_clear ||
    !mod.sketch_push_segment ||
    !mod.sketch_push_circle ||
    !mod.sketch_push_constraint ||
    !mod.sketch_evaluate ||
    !mod.result_3d_f64_ptr ||
    !mod.sketch_checks_f32_ptr
  ) {
    return null;
  }

  const enabled = constraints.filter((c) => c.enabled !== false);
  const paramMap = new Map<string, number>();
  for (const p of parameters) {
    paramMap.set(p.name, p.value);
  }

  const idToNum = new Map<string, number>();
  mod.sketch_clear();
  let nextId = 1;
  for (const ent of entities) {
    if (ent.type === "segment" && ent.p1 && ent.p2) {
      const nid = nextId++;
      idToNum.set(ent.id, nid);
      mod.sketch_push_segment(nid, ent.p1.x, ent.p1.y, ent.p2.x, ent.p2.y);
    } else if ((ent.type === "circle" || ent.type === "arc") && ent.center && ent.radius != null) {
      const nid = nextId++;
      idToNum.set(ent.id, nid);
      mod.sketch_push_circle(nid, ent.center.x, ent.center.y, ent.radius);
    }
  }

  const U32_MAX = 0xffffffff;
  for (const c of enabled) {
    const kindCode = CONSTRAINT_KIND_CODE[c.kind] ?? 0;
    let e1 = U32_MAX;
    let pt1 = 0;
    let e2 = U32_MAX;
    let pt2 = 0;
    if (c.refs && c.refs.length > 0) {
      e1 = idToNum.get(c.refs[0].entity_id) ?? U32_MAX;
      pt1 = POINT_CODE[c.refs[0].point] ?? 0;
      if (c.refs.length > 1) {
        e2 = idToNum.get(c.refs[1].entity_id) ?? U32_MAX;
        pt2 = POINT_CODE[c.refs[1].point] ?? 0;
      }
    } else if (c.entity_ids && c.entity_ids.length > 0) {
      e1 = idToNum.get(c.entity_ids[0]) ?? U32_MAX;
      if (c.entity_ids.length > 1) {
        e2 = idToNum.get(c.entity_ids[1]) ?? U32_MAX;
      }
    }
    const targetVal = c.parameter ? paramMap.get(c.parameter) : c.value;
    const hasTarget = targetVal !== undefined && targetVal !== null && Number.isFinite(targetVal);
    mod.sketch_push_constraint(
      kindCode,
      e1,
      pt1,
      e2,
      pt2,
      hasTarget ? Number(targetVal) : 0,
      hasTarget ? 1 : 0,
      c.tolerance ?? 1e-4,
      c.driven ? 1 : 0,
    );
  }

  const count = mod.sketch_evaluate();
  const sumPtr = mod.result_3d_f64_ptr();
  const sum = new Float64Array(mod.memory.buffer, sumPtr, 8);
  const chkPtr = mod.sketch_checks_f32_ptr();
  const chk = new Float32Array(mod.memory.buffer, chkPtr, count * 2);

  const checks: SketchConstraintCheck[] = enabled.map((c, idx) => {
    const entityIds = c.refs?.length
      ? c.refs.map((r) => r.entity_id)
      : [...(c.entity_ids ?? [])];
    if (c.driven) {
      return {
        constraint_id: c.id,
        ok: true,
        message: "справочный размер",
        entity_ids: entityIds,
      };
    }
    const ok = chk[idx * 2] > 0.5;
    const residual = chk[idx * 2 + 1];
    return {
      constraint_id: c.id,
      ok,
      message:
        residual < 0
          ? "недостаточно или неверно заданы ссылки ограничения"
          : `остаток ${Number(residual.toPrecision(6))}`,
      entity_ids: entityIds,
    };
  });

  const stateIdx = Math.max(0, Math.min(3, Math.round(sum[4])));
  return {
    checks,
    violated: Math.round(sum[7]),
    dof: {
      unknowns: Math.round(sum[0]),
      equations: Math.round(sum[1]),
      rank: Math.round(sum[2]),
      dof: Math.round(sum[3]),
      state: DOF_STATE_MAP[stateIdx],
      redundant: sum[5] > 0.5,
      conflict: sum[6] > 0.5,
    },
  };
}
