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

import { CadIr, IrEntity, IrLineClass } from "@/lib/studio-api";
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
