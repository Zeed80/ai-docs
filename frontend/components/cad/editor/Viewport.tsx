"use client";

import { useEffect, useMemo, useState } from "react";
import {
  Box,
  Compass,
  Eye,
  Grid,
  Layers,
  Ruler,
  Scissors,
  SlidersHorizontal,
} from "lucide-react";

import CadModelViewer, {
  type CadDisplayStyle,
  type CadDraftPreview,
  type CadProjectionMode,
  type CadSectionPlane,
  type CadViewCommand,
} from "@/components/studio/CadModelViewer";
import {
  computeMesh3dMassProperties,
  initCadWasm,
  measureExact3dClearance,
  type Mesh3dEntityInput,
} from "@/lib/cad-wasm-accel";
import type { OperationBounds } from "@/lib/emg-tree";
import type {
  CadTopologyBody,
  CadTopologyMesh,
  KernelEdgeDescriptor,
  KernelFaceDescriptor,
} from "@/lib/studio-api";

interface MeasureSummary {
  primaryLabel: string;
  secondaryLabel?: string;
  details: Array<{ label: string; value: string }>;
}

function edgeCenter(edge: KernelEdgeDescriptor): { x: number; y: number; z: number } | null {
  if (edge.center_mm) return edge.center_mm;
  if (!edge.vertices?.length) return null;
  const n = edge.vertices.length;
  return {
    x: edge.vertices.reduce((s, v) => s + v.x, 0) / n,
    y: edge.vertices.reduce((s, v) => s + v.y, 0) / n,
    z: edge.vertices.reduce((s, v) => s + v.z, 0) / n,
  };
}

function topologyEntityInput(
  topo: CadTopologyMesh | null,
  faceKey: string | null | undefined,
  edgeKey: string | null | undefined,
): Mesh3dEntityInput | null {
  if (!topo) return null;
  if (faceKey) {
    const tf = topo.faces?.find((f) => f.key === faceKey);
    if (tf?.vertices?.length && tf?.triangles?.length) {
      return { vertices: tf.vertices, triangles: tf.triangles };
    }
  }
  if (edgeKey) {
    const te = topo.edges?.find((e) => e.key === edgeKey);
    if (te?.polyline?.length) {
      return { points: te.polyline };
    }
  }
  return null;
}

function computeMeasurement(
  faces: KernelFaceDescriptor[],
  edges: KernelEdgeDescriptor[],
  primaryFaceKey: string | null | undefined,
  primaryEdgeKey: string | null | undefined,
  secondaryFaceKey: string | null,
  secondaryEdgeKey: string | null,
  topologyMesh: CadTopologyMesh | null,
): MeasureSummary | null {
  const f1 = primaryFaceKey ? faces.find((f) => f.key === primaryFaceKey) : undefined;
  const e1 = primaryEdgeKey ? edges.find((e) => e.key === primaryEdgeKey) : undefined;
  const f2 = secondaryFaceKey ? faces.find((f) => f.key === secondaryFaceKey) : undefined;
  const e2 = secondaryEdgeKey ? edges.find((e) => e.key === secondaryEdgeKey) : undefined;

  if (!f1 && !e1) return null;

  const details: Array<{ label: string; value: string }> = [];
  let primaryLabel = "";
  let p1: { x: number; y: number; z: number } | null = null;

  if (f1) {
    primaryLabel = `Грань F${f1.index} (${f1.surface})`;
    p1 = f1.center_of_mass_mm;
    details.push({ label: "Площадь", value: `${f1.area_mm2.toFixed(2)} мм²` });
    if (f1.cylinder_diameter_mm) {
      details.push({
        label: "Диаметр Ø",
        value: `${f1.cylinder_diameter_mm.toFixed(2)} мм (R${(f1.cylinder_diameter_mm / 2).toFixed(2)})`,
      });
    }
    if (f1.normal) {
      details.push({
        label: "Нормаль",
        value: `(${f1.normal.x.toFixed(2)}, ${f1.normal.y.toFixed(2)}, ${f1.normal.z.toFixed(2)})`,
      });
    }
  } else if (e1) {
    primaryLabel = `Ребро E${e1.index} (${e1.curve})`;
    p1 = edgeCenter(e1);
    details.push({ label: "Длина", value: `${e1.length_mm.toFixed(2)} мм` });
    if (e1.diameter_mm) {
      details.push({
        label: "Диаметр Ø",
        value: `${e1.diameter_mm.toFixed(2)} мм (R${(e1.diameter_mm / 2).toFixed(2)})`,
      });
    }
  }

  let secondaryLabel: string | undefined;
  let p2: { x: number; y: number; z: number } | null = null;
  if (f2) {
    secondaryLabel = `Грань F${f2.index} (${f2.surface})`;
    p2 = f2.center_of_mass_mm;
  } else if (e2) {
    secondaryLabel = `Ребро E${e2.index} (${e2.curve})`;
    p2 = edgeCenter(e2);
  }

  if (p1 && p2) {
    const entA = topologyEntityInput(topologyMesh, primaryFaceKey, primaryEdgeKey);
    const entB = topologyEntityInput(topologyMesh, secondaryFaceKey, secondaryEdgeKey);
    const exact = entA && entB ? measureExact3dClearance(entA, entB) : null;
    if (exact) {
      details.push({
        label: exact.backend === "wasm" ? "Зазор min (WASM)" : "Зазор min",
        value: `${exact.minDistanceMm.toFixed(2)} мм`,
      });
      details.push({
        label: "Δ зазора X/Y/Z",
        value: `${exact.dx.toFixed(2)} / ${exact.dy.toFixed(2)} / ${exact.dz.toFixed(2)} мм`,
      });
    }
    const dx = p2.x - p1.x;
    const dy = p2.y - p1.y;
    const dz = p2.z - p1.z;
    const dist = Math.hypot(dx, dy, dz);
    details.push({ label: "Расстояние центров", value: `${dist.toFixed(2)} мм` });
    details.push({
      label: "ΔX / ΔY / ΔZ",
      value: `${dx.toFixed(2)} / ${dy.toFixed(2)} / ${dz.toFixed(2)} мм`,
    });
  } else if (f1 && topologyMesh?.faces?.length) {
    const bodyIdx = f1.body_index ?? 0;
    const bodyFaces = topologyMesh.faces.filter((tf) => (tf.body_index ?? 0) === bodyIdx);
    const mass = computeMesh3dMassProperties(bodyFaces);
    if (mass && mass.volumeMm3 > 0) {
      details.push({
        label: "Объём тела (WASM)",
        value: `${(mass.volumeMm3 / 1000).toFixed(2)} см³`,
      });
    }
  }

  if (f1?.normal && f2?.normal) {
    const dot = Math.max(
      -1,
      Math.min(
        1,
        f1.normal.x * f2.normal.x + f1.normal.y * f2.normal.y + f1.normal.z * f2.normal.z,
      ),
    );
    const angleDeg = (Math.acos(Math.abs(dot)) * 180) / Math.PI;
    const relation =
      angleDeg < 0.2
        ? "параллельны"
        : Math.abs(angleDeg - 90) < 0.2
          ? "перпендикулярны"
          : `${angleDeg.toFixed(2)}°`;
    details.push({ label: "Угол граней", value: relation });
  }

  return { primaryLabel, secondaryLabel, details };
}

export default function Viewport({
  hasModel,
  modelUrl,
  topologyUrl,
  faces = [],
  edges = [],
  bodies = [],
  operationBounds,
  flaggedOperationIds,
  selectedOperationId,
  onOperationClick,
  selectedFaceKey,
  onFaceSelect,
  selectedEdgeKey,
  edgePickActive,
  onEdgeSelect,
  displayStyle = "shaded_edges",
  onDisplayStyleChange,
  projectionMode = "orthographic",
  onProjectionModeChange,
  sectionPlane,
  onSectionPlaneChange,
  measureActive = false,
  onMeasureActiveChange,
  hiddenBodyIndices,
  explodeFactor = 0,
  onExplodeFactorChange,
  onBodiesLoaded,
  externalViewCommand,
  draftPreview,
}: {
  hasModel: boolean;
  modelUrl: string;
  topologyUrl: string | undefined;
  faces?: KernelFaceDescriptor[];
  edges?: KernelEdgeDescriptor[];
  bodies?: CadTopologyBody[];
  operationBounds: Map<string, OperationBounds>;
  flaggedOperationIds: Set<string>;
  selectedOperationId: string | null;
  onOperationClick: (operationId: string | null) => void;
  selectedFaceKey?: string | null;
  onFaceSelect?: (faceKey: string | null) => void;
  selectedEdgeKey?: string | null;
  edgePickActive?: boolean;
  onEdgeSelect?: (edgeKey: string | null) => void;
  displayStyle?: CadDisplayStyle;
  onDisplayStyleChange?: (style: CadDisplayStyle) => void;
  projectionMode?: CadProjectionMode;
  onProjectionModeChange?: (mode: CadProjectionMode) => void;
  sectionPlane?: CadSectionPlane;
  onSectionPlaneChange?: (next: CadSectionPlane) => void;
  measureActive?: boolean;
  onMeasureActiveChange?: (active: boolean) => void;
  hiddenBodyIndices?: Set<number>;
  explodeFactor?: number;
  onExplodeFactorChange?: (factor: number) => void;
  onBodiesLoaded?: (bodies: CadTopologyBody[]) => void;
  externalViewCommand?: CadViewCommand | null;
  draftPreview?: CadDraftPreview | null;
}) {
  const [viewCommand, setViewCommand] = useState<CadViewCommand>({
    type: "fit_model",
    nonce: 0,
  });

  useEffect(() => {
    if (externalViewCommand) {
      setViewCommand(externalViewCommand);
    }
  }, [externalViewCommand]);
  const [showDatumPlanes, setShowDatumPlanes] = useState(false);
  const [secondaryFaceKey, setSecondaryFaceKey] = useState<string | null>(null);
  const [secondaryEdgeKey, setSecondaryEdgeKey] = useState<string | null>(null);
  const [topologyMesh, setTopologyMesh] = useState<CadTopologyMesh | null>(null);
  const [wasmReady, setWasmReady] = useState(false);

  useEffect(() => {
    void initCadWasm().then((ok) => {
      if (ok) setWasmReady(true);
    });
  }, []);

  const runViewCommand = (type: CadViewCommand["type"]) =>
    setViewCommand((current) => ({ type, nonce: current.nonce + 1 }));
  const canFitSelection = Boolean(
    selectedOperationId && operationBounds.has(selectedOperationId),
  );

  const activeSection: CadSectionPlane = sectionPlane ?? {
    enabled: false,
    axis: "z",
    ratio: 0.5,
    inverted: false,
  };

  const handleFaceClick = (key: string | null) => {
    if (measureActive && key && (selectedFaceKey || selectedEdgeKey) && key !== selectedFaceKey) {
      setSecondaryFaceKey(key);
      setSecondaryEdgeKey(null);
      return;
    }
    setSecondaryFaceKey(null);
    onFaceSelect?.(key);
  };

  const handleEdgeClick = (key: string | null) => {
    if (measureActive && key && (selectedFaceKey || selectedEdgeKey) && key !== selectedEdgeKey) {
      setSecondaryEdgeKey(key);
      setSecondaryFaceKey(null);
      return;
    }
    setSecondaryEdgeKey(null);
    onEdgeSelect?.(key);
  };

  const measurement = useMemo(
    () =>
      measureActive
        ? computeMeasurement(
            faces,
            edges,
            selectedFaceKey,
            selectedEdgeKey,
            secondaryFaceKey,
            secondaryEdgeKey,
            topologyMesh,
          )
        : null,
    [
      measureActive,
      faces,
      edges,
      selectedFaceKey,
      selectedEdgeKey,
      secondaryFaceKey,
      secondaryEdgeKey,
      topologyMesh,
      wasmReady,
    ],
  );

  return (
    <div className="relative min-h-0 min-w-0 flex-1 overflow-hidden select-none">
      {/* Top-left CAD Display Style & Quick Tools HUD */}
      {hasModel && (
        <div className="absolute left-2.5 top-2.5 z-10 flex flex-wrap items-center gap-1.5">
          <div
            className="flex items-center gap-0.5 rounded-md border border-white/10 bg-zinc-950/85 p-0.5 shadow-lg backdrop-blur"
            aria-label="Стиль отображения 3D"
          >
            {(
              [
                ["shaded_edges", "Рёбра"],
                ["shaded", "Гладкий"],
                ["wireframe", "Каркас"],
                ["xray", "Рентген"],
              ] as const
            ).map(([style, label]) => (
              <button
                key={style}
                type="button"
                aria-pressed={displayStyle === style}
                onClick={() => onDisplayStyleChange?.(style)}
                title={`${label} (W — переключить стиль)`}
                className={`rounded px-2 py-1 text-[10px] font-medium transition-colors ${
                  displayStyle === style
                    ? "bg-sky-500/25 text-sky-200"
                    : "text-zinc-400 hover:bg-white/10 hover:text-zinc-200"
                }`}
              >
                {label}
              </button>
            ))}
          </div>

          <div className="flex items-center gap-0.5 rounded-md border border-white/10 bg-zinc-950/85 p-0.5 shadow-lg backdrop-blur">
            <button
              type="button"
              aria-pressed={activeSection.enabled}
              onClick={() =>
                onSectionPlaneChange?.({
                  ...activeSection,
                  enabled: !activeSection.enabled,
                })
              }
              title="Динамическое сечение (X/Y/Z) (S)"
              className={`flex items-center gap-1 rounded px-2 py-1 text-[10px] font-medium transition-colors ${
                activeSection.enabled
                  ? "bg-amber-500/25 text-amber-200"
                  : "text-zinc-400 hover:bg-white/10 hover:text-zinc-200"
              }`}
            >
              <Scissors className="h-3 w-3" />
              Сечение
            </button>
            <button
              type="button"
              aria-pressed={measureActive}
              onClick={() => {
                setSecondaryFaceKey(null);
                setSecondaryEdgeKey(null);
                onMeasureActiveChange?.(!measureActive);
              }}
              title="Рулетка: замер граней, диаметров, расстояний и углов (M)"
              className={`flex items-center gap-1 rounded px-2 py-1 text-[10px] font-medium transition-colors ${
                measureActive
                  ? "bg-emerald-500/25 text-emerald-200"
                  : "text-zinc-400 hover:bg-white/10 hover:text-zinc-200"
              }`}
            >
              <Ruler className="h-3 w-3" />
              Рулетка
            </button>
            <button
              type="button"
              aria-pressed={showDatumPlanes}
              onClick={() => setShowDatumPlanes((v) => !v)}
              title="Показать/скрыть базовые плоскости XY / XZ / YZ"
              className={`flex items-center gap-1 rounded px-2 py-1 text-[10px] font-medium transition-colors ${
                showDatumPlanes
                  ? "bg-sky-500/25 text-sky-200"
                  : "text-zinc-400 hover:bg-white/10 hover:text-zinc-200"
              }`}
            >
              <Grid className="h-3 w-3" />
              Плоскости
            </button>
          </div>

          {flaggedOperationIds.size > 0 && (
            <div className="pointer-events-none flex items-center gap-2 rounded-md border border-white/10 bg-zinc-950/75 px-2 py-1 text-[10px] text-zinc-300">
              <span className="flex items-center gap-1">
                <span className="h-2 w-2 rounded-sm border border-amber-400 bg-amber-400/40" />
                проверить
              </span>
              <span className="flex items-center gap-1">
                <span className="h-2 w-2 rounded-sm border border-sky-400 bg-sky-400/40" />
                выбрано
              </span>
            </div>
          )}
        </div>
      )}

      {/* Top-right CAD ViewCube / Standard Views HUD */}
      {hasModel && (
        <div
          className="absolute right-2.5 top-2.5 z-10 flex flex-col items-end gap-1.5"
          aria-label="Ориентация 3D-вида"
        >
          <div className="flex items-center gap-1 rounded-md border border-white/10 bg-zinc-950/85 p-1 shadow-lg backdrop-blur">
            <Compass className="ml-1 h-3.5 w-3.5 text-zinc-400" />
            {(
              [
                ["view_iso", "Изо", "0/7"],
                ["view_front", "Спереди", "1"],
                ["view_top", "Сверху", "5"],
                ["view_left", "Слева", "3"],
                ["view_right", "Справа", "4"],
                ["view_back", "Сзади", "2"],
                ["view_bottom", "Снизу", "6"],
              ] as const
            ).map(([cmd, label, shortcut]) => (
              <button
                key={cmd}
                type="button"
                onClick={() => runViewCommand(cmd)}
                title={`${label} (${shortcut})`}
                className="rounded px-1.5 py-0.5 text-[10px] text-zinc-300 hover:bg-white/10 hover:text-white"
              >
                {label}
              </button>
            ))}
            <span className="mx-0.5 h-3.5 w-px bg-white/10" />
            <button
              type="button"
              onClick={() =>
                onProjectionModeChange?.(
                  projectionMode === "orthographic" ? "perspective" : "orthographic",
                )
              }
              title="Переключить Ортогональную / Перспективную проекцию (O)"
              className="rounded bg-white/5 px-1.5 py-0.5 text-[10px] font-medium text-sky-200 hover:bg-sky-500/20"
            >
              {projectionMode === "orthographic" ? "Орто" : "Персп"}
            </button>
          </div>
          {edgePickActive && (
            <div className="pointer-events-none rounded bg-sky-500/20 px-2.5 py-1 text-[10px] text-sky-200 shadow">
              Кликните по ребру на модели, чтобы выбрать его
            </div>
          )}
        </div>
      )}

      {/* Section Plane Interactive Controls */}
      {hasModel && activeSection.enabled && (
        <div className="absolute left-2.5 top-12 z-10 flex items-center gap-2 rounded-md border border-amber-500/30 bg-zinc-950/90 px-2.5 py-1.5 text-[10px] text-zinc-200 shadow-lg backdrop-blur">
          <span className="font-medium text-amber-300">Сечение:</span>
          {(["x", "y", "z"] as const).map((axis) => (
            <button
              key={axis}
              type="button"
              onClick={() => onSectionPlaneChange?.({ ...activeSection, axis })}
              className={`rounded px-1.5 py-0.5 font-mono uppercase ${
                activeSection.axis === axis
                  ? "bg-amber-500/30 text-amber-100"
                  : "bg-white/5 text-zinc-400 hover:bg-white/10"
              }`}
            >
              {axis}
            </button>
          ))}
          <input
            type="range"
            min={0.02}
            max={0.98}
            step={0.01}
            value={activeSection.ratio}
            aria-label="Смещение секущей плоскости"
            onChange={(e) =>
              onSectionPlaneChange?.({
                ...activeSection,
                ratio: Number(e.target.value),
              })
            }
            className="w-28 accent-amber-400"
          />
          <span className="w-8 text-right font-mono text-zinc-400">
            {Math.round(activeSection.ratio * 100)}%
          </span>
          <button
            type="button"
            onClick={() =>
              onSectionPlaneChange?.({
                ...activeSection,
                inverted: !activeSection.inverted,
              })
            }
            className="rounded border border-white/15 px-1.5 py-0.5 text-zinc-300 hover:bg-white/10"
          >
            Инверт
          </button>
        </div>
      )}

      {/* Measurement HUD */}
      {hasModel && measureActive && (
        <div className="absolute bottom-3 left-2.5 z-10 max-w-xs rounded-md border border-emerald-500/35 bg-zinc-950/90 p-2.5 text-[11px] text-zinc-200 shadow-xl backdrop-blur">
          <div className="mb-1 flex items-center justify-between gap-2">
            <span className="flex items-center gap-1 font-medium text-emerald-300">
              <Ruler className="h-3.5 w-3.5" /> Измерение 3D
            </span>
            {(selectedFaceKey || selectedEdgeKey || secondaryFaceKey || secondaryEdgeKey) && (
              <button
                type="button"
                onClick={() => {
                  setSecondaryFaceKey(null);
                  setSecondaryEdgeKey(null);
                  onFaceSelect?.(null);
                  onEdgeSelect?.(null);
                }}
                className="text-[10px] text-zinc-400 hover:text-white"
              >
                Сбросить
              </button>
            )}
          </div>
          {measurement ? (
            <div className="space-y-1">
              <div className="text-[10px] text-sky-300">1: {measurement.primaryLabel}</div>
              {measurement.secondaryLabel && (
                <div className="text-[10px] text-emerald-300">
                  2: {measurement.secondaryLabel}
                </div>
              )}
              <div className="mt-1 divide-y divide-white/5 border-t border-white/10 pt-1">
                {measurement.details.map((row) => (
                  <div key={row.label} className="flex items-center justify-between gap-3 py-0.5 text-[10px]">
                    <span className="text-zinc-400">{row.label}</span>
                    <span className="font-mono text-zinc-100">{row.value}</span>
                  </div>
                ))}
              </div>
              {!measurement.secondaryLabel && (
                <p className="pt-1 text-[9px] text-zinc-400">
                  Кликните по второй грани/ребру для замера расстояния и угла.
                </p>
              )}
            </div>
          ) : (
            <p className="text-[10px] text-zinc-400">
              Кликните по любой грани или ребру на модели, чтобы измерить площадь, Ø, длину или расстояние.
            </p>
          )}
        </div>
      )}

      {/* Multi-body Exploded View Slider */}
      {hasModel && bodies.length > 1 && onExplodeFactorChange && (
        <div className="absolute bottom-14 right-3 z-10 flex items-center gap-2 rounded-md border border-white/10 bg-zinc-950/85 px-2.5 py-1.5 text-[10px] text-zinc-200 shadow-lg backdrop-blur">
          <Layers className="h-3.5 w-3.5 text-sky-300" />
          <span>Разнос ({bodies.length} тел)</span>
          <input
            type="range"
            min={0}
            max={1}
            step={0.02}
            value={explodeFactor}
            aria-label="Разнесённый вид сборки"
            onChange={(e) => onExplodeFactorChange(Number(e.target.value))}
            className="w-24 accent-sky-400"
          />
          <span className="w-7 text-right font-mono text-zinc-400">
            {Math.round(explodeFactor * 100)}%
          </span>
        </div>
      )}

      {/* Bottom-right Zoom / Fit Controls + Axis Legend */}
      {hasModel && (
        <div
          className="absolute bottom-3 right-3 z-10 flex items-center gap-1 rounded-md border border-white/10 bg-zinc-950/85 p-1 shadow-lg backdrop-blur"
          aria-label="Масштаб 3D-вида"
        >
          <span className="mr-1 flex items-center gap-1 border-r border-white/10 pr-1.5 font-mono text-[9px]">
            <span className="text-red-400">X</span>
            <span className="text-emerald-400">Y</span>
            <span className="text-sky-400">Z</span>
          </span>
          <button
            type="button"
            aria-label="Приблизить 3D-модель"
            title="Приблизить"
            onClick={() => runViewCommand("zoom_in")}
            className="grid h-7 w-7 place-items-center rounded text-sm text-zinc-300 hover:bg-white/10 hover:text-white"
          >
            +
          </button>
          <button
            type="button"
            aria-label="Отдалить 3D-модель"
            title="Отдалить"
            onClick={() => runViewCommand("zoom_out")}
            className="grid h-7 w-7 place-items-center rounded text-sm text-zinc-300 hover:bg-white/10 hover:text-white"
          >
            −
          </button>
          <button
            type="button"
            aria-label="Показать всю 3D-модель"
            title="Вписать всю модель (F)"
            onClick={() => runViewCommand("fit_model")}
            className="h-7 rounded px-2 text-[10px] text-zinc-300 hover:bg-white/10 hover:text-white"
          >
            Вся
          </button>
          <button
            type="button"
            aria-label="Приблизить выбранную операцию"
            title={
              canFitSelection
                ? "Вписать точный kernel bbox выбранной операции (Shift+F)"
                : "Для операции нет измеренного kernel bbox"
            }
            disabled={!canFitSelection}
            onClick={() => runViewCommand("fit_selection")}
            className="h-7 rounded px-2 text-[10px] text-sky-200 hover:bg-sky-500/15 disabled:cursor-not-allowed disabled:text-zinc-400"
          >
            Выбор
          </button>
        </div>
      )}

      {hasModel ? (
        <CadModelViewer
          url={modelUrl}
          topologyUrl={topologyUrl}
          loadingLabel="Загрузка 3D-модели…"
          errorLabel="Не удалось загрузить 3D-модель"
          operationBounds={operationBounds}
          flaggedOperationIds={flaggedOperationIds}
          selectedOperationId={selectedOperationId}
          onOperationClick={onOperationClick}
          selectedFaceKey={selectedFaceKey}
          onFaceSelect={handleFaceClick}
          selectedEdgeKey={selectedEdgeKey}
          onEdgeSelect={handleEdgeClick}
          secondaryFaceKey={secondaryFaceKey}
          secondaryEdgeKey={secondaryEdgeKey}
          heightClassName="h-full"
          viewCommand={viewCommand}
          displayStyle={displayStyle}
          projectionMode={projectionMode}
          sectionPlane={activeSection}
          hiddenBodyIndices={hiddenBodyIndices}
          explodeFactor={explodeFactor}
          showDatumPlanes={showDatumPlanes}
          draftPreview={draftPreview}
          onBodiesLoaded={onBodiesLoaded}
          onTopologyLoaded={setTopologyMesh}
        />
      ) : (
        <div className="grid h-full place-items-center text-sm text-zinc-400">
          <div className="flex flex-col items-center gap-2 text-center">
            <Box className="h-8 w-8 text-zinc-600" />
            <span>3D-модель ещё не построена</span>
          </div>
        </div>
      )}
    </div>
  );
}

// Keep unused icon imports cleanly referenced if needed by consumers
export { Eye, SlidersHorizontal };
