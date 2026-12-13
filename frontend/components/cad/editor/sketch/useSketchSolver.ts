"use client";

import { useEffect, useState } from "react";

import {
  evaluateSketch,
  type SketchConstraintCheck,
  type SketchDofReport,
} from "@/lib/cad-sketch-api";
import { evaluateSketchLocalWasm, initCadWasm } from "@/lib/cad-wasm-accel";
import type { IrConstraint, IrEntity } from "@/lib/studio-api";

/** Ф4 + R5-Web2D: live DOF/violated feedback as the sketch changes, WITHOUT solving.
 * Evaluates locally in Rust/WASM (`aidocs_cad_wasm`) at 0 ms network latency when
 * available, falling back seamlessly to `/api/cad-sketch/evaluate` otherwise. */
export function useSketchSolver(
  entities: IrEntity[],
  constraints: IrConstraint[],
) {
  const [checks, setChecks] = useState<SketchConstraintCheck[]>([]);
  const [dof, setDof] = useState<SketchDofReport | null>(null);
  const [wasmReady, setWasmReady] = useState(false);

  useEffect(() => {
    void initCadWasm().then((ok) => {
      if (ok) setWasmReady(true);
    });
  }, []);

  useEffect(() => {
    if (constraints.length === 0 || entities.length === 0) {
      setChecks([]);
      setDof(null);
      return;
    }
    // Instant local evaluation via Rust/WASM (no network roundtrip)
    const local = evaluateSketchLocalWasm(entities, constraints);
    if (local) {
      setChecks(local.checks);
      setDof(local.dof);
      return;
    }
    const handle = window.setTimeout(() => {
      evaluateSketch(entities, constraints)
        .then((res) => {
          setChecks(res.checks);
          setDof(res.dof);
        })
        .catch(() => {
          setChecks([]);
          setDof(null);
        });
    }, 400);
    return () => window.clearTimeout(handle);
  }, [entities, constraints, wasmReady]);

  return { checks, dof };
}
