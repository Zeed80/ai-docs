"use client";

import { useEffect, useMemo, useState } from "react";
import { Plus, Trash2 } from "lucide-react";

import { engineeringApi } from "@/lib/engineering-api";
import type {
  EmgFeatureNode,
  EmgOperationNode,
  EmgParam,
} from "@/lib/emg-tree";
import { isLikelyMirrorable, kindLabel } from "@/lib/emg-tree";

const ORIGIN_LABEL: Record<string, string> = {
  observed: "С чертежа",
  traced: "Трассировка",
  derived: "Вычислено",
  standard: "ГОСТ",
  assumed: "Предположение",
  human: "Инженер",
};

const PARAM_LABELS_RU: Record<string, { label: string; unit?: string }> = {
  diameter_mm: { label: "Диаметр Ø", unit: "мм" },
  depth_mm: { label: "Глубина / Толщина", unit: "мм" },
  width_mm: { label: "Ширина", unit: "мм" },
  height_mm: { label: "Высота", unit: "мм" },
  length_mm: { label: "Длина", unit: "мм" },
  size_mm: { label: "Размер (фаска / радиус)", unit: "мм" },
  radius_mm: { label: "Радиус R", unit: "мм" },
  thickness_mm: { label: "Толщина стенки", unit: "мм" },
  corner_radius_mm: { label: "Радиус углов", unit: "мм" },
  center_x_mm: { label: "Центр X", unit: "мм" },
  center_y_mm: { label: "Центр Y", unit: "мм" },
  axial_position_mm: { label: "Позиция по оси Z", unit: "мм" },
  axial_start_mm: { label: "Начало по оси Z", unit: "мм" },
  at_z_mm: { label: "Координата Z", unit: "мм" },
  at_diameter_mm: { label: "На диаметре Ø", unit: "мм" },
  angle_deg: { label: "Угол", unit: "°" },
  pitch_mm: { label: "Шаг резьбы", unit: "мм" },
  root_diameter_mm: { label: "Диаметр дна канавки Ø", unit: "мм" },
  spec: { label: "Обозначение резьбы" },
  through: { label: "Сквозное" },
  internal: { label: "Внутреннее" },
  profile: { label: "Профиль" },
  axis: { label: "Ось" },
  from_face: { label: "С торца" },
  on_plane: { label: "Рабочая грань" },
  end_type: { label: "Исполнение паза" },
  operation: { label: "Булева операция" },
  target_body_index: { label: "Целевое тело #" },
  tool_body_index: { label: "Инструмент (тело #)" },
  body_index: { label: "Тело #" },
  edge_key: { label: "Ребро" },
  profile_points: { label: "Наружный контур вращения (R, Z)" },
  bore_points: { label: "Внутренняя расточка (R, Z)" },
};

function paramLabel(name: string): { label: string; unit?: string } {
  return PARAM_LABELS_RU[name] ?? { label: name };
}

function originClasses(origin: string): string {
  if (origin === "assumed") return "bg-amber-500/15 text-amber-300";
  if (origin === "human") return "bg-emerald-500/15 text-emerald-300";
  if (origin === "observed" || origin === "standard")
    return "bg-sky-500/15 text-sky-300";
  return "bg-white/5 text-zinc-400";
}

function formatValue(value: unknown): string {
  if (value === null || value === undefined) return "—";
  if (typeof value === "boolean") return value ? "Да" : "Нет";
  if (typeof value === "number") return String(value);
  if (typeof value === "object") return JSON.stringify(value);
  return String(value);
}

interface ProfilePoint {
  r: number;
  z: number;
}

function isProfilePointArray(value: unknown): value is ProfilePoint[] {
  return (
    Array.isArray(value) &&
    value.length >= 2 &&
    value.every(
      (item) =>
        item &&
        typeof item === "object" &&
        typeof (item as ProfilePoint).r === "number" &&
        typeof (item as ProfilePoint).z === "number",
    )
  );
}

function ProfilePointsTable({
  label,
  points,
  onChange,
}: {
  label: string;
  points: ProfilePoint[];
  onChange: (next: ProfilePoint[]) => void;
}) {
  return (
    <div className="space-y-1.5 rounded border border-white/10 bg-black/25 p-2">
      <div className="flex items-center justify-between">
        <span className="text-[11px] font-medium text-zinc-300">{label}</span>
        <button
          type="button"
          onClick={() => {
            const last = points[points.length - 1] ?? { r: 10, z: 0 };
            onChange([...points, { r: last.r, z: Math.round((last.z + 10) * 100) / 100 }]);
          }}
          className="flex items-center gap-1 rounded bg-sky-500/20 px-1.5 py-0.5 text-[10px] text-sky-200 hover:bg-sky-500/30"
        >
          <Plus className="h-3 w-3" /> Точка
        </button>
      </div>
      <div className="max-h-48 overflow-y-auto">
        <table className="w-full text-left font-mono text-[10px]">
          <thead className="text-zinc-400">
            <tr>
              <th className="py-0.5 pr-1">#</th>
              <th className="py-0.5 pr-1">Ø (мм)</th>
              <th className="py-0.5 pr-1">Z (мм)</th>
              <th className="w-5" />
            </tr>
          </thead>
          <tbody className="divide-y divide-white/5">
            {points.map((pt, idx) => (
              <tr key={idx}>
                <td className="py-0.5 pr-1 text-zinc-500">{idx + 1}</td>
                <td className="py-0.5 pr-1">
                  <input
                    type="number"
                    step="0.1"
                    value={Math.round(pt.r * 2 * 1000) / 1000}
                    onChange={(e) => {
                      const d = Number(e.target.value);
                      if (!Number.isFinite(d) || d < 0) return;
                      const next = points.map((p, i) =>
                        i === idx ? { ...p, r: Math.round((d / 2) * 10000) / 10000 } : p,
                      );
                      onChange(next);
                    }}
                    className="w-16 rounded border border-white/10 bg-zinc-950 px-1 py-0.5 text-zinc-100 outline-none focus:border-sky-400/60"
                  />
                </td>
                <td className="py-0.5 pr-1">
                  <input
                    type="number"
                    step="0.1"
                    value={pt.z}
                    onChange={(e) => {
                      const z = Number(e.target.value);
                      if (!Number.isFinite(z)) return;
                      const next = points.map((p, i) => (i === idx ? { ...p, z } : p));
                      onChange(next);
                    }}
                    className="w-16 rounded border border-white/10 bg-zinc-950 px-1 py-0.5 text-zinc-100 outline-none focus:border-sky-400/60"
                  />
                </td>
                <td className="py-0.5 text-right">
                  {points.length > 2 && (
                    <button
                      type="button"
                      title="Удалить точку"
                      onClick={() => onChange(points.filter((_, i) => i !== idx))}
                      className="rounded p-0.5 text-zinc-500 hover:bg-red-500/20 hover:text-red-300"
                    >
                      <Trash2 className="h-3 w-3" />
                    </button>
                  )}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </div>
  );
}

function FeatureParamField({
  param,
  draft,
  onChange,
}: {
  param: EmgParam;
  draft: string;
  onChange: (value: string) => void;
}) {
  const isNumeric = typeof param.value === "number";
  const isBool = typeof param.value === "boolean";
  const meta = paramLabel(param.name);
  return (
    <label className="block space-y-1">
      <span className="flex items-center justify-between gap-2 text-[11px] text-zinc-300">
        <span>
          {meta.label}
          {meta.unit ? <span className="ml-1 text-zinc-500">({meta.unit})</span> : null}
        </span>
        <span
          className={`rounded px-1.5 py-0.5 text-[9px] ${originClasses(param.origin)}`}
        >
          {ORIGIN_LABEL[param.origin] ?? param.origin}
        </span>
      </span>
      {isBool ? (
        <select
          value={draft}
          onChange={(event) => onChange(event.target.value)}
          className="w-full rounded border border-white/10 bg-zinc-950 px-2 py-1.5 text-[12px] text-zinc-100 outline-none focus:border-sky-400/60"
        >
          <option value="true">Да</option>
          <option value="false">Нет</option>
        </select>
      ) : (
        <input
          value={draft}
          onChange={(event) => onChange(event.target.value)}
          inputMode={isNumeric ? "decimal" : "text"}
          className="w-full rounded border border-white/10 bg-zinc-950 px-2 py-1.5 font-mono text-[12px] text-zinc-100 outline-none focus:border-sky-400/60"
        />
      )}
    </label>
  );
}

export default function PropertiesPanel({
  generationId,
  operation,
  features,
  onSaved,
  onRebuildQueued,
  onError,
}: {
  generationId: string;
  operation: EmgOperationNode | null;
  features: EmgFeatureNode[];
  onSaved: () => void;
  onRebuildQueued: (taskId: string) => void;
  onError: (message: string) => void;
}) {
  const [featureDrafts, setFeatureDrafts] = useState<Record<string, string>>({});
  const [opDrafts, setOpDrafts] = useState<Record<string, string>>({});
  const [opPointsDrafts, setOpPointsDrafts] = useState<Record<string, ProfilePoint[]>>({});
  const [note, setNote] = useState("");
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState<string | null>(null);

  const editableFeatureParams = useMemo(
    () =>
      features.flatMap((feature) =>
        feature.params
          .filter((param) => isLikelyMirrorable(feature.id, param.predicate))
          .map((param) => ({ feature, param })),
      ),
    [features],
  );

  const editableOpScalarParams = useMemo(
    () =>
      (operation?.params ?? []).filter(
        (p) =>
          typeof p.value === "number" ||
          typeof p.value === "string" ||
          typeof p.value === "boolean",
      ),
    [operation],
  );

  const editableOpPointParams = useMemo(
    () =>
      (operation?.params ?? []).filter(
        (p) =>
          (p.name === "profile_points" || p.name === "bore_points") &&
          isProfilePointArray(p.value),
      ),
    [operation],
  );

  useEffect(() => {
    setFeatureDrafts(
      Object.fromEntries(
        editableFeatureParams.map(({ param }) => [
          param.assertionId,
          typeof param.value === "boolean" ? String(param.value) : formatValue(param.value),
        ]),
      ),
    );
    setOpDrafts(
      Object.fromEntries(
        editableOpScalarParams.map((param) => [
          param.name,
          typeof param.value === "boolean" ? String(param.value) : formatValue(param.value),
        ]),
      ),
    );
    setOpPointsDrafts(
      Object.fromEntries(
        editableOpPointParams.map((param) => [
          param.name,
          (param.value as ProfilePoint[]).map((pt) => ({ r: pt.r, z: pt.z })),
        ]),
      ),
    );
    setMessage(null);
  }, [editableFeatureParams, editableOpScalarParams, editableOpPointParams]);

  if (!operation) {
    return (
      <p className="p-3 text-xs text-zinc-400">
        Выберите операцию в дереве слева, чтобы просмотреть и изменить её параметры.
      </p>
    );
  }

  const changedFeature = editableFeatureParams.filter(
    ({ param }) =>
      featureDrafts[param.assertionId] !==
      (typeof param.value === "boolean" ? String(param.value) : formatValue(param.value)),
  );

  const changedOpScalars = editableOpScalarParams.filter(
    (param) =>
      opDrafts[param.name] !==
      (typeof param.value === "boolean" ? String(param.value) : formatValue(param.value)),
  );

  const changedOpPoints = editableOpPointParams.filter(
    (param) =>
      JSON.stringify(opPointsDrafts[param.name] ?? []) !== JSON.stringify(param.value),
  );

  const useDirectOpUpdate =
    editableFeatureParams.length === 0 ||
    changedOpScalars.length > 0 ||
    changedOpPoints.length > 0;

  async function submitDirectOperationUpdate() {
    if (!operation) return;
    setBusy(true);
    setMessage(null);
    try {
      const updatedParams: Record<string, unknown> = {};
      for (const param of editableOpScalarParams) {
        const raw = opDrafts[param.name];
        const orig =
          typeof param.value === "boolean" ? String(param.value) : formatValue(param.value);
        if (raw === undefined || raw === orig) continue;
        if (typeof param.value === "boolean") {
          updatedParams[param.name] = raw === "true";
        } else if (typeof param.value === "number") {
          const parsed = Number(raw.replace(",", "."));
          if (!Number.isFinite(parsed)) {
            onError(`Неверное числовое значение для «${paramLabel(param.name).label}»`);
            setBusy(false);
            return;
          }
          updatedParams[param.name] = parsed;
        } else {
          updatedParams[param.name] = raw;
        }
      }
      for (const param of editableOpPointParams) {
        const pts = opPointsDrafts[param.name];
        if (pts && JSON.stringify(pts) !== JSON.stringify(param.value)) {
          updatedParams[param.name] = pts;
        }
      }
      if (Object.keys(updatedParams).length === 0) {
        setMessage("Изменений нет.");
        setBusy(false);
        return;
      }
      const result = await engineeringApi.updateGenerationModelGraphFeature(
        generationId,
        operation.id,
        {
          params: updatedParams,
          note: note.trim() || `Правка параметров операции «${kindLabel(operation.kind)}» в 3D-редакторе`,
          idempotency_key: `op-edit:${crypto.randomUUID()}`,
        },
      );
      setMessage("Параметры обновлены; пересборка 3D-модели и чертежа запущена.");
      if (result.rebuild_task_id) onRebuildQueued(result.rebuild_task_id);
      setNote("");
      onSaved();
    } catch (error) {
      onError(String(error));
    } finally {
      setBusy(false);
    }
  }

  async function submitFeatureCorrection(rebuild: boolean) {
    setBusy(true);
    setMessage(null);
    try {
      const corrections = editableFeatureParams.map(({ param }) => {
        const raw = featureDrafts[param.assertionId] ?? formatValue(param.value);
        const numeric = Number(raw.replace(",", "."));
        const value =
          typeof param.value === "boolean"
            ? raw === "true"
            : typeof param.value === "number" && Number.isFinite(numeric)
              ? numeric
              : raw;
        return {
          assertion_id: param.assertionId,
          value: { kind: "exact" as const, value },
        };
      });
      const result = await engineeringApi.correctGenerationAssertionsBatch(
        generationId,
        {
          corrections,
          note: note.trim() || `Уточнение параметров «${kindLabel(operation?.kind)}» в 3D-редакторе`,
          idempotency_key: `editor:${crypto.randomUUID()}`,
          rebuild,
        },
      );
      const local = result.dependency_validation;
      const affectedCount = new Set([
        ...local.affected_build_operation_ids,
        ...local.affected_topology_element_ids,
        ...local.affected_artifact_ids,
      ]).size;
      setMessage(
        local.status === "blocked"
          ? `Сохранено, но проверка зависимостей заблокирована: ${local.validation_errors.join(", ")}`
          : rebuild && result.rebuild_task_id
            ? `Проверено ${affectedCount} связей; пересборка 3D-модели запущена`
            : `Проверено ${affectedCount} связей; сохранено`,
      );
      if (result.rebuild_task_id) onRebuildQueued(result.rebuild_task_id);
      setNote("");
      onSaved();
    } catch (error) {
      onError(String(error));
    } finally {
      setBusy(false);
    }
  }

  const totalDirectChanges = changedOpScalars.length + changedOpPoints.length;

  return (
    <div className="space-y-3 p-3 text-xs">
      <div className="flex items-center justify-between gap-2 border-b border-white/10 pb-2">
        <div>
          <p className="text-sm font-semibold text-zinc-100">
            {kindLabel(operation.kind)}
          </p>
          <p className="font-mono text-[10px] text-zinc-500">{operation.id}</p>
        </div>
      </div>

      {/* Stepped profile / bore table editors for Revolve operations */}
      {editableOpPointParams.map((param) => (
        <ProfilePointsTable
          key={param.name}
          label={paramLabel(param.name).label}
          points={opPointsDrafts[param.name] ?? (param.value as ProfilePoint[])}
          onChange={(next) =>
            setOpPointsDrafts((curr) => ({ ...curr, [param.name]: next }))
          }
        />
      ))}

      {/* Direct BuildOperation scalar parameters (editable for ALL operations!) */}
      {editableOpScalarParams.length > 0 && (
        <section className="space-y-2">
          <h4 className="text-[10px] font-medium uppercase tracking-wide text-zinc-400">
            Параметры операции
          </h4>
          <div className="space-y-2 rounded border border-white/10 bg-black/20 p-2.5">
            {editableOpScalarParams.map((param) => (
              <FeatureParamField
                key={param.name}
                param={param}
                draft={
                  opDrafts[param.name] ??
                  (typeof param.value === "boolean"
                    ? String(param.value)
                    : formatValue(param.value))
                }
                onChange={(val) =>
                  setOpDrafts((curr) => ({ ...curr, [param.name]: val }))
                }
              />
            ))}
          </div>
        </section>
      )}

      {/* Linked drawing-read Feature assertions (when present) */}
      {editableFeatureParams.length > 0 && (
        <section className="space-y-2">
          <h4 className="text-[10px] font-medium uppercase tracking-wide text-zinc-400">
            Связанные размеры чертежа ({editableFeatureParams.length})
          </h4>
          <div className="space-y-2 rounded border border-white/10 bg-black/20 p-2.5">
            {editableFeatureParams.map(({ param }) => (
              <FeatureParamField
                key={param.assertionId}
                param={param}
                draft={featureDrafts[param.assertionId] ?? formatValue(param.value)}
                onChange={(value) =>
                  setFeatureDrafts((current) => ({
                    ...current,
                    [param.assertionId]: value,
                  }))
                }
              />
            ))}
          </div>
        </section>
      )}

      {/* Action bar (optional comment, 1-click Apply & Rebuild) */}
      {(editableOpScalarParams.length > 0 ||
        editableOpPointParams.length > 0 ||
        editableFeatureParams.length > 0) && (
        <section className="space-y-2 border-t border-white/10 pt-2.5">
          <input
            type="text"
            value={note}
            onChange={(event) => setNote(event.target.value)}
            aria-label="Инженерное обоснование"
            placeholder="Комментарий к ревизии (необязательно)"
            className="w-full rounded border border-white/10 bg-zinc-950 px-2 py-1.5 text-[11px] text-zinc-100 outline-none placeholder:text-zinc-500 focus:border-sky-400/60"
          />
          <div className="flex flex-wrap gap-1.5">
            {useDirectOpUpdate ? (
              <button
                type="button"
                disabled={busy || totalDirectChanges === 0}
                onClick={() => void submitDirectOperationUpdate()}
                className="flex-1 rounded bg-sky-600 px-3 py-1.5 font-medium text-white hover:bg-sky-500 disabled:opacity-40"
              >
                {totalDirectChanges > 0
                  ? `Применить и пересобрать (${totalDirectChanges})`
                  : "Измените параметры выше"}
              </button>
            ) : (
              <>
                <button
                  type="button"
                  disabled={busy}
                  onClick={() => void submitFeatureCorrection(true)}
                  className="flex-1 rounded bg-emerald-600 px-3 py-1.5 font-medium text-white hover:bg-emerald-500 disabled:opacity-40"
                >
                  {changedFeature.length > 0
                    ? `Применить и пересобрать (${changedFeature.length})`
                    : "Подтвердить и пересобрать"}
                </button>
                <button
                  type="button"
                  disabled={busy}
                  onClick={() => void submitFeatureCorrection(false)}
                  className="rounded border border-white/15 px-2.5 py-1.5 text-zinc-300 hover:bg-white/5 disabled:opacity-40"
                >
                  Сохранить
                </button>
              </>
            )}
          </div>
          {message && <p className="text-[11px] text-emerald-300">{message}</p>}
        </section>
      )}
    </div>
  );
}
