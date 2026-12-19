"use client";

import { useEffect, useState } from "react";

import PropertiesPanel from "@/components/cad/editor/PropertiesPanel";
import type { CadDraftPreview } from "@/components/studio/CadModelViewer";
import { engineeringApi, type AddedNativeFeature } from "@/lib/engineering-api";
import {
  kindLabel,
  type EmgFeatureNode,
  type EmgOperationNode,
} from "@/lib/emg-tree";
import type { SketchProfileSegment } from "@/lib/cad-sketch-api";
import type {
  CadTopologyBody,
  KernelEdgeDescriptor,
  KernelFaceDescriptor,
} from "@/lib/studio-api";

export type AddFeatureDraftKind =
  | "boss"
  | "pocket"
  | "hole"
  | "rib"
  | "groove"
  | "keyway"
  | "fillet"
  | "chamfer"
  | "shell"
  | "thread"
  | "extrude"
  | "revolve"
  | "boolean";

const KIND_LABEL: Record<AddFeatureDraftKind, string> = {
  boss: "Бобышка (Выдавливание)",
  pocket: "Карман (Вырез)",
  hole: "Отверстие (Мастер отверстий)",
  rib: "Ребро жёсткости",
  groove: "Канавка (токарная)",
  keyway: "Шпоночный паз (ГОСТ 23360)",
  fillet: "Скругление ребра",
  chamfer: "Фаска на ребре",
  shell: "Оболочка",
  thread: "Резьба (ГОСТ 2.311)",
  extrude: "Новое тело (Выдавливание)",
  revolve: "Новое тело (Вращение)",
  boolean: "Булева операция тел",
};

export default function PropertiesPanel2({
  generationId,
  operation,
  features,
  edges,
  bodies = [],
  addFeatureDraft,
  initialBooleanOp = "fuse",
  onAddFeatureDraftChange,
  sketchModeActive,
  onStartSketch,
  exportedSketchProfile,
  onSketchProfileConsumed,
  pickedEdgeKey,
  onEdgeKeyConsumed,
  pickedFace,
  onFaceConsumed,
  patternDraftActive,
  onPatternDraftChange,
  onSaved,
  onRebuildQueued,
  onError,
  onDraftPreviewChange,
}: {
  generationId: string;
  operation: EmgOperationNode | null;
  features: EmgFeatureNode[];
  edges: KernelEdgeDescriptor[];
  bodies?: CadTopologyBody[];
  addFeatureDraft: AddFeatureDraftKind | null;
  initialBooleanOp?: "fuse" | "cut" | "common";
  onAddFeatureDraftChange: (draft: AddFeatureDraftKind | null) => void;
  sketchModeActive: boolean;
  onStartSketch: () => void;
  exportedSketchProfile: SketchProfileSegment[] | null;
  onSketchProfileConsumed: () => void;
  pickedEdgeKey?: string | null;
  onEdgeKeyConsumed?: () => void;
  pickedFace?: KernelFaceDescriptor | null;
  onFaceConsumed?: () => void;
  patternDraftActive?: boolean;
  onPatternDraftChange?: (active: boolean) => void;
  onSaved: () => void;
  onRebuildQueued: (taskId: string) => void;
  onError: (message: string) => void;
  onDraftPreviewChange?: (preview: CadDraftPreview | null) => void;
}) {
  useEffect(() => {
    if (!addFeatureDraft || sketchModeActive) {
      onDraftPreviewChange?.(null);
    }
  }, [addFeatureDraft, sketchModeActive, onDraftPreviewChange]);
  if (patternDraftActive) {
    return (
      <PatternForm
        generationId={generationId}
        operation={operation}
        onCancel={() => onPatternDraftChange?.(false)}
        onAdded={(taskId) => {
          onPatternDraftChange?.(false);
          onRebuildQueued(taskId);
        }}
        onSaved={onSaved}
        onError={onError}
      />
    );
  }
  if (addFeatureDraft) {
    if (sketchModeActive) {
      return (
        <p className="p-3 text-[11px] text-zinc-400">
          Эскиз открыт в центральной области. Нарисуйте замкнутый контур и нажмите
          «Использовать этот контур», чтобы продолжить.
        </p>
      );
    }
    return (
      <AddFeatureForm
        generationId={generationId}
        kind={addFeatureDraft}
        initialBooleanOp={initialBooleanOp}
        edges={edges}
        bodies={bodies}
        onStartSketch={onStartSketch}
        exportedSketchProfile={exportedSketchProfile}
        onSketchProfileConsumed={onSketchProfileConsumed}
        pickedEdgeKey={pickedEdgeKey}
        onEdgeKeyConsumed={onEdgeKeyConsumed}
        pickedFace={pickedFace}
        onFaceConsumed={onFaceConsumed}
        onCancel={() => onAddFeatureDraftChange(null)}
        onAdded={(taskId) => {
          onAddFeatureDraftChange(null);
          onRebuildQueued(taskId);
        }}
        onSaved={onSaved}
        onError={onError}
        onDraftPreviewChange={onDraftPreviewChange}
      />
    );
  }
  return (
    <PropertiesPanel
      generationId={generationId}
      operation={operation}
      features={features}
      onSaved={onSaved}
      onRebuildQueued={onRebuildQueued}
      onError={onError}
    />
  );
}

function edgeLabel(edge: KernelEdgeDescriptor): string {
  const dia = edge.diameter_mm ? ` Ø${edge.diameter_mm.toFixed(1)}` : "";
  return `E${edge.index} ${edge.curve}${dia} — ${edge.length_mm.toFixed(1)} мм`;
}

function AddFeatureForm({
  generationId,
  kind,
  initialBooleanOp,
  edges,
  bodies,
  onStartSketch,
  exportedSketchProfile,
  onSketchProfileConsumed,
  pickedEdgeKey,
  onEdgeKeyConsumed,
  pickedFace,
  onFaceConsumed,
  onCancel,
  onAdded,
  onSaved,
  onError,
  onDraftPreviewChange,
}: {
  generationId: string;
  kind: AddFeatureDraftKind;
  initialBooleanOp: "fuse" | "cut" | "common";
  edges: KernelEdgeDescriptor[];
  bodies: CadTopologyBody[];
  onStartSketch: () => void;
  exportedSketchProfile: SketchProfileSegment[] | null;
  onSketchProfileConsumed: () => void;
  pickedEdgeKey?: string | null;
  onEdgeKeyConsumed?: () => void;
  pickedFace?: KernelFaceDescriptor | null;
  onFaceConsumed?: () => void;
  onCancel: () => void;
  onAdded: (taskId: string) => void;
  onSaved: () => void;
  onError: (message: string) => void;
  onDraftPreviewChange?: (preview: CadDraftPreview | null) => void;
}) {
  const isProfileKind = kind === "boss" || kind === "pocket" || kind === "rib";
  const isEdgeKind = kind === "fillet" || kind === "chamfer";
  const supportsFacePlacement = isProfileKind || kind === "hole";

  const [profile, setProfile] = useState<"circle" | "rectangle" | "sketch">(
    kind === "rib" ? "rectangle" : "circle",
  );
  const [sketchProfile, setSketchProfile] = useState<SketchProfileSegment[] | null>(null);
  const [attachedFace, setAttachedFace] = useState<KernelFaceDescriptor | null>(null);
  const [centerX, setCenterX] = useState("0");
  const [centerY, setCenterY] = useState("0");
  const [depth, setDepth] = useState("10");
  const [diameter, setDiameter] = useState("10");
  const [width, setWidth] = useState("20");
  const [height, setHeight] = useState("20");
  const [lengthMm, setLengthMm] = useState("25");
  const [edgeKey, setEdgeKey] = useState(edges[0]?.key ?? "");
  const [sizeMm, setSizeMm] = useState("2");
  const [thicknessMm, setThicknessMm] = useState("3");
  const [threadSpec, setThreadSpec] = useState("M10");
  const [pitchMm, setPitchMm] = useState("");
  // Hole & turned params
  const [through, setThrough] = useState(true);
  const [holeAxis, setHoleAxis] = useState<"z" | "radial">("z");
  const [axialPos, setAxialPos] = useState("15");
  const [angleDeg, setAngleDeg] = useState("0");
  const [internal, setInternal] = useState(false);
  // New body offset
  const [posX, setPosX] = useState("0");
  const [posY, setPosY] = useState("0");
  const [posZ, setPosZ] = useState("0");
  // Boolean params
  const [booleanOp, setBooleanOp] = useState<"fuse" | "cut" | "common">(initialBooleanOp);
  const [targetBody, setTargetBody] = useState("0");
  const [toolBody, setToolBody] = useState(String(bodies[1]?.body_index ?? 1));
  const [note, setNote] = useState("");
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    setBooleanOp(initialBooleanOp);
  }, [initialBooleanOp]);

  useEffect(() => {
    if (exportedSketchProfile) {
      setSketchProfile(exportedSketchProfile);
      setProfile("sketch");
      onSketchProfileConsumed();
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [exportedSketchProfile]);

  useEffect(() => {
    if (pickedEdgeKey) {
      setEdgeKey(pickedEdgeKey);
      onEdgeKeyConsumed?.();
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [pickedEdgeKey]);

  useEffect(() => {
    if (pickedFace && supportsFacePlacement) {
      setAttachedFace(pickedFace);
      setCenterX(String(Math.round(pickedFace.center_of_mass_mm.x * 100) / 100));
      setCenterY(String(Math.round(pickedFace.center_of_mass_mm.y * 100) / 100));
      onFaceConsumed?.();
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [pickedFace, supportsFacePlacement]);

  const num = (raw: string) => Number(raw.replace(",", "."));

  useEffect(() => {
    if (!onDraftPreviewChange) return;
    const safe = (raw: string, fallback: number) => {
      const n = Number(raw.replace(",", "."));
      return Number.isFinite(n) && n > 0 ? n : fallback;
    };
    const safeCoord = (raw: string, fallback = 0) => {
      const n = Number(raw.replace(",", "."));
      return Number.isFinite(n) ? n : fallback;
    };

    if (kind === "hole") {
      onDraftPreviewChange({
        kind,
        centerX: attachedFace
          ? attachedFace.center_of_mass_mm.x
          : safeCoord(centerX),
        centerY: attachedFace
          ? attachedFace.center_of_mass_mm.y
          : safeCoord(centerY),
        z: attachedFace ? attachedFace.center_of_mass_mm.z : safeCoord(axialPos),
        diameter: safe(diameter, 10),
        depth: through ? 30 : safe(depth, 10),
        axis: !attachedFace && holeAxis === "radial" ? "radial" : "z",
        angleDeg: safeCoord(angleDeg),
      });
    } else if (kind === "boss" || kind === "pocket" || kind === "rib") {
      const isCircle = profile === "circle";
      onDraftPreviewChange({
        kind,
        centerX: attachedFace
          ? attachedFace.center_of_mass_mm.x
          : safeCoord(centerX),
        centerY: attachedFace
          ? attachedFace.center_of_mass_mm.y
          : safeCoord(centerY),
        z: attachedFace ? attachedFace.center_of_mass_mm.z : 0,
        ...(isCircle
          ? { diameter: safe(diameter, 10) }
          : { width: safe(width, 20), height: safe(height, 20) }),
        depth: safe(depth, 10),
      });
    } else if (kind === "extrude") {
      onDraftPreviewChange({
        kind,
        centerX: safeCoord(posX),
        centerY: safeCoord(posY),
        z: safeCoord(posZ),
        width: safe(width, 20),
        height: safe(height, 20),
        depth: safe(depth, 10),
      });
    } else if (kind === "revolve") {
      onDraftPreviewChange({
        kind,
        centerX: safeCoord(posX),
        centerY: safeCoord(posY),
        z: safeCoord(posZ) + safe(lengthMm, 25) / 2,
        diameter: safe(diameter, 10),
        depth: safe(lengthMm, 25),
      });
    } else if (kind === "groove") {
      onDraftPreviewChange({
        kind,
        centerX: 0,
        centerY: 0,
        z: safeCoord(axialPos),
        diameter: safe(diameter, 24),
        depth: safe(width, 5),
      });
    } else {
      onDraftPreviewChange(null);
    }
    return () => {
      onDraftPreviewChange(null);
    };
  }, [
    angleDeg,
    attachedFace,
    axialPos,
    centerX,
    centerY,
    depth,
    diameter,
    height,
    holeAxis,
    kind,
    lengthMm,
    onDraftPreviewChange,
    posX,
    posY,
    posZ,
    profile,
    through,
    width,
  ]);

  function buildFacePlacement(addsMaterial: boolean) {
    if (!attachedFace?.normal) return null;
    const n = attachedFace.normal;
    const sign = addsMaterial ? 1 : -1;
    const axis: [number, number, number] = [sign * n.x, sign * n.y, sign * n.z];
    const ref: [number, number, number] = attachedFace.u_axis
      ? [attachedFace.u_axis.x, attachedFace.u_axis.y, attachedFace.u_axis.z]
      : [1, 0, 0];
    return {
      origin: [
        attachedFace.center_of_mass_mm.x,
        attachedFace.center_of_mass_mm.y,
        attachedFace.center_of_mass_mm.z,
      ] as [number, number, number],
      axis,
      ref,
    };
  }

  function buildFeature(): AddedNativeFeature | null {
    if (kind === "boolean") {
      return {
        kind: "boolean",
        operation: booleanOp,
        target_body_index: Number(targetBody),
        tool_body_index: Number(toolBody),
      };
    }
    if (kind === "extrude") {
      const px = num(posX);
      const py = num(posY);
      const pz = num(posZ);
      const placement =
        px !== 0 || py !== 0 || pz !== 0
          ? { position_mm: [px, py, pz] as [number, number, number], axis: [0, 0, 1] as [number, number, number], angle_deg: 0 }
          : null;
      if (profile === "sketch" && sketchProfile) {
        return { kind: "extrude", sketch_profile: sketchProfile, depth_mm: num(depth), placement };
      }
      return {
        kind: "extrude",
        width_mm: num(width),
        height_mm: num(height),
        depth_mm: num(depth),
        placement,
      };
    }
    if (kind === "revolve") {
      const r = num(diameter) / 2;
      const len = num(lengthMm);
      const px = num(posX);
      const py = num(posY);
      const pz = num(posZ);
      const placement =
        px !== 0 || py !== 0 || pz !== 0
          ? { position_mm: [px, py, pz] as [number, number, number], axis: [0, 0, 1] as [number, number, number], angle_deg: 0 }
          : null;
      return {
        kind: "revolve",
        profile_points: [
          { r, z: 0 },
          { r, z: len },
        ],
        placement,
      };
    }
    if (kind === "hole") {
      const facePl = buildFacePlacement(false);
      if (facePl) {
        return {
          kind: "hole",
          diameter_mm: num(diameter),
          through,
          ...(through ? {} : { depth_mm: num(depth) }),
          placement: facePl,
          body_index: attachedFace?.body_index ?? 0,
        };
      }
      if (holeAxis === "radial") {
        return {
          kind: "hole",
          axis: "radial",
          diameter_mm: num(diameter),
          axial_position_mm: num(axialPos),
          angle_deg: num(angleDeg),
          center_x_mm: 0,
          center_y_mm: 0,
          through,
          ...(through ? {} : { depth_mm: num(depth) }),
        };
      }
      return {
        kind: "hole",
        diameter_mm: num(diameter),
        center_x_mm: num(centerX),
        center_y_mm: num(centerY),
        through,
        ...(through ? {} : { depth_mm: num(depth) }),
      };
    }
    if (kind === "groove") {
      return {
        kind: "groove",
        axial_position_mm: num(axialPos),
        width_mm: num(width),
        depth_mm: num(depth),
        internal,
      };
    }
    if (kind === "keyway") {
      return {
        kind: "keyway",
        axial_start_mm: num(axialPos),
        length_mm: num(lengthMm),
        width_mm: num(width),
        depth_mm: num(depth),
        angle_deg: num(angleDeg),
        end_type: "closed",
      };
    }
    if (isProfileKind) {
      const addsMaterial = kind === "boss" || kind === "rib";
      const facePl = buildFacePlacement(addsMaterial);
      if (facePl && profile !== "sketch") {
        return {
          kind,
          profile,
          depth_mm: num(depth),
          placement: facePl,
          body_index: attachedFace?.body_index ?? 0,
          ...(profile === "circle"
            ? { diameter_mm: num(diameter) }
            : { width_mm: num(width), height_mm: num(height) }),
        };
      }
      if (profile === "sketch") {
        if (!sketchProfile) {
          onError("Сначала нарисуйте и используйте контур эскиза.");
          return null;
        }
        return {
          kind,
          profile: "sketch",
          center_x_mm: num(centerX),
          center_y_mm: num(centerY),
          depth_mm: num(depth),
          sketch_profile: sketchProfile,
        };
      }
      return {
        kind,
        profile,
        center_x_mm: num(centerX),
        center_y_mm: num(centerY),
        depth_mm: num(depth),
        ...(profile === "circle"
          ? { diameter_mm: num(diameter) }
          : { width_mm: num(width), height_mm: num(height) }),
      };
    }
    if (isEdgeKind) {
      if (!edgeKey) {
        onError("Выберите ребро на модели или в списке.");
        return null;
      }
      return { kind, edge_key: edgeKey, size_mm: num(sizeMm) };
    }
    if (kind === "shell") {
      return { kind, thickness_mm: num(thicknessMm) };
    }
    return {
      kind: "thread",
      diameter_mm: num(diameter),
      spec: threadSpec.trim(),
      ...(pitchMm.trim() ? { pitch_mm: num(pitchMm) } : {}),
    };
  }

  async function submit() {
    const feature = buildFeature();
    if (!feature) return;
    setBusy(true);
    try {
      const result = await engineeringApi.addGenerationModelGraphFeature(
        generationId,
        {
          feature,
          note: note.trim() || `Добавлена операция «${KIND_LABEL[kind]}» в 3D-редакторе`,
          idempotency_key: `add-feature:${crypto.randomUUID()}`,
        },
      );
      onAdded(result.rebuild_task_id);
      onSaved();
    } catch (error) {
      onError(String(error));
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="space-y-3 border-b border-white/10 bg-sky-950/15 p-3 text-xs">
      <div className="flex items-center justify-between gap-2">
        <p className="text-sm font-semibold text-sky-200">{KIND_LABEL[kind]}</p>
        <button
          type="button"
          onClick={onCancel}
          className="rounded px-2 py-0.5 text-[11px] text-zinc-400 hover:bg-white/10 hover:text-white"
        >
          ✕ Отмена
        </button>
      </div>

      {/* 3D Face attachment badge */}
      {supportsFacePlacement && (
        <div className="rounded border border-sky-500/30 bg-sky-500/10 px-2.5 py-1.5 text-[11px]">
          {attachedFace ? (
            <div className="flex items-center justify-between gap-2">
              <span className="text-sky-200">
                Грань: <strong>F{attachedFace.index}</strong> ({attachedFace.surface})
                {attachedFace.normal
                  ? ` · n=(${attachedFace.normal.x.toFixed(1)}, ${attachedFace.normal.y.toFixed(1)}, ${attachedFace.normal.z.toFixed(1)})`
                  : ""}
              </span>
              <button
                type="button"
                onClick={() => setAttachedFace(null)}
                className="text-[10px] text-zinc-300 underline hover:text-white"
              >
                Сбросить
              </button>
            </div>
          ) : (
            <span className="text-zinc-300">
              Совет: кликните по любой грани на 3D-модели, чтобы привязать элемент прямо к ней по нормали.
            </span>
          )}
        </div>
      )}

      {/* BOOLEAN */}
      {kind === "boolean" && (
        <div className="space-y-2">
          <label className="block space-y-1">
            <span className="text-[11px] text-zinc-400">Операция</span>
            <select
              value={booleanOp}
              onChange={(e) => setBooleanOp(e.target.value as "fuse" | "cut" | "common")}
              className="w-full rounded border border-white/10 bg-zinc-950 px-2 py-1.5 text-zinc-100"
            >
              <option value="fuse">Объединение (Fuse)</option>
              <option value="cut">Вычитание (Cut)</option>
              <option value="common">Пересечение (Common)</option>
            </select>
          </label>
          <div className="grid grid-cols-2 gap-2">
            <NumField label="Целевое тело #" value={targetBody} onChange={setTargetBody} />
            <NumField label="Инструмент (тело #)" value={toolBody} onChange={setToolBody} />
          </div>
          {bodies.length < 2 && (
            <p className="text-[10px] text-amber-300">
              Для булевой операции нужно минимум 2 тела (добавьте через «Новое тело»).
            </p>
          )}
        </div>
      )}

      {/* EXTRUDE / REVOLVE NEW BODY */}
      {(kind === "extrude" || kind === "revolve") && (
        <div className="space-y-2">
          {kind === "extrude" ? (
            <>
              <div className="flex gap-1">
                <button
                  type="button"
                  onClick={() => setProfile("rectangle")}
                  className={`flex-1 rounded py-1 text-[11px] ${profile !== "sketch" ? "bg-sky-500/25 text-sky-200" : "bg-white/5 text-zinc-400"}`}
                >
                  Прямоугольник
                </button>
                <button
                  type="button"
                  onClick={() => {
                    setProfile("sketch");
                    onStartSketch();
                  }}
                  className={`flex-1 rounded py-1 text-[11px] ${profile === "sketch" ? "bg-sky-500/25 text-sky-200" : "bg-white/5 text-zinc-400"}`}
                >
                  Эскиз 2D
                </button>
              </div>
              {profile !== "sketch" && (
                <div className="grid grid-cols-2 gap-2">
                  <NumField label="Ширина X (мм)" value={width} onChange={setWidth} />
                  <NumField label="Высота Y (мм)" value={height} onChange={setHeight} />
                </div>
              )}
              <NumField label="Толщина / Глубина Z (мм)" value={depth} onChange={setDepth} />
            </>
          ) : (
            <div className="grid grid-cols-2 gap-2">
              <NumField label="Диаметр Ø (мм)" value={diameter} onChange={setDiameter} />
              <NumField label="Длина L (мм)" value={lengthMm} onChange={setLengthMm} />
            </div>
          )}
          <div className="grid grid-cols-3 gap-1.5">
            <NumField label="Сдвиг X" value={posX} onChange={setPosX} />
            <NumField label="Сдвиг Y" value={posY} onChange={setPosY} />
            <NumField label="Сдвиг Z" value={posZ} onChange={setPosZ} />
          </div>
        </div>
      )}

      {/* HOLE WIZARD */}
      {kind === "hole" && (
        <div className="space-y-2">
          <div className="grid grid-cols-2 gap-2">
            <NumField label="Диаметр Ø (мм)" value={diameter} onChange={setDiameter} />
            <label className="block space-y-1">
              <span className="text-[11px] text-zinc-400">Тип</span>
              <select
                value={through ? "through" : "blind"}
                onChange={(e) => setThrough(e.target.value === "through")}
                className="w-full rounded border border-white/10 bg-zinc-950 px-2 py-1.5 text-zinc-100"
              >
                <option value="through">Сквозное</option>
                <option value="blind">Глухое</option>
              </select>
            </label>
          </div>
          {!through && <NumField label="Глубина (мм)" value={depth} onChange={setDepth} />}
          {!attachedFace && (
            <>
              <label className="block space-y-1">
                <span className="text-[11px] text-zinc-400">Направление</span>
                <select
                  value={holeAxis}
                  onChange={(e) => setHoleAxis(e.target.value as "z" | "radial")}
                  className="w-full rounded border border-white/10 bg-zinc-950 px-2 py-1.5 text-zinc-100"
                >
                  <option value="z">Осевое (вдоль Z)</option>
                  <option value="radial">Поперечное радиальное (вал)</option>
                </select>
              </label>
              {holeAxis === "radial" ? (
                <div className="grid grid-cols-2 gap-2">
                  <NumField label="Позиция Z (мм)" value={axialPos} onChange={setAxialPos} />
                  <NumField label="Угол (°)" value={angleDeg} onChange={setAngleDeg} />
                </div>
              ) : (
                <div className="grid grid-cols-2 gap-2">
                  <NumField label="Центр X (мм)" value={centerX} onChange={setCenterX} />
                  <NumField label="Центр Y (мм)" value={centerY} onChange={setCenterY} />
                </div>
              )}
            </>
          )}
        </div>
      )}

      {/* GROOVE */}
      {kind === "groove" && (
        <div className="space-y-2">
          <div className="grid grid-cols-2 gap-2">
            <NumField label="Позиция Z (мм)" value={axialPos} onChange={setAxialPos} />
            <NumField label="Ширина (мм)" value={width} onChange={setWidth} />
          </div>
          <div className="grid grid-cols-2 gap-2">
            <NumField label="Глубина (мм)" value={depth} onChange={setDepth} />
            <label className="flex items-center gap-2 pt-4 text-[11px] text-zinc-300">
              <input
                type="checkbox"
                checked={internal}
                onChange={(e) => setInternal(e.target.checked)}
              />
              Внутренняя
            </label>
          </div>
        </div>
      )}

      {/* KEYWAY */}
      {kind === "keyway" && (
        <div className="space-y-2">
          <div className="grid grid-cols-2 gap-2">
            <NumField label="Начало Z (мм)" value={axialPos} onChange={setAxialPos} />
            <NumField label="Длина паза (мм)" value={lengthMm} onChange={setLengthMm} />
          </div>
          <div className="grid grid-cols-3 gap-1.5">
            <NumField label="Ширина b" value={width} onChange={setWidth} />
            <NumField label="Глубина t1" value={depth} onChange={setDepth} />
            <NumField label="Угол (°)" value={angleDeg} onChange={setAngleDeg} />
          </div>
        </div>
      )}

      {/* BOSS / POCKET / RIB */}
      {isProfileKind && (
        <div className="space-y-2">
          <div className="flex gap-1">
            {(
              [
                ["circle", "Круг"],
                ["rectangle", "Прямоуг."],
                ["sketch", "Эскиз 2D"],
              ] as const
            ).map(([p, lbl]) => (
              <button
                key={p}
                type="button"
                onClick={() => {
                  setProfile(p);
                  if (p === "sketch" && !sketchProfile) onStartSketch();
                }}
                className={`flex-1 rounded py-1 text-[11px] ${
                  profile === p
                    ? "bg-sky-500/25 text-sky-200"
                    : "bg-white/5 text-zinc-400 hover:bg-white/10"
                }`}
              >
                {lbl}
              </button>
            ))}
          </div>
          {profile === "circle" && (
            <NumField label="Диаметр Ø (мм)" value={diameter} onChange={setDiameter} />
          )}
          {profile === "rectangle" && (
            <div className="grid grid-cols-2 gap-2">
              <NumField label="Ширина (мм)" value={width} onChange={setWidth} />
              <NumField label="Высота (мм)" value={height} onChange={setHeight} />
            </div>
          )}
          {profile === "sketch" && (
            <div className="flex items-center justify-between rounded border border-white/10 bg-black/25 px-2 py-1.5">
              <span className="text-[11px] text-zinc-300">
                {sketchProfile ? `Контур готов (${sketchProfile.length} сегм.)` : "Контур не задан"}
              </span>
              <button
                type="button"
                onClick={onStartSketch}
                className="rounded bg-sky-500/20 px-2 py-0.5 text-[10px] text-sky-200 hover:bg-sky-500/30"
              >
                {sketchProfile ? "Изменить эскиз" : "Рисовать"}
              </button>
            </div>
          )}
          <NumField
            label={kind === "pocket" ? "Глубина выреза (мм)" : "Высота выдавливания (мм)"}
            value={depth}
            onChange={setDepth}
          />
          {!attachedFace && (
            <div className="grid grid-cols-2 gap-2">
              <NumField label="Центр X (мм)" value={centerX} onChange={setCenterX} />
              <NumField label="Центр Y (мм)" value={centerY} onChange={setCenterY} />
            </div>
          )}
        </div>
      )}

      {/* FILLET / CHAMFER */}
      {isEdgeKind && (
        <div className="space-y-2">
          <label className="block space-y-1">
            <span className="text-[11px] text-zinc-400">
              Ребро (кликните на модели или выберите)
            </span>
            <select
              value={edgeKey}
              onChange={(e) => setEdgeKey(e.target.value)}
              className="w-full rounded border border-white/10 bg-zinc-950 px-2 py-1.5 font-mono text-[11px] text-zinc-100"
            >
              {edges.length === 0 ? (
                <option value="">Рёбра недоступны</option>
              ) : (
                edges.map((edge) => (
                  <option key={edge.key} value={edge.key}>
                    {edgeLabel(edge)}
                  </option>
                ))
              )}
            </select>
          </label>
          <NumField
            label={kind === "fillet" ? "Радиус R (мм)" : "Катет фаски C (мм)"}
            value={sizeMm}
            onChange={setSizeMm}
          />
        </div>
      )}

      {/* SHELL */}
      {kind === "shell" && (
        <NumField label="Толщина стенки (мм)" value={thicknessMm} onChange={setThicknessMm} />
      )}

      {/* THREAD */}
      {kind === "thread" && (
        <div className="space-y-2">
          <div className="grid grid-cols-2 gap-2">
            <label className="block space-y-1">
              <span className="text-[11px] text-zinc-400">Обозначение</span>
              <input
                value={threadSpec}
                onChange={(e) => setThreadSpec(e.target.value)}
                placeholder="M10"
                className="w-full rounded border border-white/10 bg-zinc-950 px-2 py-1.5 font-mono text-zinc-100"
              />
            </label>
            <NumField label="Номинальный Ø (мм)" value={diameter} onChange={setDiameter} />
          </div>
          <NumField label="Шаг (мм, необяз.)" value={pitchMm} onChange={setPitchMm} />
        </div>
      )}

      <input
        type="text"
        value={note}
        onChange={(e) => setNote(e.target.value)}
        placeholder="Комментарий к операции (необязательно)"
        className="w-full rounded border border-white/10 bg-zinc-950 px-2 py-1.5 text-[11px] text-zinc-100 outline-none placeholder:text-zinc-500 focus:border-sky-400/60"
      />
      <div className="flex gap-2">
        <button
          type="button"
          disabled={busy}
          onClick={() => void submit()}
          className="flex-1 rounded bg-sky-600 px-3 py-1.5 font-medium text-white hover:bg-sky-500 disabled:opacity-40"
        >
          {busy ? "Пересборка…" : "Построить операцию"}
        </button>
        <button
          type="button"
          onClick={onCancel}
          className="rounded border border-white/15 px-2.5 py-1.5 text-zinc-300 hover:bg-white/5"
        >
          Отмена
        </button>
      </div>
    </div>
  );
}

function NumField({
  label,
  value,
  onChange,
}: {
  label: string;
  value: string;
  onChange: (value: string) => void;
}) {
  return (
    <label className="block space-y-1">
      <span className="text-[11px] text-zinc-400">{label}</span>
      <input
        value={value}
        onChange={(e) => onChange(e.target.value)}
        inputMode="decimal"
        className="w-full rounded border border-white/10 bg-zinc-950 px-2 py-1.5 font-mono text-[12px] text-zinc-100 outline-none focus:border-sky-400/60"
      />
    </label>
  );
}

function PatternForm({
  generationId,
  operation,
  onCancel,
  onAdded,
  onSaved,
  onError,
}: {
  generationId: string;
  operation: EmgOperationNode | null;
  onCancel: () => void;
  onAdded: (taskId: string) => void;
  onSaved: () => void;
  onError: (message: string) => void;
}) {
  const [kind, setKind] = useState<"linear" | "circular">("circular");
  const [count, setCount] = useState("4");
  const [dx, setDx] = useState("20");
  const [dy, setDy] = useState("0");
  const [cx, setCx] = useState("0");
  const [cy, setCy] = useState("0");
  const [angle, setAngle] = useState("360");
  const [note, setNote] = useState("");
  const [busy, setBusy] = useState(false);

  if (!operation) {
    return (
      <div className="space-y-2 p-3 text-xs text-zinc-400">
        <p>Выберите операцию (отверстие, бобышку или карман) в дереве слева.</p>
        <button type="button" onClick={onCancel} className="rounded border border-white/15 px-2 py-1 text-zinc-300">
          Закрыть
        </button>
      </div>
    );
  }

  async function submit() {
    if (!operation) return;
    setBusy(true);
    try {
      const n = Number(count);
      const pattern =
        kind === "linear"
          ? { kind: "linear" as const, count: n, dx_mm: Number(dx), dy_mm: Number(dy) }
          : {
              kind: "circular" as const,
              count: n,
              center_x_mm: Number(cx),
              center_y_mm: Number(cy),
              total_angle_deg: Number(angle),
            };
      const result = await engineeringApi.patternGenerationModelGraphFeature(
        generationId,
        operation.id,
        {
          pattern,
          note: note.trim() || `Массив (${kind === "linear" ? "линейный" : "круговой"}, ×${n})`,
          idempotency_key: `pattern:${crypto.randomUUID()}`,
        },
      );
      onAdded(result.rebuild_task_id);
      onSaved();
    } catch (error) {
      onError(String(error));
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="space-y-3 border-b border-white/10 bg-sky-950/15 p-3 text-xs">
      <div className="flex items-center justify-between">
        <p className="text-sm font-semibold text-sky-200">
          Массив — {kindLabel(operation.kind)}
        </p>
        <button type="button" onClick={onCancel} className="text-zinc-400 hover:text-white">
          ✕
        </button>
      </div>
      <div className="flex gap-1">
        <button
          type="button"
          onClick={() => setKind("circular")}
          className={`flex-1 rounded py-1 text-[11px] ${kind === "circular" ? "bg-sky-500/25 text-sky-200" : "bg-white/5 text-zinc-400"}`}
        >
          Круговой
        </button>
        <button
          type="button"
          onClick={() => setKind("linear")}
          className={`flex-1 rounded py-1 text-[11px] ${kind === "linear" ? "bg-sky-500/25 text-sky-200" : "bg-white/5 text-zinc-400"}`}
        >
          Линейный
        </button>
      </div>
      <NumField label="Количество экземпляров" value={count} onChange={setCount} />
      {kind === "linear" ? (
        <div className="grid grid-cols-2 gap-2">
          <NumField label="Шаг ΔX (мм)" value={dx} onChange={setDx} />
          <NumField label="Шаг ΔY (мм)" value={dy} onChange={setDy} />
        </div>
      ) : (
        <div className="grid grid-cols-3 gap-1.5">
          <NumField label="Центр X" value={cx} onChange={setCx} />
          <NumField label="Центр Y" value={cy} onChange={setCy} />
          <NumField label="Угол (°)" value={angle} onChange={setAngle} />
        </div>
      )}
      <input
        type="text"
        value={note}
        onChange={(e) => setNote(e.target.value)}
        placeholder="Комментарий (необязательно)"
        className="w-full rounded border border-white/10 bg-zinc-950 px-2 py-1.5 text-[11px] text-zinc-100"
      />
      <div className="flex gap-2">
        <button
          type="button"
          disabled={busy}
          onClick={() => void submit()}
          className="flex-1 rounded bg-sky-600 px-3 py-1.5 font-medium text-white hover:bg-sky-500 disabled:opacity-40"
        >
          {busy ? "Построение…" : "Создать массив"}
        </button>
        <button type="button" onClick={onCancel} className="rounded border border-white/15 px-2.5 py-1.5 text-zinc-300">
          Отмена
        </button>
      </div>
    </div>
  );
}
