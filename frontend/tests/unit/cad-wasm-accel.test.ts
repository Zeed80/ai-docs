import fs from "node:fs";
import path from "node:path";
import { beforeAll, describe, expect, it } from "vitest";
import type { CadIr, IrEntity } from "@/lib/studio-api";
import {
  CadSpatialAccelerator,
  initCadWasmFromBytes,
  isCadWasmReady,
} from "@/lib/cad-wasm-accel";

function makeIr(entities: IrEntity[]): CadIr {
  return {
    version: "1",
    source: {
      image_width: 2000,
      image_height: 1400,
      scale_mm_per_px: 0.1,
    },
    entities,
    unresolved_regions: [],
  } as unknown as CadIr;
}

describe("aidocs_cad_wasm browser CAD geometry accelerator", () => {
  beforeAll(async () => {
    const wasmPath = path.resolve(
      process.cwd(),
      "public/wasm/aidocs_cad_wasm.wasm",
    );
    const bytes = fs.readFileSync(wasmPath);
    const ok = await initCadWasmFromBytes(bytes);
    expect(ok).toBe(true);
    expect(isCadWasmReady()).toBe(true);
  });

  it("snaps to endpoints, midpoints, local intersections, circle centers/tangents, and ortho", () => {
    const entities: IrEntity[] = [
      {
        id: "seg-1",
        type: "segment",
        p1: { x: 0, y: 0 },
        p2: { x: 100, y: 100 },
        line_class: "contour",
        width_class: "main",
        assurance: "inferred",
      } as IrEntity,
      {
        id: "seg-2",
        type: "segment",
        p1: { x: 0, y: 100 },
        p2: { x: 100, y: 0 },
        line_class: "contour",
        width_class: "main",
        assurance: "inferred",
      } as IrEntity,
      {
        id: "cir-1",
        type: "circle",
        center: { x: 300, y: 100 },
        radius: 20,
        line_class: "thin",
        width_class: "thin",
        assurance: "inferred",
      } as IrEntity,
    ];
    const ir = makeIr(entities);
    const accel = new CadSpatialAccelerator();
    expect(accel.rebuild(entities)).toBe(true);

    // Endpoint
    const sEnd = accel.snap(ir, 2, 1.5, null, 10, { osnap: true });
    expect(sEnd.backend).toBe("wasm");
    expect(sEnd.kind).toBe("endpoint");
    expect(sEnd.x).toBeCloseTo(0, 5);
    expect(sEnd.y).toBeCloseTo(0, 5);

    // Intersection / midpoint at (50, 50)
    const sMid = accel.snap(ir, 51, 49, null, 10, { osnap: true });
    expect(["midpoint", "intersection"]).toContain(sMid.kind);
    expect(sMid.x).toBeCloseTo(50, 5);
    expect(sMid.y).toBeCloseTo(50, 5);

    // Circle center
    const sCenter = accel.snap(ir, 302, 98, null, 10, { osnap: true });
    expect(sCenter.kind).toBe("center");
    expect(sCenter.x).toBeCloseTo(300, 5);
    expect(sCenter.y).toBeCloseTo(100, 5);

    // Hard ortho
    const sOrtho = accel.snap(ir, 180, 12, { x: 100, y: 0 }, 8, {
      osnap: false,
      ortho: true,
    });
    expect(sOrtho.kind).toBe("ortho");
    expect(sOrtho.x).toBeCloseTo(180, 5);
    expect(sOrtho.y).toBeCloseTo(0, 5);
  });

  it("performs window/crossing box-selection and viewport culling", () => {
    const entities: IrEntity[] = [
      {
        id: "a",
        type: "segment",
        p1: { x: 10, y: 10 },
        p2: { x: 40, y: 40 },
        line_class: "contour",
        width_class: "main",
        assurance: "inferred",
      } as IrEntity,
      {
        id: "b",
        type: "segment",
        p1: { x: 30, y: 30 },
        p2: { x: 150, y: 150 },
        line_class: "contour",
        width_class: "main",
        assurance: "inferred",
      } as IrEntity,
      {
        id: "c",
        type: "circle",
        center: { x: 900, y: 900 },
        radius: 15,
        line_class: "axis",
        width_class: "thin",
        assurance: "inferred",
      } as IrEntity,
    ];
    const accel = new CadSpatialAccelerator();
    accel.rebuild(entities);

    // Window (fully inside [0..50, 0..50]) -> only "a"
    expect(accel.selectRect(entities, { x0: 0, y0: 0, x1: 50, y1: 50 }, false)).toEqual(["a"]);
    // Crossing -> both "a" and "b"
    expect(accel.selectRect(entities, { x0: 0, y0: 0, x1: 50, y1: 50 }, true)).toEqual([
      "a",
      "b",
    ]);

    // Viewport culling keeps on-screen entities + alwaysKeepIds
    const culled = accel.cullViewport(
      entities,
      { x0: 0, y0: 0, x1: 200, y1: 200 },
      1,
      new Set(["c"]),
    );
    expect(culled.map((e) => e.id).sort()).toEqual(["a", "b", "c"]);
    const culledNoKeep = accel.cullViewport(
      entities,
      { x0: 0, y0: 0, x1: 200, y1: 200 },
      1,
    );
    expect(culledNoKeep.map((e) => e.id)).toEqual(["a", "b"]);
  });

  it("snaps on 2,000 segments in sub-millisecond average latency", () => {
    const entities: IrEntity[] = [];
    for (let i = 0; i < 2000; i++) {
      const gx = (i % 50) * 40;
      const gy = Math.floor(i / 50) * 40;
      entities.push({
        id: `s-${i}`,
        type: "segment",
        p1: { x: gx, y: gy },
        p2: { x: gx + 30, y: gy + 25 },
        line_class: "contour",
        width_class: "main",
        assurance: "inferred",
      } as IrEntity);
    }
    const ir = makeIr(entities);
    const accel = new CadSpatialAccelerator();
    accel.rebuild(entities);

    const t0 = performance.now();
    for (let k = 0; k < 100; k++) {
      const res = accel.snap(ir, (k % 50) * 40 + 1, Math.floor(k / 50) * 40 + 1, null, 8, {
        osnap: true,
      });
      expect(res.backend).toBe("wasm");
      expect(res.kind).toBe("endpoint");
    }
    const avgMs = (performance.now() - t0) / 100;
    expect(avgMs).toBeLessThan(1.0);
  });
});
