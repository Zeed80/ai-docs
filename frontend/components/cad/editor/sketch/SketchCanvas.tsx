"use client";

import { useCallback, useEffect, useMemo, useRef, useState } from "react";

import SketchToolbar, {
  type SketchTargetKind,
  type SketchTool,
} from "@/components/cad/editor/sketch/SketchToolbar";
import { useSketchSolver } from "@/components/cad/editor/sketch/useSketchSolver";
import {
  exportSketchProfile,
  solveSketch,
  type SketchProfileSegment,
} from "@/lib/cad-sketch-api";
import {
  availableConstraints,
  nearestRefs,
  CONSTRAINT_NEEDS_VALUE,
  type ConstraintKind,
} from "@/lib/sketch-geometry";
import type { IrConstraint, IrEntity } from "@/lib/studio-api";

const CONSTRAINT_LABEL: Record<ConstraintKind, string> = {
  horizontal: "Горизонталь",
  vertical: "Вертикаль",
  radius: "Радиус",
  diameter: "Диаметр",
  parallel: "Параллельность",
  perpendicular: "Перпендикулярность",
  angle: "Угол",
  equal: "Равенство",
  concentric: "Соосность",
  distance: "Расстояние",
  coincident: "Совпадение",
};

interface Pt {
  x: number;
  y: number;
}

interface SketchViewBox {
  minX: number;
  minY: number;
  width: number;
  height: number;
}

const DEFAULT_VIEW: SketchViewBox = {
  minX: -60,
  minY: -60,
  width: 240,
  height: 240,
}; // mm, y-down (matches CadIR)

function newId(): string {
  return `sketch_${crypto.randomUUID().slice(0, 12)}`;
}

function distToSegment(p: Pt, a: Pt, b: Pt): number {
  const l2 = (b.x - a.x) ** 2 + (b.y - a.y) ** 2;
  if (l2 === 0) return Math.hypot(p.x - a.x, p.y - a.y);
  let t = ((p.x - a.x) * (b.x - a.x) + (p.y - a.y) * (b.y - a.y)) / l2;
  t = Math.max(0, Math.min(1, t));
  const proj = { x: a.x + t * (b.x - a.x), y: a.y + t * (b.y - a.y) };
  return Math.hypot(p.x - proj.x, p.y - proj.y);
}

function angleOf(center: Pt, point: Pt): number {
  return (Math.atan2(point.y - center.y, point.x - center.x) * 180) / Math.PI;
}

function pointOnArc(center: Pt, radius: number, angleDeg: number): Pt {
  const rad = (angleDeg * Math.PI) / 180;
  return {
    x: center.x + radius * Math.cos(rad),
    y: center.y + radius * Math.sin(rad),
  };
}

function distToArc(
  p: Pt,
  center: Pt,
  radius: number,
  startAngle: number,
  endAngle: number,
): number {
  const pointAngle = angleOf(center, p);
  const sweep = (((endAngle - startAngle) % 360) + 360) % 360;
  const fromStart = (((pointAngle - startAngle) % 360) + 360) % 360;
  if (fromStart > sweep) return Infinity;
  return Math.abs(Math.hypot(p.x - center.x, p.y - center.y) - radius);
}

function arcPath(
  center: Pt,
  radius: number,
  startAngle: number,
  endAngle: number,
): string {
  const start = pointOnArc(center, radius, startAngle);
  const end = pointOnArc(center, radius, endAngle);
  const sweep = (((endAngle - startAngle) % 360) + 360) % 360;
  const largeArcFlag = sweep > 180 ? 1 : 0;
  return `M ${start.x} ${start.y} A ${radius} ${radius} 0 ${largeArcFlag} 1 ${end.x} ${end.y}`;
}

function nearestEntity(point: Pt, entities: IrEntity[], tolMm: number): string | null {
  let best: string | null = null;
  let bestD = tolMm;
  for (const e of entities) {
    let d = Infinity;
    if (e.type === "segment" && e.p1 && e.p2) {
      d = distToSegment(point, e.p1, e.p2);
    } else if (e.type === "circle" && e.center && e.radius) {
      d = Math.abs(Math.hypot(point.x - e.center.x, point.y - e.center.y) - e.radius);
    } else if (
      e.type === "arc" &&
      e.center &&
      e.radius &&
      e.start_angle !== undefined &&
      e.end_angle !== undefined
    ) {
      d = distToArc(point, e.center, e.radius, e.start_angle, e.end_angle);
    }
    if (d < bestD) {
      bestD = d;
      best = e.id;
    }
  }
  return best;
}

function adaptiveGridStep(viewWidth: number): number {
  if (viewWidth <= 40) return 1;
  if (viewWidth <= 120) return 5;
  if (viewWidth <= 400) return 10;
  if (viewWidth <= 1200) return 25;
  return 50;
}

/** Interactive 2D parametric sketcher with accurate SVG CTM coordinate mapping,
 * zoom/pan, adaptive grid + endpoint snapping, live rubber-band previews,
 * constraint solving, and safe cancellation. */
export default function SketchCanvas({
  onCancel,
  onExported,
  onError,
  targetKind,
  onTargetKindChange,
}: {
  onCancel: () => void;
  onExported: (profile: SketchProfileSegment[]) => void;
  onError: (message: string) => void;
  targetKind?: SketchTargetKind;
  onTargetKindChange?: (kind: SketchTargetKind) => void;
}) {
  const svgRef = useRef<SVGSVGElement | null>(null);
  const [entities, setEntities] = useState<IrEntity[]>([]);
  const [constraints, setConstraints] = useState<IrConstraint[]>([]);
  const [tool, setTool] = useState<SketchTool>("line");
  const [viewBox, setViewBox] = useState<SketchViewBox>(DEFAULT_VIEW);
  const [snapEnabled, setSnapEnabled] = useState(true);
  const [cursorMm, setCursorMm] = useState<Pt | null>(null);
  const [snapTarget, setSnapTarget] = useState<Pt | null>(null);
  const [spacePressed, setSpacePressed] = useState(false);
  const [shiftPressed, setShiftPressed] = useState(false);
  const [altPressed, setAltPressed] = useState(false);
  const [panDrag, setPanDrag] = useState<{
    clientX: number;
    clientY: number;
    vb: SketchViewBox;
  } | null>(null);
  const [confirmCancel, setConfirmCancel] = useState(false);

  const [chain, setChain] = useState<{ start: Pt; current: Pt } | null>(null);
  const [pendingFirst, setPendingFirst] = useState<Pt | null>(null);
  const [pendingArcStart, setPendingArcStart] = useState<Pt | null>(null);
  const [selected, setSelected] = useState<string[]>([]);
  const [constraintValue, setConstraintValue] = useState("");
  const [busy, setBusy] = useState(false);
  const [solveMessage, setSolveMessage] = useState<string | null>(null);

  const { checks, dof } = useSketchSolver(entities, constraints);
  const violatedEntityIds = new Set(
    checks.filter((c) => !c.ok).flatMap((c) => c.entity_ids),
  );

  const gridStep = useMemo(() => adaptiveGridStep(viewBox.width), [viewBox.width]);

  const svgPoint = useCallback(
    (clientX: number, clientY: number): Pt | null => {
      const svg = svgRef.current;
      if (!svg) return null;
      const ctm = svg.getScreenCTM?.();
      if (ctm && typeof DOMPoint !== "undefined") {
        const pt = new DOMPoint(clientX, clientY).matrixTransform(ctm.inverse());
        if (Number.isFinite(pt.x) && Number.isFinite(pt.y)) {
          return { x: pt.x, y: pt.y };
        }
      }
      // Aspect-preserving fallback for headless/JSDOM environments without getScreenCTM.
      const rect = svg.getBoundingClientRect();
      if (rect.width <= 0 || rect.height <= 0) return null;
      const scale = Math.min(
        rect.width / viewBox.width,
        rect.height / viewBox.height,
      );
      const renderedW = viewBox.width * scale;
      const renderedH = viewBox.height * scale;
      const offsetX = rect.left + (rect.width - renderedW) / 2;
      const offsetY = rect.top + (rect.height - renderedH) / 2;
      return {
        x: viewBox.minX + ((clientX - offsetX) / renderedW) * viewBox.width,
        y: viewBox.minY + ((clientY - offsetY) / renderedH) * viewBox.height,
      };
    },
    [viewBox],
  );

  const snapPointMm = useCallback(
    (raw: Pt, anchor: Pt | null): { pt: Pt; snapped: Pt | null } => {
      let p = { ...raw };
      if (shiftPressed && anchor) {
        if (Math.abs(p.x - anchor.x) >= Math.abs(p.y - anchor.y)) {
          p = { x: p.x, y: anchor.y };
        } else {
          p = { x: anchor.x, y: p.y };
        }
      }
      if (!snapEnabled || altPressed) {
        return { pt: p, snapped: null };
      }
      const tol = viewBox.width * 0.018;
      let best: Pt | null = null;
      let bestD = tol;
      const consider = (cand?: Pt | null) => {
        if (!cand) return;
        const d = Math.hypot(cand.x - p.x, cand.y - p.y);
        if (d < bestD) {
          bestD = d;
          best = cand;
        }
      };
      consider({ x: 0, y: 0 });
      for (const e of entities) {
        consider(e.p1);
        consider(e.p2);
        consider(e.center);
      }
      if (best) {
        return { pt: best, snapped: best };
      }
      // Grid snap
      const gx = Math.round(p.x / gridStep) * gridStep;
      const gy = Math.round(p.y / gridStep) * gridStep;
      const gridPt = { x: gx, y: gy };
      return { pt: gridPt, snapped: null };
    },
    [altPressed, entities, gridStep, shiftPressed, snapEnabled, viewBox.width],
  );

  const fitView = useCallback(() => {
    const pts: Pt[] = [];
    for (const e of entities) {
      if (e.p1) pts.push(e.p1);
      if (e.p2) pts.push(e.p2);
      if (e.center) {
        const r = e.radius ?? 10;
        pts.push(
          { x: e.center.x - r, y: e.center.y - r },
          { x: e.center.x + r, y: e.center.y + r },
        );
      }
    }
    if (pts.length === 0) {
      setViewBox(DEFAULT_VIEW);
      return;
    }
    const minX = Math.min(...pts.map((p) => p.x));
    const maxX = Math.max(...pts.map((p) => p.x));
    const minY = Math.min(...pts.map((p) => p.y));
    const maxY = Math.max(...pts.map((p) => p.y));
    const span = Math.max(40, maxX - minX, maxY - minY);
    const pad = span * 0.25;
    const size = span + pad * 2;
    const cx = (minX + maxX) / 2;
    const cy = (minY + maxY) / 2;
    setViewBox({
      minX: cx - size / 2,
      minY: cy - size / 2,
      width: size,
      height: size,
    });
  }, [entities]);

  const deleteSelected = useCallback(() => {
    if (selected.length === 0) return;
    const removeSet = new Set(selected);
    setEntities((curr) => curr.filter((e) => !removeSet.has(e.id)));
    setConstraints((curr) =>
      curr.filter(
        (c) =>
          !c.entity_ids.some((id) => removeSet.has(id)) &&
          !c.refs.some((r) => removeSet.has(r.entity_id)),
      ),
    );
    setSelected([]);
  }, [selected]);

  const undoLast = useCallback(() => {
    setEntities((current) => {
      const removed = current.at(-1);
      if (removed) {
        setConstraints((existing) =>
          existing.filter(
            (constraint) =>
              !constraint.entity_ids.includes(removed.id) &&
              !constraint.refs.some((ref) => ref.entity_id === removed.id),
          ),
        );
        setSelected((existing) => existing.filter((id) => id !== removed.id));
      }
      return current.slice(0, -1);
    });
    setChain(null);
  }, []);

  const requestCancel = useCallback(() => {
    if (entities.length > 0) {
      setConfirmCancel(true);
    } else {
      onCancel();
    }
  }, [entities.length, onCancel]);

  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      const target = e.target as HTMLElement | null;
      const typing =
        target &&
        (["INPUT", "TEXTAREA", "SELECT"].includes(target.tagName) ||
          target.isContentEditable);
      if (typing) return;

      if (e.key === " ") {
        e.preventDefault();
        setSpacePressed(true);
        return;
      }
      if (e.key === "Shift") setShiftPressed(true);
      if (e.key === "Alt") setAltPressed(true);

      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "z") {
        e.preventDefault();
        undoLast();
        return;
      }
      if (e.key === "Delete" || e.key === "Backspace") {
        if (selected.length > 0) {
          e.preventDefault();
          deleteSelected();
        }
        return;
      }
      if (e.key === "Enter" && tool === "line" && chain) {
        e.preventDefault();
        setChain(null);
        setTool("select");
        return;
      }
      if (e.key === "Escape") {
        e.preventDefault();
        e.stopPropagation();
        if (confirmCancel) {
          setConfirmCancel(false);
          return;
        }
        if (chain || pendingFirst || pendingArcStart || selected.length > 0) {
          setChain(null);
          setPendingFirst(null);
          setPendingArcStart(null);
          setSelected([]);
          return;
        }
        requestCancel();
        return;
      }
      if (e.ctrlKey || e.metaKey || e.altKey) return;
      const k = e.key.toLowerCase();
      if (k === "v") {
        setTool("select");
        setChain(null);
        setPendingFirst(null);
        setPendingArcStart(null);
      } else if (k === "l") {
        setTool("line");
        setPendingFirst(null);
        setPendingArcStart(null);
      } else if (k === "r") {
        setTool("rectangle");
        setChain(null);
        setPendingArcStart(null);
      } else if (k === "c") {
        setTool("circle");
        setChain(null);
        setPendingArcStart(null);
      } else if (k === "a") {
        setTool("arc");
        setChain(null);
        setPendingFirst(null);
        setPendingArcStart(null);
      } else if (k === "f") {
        e.preventDefault();
        fitView();
      }
    };
    const onKeyUp = (e: KeyboardEvent) => {
      if (e.key === " ") setSpacePressed(false);
      if (e.key === "Shift") setShiftPressed(false);
      if (e.key === "Alt") setAltPressed(false);
    };
    window.addEventListener("keydown", onKeyDown, true);
    window.addEventListener("keyup", onKeyUp);
    return () => {
      window.removeEventListener("keydown", onKeyDown, true);
      window.removeEventListener("keyup", onKeyUp);
    };
  }, [
    chain,
    confirmCancel,
    deleteSelected,
    fitView,
    pendingArcStart,
    pendingFirst,
    requestCancel,
    selected.length,
    tool,
    undoLast,
  ]);

  function addEntity(entity: IrEntity) {
    setEntities((current) => [...current, entity]);
  }

  function handlePointerDown(event: React.PointerEvent<SVGSVGElement>) {
    if (event.button === 1 || spacePressed) {
      event.preventDefault();
      setPanDrag({
        clientX: event.clientX,
        clientY: event.clientY,
        vb: viewBox,
      });
    }
  }

  function handlePointerMove(event: React.PointerEvent<SVGSVGElement>) {
    if (panDrag && svgRef.current) {
      const rect = svgRef.current.getBoundingClientRect();
      const scale = Math.max(
        1e-6,
        Math.min(rect.width / panDrag.vb.width, rect.height / panDrag.vb.height),
      );
      const dx = (event.clientX - panDrag.clientX) / scale;
      const dy = (event.clientY - panDrag.clientY) / scale;
      setViewBox({
        ...panDrag.vb,
        minX: panDrag.vb.minX - dx,
        minY: panDrag.vb.minY - dy,
      });
      return;
    }
    const raw = svgPoint(event.clientX, event.clientY);
    if (!raw) return;
    const anchor = chain?.current ?? pendingFirst ?? null;
    const { pt, snapped } =
      tool === "select" ? { pt: raw, snapped: null } : snapPointMm(raw, anchor);
    setCursorMm(pt);
    setSnapTarget(snapped);
  }

  function handlePointerUp() {
    if (panDrag) setPanDrag(null);
  }

  function handleWheel(event: React.WheelEvent<SVGSVGElement>) {
    event.preventDefault();
    const raw = svgPoint(event.clientX, event.clientY);
    if (!raw) return;
    const factor = event.deltaY < 0 ? 0.85 : 1.18;
    const nextW = Math.max(20, Math.min(4000, viewBox.width * factor));
    const nextH = Math.max(20, Math.min(4000, viewBox.height * factor));
    const rx = (raw.x - viewBox.minX) / viewBox.width;
    const ry = (raw.y - viewBox.minY) / viewBox.height;
    setViewBox({
      minX: raw.x - rx * nextW,
      minY: raw.y - ry * nextH,
      width: nextW,
      height: nextH,
    });
  }

  function handleCanvasClick(event: React.MouseEvent) {
    if (panDrag || spacePressed || event.button !== 0) return;
    const raw = svgPoint(event.clientX, event.clientY);
    if (!raw) return;

    if (tool === "select") {
      const tol = Math.max(1.5, viewBox.width * 0.015);
      const hit = nearestEntity(raw, entities, tol);
      if (!hit) {
        setSelected([]);
        return;
      }
      setSelected((current) => {
        if (current.includes(hit)) return current.filter((id) => id !== hit);
        if (current.length >= 2) return [hit];
        return [...current, hit];
      });
      return;
    }

    const anchor = chain?.current ?? pendingFirst ?? null;
    const point = snapPointMm(raw, anchor).pt;

    if (tool === "line") {
      if (!chain) {
        setChain({ start: point, current: point });
        return;
      }
      const closeTol = Math.max(1.5, viewBox.width * 0.015);
      const closing =
        Math.hypot(point.x - chain.start.x, point.y - chain.start.y) <= closeTol;
      const to = closing ? chain.start : point;
      if (Math.hypot(to.x - chain.current.x, to.y - chain.current.y) < 0.05) {
        return;
      }
      addEntity({
        id: newId(),
        type: "segment",
        line_class: "contour",
        width_class: "main",
        confidence: 1,
        origin: "human",
        assurance: "human_approved",
        p1: chain.current,
        p2: to,
      } as IrEntity);
      if (closing) {
        setChain(null);
        setTool("select");
      } else {
        setChain({ start: chain.start, current: to });
      }
      return;
    }

    if (tool === "rectangle") {
      if (!pendingFirst) {
        setPendingFirst(point);
        return;
      }
      const a = pendingFirst;
      const c = point;
      if (Math.abs(c.x - a.x) < 0.1 || Math.abs(c.y - a.y) < 0.1) {
        setPendingFirst(null);
        return;
      }
      const corners = [
        { x: a.x, y: a.y },
        { x: c.x, y: a.y },
        { x: c.x, y: c.y },
        { x: a.x, y: c.y },
      ];
      for (let i = 0; i < 4; i++) {
        addEntity({
          id: newId(),
          type: "segment",
          line_class: "contour",
          width_class: "main",
          confidence: 1,
          origin: "human",
          assurance: "human_approved",
          p1: corners[i],
          p2: corners[(i + 1) % 4],
        } as IrEntity);
      }
      setPendingFirst(null);
      setTool("select");
      return;
    }

    if (tool === "circle") {
      if (!pendingFirst) {
        setPendingFirst(point);
        return;
      }
      const radius = Math.hypot(
        point.x - pendingFirst.x,
        point.y - pendingFirst.y,
      );
      if (radius > 0.1) {
        addEntity({
          id: newId(),
          type: "circle",
          line_class: "contour",
          width_class: "main",
          confidence: 1,
          origin: "human",
          assurance: "human_approved",
          center: pendingFirst,
          radius,
        } as IrEntity);
      }
      setPendingFirst(null);
      setTool("select");
      return;
    }

    if (tool === "arc") {
      if (!pendingFirst) {
        setPendingFirst(point);
        return;
      }
      if (!pendingArcStart) {
        const radius = Math.hypot(
          point.x - pendingFirst.x,
          point.y - pendingFirst.y,
        );
        if (radius > 0.1) {
          setPendingArcStart(point);
        }
        return;
      }
      const center = pendingFirst;
      const radius = Math.hypot(
        pendingArcStart.x - center.x,
        pendingArcStart.y - center.y,
      );
      const startAngle = angleOf(center, pendingArcStart);
      const endAngle = angleOf(center, point);
      if (radius > 0.1 && Math.abs(endAngle - startAngle) > 0.5) {
        addEntity({
          id: newId(),
          type: "arc",
          line_class: "contour",
          width_class: "main",
          confidence: 1,
          origin: "human",
          assurance: "human_approved",
          center,
          radius,
          start_angle: startAngle,
          end_angle: endAngle,
        } as IrEntity);
      }
      setPendingFirst(null);
      setPendingArcStart(null);
      setTool("select");
    }
  }

  const selectedEntities = entities.filter((e) => selected.includes(e.id));
  const availableKinds = availableConstraints(selectedEntities);

  function addConstraint(kind: ConstraintKind) {
    let value: number | null = CONSTRAINT_NEEDS_VALUE.has(kind)
      ? Number(constraintValue.replace(",", "."))
      : null;
    if (
      CONSTRAINT_NEEDS_VALUE.has(kind) &&
      (!Number.isFinite(value) || (value ?? 0) < 0)
    ) {
      onError("Укажите числовое значение ограничения.");
      return;
    }
    const base: IrConstraint = {
      id: newId(),
      kind,
      refs: [],
      entity_ids: [],
      value: null,
      parameter: null,
      tolerance: 0.001,
      enabled: true,
    };
    if (kind === "coincident" || kind === "distance") {
      const pair = nearestRefs(selectedEntities[0], selectedEntities[1]);
      if (!pair) {
        onError("Не удалось определить точки для этого ограничения.");
        return;
      }
      base.refs = pair;
      if (kind === "distance" && value === null) value = 0;
    } else {
      base.entity_ids = selectedEntities.map((e) => e.id);
    }
    if (value !== null) base.value = value;
    setConstraints((current) => [...current, base]);
    setConstraintValue("");
  }

  async function handleSolve() {
    setBusy(true);
    setSolveMessage(null);
    try {
      const result = await solveSketch(entities, constraints);
      setEntities(result.entities);
      setSolveMessage(
        result.converged
          ? "Решено — ограничения согласованы"
          : `Не удалось согласовать: ${result.message}`,
      );
      if (!result.converged) onError(`Решатель: ${result.message}`);
    } catch (error) {
      onError(String(error));
    } finally {
      setBusy(false);
    }
  }

  async function handleExport() {
    setBusy(true);
    try {
      const result = await exportSketchProfile(entities);
      onExported(result.sketch_profile);
    } catch (error) {
      onError(String(error));
    } finally {
      setBusy(false);
    }
  }

  function clearAll() {
    setEntities([]);
    setConstraints([]);
    setSelected([]);
    setChain(null);
    setPendingFirst(null);
    setPendingArcStart(null);
    setConfirmCancel(false);
  }

  const pxScale = viewBox.width / 240;
  const gridLines = [];
  for (
    let x = Math.ceil(viewBox.minX / gridStep) * gridStep;
    x <= viewBox.minX + viewBox.width;
    x += gridStep
  ) {
    gridLines.push(
      <line
        key={`gx${x}`}
        x1={x}
        y1={viewBox.minY}
        x2={x}
        y2={viewBox.minY + viewBox.height}
        stroke="#27272a"
        strokeWidth={0.3 * pxScale}
      />,
    );
  }
  for (
    let y = Math.ceil(viewBox.minY / gridStep) * gridStep;
    y <= viewBox.minY + viewBox.height;
    y += gridStep
  ) {
    gridLines.push(
      <line
        key={`gy${y}`}
        x1={viewBox.minX}
        y1={y}
        x2={viewBox.minX + viewBox.width}
        y2={y}
        stroke="#27272a"
        strokeWidth={0.3 * pxScale}
      />,
    );
  }

  let liveMetric: string | null = null;
  if (cursorMm) {
    if (tool === "line" && chain) {
      const len = Math.hypot(
        cursorMm.x - chain.current.x,
        cursorMm.y - chain.current.y,
      );
      liveMetric = `L = ${len.toFixed(1)} мм`;
    } else if (tool === "rectangle" && pendingFirst) {
      const w = Math.abs(cursorMm.x - pendingFirst.x);
      const h = Math.abs(cursorMm.y - pendingFirst.y);
      liveMetric = `${w.toFixed(1)} × ${h.toFixed(1)} мм`;
    } else if (tool === "circle" && pendingFirst) {
      const r = Math.hypot(
        cursorMm.x - pendingFirst.x,
        cursorMm.y - pendingFirst.y,
      );
      liveMetric = `R = ${r.toFixed(1)} мм (Ø${(r * 2).toFixed(1)})`;
    } else if (tool === "arc" && pendingFirst) {
      const r = pendingArcStart
        ? Math.hypot(
            pendingArcStart.x - pendingFirst.x,
            pendingArcStart.y - pendingFirst.y,
          )
        : Math.hypot(
            cursorMm.x - pendingFirst.x,
            cursorMm.y - pendingFirst.y,
          );
      liveMetric = `R = ${r.toFixed(1)} мм`;
    }
  }

  return (
    <div className="flex h-full min-h-0 flex-col">
      <SketchToolbar
        active={tool}
        onChange={(next) => {
          setTool(next);
          setChain(null);
          setPendingFirst(null);
          setPendingArcStart(null);
        }}
        snapEnabled={snapEnabled}
        onToggleSnap={() => setSnapEnabled((v) => !v)}
        onFitView={fitView}
        targetKind={targetKind}
        onTargetKindChange={onTargetKindChange}
      />
      {confirmCancel && (
        <div className="flex items-center justify-between border-b border-amber-500/40 bg-amber-950/30 px-3 py-1.5 text-xs text-amber-200">
          <span>В эскизе есть несохранённые элементы ({entities.length}). Закрыть и сбросить?</span>
          <div className="flex items-center gap-1.5">
            <button
              type="button"
              onClick={() => {
                setConfirmCancel(false);
                onCancel();
              }}
              className="rounded bg-red-500/25 px-2.5 py-0.5 font-medium text-red-200 hover:bg-red-500/40"
            >
              Да, сбросить
            </button>
            <button
              type="button"
              onClick={() => setConfirmCancel(false)}
              className="rounded border border-white/15 px-2 py-0.5 text-zinc-200 hover:bg-white/10"
            >
              Остаться
            </button>
          </div>
        </div>
      )}
      <div className="flex min-h-0 flex-1">
        <div className="relative min-h-0 flex-1 bg-zinc-950">
          <svg
            ref={svgRef}
            viewBox={`${viewBox.minX} ${viewBox.minY} ${viewBox.width} ${viewBox.height}`}
            className={`h-full w-full ${
              panDrag || spacePressed ? "cursor-grab active:cursor-grabbing" : "cursor-crosshair"
            }`}
            onPointerDown={handlePointerDown}
            onPointerMove={handlePointerMove}
            onPointerUp={handlePointerUp}
            onPointerLeave={() => {
              setPanDrag(null);
              setCursorMm(null);
              setSnapTarget(null);
            }}
            onWheel={handleWheel}
            onClick={handleCanvasClick}
          >
            {gridLines}
            <line
              x1={viewBox.minX}
              y1={0}
              x2={viewBox.minX + viewBox.width}
              y2={0}
              stroke="#3f3f46"
              strokeWidth={0.6 * pxScale}
            />
            <line
              x1={0}
              y1={viewBox.minY}
              x2={0}
              y2={viewBox.minY + viewBox.height}
              stroke="#3f3f46"
              strokeWidth={0.6 * pxScale}
            />
            {entities.map((e) => {
              const isSelected = selected.includes(e.id);
              const isViolated = violatedEntityIds.has(e.id);
              const stroke = isSelected
                ? "#38bdf8"
                : isViolated
                  ? "#f59e0b"
                  : "#e4e4e7";
              if (e.type === "segment" && e.p1 && e.p2) {
                return (
                  <line
                    key={e.id}
                    x1={e.p1.x}
                    y1={e.p1.y}
                    x2={e.p2.x}
                    y2={e.p2.y}
                    stroke={stroke}
                    strokeWidth={(isSelected ? 1.6 : 1) * pxScale}
                  />
                );
              }
              if (e.type === "circle" && e.center && e.radius) {
                return (
                  <circle
                    key={e.id}
                    cx={e.center.x}
                    cy={e.center.y}
                    r={e.radius}
                    fill="none"
                    stroke={stroke}
                    strokeWidth={(isSelected ? 1.6 : 1) * pxScale}
                  />
                );
              }
              if (
                e.type === "arc" &&
                e.center &&
                e.radius &&
                e.start_angle !== undefined &&
                e.end_angle !== undefined
              ) {
                return (
                  <path
                    key={e.id}
                    d={arcPath(e.center, e.radius, e.start_angle, e.end_angle)}
                    fill="none"
                    stroke={stroke}
                    strokeWidth={(isSelected ? 1.6 : 1) * pxScale}
                  />
                );
              }
              return null;
            })}

            {/* Live rubber-band previews */}
            {tool === "line" && chain && cursorMm && (
              <line
                x1={chain.current.x}
                y1={chain.current.y}
                x2={cursorMm.x}
                y2={cursorMm.y}
                stroke="#38bdf8"
                strokeWidth={0.9 * pxScale}
                strokeDasharray={`${3 * pxScale} ${2 * pxScale}`}
              />
            )}
            {tool === "rectangle" && pendingFirst && cursorMm && (
              <rect
                x={Math.min(pendingFirst.x, cursorMm.x)}
                y={Math.min(pendingFirst.y, cursorMm.y)}
                width={Math.abs(cursorMm.x - pendingFirst.x)}
                height={Math.abs(cursorMm.y - pendingFirst.y)}
                fill="rgba(56,189,248,0.08)"
                stroke="#38bdf8"
                strokeWidth={0.9 * pxScale}
                strokeDasharray={`${3 * pxScale} ${2 * pxScale}`}
              />
            )}
            {tool === "circle" && pendingFirst && cursorMm && (
              <circle
                cx={pendingFirst.x}
                cy={pendingFirst.y}
                r={Math.max(
                  0.1,
                  Math.hypot(
                    cursorMm.x - pendingFirst.x,
                    cursorMm.y - pendingFirst.y,
                  ),
                )}
                fill="rgba(56,189,248,0.06)"
                stroke="#38bdf8"
                strokeWidth={0.9 * pxScale}
                strokeDasharray={`${3 * pxScale} ${2 * pxScale}`}
              />
            )}
            {tool === "arc" && pendingFirst && pendingArcStart && cursorMm && (
              <path
                d={arcPath(
                  pendingFirst,
                  Math.max(
                    0.1,
                    Math.hypot(
                      pendingArcStart.x - pendingFirst.x,
                      pendingArcStart.y - pendingFirst.y,
                    ),
                  ),
                  angleOf(pendingFirst, pendingArcStart),
                  angleOf(pendingFirst, cursorMm),
                )}
                fill="none"
                stroke="#38bdf8"
                strokeWidth={0.9 * pxScale}
                strokeDasharray={`${3 * pxScale} ${2 * pxScale}`}
              />
            )}
            {snapTarget && (
              <circle
                cx={snapTarget.x}
                cy={snapTarget.y}
                r={2.2 * pxScale}
                fill="none"
                stroke="#34d399"
                strokeWidth={0.9 * pxScale}
              />
            )}

            {chain && (
              <circle
                cx={chain.current.x}
                cy={chain.current.y}
                r={1.5 * pxScale}
                fill="#38bdf8"
              />
            )}
            {pendingFirst && (
              <circle
                cx={pendingFirst.x}
                cy={pendingFirst.y}
                r={1.5 * pxScale}
                fill="#38bdf8"
              />
            )}
            {pendingArcStart && (
              <circle
                cx={pendingArcStart.x}
                cy={pendingArcStart.y}
                r={1.5 * pxScale}
                fill="#38bdf8"
              />
            )}
          </svg>
          <div className="pointer-events-none absolute left-2 top-2 rounded bg-zinc-950/80 px-2 py-1 text-[10px] text-zinc-400">
            {tool === "line" &&
              (chain
                ? "Клик — следующая точка (рядом с началом — замкнуть; Enter — завершить; Shift — орто)"
                : "Клик — первая точка контура")}
            {tool === "rectangle" &&
              (pendingFirst
                ? "Кликните противоположный угол"
                : "Кликните первый угол")}
            {tool === "circle" &&
              (pendingFirst
                ? "Кликните точку на окружности (радиус)"
                : "Кликните центр")}
            {tool === "arc" &&
              (pendingArcStart
                ? "Кликните конец дуги (направление)"
                : pendingFirst
                  ? "Кликните начало дуги (радиус)"
                  : "Кликните центр дуги")}
            {tool === "select" &&
              "Кликните элемент (до 2 для ограничения; Del — удалить)"}
          </div>
          <div className="pointer-events-none absolute bottom-2 left-2 flex items-center gap-2 rounded border border-white/10 bg-zinc-950/85 px-2.5 py-1 font-mono text-[10px] text-zinc-300">
            <span>
              {cursorMm
                ? `X: ${cursorMm.x.toFixed(1)} мм  Y: ${cursorMm.y.toFixed(1)} мм`
                : "Колесо — зум · Пробел/СКМ — панорама"}
            </span>
            {liveMetric && (
              <span className="border-l border-white/15 pl-2 text-sky-300">
                {liveMetric}
              </span>
            )}
            <span className="border-l border-white/15 pl-2 text-zinc-400">
              Сетка {gridStep} мм
            </span>
          </div>
        </div>

        <aside className="w-64 shrink-0 overflow-y-auto border-l border-white/10 bg-zinc-900/60 p-2 text-xs">
          <div className="mb-2 flex flex-wrap gap-1.5">
            <button
              type="button"
              onClick={undoLast}
              disabled={entities.length === 0}
              className="rounded border border-white/10 px-2 py-1 text-[11px] text-zinc-300 hover:bg-white/5 disabled:opacity-40"
            >
              ↶ Отменить
            </button>
            <button
              type="button"
              onClick={clearAll}
              disabled={entities.length === 0}
              className="rounded border border-white/10 px-2 py-1 text-[11px] text-zinc-300 hover:bg-white/5 disabled:opacity-40"
            >
              Очистить
            </button>
          </div>

          {selectedEntities.length > 0 && (
            <div className="mb-2 space-y-1.5 border-t border-white/10 pt-2">
              <div className="flex items-center justify-between">
                <p className="text-[11px] text-zinc-400">
                  Выбрано: {selectedEntities.length}
                </p>
                <button
                  type="button"
                  onClick={deleteSelected}
                  className="rounded border border-red-500/30 px-1.5 py-0.5 text-[10px] text-red-300 hover:bg-red-500/15"
                >
                  Удалить (Del)
                </button>
              </div>
              {availableKinds.some((k) => CONSTRAINT_NEEDS_VALUE.has(k)) && (
                <input
                  value={constraintValue}
                  onChange={(event) => setConstraintValue(event.target.value)}
                  placeholder="значение, мм"
                  inputMode="decimal"
                  className="w-full rounded border border-white/10 bg-black/30 px-2 py-1 text-[11px] text-zinc-100"
                />
              )}
              <div className="flex flex-wrap gap-1">
                {availableKinds.map((k) => (
                  <button
                    key={k}
                    type="button"
                    onClick={() => addConstraint(k)}
                    className="rounded bg-white/5 px-2 py-0.5 text-[11px] text-zinc-200 hover:bg-white/15"
                  >
                    {CONSTRAINT_LABEL[k]}
                  </button>
                ))}
              </div>
            </div>
          )}

          {constraints.length > 0 && (
            <div className="mb-2 space-y-1 border-t border-white/10 pt-2">
              <p className="text-[11px] text-zinc-400">
                Ограничения: {constraints.length}
                {dof && (
                  <span
                    className={`ml-1 ${
                      dof.state === "well_constrained"
                        ? "text-emerald-400"
                        : dof.state === "over_constrained"
                          ? "text-amber-300"
                          : "text-sky-300"
                    }`}
                  >
                    · {dof.state}
                    {dof.dof > 0 ? ` (${dof.dof} своб.)` : ""}
                  </span>
                )}
              </p>
              <ul className="space-y-0.5">
                {constraints.map((c) => {
                  const chk = checks.find(
                    (item) => item.constraint_id === c.id,
                  );
                  return (
                    <li key={c.id} className="flex items-center gap-1.5">
                      <span
                        className={
                          chk
                            ? chk.ok
                              ? "text-emerald-400"
                              : "text-amber-300"
                            : "text-zinc-400"
                        }
                      >
                        {chk ? (chk.ok ? "✓" : "✗") : "•"}
                      </span>
                      <span className="flex-1 truncate text-zinc-300">
                        {CONSTRAINT_LABEL[c.kind as ConstraintKind] ?? c.kind}
                        {c.value !== null ? ` = ${c.value}` : ""}
                      </span>
                      <button
                        type="button"
                        onClick={() =>
                          setConstraints((current) =>
                            current.filter((item) => item.id !== c.id),
                          )
                        }
                        className="text-zinc-400 hover:text-red-300"
                      >
                        ✕
                      </button>
                    </li>
                  );
                })}
              </ul>
            </div>
          )}

          <div className="space-y-1.5 border-t border-white/10 pt-2">
            <button
              type="button"
              disabled={busy || constraints.length === 0}
              onClick={() => void handleSolve()}
              className="w-full rounded border border-sky-400/30 bg-sky-500/10 px-2 py-1.5 text-[11px] text-sky-200 hover:bg-sky-500/20 disabled:opacity-40"
            >
              Решить
            </button>
            {solveMessage && (
              <p className="text-[10px] text-zinc-400">{solveMessage}</p>
            )}
            <button
              type="button"
              disabled={busy || entities.length === 0}
              onClick={() => void handleExport()}
              className="w-full rounded bg-emerald-500/20 px-2 py-1.5 text-[11px] text-emerald-200 hover:bg-emerald-500/30 disabled:opacity-40"
            >
              Использовать этот контур
            </button>
            <button
              type="button"
              onClick={requestCancel}
              className="w-full rounded border border-white/10 px-2 py-1.5 text-[11px] text-zinc-400 hover:bg-white/5"
            >
              Отмена
            </button>
          </div>
        </aside>
      </div>
    </div>
  );
}
