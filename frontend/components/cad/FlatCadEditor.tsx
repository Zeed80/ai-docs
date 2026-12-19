"use client";

import React, {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";

import {
  CadIr,
  Generation,
  IrEntity,
  IrLineClass,
  IrPatchOp,
  artifactUrl,
  getIr,
  patchIr,
  revertIr,
  sourceUrl,
} from "@/lib/studio-api";
import EntityShape from "@/components/cad/EntityShape";
import {
  CadSpatialAccelerator,
  initCadWasm,
  isCadWasmReady,
} from "@/lib/cad-wasm-accel";
import { setCadCommands } from "@/lib/cad-command-bus";
import { setActiveCadContext } from "@/lib/workspace-context";

type FlatTool = "select" | "pan" | "line" | "rect" | "circle" | "text";

interface Pt {
  x: number;
  y: number;
}

function distToSegmentPt(p: Pt, a: Pt, b: Pt): number {
  const l2 = (b.x - a.x) ** 2 + (b.y - a.y) ** 2;
  if (l2 === 0) return Math.hypot(p.x - a.x, p.y - a.y);
  let t = ((p.x - a.x) * (b.x - a.x) + (p.y - a.y) * (b.y - a.y)) / l2;
  t = Math.max(0, Math.min(1, t));
  return Math.hypot(p.x - (a.x + t * (b.x - a.x)), p.y - (a.y + t * (b.y - a.y)));
}

function distToEntityPt(e: IrEntity, pt: Pt): number {
  if (e.type === "segment" && e.p1 && e.p2) {
    return distToSegmentPt(pt, e.p1, e.p2);
  }
  if ((e.type === "circle" || e.type === "arc") && e.center && e.radius) {
    return Math.abs(Math.hypot(pt.x - e.center.x, pt.y - e.center.y) - e.radius);
  }
  if (e.type === "polyline" && e.points && e.points.length >= 2) {
    let best = Infinity;
    const count = e.closed ? e.points.length : e.points.length - 1;
    for (let i = 0; i < count; i++) {
      const d = distToSegmentPt(pt, e.points[i], e.points[(i + 1) % e.points.length]);
      if (d < best) best = d;
    }
    return best;
  }
  if (e.type === "text" && e.position) {
    const h = e.height ?? 14;
    const w = Math.max(20, (e.text?.length ?? 3) * h * 0.6);
    const dx = Math.max(e.position.x - pt.x, 0, pt.x - (e.position.x + w));
    const dy = Math.max(e.position.y - h - pt.y, 0, pt.y - e.position.y);
    return Math.hypot(dx, dy);
  }
  if (e.type === "dimension" && e.p1 && e.p2) {
    return distToSegmentPt(pt, e.p1, e.p2);
  }
  return Infinity;
}

export function pickNearestEntity(
  entities: IrEntity[],
  pt: Pt,
  tol: number,
  accel?: CadSpatialAccelerator | null,
): IrEntity | null {
  let candidates = entities;
  if (accel && entities.length > 0) {
    accel.ensureSynced(entities);
    const hitIds = new Set(
      accel.selectRect(
        entities,
        { x0: pt.x - tol, y0: pt.y - tol, x1: pt.x + tol, y1: pt.y + tol },
        true,
      ),
    );
    if (hitIds.size > 0) {
      candidates = entities.filter((e) => hitIds.has(e.id));
    } else {
      return null;
    }
  }
  let best: IrEntity | null = null;
  let bestD = tol;
  for (const e of candidates) {
    const d = distToEntityPt(e, pt);
    if (d <= bestD) {
      bestD = d;
      best = e;
    }
  }
  return best;
}

const LAYER_META: {
  id: IrLineClass;
  label: string;
  color: string;
}[] = [
  { id: "contour", label: "Основной (OBJECT)", color: "#e4e4e7" },
  { id: "thin", label: "Тонкий (OBJECT_THIN)", color: "#a1a1aa" },
  { id: "axis", label: "Осевые (CENTER)", color: "#38bdf8" },
  { id: "hidden", label: "Невидимые (HIDDEN)", color: "#fbbf24" },
  { id: "dim", label: "Размеры / текст (DIM)", color: "#4ade80" },
  { id: "hatch", label: "Штриховка (HATCH)", color: "#c084fc" },
];

interface Props {
  gen: Generation;
  onChanged: () => void;
  onSwitchToFull?: () => void;
}

export default function FlatCadEditor({
  gen,
  onChanged,
  onSwitchToFull,
}: Props) {
  const [ir, setIr] = useState<CadIr | null>(null);
  const [revision, setRevision] = useState<number>(0);
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [downloading, setDownloading] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  // Active tool & drawing state
  const [tool, setTool] = useState<FlatTool>("select");
  const [activeLayer, setActiveLayer] = useState<IrLineClass>("contour");
  const [draftStart, setDraftStart] = useState<Pt | null>(null);
  const [cursor, setCursor] = useState<Pt | null>(null);
  const [snapPreview, setSnapPreview] = useState<Pt | null>(null);

  // Selection & box-select & drag-move
  const [selectedIds, setSelectedIds] = useState<Set<string>>(new Set());
  const [boxSelect, setBoxSelect] = useState<{ start: Pt; end: Pt } | null>(
    null,
  );
  const [dragMove, setDragMove] = useState<{
    start: Pt;
    dx: number;
    dy: number;
  } | null>(null);

  // Inline text edit state (for double-clicked or newly placed text)
  const [editingText, setEditingText] = useState<{
    entityId: string | null; // null = new text at pos
    pos: Pt;
    value: string;
    height: number;
    rotation: number;
  } | null>(null);

  // Viewport: pan + zoom (screen = world * zoom + pan)
  const svgRef = useRef<SVGSVGElement | null>(null);
  const canvasRef = useRef<HTMLCanvasElement | null>(null);
  const containerRef = useRef<HTMLDivElement | null>(null);
  const [viewportSize, setViewportSize] = useState<{ w: number; h: number }>({
    w: 1200,
    h: 800,
  });
  const [wasmReady, setWasmReady] = useState<boolean>(() => isCadWasmReady());
  const [turboCanvas, setTurboCanvas] = useState<boolean>(false);
  const [lastSnapUs, setLastSnapUs] = useState<number>(0);
  const accelRef = useRef<CadSpatialAccelerator | null>(null);
  if (!accelRef.current) {
    accelRef.current = new CadSpatialAccelerator();
  }
  const [zoom, setZoom] = useState(1);
  const [pan, setPan] = useState<Pt>({ x: 0, y: 0 });
  const [panDrag, setPanDrag] = useState<{
    screenStart: Pt;
    panStart: Pt;
  } | null>(null);
  const [spacePressed, setSpacePressed] = useState(false);
  const [shiftPressed, setShiftPressed] = useState(false);

  // Overlays & layers
  const [underlayOpacity, setUnderlayOpacity] = useState(0.32);
  const [showUnresolved, setShowUnresolved] = useState(false);
  const [showLayers, setShowLayers] = useState(false);
  const [hiddenLayers, setHiddenLayers] = useState<Set<IrLineClass>>(new Set());
  const [contextMenu, setContextMenu] = useState<{
    x: number;
    y: number;
    worldPt: Pt;
  } | null>(null);
  const [agentBanner, setAgentBanner] = useState<string | null>(null);
  const historyRef = useRef<number[]>([]);
  const [historyIdx, setHistoryIdx] = useState(-1);
  const canUndo = historyIdx > 0;
  const canRedo = historyIdx >= 0 && historyIdx < historyRef.current.length - 1;

  const imgW = ir?.source.image_width ?? 1600;
  const imgH = ir?.source.image_height ?? 1000;

  const fitToView = useCallback(
    (w = imgW, h = imgH) => {
      const el = containerRef.current;
      if (!el || w <= 0 || h <= 0) return;
      const rect = el.getBoundingClientRect();
      if (rect.width <= 0 || rect.height <= 0) return;
      const pad = 24;
      const z = Math.min((rect.width - pad * 2) / w, (rect.height - pad * 2) / h);
      const clampedZ = Math.max(0.05, Math.min(4, z));
      setZoom(clampedZ);
      setPan({
        x: (rect.width - w * clampedZ) * 0.5,
        y: (rect.height - h * clampedZ) * 0.5,
      });
    },
    [imgW, imgH],
  );

  // Load Rust->WASM CAD spatial & tessellation accelerator once
  useEffect(() => {
    let alive = true;
    void initCadWasm().then((ok) => {
      if (alive && ok) setWasmReady(true);
    });
    return () => {
      alive = false;
    };
  }, []);

  // Track container viewport size for frustum culling & turbo canvas backing store
  useEffect(() => {
    const el = containerRef.current;
    if (!el || typeof ResizeObserver === "undefined") return;
    const syncSize = () => {
      const r = el.getBoundingClientRect();
      if (r.width > 0 && r.height > 0) {
        setViewportSize({ w: Math.round(r.width), h: Math.round(r.height) });
      }
    };
    syncSize();
    const ro = new ResizeObserver(syncSize);
    ro.observe(el);
    return () => ro.disconnect();
  }, []);

  // Load CadIR
  useEffect(() => {
    let cancelled = false;
    setLoading(true);
    getIr(gen.id)
      .then((env) => {
        if (cancelled) return;
        setIr(env.ir);
        setRevision(env.revision);
        historyRef.current = [env.revision];
        setHistoryIdx(0);
        setError(null);
        setLoading(false);
        requestAnimationFrame(() =>
          fitToView(env.ir.source.image_width, env.ir.source.image_height),
        );
      })
      .catch((e) => {
        if (cancelled) return;
        setError(String((e as Error).message || e));
        setLoading(false);
      });
    return () => {
      cancelled = true;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [gen.id]);

  // Apply patch ops with server persistence
  const applyOps = useCallback(
    async (ops: IrPatchOp[]) => {
      if (!ops.length) return;
      setSaving(true);
      setError(null);
      try {
        const env = await patchIr(gen.id, ops);
        setIr(env.ir);
        setRevision(env.revision);
        historyRef.current = [
          ...historyRef.current.slice(0, historyIdx + 1),
          env.revision,
        ];
        setHistoryIdx(historyRef.current.length - 1);
        onChanged();
      } catch (e) {
        setError(String((e as Error).message || e));
      } finally {
        setSaving(false);
      }
    },
    [gen.id, historyIdx, onChanged],
  );

  const handleUndo = useCallback(async () => {
    if (!canUndo || saving) return;
    const targetRev = historyRef.current[historyIdx - 1];
    setSaving(true);
    setError(null);
    try {
      const env = await revertIr(gen.id, targetRev);
      setIr(env.ir);
      setRevision(env.revision);
      setHistoryIdx((i) => Math.max(0, i - 1));
      setSelectedIds(new Set());
      onChanged();
    } catch (e) {
      setError(String((e as Error).message || e));
    } finally {
      setSaving(false);
    }
  }, [canUndo, gen.id, historyIdx, onChanged, saving]);

  const handleRedo = useCallback(async () => {
    if (!canRedo || saving) return;
    const targetRev = historyRef.current[historyIdx + 1];
    setSaving(true);
    setError(null);
    try {
      const env = await revertIr(gen.id, targetRev);
      setIr(env.ir);
      setRevision(env.revision);
      setHistoryIdx((i) => Math.min(historyRef.current.length - 1, i + 1));
      setSelectedIds(new Set());
      onChanged();
    } catch (e) {
      setError(String((e as Error).message || e));
    } finally {
      setSaving(false);
    }
  }, [canRedo, gen.id, historyIdx, onChanged, saving]);

  const handleDeleteSelected = useCallback(async () => {
    if (selectedIds.size === 0 || saving) return;
    const ops: IrPatchOp[] = Array.from(selectedIds).map((id) => ({
      op: "delete",
      entity_id: id,
    }));
    setSelectedIds(new Set());
    await applyOps(ops);
  }, [applyOps, saving, selectedIds]);

  const handleDuplicateSelected = useCallback(async () => {
    if (selectedIds.size === 0 || saving) return;
    const ops: IrPatchOp[] = Array.from(selectedIds).map((id) => ({
      op: "copy",
      entity_id: id,
      dx: 24,
      dy: 24,
    }));
    await applyOps(ops);
  }, [applyOps, saving, selectedIds]);

  const canExplodeSelected = useMemo(() => {
    if (!ir || selectedIds.size === 0) return false;
    return ir.entities.some(
      (e) =>
        selectedIds.has(e.id) &&
        (e.type === "polyline" || e.type === "hatch"),
    );
  }, [ir, selectedIds]);

  const handleExplodeSelected = useCallback(async () => {
    if (!ir || selectedIds.size === 0 || saving) return;
    const ops: IrPatchOp[] = [];
    for (const e of ir.entities) {
      if (!selectedIds.has(e.id)) continue;
      if (e.type === "polyline" && e.points && e.points.length >= 2) {
        const pts = e.points;
        const count = e.closed ? pts.length : pts.length - 1;
        for (let i = 0; i < count; i++) {
          const p1 = pts[i];
          const p2 = pts[(i + 1) % pts.length];
          if (Math.hypot(p2.x - p1.x, p2.y - p1.y) < 0.5) continue;
          ops.push({
            op: "add",
            entity: {
              type: "segment",
              p1: { x: p1.x, y: p1.y },
              p2: { x: p2.x, y: p2.y },
              line_class: e.line_class,
              width_class: e.width_class,
              origin: "human",
            },
          });
        }
        ops.push({ op: "delete", entity_id: e.id });
      } else if (e.type === "hatch" && e.boundary && e.boundary.length >= 3) {
        const pts = e.boundary;
        for (let i = 0; i < pts.length; i++) {
          const p1 = pts[i];
          const p2 = pts[(i + 1) % pts.length];
          if (Math.hypot(p2.x - p1.x, p2.y - p1.y) < 0.5) continue;
          ops.push({
            op: "add",
            entity: {
              type: "segment",
              p1: { x: p1.x, y: p1.y },
              p2: { x: p2.x, y: p2.y },
              line_class: "contour",
              width_class: "main",
              origin: "human",
            },
          });
        }
        ops.push({ op: "delete", entity_id: e.id });
      }
    }
    if (!ops.length) return;
    setSelectedIds(new Set());
    await applyOps(ops);
  }, [applyOps, ir, saving, selectedIds]);

  // Keyboard shortcuts
  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      const tag = (e.target as HTMLElement | null)?.tagName;
      if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") {
        if (e.key === "Escape") {
          setEditingText(null);
        }
        return;
      }
      if (e.key === " ") {
        e.preventDefault();
        setSpacePressed(true);
        return;
      }
      if (e.key === "Shift") {
        setShiftPressed(true);
        return;
      }
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "z") {
        e.preventDefault();
        if (e.shiftKey) void handleRedo();
        else void handleUndo();
        return;
      }
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "y") {
        e.preventDefault();
        void handleRedo();
        return;
      }
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "d") {
        e.preventDefault();
        void handleDuplicateSelected();
        return;
      }
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "a") {
        e.preventDefault();
        if (ir) {
          setSelectedIds(
            new Set(
              ir.entities
                .filter((ent) => !hiddenLayers.has(ent.line_class))
                .map((ent) => ent.id),
            ),
          );
        }
        return;
      }
      if (e.key === "Delete" || e.key === "Backspace") {
        if (selectedIds.size > 0) {
          e.preventDefault();
          void handleDeleteSelected();
        }
        return;
      }
      if (e.key === "Escape") {
        setDraftStart(null);
        setEditingText(null);
        setContextMenu(null);
        setSelectedIds(new Set());
        setTool("select");
        return;
      }
      const k = e.key.toLowerCase();
      if (k === "x") {
        if (canExplodeSelected) {
          e.preventDefault();
          void handleExplodeSelected();
        }
      } else if (k === "v") setTool("select");
      else if (k === "h") setTool("pan");
      else if (k === "l") {
        setDraftStart(null);
        setTool("line");
      } else if (k === "r") {
        setDraftStart(null);
        setTool("rect");
      } else if (k === "c") {
        setDraftStart(null);
        setTool("circle");
      } else if (k === "t") {
        setDraftStart(null);
        setTool("text");
      } else if (k === "f") {
        fitToView();
      }
    };
    const onKeyUp = (e: KeyboardEvent) => {
      if (e.key === " ") setSpacePressed(false);
      if (e.key === "Shift") setShiftPressed(false);
    };
    window.addEventListener("keydown", onKeyDown);
    window.addEventListener("keyup", onKeyUp);
    return () => {
      window.removeEventListener("keydown", onKeyDown);
      window.removeEventListener("keyup", onKeyUp);
    };
  }, [
    canExplodeSelected,
    fitToView,
    handleDeleteSelected,
    handleDuplicateSelected,
    handleExplodeSelected,
    handleRedo,
    handleUndo,
    hiddenLayers,
    ir,
    selectedIds.size,
  ]);

  // Publish live 2D CAD context for Sveta & listen for live mutations from chat
  useEffect(() => {
    setActiveCadContext({
      generation_id: gen.id,
      mode: "2d_flat",
      title: gen.prompt || undefined,
      revision,
      selected_entity_ids: Array.from(selectedIds).slice(0, 20),
      entity_count: ir?.entities.length ?? 0,
    });
    return () => {
      setActiveCadContext(null);
    };
  }, [gen.id, gen.prompt, ir?.entities.length, revision, selectedIds]);

  useEffect(() => {
    const onDocUpdated = (ev: Event) => {
      const detail = (
        ev as CustomEvent<{ generationId?: string; action?: string }>
      ).detail;
      if (!detail || detail.generationId !== gen.id) return;
      void getIr(gen.id)
        .then((env) => {
          setIr(env.ir);
          setRevision(env.revision);
          historyRef.current = [
            ...historyRef.current.slice(0, historyIdx + 1),
            env.revision,
          ];
          setHistoryIdx(historyRef.current.length - 1);
          setAgentBanner("Света обновила 2D-чертёж");
          onChanged();
        })
        .catch((err) => setError(String((err as Error).message || err)));
    };
    window.addEventListener("cad-document-updated", onDocUpdated);
    return () => window.removeEventListener("cad-document-updated", onDocUpdated);
  }, [gen.id, historyIdx, onChanged]);

  // Coordinate helper: client -> world (image pixel space)
  const clientToWorld = useCallback(
    (clientX: number, clientY: number): Pt => {
      const rect = containerRef.current?.getBoundingClientRect();
      if (!rect) return { x: 0, y: 0 };
      const sx = clientX - rect.left;
      const sy = clientY - rect.top;
      return {
        x: (sx - pan.x) / zoom,
        y: (sy - pan.y) / zoom,
      };
    },
    [pan.x, pan.y, zoom],
  );

  // Wheel zoom around cursor
  const onWheel = useCallback(
    (e: React.WheelEvent<HTMLDivElement>) => {
      e.preventDefault();
      const rect = containerRef.current?.getBoundingClientRect();
      if (!rect) return;
      const sx = e.clientX - rect.left;
      const sy = e.clientY - rect.top;
      const factor = e.deltaY < 0 ? 1.15 : 1 / 1.15;
      const nextZoom = Math.max(0.05, Math.min(20, zoom * factor));
      const ratio = nextZoom / zoom;
      setZoom(nextZoom);
      setPan({
        x: sx - (sx - pan.x) * ratio,
        y: sy - (sy - pan.y) * ratio,
      });
    },
    [pan.x, pan.y, zoom],
  );

  const visibleEntities = useMemo(() => {
    if (!ir) return [];
    return ir.entities.filter((e) => !hiddenLayers.has(e.line_class));
  }, [hiddenLayers, ir]);

  // Auto-enable WASM turbo canvas batching on dense sheets (>= 800 primitives)
  useEffect(() => {
    if (wasmReady && visibleEntities.length >= 800) {
      setTurboCanvas(true);
    }
  }, [visibleEntities.length, wasmReady]);

  // Keep WASM spatial hash index synchronized with visible entities
  useEffect(() => {
    if (!wasmReady) return;
    accelRef.current?.rebuild(visibleEntities);
  }, [visibleEntities, wasmReady]);

  const worldViewport = useMemo(() => {
    const pad = 64 / Math.max(0.1, zoom);
    return {
      x0: -pan.x / zoom - pad,
      y0: -pan.y / zoom - pad,
      x1: (viewportSize.w - pan.x) / zoom + pad,
      y1: (viewportSize.h - pan.y) / zoom + pad,
    };
  }, [pan.x, pan.y, viewportSize.h, viewportSize.w, zoom]);

  const svgEntities = useMemo(() => {
    let list = visibleEntities;
    if (wasmReady && list.length > 300 && accelRef.current) {
      accelRef.current.ensureSynced(visibleEntities);
      list = accelRef.current.cullViewport(
        visibleEntities,
        worldViewport,
        zoom,
        selectedIds,
      );
    }
    if (turboCanvas && wasmReady) {
      // Bulk unselected line/arc/circle/polyline geometry renders on the WASM <canvas>;
      // keep selected entities and text/dimensions/hatch/annotations interactive in SVG.
      return list.filter(
        (e) =>
          selectedIds.has(e.id) ||
          (e.type !== "segment" &&
            e.type !== "circle" &&
            e.type !== "arc" &&
            e.type !== "polyline"),
      );
    }
    return list;
  }, [selectedIds, turboCanvas, visibleEntities, wasmReady, worldViewport, zoom]);

  const selectedEntities = useMemo(() => {
    if (!ir || selectedIds.size === 0) return [];
    return ir.entities.filter((e) => selectedIds.has(e.id));
  }, [ir, selectedIds]);

  const singleSelected =
    selectedEntities.length === 1 ? selectedEntities[0] : null;

  const snapOrRaw = useCallback(
    (raw: Pt): Pt => {
      if (!ir) return raw;
      const radius = 12 / Math.max(0.2, zoom);
      const accel = accelRef.current;
      if (accel) {
        accel.ensureSynced(visibleEntities);
        const res = accel.snap(ir, raw.x, raw.y, draftStart, radius, {
          osnap: true,
          ortho: shiftPressed,
        });
        setLastSnapUs(res.elapsedUs);
        return { x: res.x, y: res.y };
      }
      return raw;
    },
    [draftStart, ir, shiftPressed, visibleEntities, zoom],
  );

  const orthoConstrain = useCallback(
    (start: Pt, end: Pt): Pt => {
      if (!shiftPressed) return end;
      const dx = Math.abs(end.x - start.x);
      const dy = Math.abs(end.y - start.y);
      return dx >= dy ? { x: end.x, y: start.y } : { x: start.x, y: end.y };
    },
    [shiftPressed],
  );

  // Canvas pointer handlers
  const onCanvasPointerDown = useCallback(
    (e: React.PointerEvent<SVGSVGElement>) => {
      // Middle mouse button or Space or Pan tool -> pan
      if (e.button === 1 || spacePressed || tool === "pan") {
        e.preventDefault();
        setPanDrag({
          screenStart: { x: e.clientX, y: e.clientY },
          panStart: { ...pan },
        });
        return;
      }
      if (e.button !== 0) return;

      const world = clientToWorld(e.clientX, e.clientY);

      setContextMenu(null);
      if (tool === "select") {
        // Support single-click picking even in WASM Turbo Canvas mode where
        // unselected primitives are rendered on <canvas> instead of SVG DOM.
        const tol = 10 / Math.max(0.2, zoom);
        const hit = pickNearestEntity(
          visibleEntities,
          world,
          tol,
          wasmReady ? accelRef.current : null,
        );
        if (hit) {
          if (e.shiftKey) {
            setSelectedIds((prev) => {
              const next = new Set(prev);
              if (next.has(hit.id)) next.delete(hit.id);
              else next.add(hit.id);
              return next;
            });
          } else {
            if (!selectedIds.has(hit.id)) {
              setSelectedIds(new Set([hit.id]));
            }
            setDragMove({ start: world, dx: 0, dy: 0 });
          }
          return;
        }
        // Clicked empty canvas -> start box selection
        if (!e.shiftKey) setSelectedIds(new Set());
        setBoxSelect({ start: world, end: world });
        return;
      }

      const pt = snapOrRaw(world);

      if (tool === "text") {
        setEditingText({
          entityId: null,
          pos: pt,
          value: "",
          height: Math.max(18, Math.round(imgH * 0.014)),
          rotation: 0,
        });
        return;
      }

      if (tool === "line" || tool === "rect" || tool === "circle") {
        if (!draftStart) {
          setDraftStart(pt);
          return;
        }
        const endPt = tool === "line" ? orthoConstrain(draftStart, pt) : pt;
        setDraftStart(null);

        if (tool === "line") {
          if (Math.hypot(endPt.x - draftStart.x, endPt.y - draftStart.y) < 1) {
            return;
          }
          void applyOps([
            {
              op: "add",
              entity: {
                type: "segment",
                p1: { x: Number(draftStart.x.toFixed(1)), y: Number(draftStart.y.toFixed(1)) },
                p2: { x: Number(endPt.x.toFixed(1)), y: Number(endPt.y.toFixed(1)) },
                line_class: activeLayer,
                width_class: activeLayer === "contour" ? "main" : "thin",
                origin: "human",
              },
            },
          ]);
        } else if (tool === "rect") {
          const x0 = Math.min(draftStart.x, endPt.x);
          const y0 = Math.min(draftStart.y, endPt.y);
          const x1 = Math.max(draftStart.x, endPt.x);
          const y1 = Math.max(draftStart.y, endPt.y);
          if (x1 - x0 < 2 || y1 - y0 < 2) return;
          void applyOps([
            {
              op: "add",
              entity: {
                type: "polyline",
                points: [
                  { x: Number(x0.toFixed(1)), y: Number(y0.toFixed(1)) },
                  { x: Number(x1.toFixed(1)), y: Number(y0.toFixed(1)) },
                  { x: Number(x1.toFixed(1)), y: Number(y1.toFixed(1)) },
                  { x: Number(x0.toFixed(1)), y: Number(y1.toFixed(1)) },
                ],
                closed: true,
                line_class: activeLayer,
                width_class: activeLayer === "contour" ? "main" : "thin",
                origin: "human",
              },
            },
          ]);
        } else if (tool === "circle") {
          const r = Math.hypot(endPt.x - draftStart.x, endPt.y - draftStart.y);
          if (r < 1) return;
          void applyOps([
            {
              op: "add",
              entity: {
                type: "circle",
                center: {
                  x: Number(draftStart.x.toFixed(1)),
                  y: Number(draftStart.y.toFixed(1)),
                },
                radius: Number(r.toFixed(1)),
                line_class: activeLayer,
                width_class: activeLayer === "contour" ? "main" : "thin",
                origin: "human",
              },
            },
          ]);
        }
      }
    },
    [
      activeLayer,
      applyOps,
      clientToWorld,
      draftStart,
      imgH,
      orthoConstrain,
      pan,
      snapOrRaw,
      spacePressed,
      tool,
      visibleEntities,
      wasmReady,
      zoom,
    ],
  );

  const onCanvasPointerMove = useCallback(
    (e: React.PointerEvent<SVGSVGElement>) => {
      if (panDrag) {
        setPan({
          x: panDrag.panStart.x + (e.clientX - panDrag.screenStart.x),
          y: panDrag.panStart.y + (e.clientY - panDrag.screenStart.y),
        });
        return;
      }
      const world = clientToWorld(e.clientX, e.clientY);
      setCursor(world);

      if (dragMove) {
        setDragMove({
          ...dragMove,
          dx: world.x - dragMove.start.x,
          dy: world.y - dragMove.start.y,
        });
        return;
      }

      if (boxSelect) {
        setBoxSelect({ ...boxSelect, end: world });
        return;
      }

      if ((tool === "line" || tool === "rect" || tool === "circle") && ir) {
        const radius = 12 / Math.max(0.2, zoom);
        const accel = accelRef.current;
        if (accel) {
          accel.ensureSynced(visibleEntities);
          const sn = accel.snap(ir, world.x, world.y, draftStart, radius, {
            osnap: true,
            ortho: shiftPressed,
          });
          setLastSnapUs(sn.elapsedUs);
          const moved = Math.hypot(sn.x - world.x, sn.y - world.y) > 0.5;
          setSnapPreview(moved ? { x: sn.x, y: sn.y } : null);
        } else {
          setSnapPreview(null);
        }
      } else {
        setSnapPreview(null);
      }
    },
    [boxSelect, clientToWorld, draftStart, dragMove, ir, panDrag, shiftPressed, tool, visibleEntities, zoom],
  );

  const onCanvasPointerUp = useCallback(() => {
    if (panDrag) {
      setPanDrag(null);
      return;
    }
    if (dragMove) {
      const { dx, dy } = dragMove;
      setDragMove(null);
      if (Math.hypot(dx, dy) >= 2 && selectedIds.size > 0) {
        const ops: IrPatchOp[] = Array.from(selectedIds).map((id) => ({
          op: "move",
          entity_id: id,
          dx: Number(dx.toFixed(1)),
          dy: Number(dy.toFixed(1)),
        }));
        void applyOps(ops);
      }
      return;
    }
    if (boxSelect) {
      const x0 = Math.min(boxSelect.start.x, boxSelect.end.x);
      const y0 = Math.min(boxSelect.start.y, boxSelect.end.y);
      const x1 = Math.max(boxSelect.start.x, boxSelect.end.x);
      const y1 = Math.max(boxSelect.start.y, boxSelect.end.y);
      setBoxSelect(null);
      if (x1 - x0 > 4 && y1 - y0 > 4) {
        const crossing = boxSelect.end.x < boxSelect.start.x;
        const accel = accelRef.current;
        accel?.ensureSynced(visibleEntities);
        const hits = accel
          ? accel.selectRect(visibleEntities, { x0, y0, x1, y1 }, crossing)
          : [];
        setSelectedIds((prev) => {
          const next = new Set(prev);
          hits.forEach((id) => next.add(id));
          return next;
        });
      }
    }
  }, [applyOps, boxSelect, dragMove, panDrag, selectedIds, visibleEntities]);

  const onEntityClick = useCallback(
    (entity: IrEntity, e: React.MouseEvent) => {
      if (tool !== "select" || spacePressed) return;
      e.stopPropagation();
      setSelectedIds((prev) => {
        if (e.shiftKey) {
          const next = new Set(prev);
          if (next.has(entity.id)) next.delete(entity.id);
          else next.add(entity.id);
          return next;
        }
        return new Set([entity.id]);
      });
    },
    [spacePressed, tool],
  );

  const onEntityPointerDown = useCallback(
    (entity: IrEntity, e: React.PointerEvent) => {
      if (tool !== "select" || spacePressed || e.button !== 0) return;
      e.stopPropagation();
      if (!selectedIds.has(entity.id)) {
        setSelectedIds(
          e.shiftKey ? new Set([...selectedIds, entity.id]) : new Set([entity.id]),
        );
      }
      const world = clientToWorld(e.clientX, e.clientY);
      setDragMove({ start: world, dx: 0, dy: 0 });
    },
    [clientToWorld, selectedIds, spacePressed, tool],
  );

  const onEntityDoubleClick = useCallback(
    (entity: IrEntity, e: React.MouseEvent) => {
      if (entity.type !== "text" || !entity.position) return;
      e.stopPropagation();
      setEditingText({
        entityId: entity.id,
        pos: entity.position,
        value: entity.text ?? "",
        height: entity.height ?? 16,
        rotation: entity.rotation ?? 0,
      });
    },
    [],
  );

  const commitTextEdit = useCallback(async () => {
    if (!editingText) return;
    const trimmed = editingText.value.trim();
    const target = editingText;
    setEditingText(null);
    if (!trimmed) {
      if (target.entityId) {
        await applyOps([{ op: "delete", entity_id: target.entityId }]);
      }
      return;
    }
    if (target.entityId) {
      await applyOps([
        {
          op: "update",
          entity_id: target.entityId,
          entity: {
            text: trimmed,
            height: Math.max(4, target.height),
            rotation: target.rotation,
          },
        },
      ]);
    } else {
      await applyOps([
        {
          op: "add",
          entity: {
            type: "text",
            position: {
              x: Number(target.pos.x.toFixed(1)),
              y: Number(target.pos.y.toFixed(1)),
            },
            text: trimmed,
            height: Math.max(4, target.height),
            rotation: target.rotation,
            line_class: "dim",
            width_class: "thin",
            origin: "human",
          },
        },
      ]);
    }
  }, [applyOps, editingText]);

  const changeSelectedLayer = useCallback(
    async (layer: IrLineClass) => {
      if (selectedIds.size === 0) return;
      const ops: IrPatchOp[] = Array.from(selectedIds).map((id) => ({
        op: "update",
        entity_id: id,
        entity: {
          line_class: layer,
          width_class: layer === "contour" ? "main" : "thin",
        },
      }));
      await applyOps(ops);
    },
    [applyOps, selectedIds],
  );

  const toggleLayerVisibility = (layer: IrLineClass) => {
    setHiddenLayers((prev) => {
      const next = new Set(prev);
      if (next.has(layer)) next.delete(layer);
      else next.add(layer);
      return next;
    });
  };

  const handleDownload = useCallback(
    async (kind: "dxf" | "dwg" | "svg") => {
      setDownloading(kind);
      setError(null);
      try {
        const res = await fetch(artifactUrl(gen.id, kind), {
          credentials: "include",
        });
        if (!res.ok) {
          let detail = `HTTP ${res.status}`;
          try {
            const j = await res.json();
            if (j?.detail) detail = String(j.detail);
          } catch {
            // ignore non-json error body
          }
          throw new Error(`Экспорт ${kind.toUpperCase()}: ${detail}`);
        }
        const blob = await res.blob();
        const url = URL.createObjectURL(blob);
        const rawBase =
          (gen.prompt || "drawing").replace(/\.[^.]+$/, "").trim() || "drawing";
        const a = document.createElement("a");
        a.href = url;
        a.download = `${rawBase}.${kind}`;
        document.body.appendChild(a);
        a.click();
        a.remove();
        URL.revokeObjectURL(url);
      } catch (e) {
        setError(String((e as Error).message || e));
      } finally {
        setDownloading(null);
      }
    },
    [gen.id, gen.prompt],
  );

  useEffect(() => {
    setCadCommands([
      {
        id: "flat-select",
        label: "2D: Выбор (Выделить)",
        shortcut: "V",
        run: () => setTool("select"),
      },
      {
        id: "flat-pan",
        label: "2D: Панорама (Рука)",
        shortcut: "H",
        run: () => setTool("pan"),
      },
      {
        id: "flat-line",
        label: "2D: Отрезок (Линия)",
        shortcut: "L",
        run: () => {
          setDraftStart(null);
          setTool("line");
        },
      },
      {
        id: "flat-rect",
        label: "2D: Прямоугольник",
        shortcut: "R",
        run: () => {
          setDraftStart(null);
          setTool("rect");
        },
      },
      {
        id: "flat-circle",
        label: "2D: Окружность",
        shortcut: "C",
        run: () => {
          setDraftStart(null);
          setTool("circle");
        },
      },
      {
        id: "flat-text",
        label: "2D: Текст",
        shortcut: "T",
        run: () => {
          setDraftStart(null);
          setTool("text");
        },
      },
      {
        id: "flat-fit",
        label: "2D: Вписать чертёж в экран",
        shortcut: "F",
        run: () => fitToView(),
      },
      {
        id: "flat-undo",
        label: "2D: Отменить",
        shortcut: "Ctrl+Z",
        run: () => void handleUndo(),
      },
      {
        id: "flat-redo",
        label: "2D: Повторить",
        shortcut: "Ctrl+Y",
        run: () => void handleRedo(),
      },
      {
        id: "flat-layers",
        label: "2D: Переключить панель слоёв",
        run: () => setShowLayers((v) => !v),
      },
      {
        id: "flat-dxf",
        label: "2D: Скачать DXF",
        run: () => void handleDownload("dxf"),
      },
      {
        id: "flat-svg",
        label: "2D: Скачать SVG",
        run: () => void handleDownload("svg"),
      },
      {
        id: "flat-ask-sveta",
        label: "Спросить Свету по текущему 2D-чертежу",
        run: () => {
          const prompt = `Проверь и помоги с текущим 2D-чертежом (${gen.id}).`;
          window.dispatchEvent(
            new CustomEvent("cad-open-assistant", { detail: { prompt } }),
          );
          window.dispatchEvent(
            new CustomEvent("aidocs:ask", { detail: { text: prompt } }),
          );
        },
      },
    ]);
    return () => setCadCommands([]);
  }, [fitToView, gen.id, handleDownload, handleRedo, handleUndo]);

  const flatReport = (gen.params?.flat_svg_report ?? null) as
    | {
        recall_4px?: number;
        precision_4px?: number;
        drift_med_px?: number;
        tiled?: boolean;
        tiles_processed?: number;
        elapsed_s?: number;
        dimensions_promoted?: number;
        engineer_blueprint?: {
          sheet_class?: string;
          designation?: string;
          title?: string;
        };
        engineer_audit?: {
          quality_score?: number;
          summary_ru?: string;
        };
      }
    | null;
  const layerColorByClass = useMemo(
    () =>
      Object.fromEntries(LAYER_META.map((l) => [l.id, l.color])) as Record<
        IrLineClass,
        string
      >,
    [],
  );

  // Render WASM-tessellated geometry onto the high-speed <canvas> layer in turbo mode
  useEffect(() => {
    const canvas = canvasRef.current;
    if (!canvas) return;
    const ctx = canvas.getContext("2d");
    if (!ctx) return;
    const dpr = typeof window !== "undefined" ? window.devicePixelRatio || 1 : 1;
    const bw = Math.max(1, Math.round(viewportSize.w * dpr));
    const bh = Math.max(1, Math.round(viewportSize.h * dpr));
    if (canvas.width !== bw || canvas.height !== bh) {
      canvas.width = bw;
      canvas.height = bh;
    }
    ctx.setTransform(1, 0, 0, 1, 0, 0);
    ctx.clearRect(0, 0, bw, bh);
    if (!turboCanvas || !wasmReady || !accelRef.current) return;
    accelRef.current.ensureSynced(visibleEntities);
    accelRef.current.tessellateToCanvas(
      ctx,
      worldViewport,
      zoom,
      pan,
      layerColorByClass,
      hiddenLayers,
      dpr,
    );
  }, [
    hiddenLayers,
    layerColorByClass,
    pan,
    turboCanvas,
    viewportSize.h,
    viewportSize.w,
    visibleEntities,
    wasmReady,
    worldViewport,
    zoom,
  ]);

  if (loading) {
    return (
      <div className="flex h-[75vh] items-center justify-center rounded border border-white/10 bg-zinc-900/40 text-sm text-zinc-400">
        Загрузка 2D-чертежа…
      </div>
    );
  }

  return (
    <div className="flex h-[calc(100vh-88px)] min-h-[560px] flex-col overflow-hidden rounded-lg border border-white/10 bg-zinc-950">
      {/* Top toolbar */}
      <div className="flex flex-wrap items-center gap-1.5 border-b border-white/10 bg-zinc-900/90 px-2.5 py-2 text-xs">
        {/* Drawing tools */}
        <div className="flex items-center gap-1 rounded border border-white/10 bg-zinc-950 p-0.5">
          {(
            [
              ["select", "Выбор (V)"],
              ["pan", "Рука (H)"],
              ["line", "Линия (L)"],
              ["rect", "Прямоуг. (R)"],
              ["circle", "Круг (C)"],
              ["text", "Текст (T)"],
            ] as [FlatTool, string][]
          ).map(([id, label]) => (
            <button
              key={id}
              type="button"
              onClick={() => {
                setDraftStart(null);
                setTool(id);
              }}
              className={`rounded px-2 py-1 transition ${
                tool === id
                  ? "bg-sky-600 font-medium text-white"
                  : "text-zinc-300 hover:bg-white/10"
              }`}
            >
              {label}
            </button>
          ))}
        </div>

        {/* Edit actions */}
        <div className="flex items-center gap-1">
          <button
            type="button"
            disabled={!canUndo || saving}
            onClick={() => void handleUndo()}
            title="Отменить последнее действие (Ctrl+Z)"
            className="rounded border border-white/10 px-2 py-1 text-zinc-200 hover:bg-white/10 disabled:opacity-40"
          >
            ↶ Отменить
          </button>
          <button
            type="button"
            disabled={!canRedo || saving}
            onClick={() => void handleRedo()}
            title="Повторить отменённое действие (Ctrl+Shift+Z / Ctrl+Y)"
            className="rounded border border-white/10 px-2 py-1 text-zinc-200 hover:bg-white/10 disabled:opacity-40"
          >
            ↷ Повторить
          </button>
          <button
            type="button"
            disabled={selectedIds.size === 0 || saving}
            onClick={() => void handleDuplicateSelected()}
            title="Дублировать выделенное (Ctrl+D)"
            className="rounded border border-white/10 px-2 py-1 text-zinc-200 hover:bg-white/10 disabled:opacity-40"
          >
            ⧉ Копия
          </button>
          <button
            type="button"
            disabled={!canExplodeSelected || saving}
            onClick={() => void handleExplodeSelected()}
            title="Разбить выделенные полилинии/контуры на отдельные отрезки (X)"
            className="rounded border border-amber-500/35 px-2 py-1 text-amber-200 hover:bg-amber-500/15 disabled:opacity-40"
          >
            ⇳ Разбить (X)
          </button>
          <button
            type="button"
            disabled={selectedIds.size === 0 || saving}
            onClick={() => void handleDeleteSelected()}
            title="Удалить выделенное (Delete)"
            className="rounded border border-red-500/30 px-2 py-1 text-red-300 hover:bg-red-500/15 disabled:opacity-40"
          >
            ✕ Удалить{selectedIds.size > 0 ? ` (${selectedIds.size})` : ""}
          </button>
        </div>

        {/* Underlay opacity & fit */}
        <div className="flex items-center gap-2 rounded border border-white/10 bg-zinc-950/70 px-2 py-1">
          <span className="text-zinc-400">Подложка</span>
          <input
            type="range"
            min={0}
            max={100}
            value={Math.round(underlayOpacity * 100)}
            onChange={(e) => setUnderlayOpacity(Number(e.target.value) / 100)}
            className="w-20 accent-sky-500"
          />
          <span className="w-8 text-right font-mono text-[11px] text-zinc-300">
            {Math.round(underlayOpacity * 100)}%
          </span>
        </div>

        <button
          type="button"
          onClick={() => fitToView()}
          title="Вписать чертёж в экран (F)"
          className="rounded border border-white/10 px-2 py-1 text-zinc-200 hover:bg-white/10"
        >
          ⊡ {Math.round(zoom * 100)}%
        </button>

        {/* Layers popover button */}
        <div className="relative">
          <button
            type="button"
            onClick={() => setShowLayers((v) => !v)}
            className={`rounded border px-2 py-1 ${
              showLayers
                ? "border-sky-500 bg-sky-500/15 text-sky-200"
                : "border-white/10 text-zinc-200 hover:bg-white/10"
            }`}
          >
            Слои
          </button>
          {showLayers && (
            <div className="absolute left-0 top-9 z-30 w-60 rounded-md border border-white/15 bg-zinc-900 p-2 shadow-xl">
              <div className="mb-1.5 text-[11px] font-medium text-zinc-400">
                Видимость и активный слой
              </div>
              <div className="space-y-1">
                {LAYER_META.map((layer) => {
                  const visible = !hiddenLayers.has(layer.id);
                  const active = activeLayer === layer.id;
                  return (
                    <div
                      key={layer.id}
                      className="flex items-center justify-between gap-2 rounded px-1.5 py-1 hover:bg-white/5"
                    >
                      <label className="flex cursor-pointer items-center gap-2 text-zinc-200">
                        <input
                          type="checkbox"
                          checked={visible}
                          onChange={() => toggleLayerVisibility(layer.id)}
                        />
                        <span
                          className="inline-block h-2.5 w-2.5 rounded-full"
                          style={{ background: layer.color }}
                        />
                        <span>{layer.label}</span>
                      </label>
                      <button
                        type="button"
                        onClick={() => setActiveLayer(layer.id)}
                        className={`rounded px-1.5 py-0.5 text-[10px] ${
                          active
                            ? "bg-sky-600 text-white"
                            : "text-zinc-400 hover:bg-white/10"
                        }`}
                      >
                        {active ? "акт." : "выбр."}
                      </button>
                    </div>
                  );
                })}
              </div>
              <label className="mt-2 flex cursor-pointer items-center gap-2 border-t border-white/10 pt-2 text-[11px] text-amber-300">
                <input
                  type="checkbox"
                  checked={showUnresolved}
                  onChange={(e) => setShowUnresolved(e.target.checked)}
                />
                Показать спорные зоны ({ir?.unresolved_regions.length ?? 0})
              </label>
              {ir && (ir.unresolved_regions.length > 0 || ir.entities.some((e) => e.assurance === "inferred" || e.assurance === "observed")) && (
                <button
                  type="button"
                  disabled={saving}
                  onClick={() => {
                    const reviewOps: IrPatchOp[] = ir.entities
                      .filter((e) => e.assurance === "inferred" || e.assurance === "observed")
                      .map((e) => ({
                        op: "update" as const,
                        entity_id: e.id,
                        entity: { assurance: "human_approved" as const },
                      }));
                    if (reviewOps.length > 0) {
                      void applyOps(reviewOps);
                    }
                    setShowUnresolved(false);
                  }}
                  className="mt-2 w-full rounded border border-emerald-500/40 bg-emerald-500/15 px-2 py-1 text-[11px] text-emerald-200 hover:bg-emerald-500/25 disabled:opacity-50"
                >
                  Подтвердить проверенные ({ir.entities.filter((e) => e.assurance === "inferred" || e.assurance === "observed").length})
                </button>
              )}
            </div>
          )}
        </div>

        <span className="flex-1" />

        {/* Primary CAD exports: DXF / DWG / SVG */}
        <div className="flex items-center gap-1.5">
          <button
            type="button"
            disabled={downloading !== null}
            onClick={() => void handleDownload("dxf")}
            className="rounded bg-emerald-600 px-3 py-1.5 font-semibold text-white hover:bg-emerald-500 disabled:opacity-50"
          >
            {downloading === "dxf" ? "Готовим DXF…" : "⬇ Скачать DXF"}
          </button>
          <button
            type="button"
            disabled={downloading !== null}
            onClick={() => void handleDownload("dwg")}
            className="rounded bg-sky-600 px-3 py-1.5 font-semibold text-white hover:bg-sky-500 disabled:opacity-50"
          >
            {downloading === "dwg" ? "Готовим DWG…" : "⬇ DWG"}
          </button>
          <button
            type="button"
            disabled={downloading !== null}
            onClick={() => void handleDownload("svg")}
            className="rounded border border-white/15 px-2.5 py-1.5 text-zinc-200 hover:bg-white/10 disabled:opacity-50"
          >
            {downloading === "svg" ? "…" : "SVG"}
          </button>
        </div>
      </div>

      {agentBanner && (
        <div className="flex items-center justify-between border-b border-sky-500/30 bg-sky-950/30 px-3 py-1.5 text-xs text-sky-200">
          <span>{agentBanner}</span>
          <div className="flex items-center gap-2">
            {canUndo && (
              <button
                type="button"
                onClick={() => {
                  setAgentBanner(null);
                  void handleUndo();
                }}
                className="rounded bg-sky-500/20 px-2 py-0.5 text-[11px] text-sky-100 hover:bg-sky-500/30"
              >
                ↶ Отменить правку
              </button>
            )}
            <button
              type="button"
              onClick={() => setAgentBanner(null)}
              className="text-zinc-400 hover:text-white"
            >
              ✕
            </button>
          </div>
        </div>
      )}

      {error && (
        <div className="border-b border-red-500/40 bg-red-500/15 px-3 py-1.5 text-xs text-red-200">
          {error}
        </div>
      )}

      {/* Main interactive 2D viewport */}
      <div
        ref={containerRef}
        onWheel={onWheel}
        className={`relative min-h-0 flex-1 overflow-hidden bg-[#111318] select-none ${
          panDrag || spacePressed || tool === "pan"
            ? "cursor-grab active:cursor-grabbing"
            : tool === "select"
              ? "cursor-default"
              : "cursor-crosshair"
        }`}
      >
        <canvas
          ref={canvasRef}
          className="pointer-events-none absolute inset-0 h-full w-full"
          style={{ display: turboCanvas && wasmReady ? "block" : "none" }}
        />
        <svg
          ref={svgRef}
          className="relative h-full w-full"
          onPointerDown={onCanvasPointerDown}
          onPointerMove={onCanvasPointerMove}
          onPointerUp={onCanvasPointerUp}
          onContextMenu={(e) => {
            e.preventDefault();
            const rect = containerRef.current?.getBoundingClientRect();
            const worldPt = clientToWorld(e.clientX, e.clientY);
            const tol = 10 / Math.max(0.2, zoom);
            const hit = pickNearestEntity(
              visibleEntities,
              worldPt,
              tol,
              wasmReady ? accelRef.current : null,
            );
            if (hit && !selectedIds.has(hit.id)) {
              setSelectedIds(new Set([hit.id]));
            }
            if (rect) {
              setContextMenu({
                x: Math.min(rect.width - 210, Math.max(8, e.clientX - rect.left)),
                y: Math.min(rect.height - 220, Math.max(8, e.clientY - rect.top)),
                worldPt,
              });
            }
          }}
        >
          <defs>
            <pattern
              id="flat-gost-hatch-45"
              width="8"
              height="8"
              patternUnits="userSpaceOnUse"
              patternTransform="rotate(45)"
            >
              <line
                x1="0"
                y1="0"
                x2="0"
                y2="8"
                stroke="#c084fc"
                strokeWidth="0.9"
                strokeOpacity="0.85"
              />
            </pattern>
          </defs>
          <g transform={`translate(${pan.x}, ${pan.y}) scale(${zoom})`}>
            {/* Sheet paper background */}
            <rect
              x={0}
              y={0}
              width={imgW}
              height={imgH}
              fill="#181b22"
              stroke="#3f3f46"
              strokeWidth={1 / zoom}
            />

            {/* Source scan underlay */}
            {underlayOpacity > 0 && (
              <image
                href={sourceUrl(gen.id)}
                x={0}
                y={0}
                width={imgW}
                height={imgH}
                opacity={underlayOpacity}
                style={{ pointerEvents: "none" }}
              />
            )}

            {/* Optional unresolved regions overlay */}
            {showUnresolved &&
              ir?.unresolved_regions.map((u) => (
                <rect
                  key={u.id}
                  x={u.region.x0}
                  y={u.region.y0}
                  width={Math.max(4, u.region.x1 - u.region.x0)}
                  height={Math.max(4, u.region.y1 - u.region.y0)}
                  fill="rgba(245, 158, 11, 0.14)"
                  stroke="#f59e0b"
                  strokeWidth={1.5 / zoom}
                  strokeDasharray={`${4 / zoom} ${3 / zoom}`}
                  style={{ pointerEvents: "none" }}
                />
              ))}

            {/* Vector entities (frustum-culled & WASM-accelerated) */}
            {svgEntities.map((entity) => {
              const isSelected = selectedIds.has(entity.id);
              const shiftTransform =
                isSelected && dragMove
                  ? `translate(${dragMove.dx}, ${dragMove.dy})`
                  : undefined;
              return (
                <g
                  key={entity.id}
                  transform={shiftTransform}
                  onPointerDown={(e) => onEntityPointerDown(entity, e)}
                  onDoubleClick={(e) => onEntityDoubleClick(entity, e)}
                >
                  <EntityShape
                    e={entity}
                    selected={isSelected}
                    flagged={false}
                    arrowLen={12 / Math.max(0.25, zoom)}
                    tool={tool === "select" ? "select" : "pan"}
                    layerColor={layerColorByClass[entity.line_class]}
                    hatchPatternId="flat-gost-hatch-45"
                    onClick={(_id, ev) => onEntityClick(entity, ev)}
                  />
                </g>
              );
            })}

            {/* Draft preview while drawing */}
            {draftStart && cursor && tool === "line" && (
              <line
                x1={draftStart.x}
                y1={draftStart.y}
                x2={orthoConstrain(draftStart, snapPreview ?? cursor).x}
                y2={orthoConstrain(draftStart, snapPreview ?? cursor).y}
                stroke="#38bdf8"
                strokeWidth={2 / zoom}
                strokeDasharray={`${6 / zoom} ${4 / zoom}`}
                style={{ pointerEvents: "none" }}
              />
            )}
            {draftStart && cursor && tool === "rect" && (
              <rect
                x={Math.min(draftStart.x, (snapPreview ?? cursor).x)}
                y={Math.min(draftStart.y, (snapPreview ?? cursor).y)}
                width={Math.abs((snapPreview ?? cursor).x - draftStart.x)}
                height={Math.abs((snapPreview ?? cursor).y - draftStart.y)}
                fill="rgba(56,189,248,0.08)"
                stroke="#38bdf8"
                strokeWidth={2 / zoom}
                strokeDasharray={`${6 / zoom} ${4 / zoom}`}
                style={{ pointerEvents: "none" }}
              />
            )}
            {draftStart && cursor && tool === "circle" && (
              <circle
                cx={draftStart.x}
                cy={draftStart.y}
                r={Math.hypot(
                  (snapPreview ?? cursor).x - draftStart.x,
                  (snapPreview ?? cursor).y - draftStart.y,
                )}
                fill="rgba(56,189,248,0.08)"
                stroke="#38bdf8"
                strokeWidth={2 / zoom}
                strokeDasharray={`${6 / zoom} ${4 / zoom}`}
                style={{ pointerEvents: "none" }}
              />
            )}

            {/* Snap marker */}
            {snapPreview && (
              <circle
                cx={snapPreview.x}
                cy={snapPreview.y}
                r={5 / zoom}
                fill="none"
                stroke="#22d3ee"
                strokeWidth={2 / zoom}
                style={{ pointerEvents: "none" }}
              />
            )}

            {/* Box-selection rectangle */}
            {boxSelect && (
              <rect
                x={Math.min(boxSelect.start.x, boxSelect.end.x)}
                y={Math.min(boxSelect.start.y, boxSelect.end.y)}
                width={Math.abs(boxSelect.end.x - boxSelect.start.x)}
                height={Math.abs(boxSelect.end.y - boxSelect.start.y)}
                fill="rgba(56,189,248,0.14)"
                stroke="#38bdf8"
                strokeWidth={1.5 / zoom}
                style={{ pointerEvents: "none" }}
              />
            )}
          </g>
        </svg>

        {/* Floating inline text editor modal */}
        {editingText && (
          <div className="absolute left-1/2 top-4 z-30 flex -translate-x-1/2 flex-wrap items-center gap-2 rounded-lg border border-sky-500/50 bg-zinc-900/95 px-3 py-2 text-xs shadow-2xl">
            <input
              autoFocus
              type="text"
              value={editingText.value}
              onChange={(e) =>
                setEditingText({ ...editingText, value: e.target.value })
              }
              onKeyDown={(e) => {
                if (e.key === "Enter") {
                  e.preventDefault();
                  void commitTextEdit();
                } else if (e.key === "Escape") {
                  setEditingText(null);
                }
              }}
              placeholder="Введите текст…"
              className="w-64 rounded border border-white/15 bg-zinc-950 px-2 py-1 text-zinc-100 outline-none focus:border-sky-500"
            />
            <label className="flex items-center gap-1 text-zinc-400">
              Размер
              <input
                type="number"
                min={6}
                max={200}
                value={Math.round(editingText.height)}
                onChange={(e) =>
                  setEditingText({
                    ...editingText,
                    height: Number(e.target.value) || 16,
                  })
                }
                className="w-16 rounded border border-white/15 bg-zinc-950 px-1.5 py-1 text-zinc-100"
              />
            </label>
            <label className="flex items-center gap-1 text-zinc-400">
              Угол°
              <input
                type="number"
                step={15}
                value={editingText.rotation}
                onChange={(e) =>
                  setEditingText({
                    ...editingText,
                    rotation: Number(e.target.value) || 0,
                  })
                }
                className="w-16 rounded border border-white/15 bg-zinc-950 px-1.5 py-1 text-zinc-100"
              />
            </label>
            <button
              type="button"
              onClick={() => void commitTextEdit()}
              className="rounded bg-sky-600 px-2.5 py-1 font-medium text-white hover:bg-sky-500"
            >
              Сохранить
            </button>
            <button
              type="button"
              onClick={() => setEditingText(null)}
              className="rounded border border-white/15 px-2 py-1 text-zinc-300 hover:bg-white/10"
            >
              Отмена
            </button>
          </div>
        )}

        {/* Compact floating selection properties bar (bottom-left) */}
        {selectedIds.size > 0 && !editingText && (
          <div className="absolute bottom-3 left-3 z-20 flex flex-wrap items-center gap-2 rounded-md border border-white/15 bg-zinc-900/95 px-3 py-1.5 text-xs shadow-xl">
            <span className="font-medium text-sky-300">
              {singleSelected
                ? singleSelected.type === "text"
                  ? `Текст: «${(singleSelected.text ?? "").slice(0, 28)}»`
                  : `Объект: ${singleSelected.type}`
                : `Выделено: ${selectedIds.size}`}
            </span>
            <select
              value={singleSelected?.line_class ?? activeLayer}
              onChange={(e) =>
                void changeSelectedLayer(e.target.value as IrLineClass)
              }
              className="rounded border border-white/15 bg-zinc-950 px-1.5 py-0.5 text-zinc-200"
            >
              {LAYER_META.map((l) => (
                <option key={l.id} value={l.id}>
                  {l.label}
                </option>
              ))}
            </select>
            {singleSelected?.type === "text" && singleSelected.position && (
              <button
                type="button"
                onClick={() =>
                  setEditingText({
                    entityId: singleSelected.id,
                    pos: singleSelected.position!,
                    value: singleSelected.text ?? "",
                    height: singleSelected.height ?? 16,
                    rotation: singleSelected.rotation ?? 0,
                  })
                }
                className="rounded bg-sky-600/80 px-2 py-0.5 text-white hover:bg-sky-500"
              >
                ✎ Изменить текст
              </button>
            )}
          </div>
        )}

        {/* Right-click context menu */}
        {contextMenu && (
          <div
            className="fixed inset-0 z-30"
            onClick={() => setContextMenu(null)}
            onContextMenu={(e) => {
              e.preventDefault();
              setContextMenu(null);
            }}
          >
            <div
              onClick={(e) => e.stopPropagation()}
              style={{ left: contextMenu.x, top: contextMenu.y }}
              className="absolute z-40 w-52 rounded-md border border-white/15 bg-zinc-900 py-1 text-xs text-zinc-200 shadow-2xl"
            >
              {selectedIds.size > 0 && (
                <>
                  <button
                    type="button"
                    onClick={() => {
                      setContextMenu(null);
                      void handleDuplicateSelected();
                    }}
                    className="flex w-full items-center justify-between px-3 py-1.5 text-left hover:bg-white/10"
                  >
                    <span>Дублировать</span>
                    <span className="text-[10px] text-zinc-400">Ctrl+D</span>
                  </button>
                  {canExplodeSelected && (
                    <button
                      type="button"
                      onClick={() => {
                        setContextMenu(null);
                        void handleExplodeSelected();
                      }}
                      className="flex w-full items-center justify-between px-3 py-1.5 text-left hover:bg-white/10"
                    >
                      <span>Разбить контур</span>
                      <span className="text-[10px] text-zinc-400">X</span>
                    </button>
                  )}
                  <button
                    type="button"
                    onClick={() => {
                      setContextMenu(null);
                      void handleDeleteSelected();
                    }}
                    className="flex w-full items-center justify-between px-3 py-1.5 text-left text-red-300 hover:bg-red-500/15"
                  >
                    <span>Удалить ({selectedIds.size})</span>
                    <span className="text-[10px] text-zinc-400">Del</span>
                  </button>
                  <div className="my-1 border-t border-white/10 px-3 py-1 text-[10px] text-zinc-400">
                    Слой объекта:
                  </div>
                  <div className="grid grid-cols-2 gap-0.5 px-2 pb-1">
                    {LAYER_META.map((l) => (
                      <button
                        key={l.id}
                        type="button"
                        onClick={() => {
                          setContextMenu(null);
                          void changeSelectedLayer(l.id);
                        }}
                        className="flex items-center gap-1 rounded px-1.5 py-1 text-left text-[10px] hover:bg-white/10"
                      >
                        <span
                          className="h-2 w-2 shrink-0 rounded-full"
                          style={{ background: l.color }}
                        />
                        <span className="truncate">{l.id}</span>
                      </button>
                    ))}
                  </div>
                  <div className="my-1 border-t border-white/10" />
                </>
              )}
              <button
                type="button"
                disabled={!canUndo}
                onClick={() => {
                  setContextMenu(null);
                  void handleUndo();
                }}
                className="flex w-full items-center justify-between px-3 py-1.5 text-left hover:bg-white/10 disabled:opacity-40"
              >
                <span>Отменить</span>
                <span className="text-[10px] text-zinc-400">Ctrl+Z</span>
              </button>
              <button
                type="button"
                disabled={!canRedo}
                onClick={() => {
                  setContextMenu(null);
                  void handleRedo();
                }}
                className="flex w-full items-center justify-between px-3 py-1.5 text-left hover:bg-white/10 disabled:opacity-40"
              >
                <span>Повторить</span>
                <span className="text-[10px] text-zinc-400">Ctrl+Y</span>
              </button>
              <button
                type="button"
                onClick={() => {
                  setContextMenu(null);
                  fitToView();
                }}
                className="flex w-full items-center justify-between px-3 py-1.5 text-left hover:bg-white/10"
              >
                <span>Вписать в экран</span>
                <span className="text-[10px] text-zinc-400">F</span>
              </button>
              <button
                type="button"
                onClick={() => {
                  setContextMenu(null);
                  const target = singleSelected
                    ? `Объясни или помоги поправить объект ${singleSelected.type} (${singleSelected.id}) на слое ${singleSelected.line_class} в этом 2D-чертеже.`
                    : `Проверь и помоги с этим 2D-чертежом (${gen.id}).`;
                  window.dispatchEvent(
                    new CustomEvent("cad-open-assistant", {
                      detail: { prompt: target },
                    }),
                  );
                  window.dispatchEvent(
                    new CustomEvent("aidocs:ask", {
                      detail: { text: target },
                    }),
                  );
                }}
                className="flex w-full items-center gap-1.5 border-t border-white/10 px-3 py-1.5 text-left text-sky-300 hover:bg-sky-500/15"
              >
                <span>✦ Спросить Свету</span>
              </button>
            </div>
          </div>
        )}
      </div>

      {/* Compact status bar */}
      <div className="flex flex-wrap items-center justify-between gap-2 border-t border-white/10 bg-zinc-900/90 px-3 py-1.5 text-[11px] text-zinc-400">
        <div className="flex flex-wrap items-center gap-3">
          <span className="font-mono text-zinc-300">
            {cursor
              ? `X: ${Math.round(cursor.x)}  Y: ${Math.round(cursor.y)}`
              : `${imgW}×${imgH} px`}
          </span>
          <span>Объектов: {ir?.entities.length ?? 0}</span>
          <span>Рев. {revision}</span>
          <span
            className="rounded border border-cyan-500/30 bg-cyan-500/10 px-1.5 py-0.5 font-mono text-[10px] text-cyan-300"
            title={
              wasmReady
                ? `Rust/WASM пространственный индекс · привязка ${lastSnapUs} мкс`
                : "JS фолбэк геометрии"
            }
          >
            {wasmReady
              ? `WASM CAD · ${visibleEntities.length} прим.${lastSnapUs > 0 ? ` · ${lastSnapUs} мкс` : ""}`
              : "JS CAD"}
          </span>
          {wasmReady && (
            <button
              type="button"
              onClick={() => setTurboCanvas((v) => !v)}
              className={`rounded border px-1.5 py-0.5 text-[10px] transition-colors ${
                turboCanvas
                  ? "border-emerald-500/50 bg-emerald-500/15 text-emerald-300"
                  : "border-zinc-700 bg-zinc-800/80 text-zinc-400 hover:text-zinc-200"
              }`}
              title="Аппаратная пакетная отрисовка сегментов/дуг/окружностей на Canvas2D через Rust/WASM"
            >
              {turboCanvas ? "Турбо-холст: ВКЛ" : "Турбо-холст: ВЫКЛ"}
            </button>
          )}
          {flatReport?.recall_4px !== undefined && (
            <span className="text-emerald-400">
              Покрытие: {Math.round(flatReport.recall_4px * 100)}%
              {flatReport.tiled
                ? ` (${flatReport.tiles_processed ?? 1} пл.)`
                : ""}
            </span>
          )}
          {flatReport?.engineer_blueprint?.title && (
            <span
              className="text-sky-300"
              title={flatReport.engineer_audit?.summary_ru || undefined}
            >
              {flatReport.engineer_blueprint.designation
                ? `${flatReport.engineer_blueprint.designation} — `
                : ""}
              {flatReport.engineer_blueprint.title}
              {flatReport.engineer_audit?.quality_score
                ? ` (${flatReport.engineer_audit.quality_score}/10)`
                : ""}
            </span>
          )}
          {saving && <span className="text-amber-300">Сохранение…</span>}
        </div>
        <div className="flex items-center gap-3">
          <span className="hidden md:inline">
            Колесо — зум · Средняя/Пробел — панорама · 2× клик по тексту — правка · Del — удалить
          </span>
          {onSwitchToFull && (
            <button
              type="button"
              onClick={onSwitchToFull}
              className="text-zinc-400 underline hover:text-zinc-200"
            >
              Полный режим CAD
            </button>
          )}
        </div>
      </div>
    </div>
  );
}
