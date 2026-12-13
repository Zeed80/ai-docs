import fs from "node:fs";
import path from "node:path";
import { beforeAll, describe, expect, it } from "vitest";
import type { CadIr, IrConstraint, IrEntity } from "@/lib/studio-api";
import {
  CadSpatialAccelerator,
  computeMesh3dMassProperties,
  evaluateSketchLocalWasm,
  initCadWasmFromBytes,
  isCadWasmReady,
  measureExact3dClearance,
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

  it("computes exact 3D mesh-to-mesh clearance and volume/area in WASM", () => {
    const faceA = {
      vertices: [
        [0, 0, 0],
        [20, 0, 0],
        [20, 20, 0],
        [0, 20, 0],
      ] as [number, number, number][],
      triangles: [
        [0, 1, 2],
        [0, 2, 3],
      ] as [number, number, number][],
    };
    const faceB = {
      vertices: [
        [5, 5, 14.25],
        [15, 5, 14.25],
        [15, 15, 14.25],
      ] as [number, number, number][],
      triangles: [[0, 1, 2]] as [number, number, number][],
    };
    const clearance = measureExact3dClearance(faceA, faceB);
    expect(clearance).not.toBeNull();
    expect(clearance!.backend).toBe("wasm");
    expect(clearance!.minDistanceMm).toBeCloseTo(14.25, 4);
    expect(clearance!.dz).toBeCloseTo(14.25, 4);

    // 10 x 10 x 10 cube -> volume 1000, area 600
    const cubeVerts: [number, number, number][] = [
      [0, 0, 0], [10, 0, 0], [10, 10, 0], [0, 10, 0],
      [0, 0, 10], [10, 0, 10], [10, 10, 10], [0, 10, 10],
    ];
    const cubeTris: [number, number, number][] = [
      [0, 2, 1], [0, 3, 2],
      [4, 5, 6], [4, 6, 7],
      [0, 1, 5], [0, 5, 4],
      [2, 3, 7], [2, 7, 6],
      [0, 4, 7], [0, 7, 3],
      [1, 2, 6], [1, 6, 5],
    ];
    const mass = computeMesh3dMassProperties([{ vertices: cubeVerts, triangles: cubeTris }]);
    expect(mass).not.toBeNull();
    expect(mass!.backend).toBe("wasm");
    expect(mass!.volumeMm3).toBeCloseTo(1000, 3);
    expect(mass!.areaMm2).toBeCloseTo(600, 3);
  });

  it("evaluates 2D sketch constraints and DoF locally in WASM", () => {
    const entities: IrEntity[] = [
      {
        id: "s1",
        type: "segment",
        p1: { x: 0, y: 0 },
        p2: { x: 100, y: 0 },
        line_class: "contour",
        width_class: "main",
        assurance: "inferred",
      } as IrEntity,
      {
        id: "c1",
        type: "circle",
        center: { x: 50, y: 50 },
        radius: 10,
        line_class: "contour",
        width_class: "main",
        assurance: "inferred",
      } as IrEntity,
    ];
    const constraints: IrConstraint[] = [
      {
        id: "k1",
        kind: "horizontal",
        refs: [],
        entity_ids: ["s1"],
        value: null,
        parameter: null,
        tolerance: 1e-3,
        enabled: true,
      },
      {
        id: "k2",
        kind: "diameter",
        refs: [],
        entity_ids: ["c1"],
        value: 20,
        parameter: null,
        tolerance: 1e-3,
        enabled: true,
      },
    ];
    const res = evaluateSketchLocalWasm(entities, constraints);
    expect(res).not.toBeNull();
    expect(res!.violated).toBe(0);
    expect(res!.checks.every((c) => c.ok)).toBe(true);
    expect(res!.dof.unknowns).toBe(7);
    expect(res!.dof.equations).toBe(2);
    expect(res!.dof.rank).toBe(2);
    expect(res!.dof.dof).toBe(5);
    expect(res!.dof.state).toBe("under_constrained");
  });
});
