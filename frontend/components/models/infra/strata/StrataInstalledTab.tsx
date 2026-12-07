"use client";

import { useState } from "react";
import { useToast } from "@/components/ui/primitives/Toast";
import { select } from "@/components/ui/primitives/tokens";
import {
  strataCleanupPartial,
  strataConfig,
  strataLoad,
  strataMoveQuantDisk,
} from "@/lib/models/api";
import type { StorageDiskId, StrataQuant, StrataStatus } from "@/lib/models/types";
import {
  btnPrimary,
  btnSecondary,
  ctxLabel,
  DiskBadge,
  EngineBadge,
  errText,
  familyTitle,
  olderThan,
  QuantDelete,
  RAM_MODE,
} from "./shared";

export function StrataInstalledTab({
  st,
  params,
  setParams,
  onStatus,
  onOpenCatalog,
}: {
  st: StrataStatus;
  params: { context: number; vision: boolean; loop: boolean } | null;
  setParams: (p: { context: number; vision: boolean; loop: boolean }) => void;
  onStatus: (s: StrataStatus) => void;
  onOpenCatalog: () => void;
}) {
  const toast = useToast();
  const [busy, setBusy] = useState(false);
  const [movingId, setMovingId] = useState<string | null>(null);
  const extraDisk = st.storage_disks?.find((d) => d.id === "extra");
  const extraAvailable = extraDisk?.available ?? false;

  const installed = st.quants.filter((q) => q.installed);
  const partials = st.quants.filter(
    (q) => !q.installed && q.partial_on_disk_gb != null && q.partial_on_disk_gb > 0,
  );
  const current = st.quants.find((q) => q.id === st.desired.id);
  const recorded = current?.installed_settings;
  const currentSupportsVision = current?.supports_vision !== false;
  const currentSupportsLoop = Boolean(
    current?.supports_loop || current?.family === "qwen4-35b-a3b",
  );
  const recordedLoop = Boolean(recorded?.loop ?? st.desired.loop ?? false);
  const paramsChanged =
    !!params &&
    (params.context !== (recorded?.context ?? st.desired.context) ||
      params.vision !== (recorded?.vision ?? st.desired.vision) ||
      (currentSupportsLoop && params.loop !== recordedLoop));
  const running = st.container === "running";
  const notCreated = st.phase === "not_created";

  const loadModel = async (q: StrataQuant) => {
    setBusy(true);
    try {
      const r = await strataLoad(q.id);
      onStatus(r.status);
      toast.ok(
        `Выбрана ${q.id}`,
        (r.restarted
          ? r.setup_pass
            ? "Сервер перенастраивается и загружает модель (несколько минут)"
            : "Модель загружается (1–3 мин)"
          : "Загрузится при следующем включении") +
          (r.moved.length ? `; слотов перешло: ${r.moved.length}` : ""),
      );
    } catch (e) {
      toast.error("Модель не загружена", errText(e));
    } finally {
      setBusy(false);
    }
  };

  const applyParams = async () => {
    if (!params) return;
    setBusy(true);
    try {
      const r = await strataConfig({
        model: st.desired.id,
        context: params.context,
        vision: params.vision,
        loop: currentSupportsLoop ? params.loop : false,
      });
      onStatus(r.status);
      setParams({
        context: r.status.desired.context,
        vision: r.status.desired.vision,
        loop: Boolean(r.status.desired.loop ?? false),
      });
      toast.ok(
        "Параметры модели сохранены",
        r.restarted
          ? "Сервер перенастраивается и перезапускается"
          : "Применятся при следующем включении",
      );
    } catch (e) {
      toast.error("Не удалось сохранить параметры", errText(e));
    } finally {
      setBusy(false);
    }
  };

  const moveDisk = async (q: StrataQuant, target: StorageDiskId) => {
    setBusy(true);
    setMovingId(q.id);
    try {
      const r = await strataMoveQuantDisk(q.id, target);
      onStatus(r.status);
      toast.ok(
        `${q.id} перенесена`,
        `${target === "extra" ? "На доп. диск" : "На основной диск"} (~${r.moved_gb.toFixed(1)} ГБ)`,
      );
    } catch (e) {
      toast.error("Не удалось перенести модель", errText(e));
    } finally {
      setBusy(false);
      setMovingId(null);
    }
  };

  const cleanupPartial = async (q: StrataQuant) => {
    setBusy(true);
    try {
      const r = await strataCleanupPartial(q.id);
      onStatus(r.status);
      toast.ok(
        `Остатки ${q.id} очищены`,
        `Освобождено ~${r.freed_gb.toFixed(1)} ГБ`,
      );
    } catch (e) {
      toast.error("Не удалось очистить остатки", errText(e));
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="space-y-3">
      {installed.length === 0 ? (
        <div className="rounded border border-slate-800 bg-slate-900/40 p-4 text-xs text-slate-400 flex flex-wrap items-center justify-between gap-2">
          <span>Скачанных моделей пока нет.</span>
          <button
            type="button"
            className={btnPrimary}
            onClick={onOpenCatalog}
          >
            Открыть каталог моделей
          </button>
        </div>
      ) : (
        <div className="space-y-2">
          {installed.map((q) => {
            const selected = q.id === st.desired.id;
            const tooOld =
              q.engine !== "maya" &&
              olderThan(st.server?.current?.version, q.min_version);
            const stateLabel = selected
              ? st.phase === "unloaded"
                ? "выгружена по простою"
                : st.active_variant_id === q.id
                  ? "загружена"
                  : running
                    ? "выбрана"
                    : "выбрана (выключена)"
              : "скачана";
            return (
              <div
                key={q.id}
                className={`flex flex-wrap items-center gap-2 rounded border px-3 py-2 text-xs ${
                  selected
                    ? "border-blue-600 bg-blue-950/30"
                    : "border-slate-700/80 bg-slate-900/30"
                }`}
              >
                <div className="flex-1 min-w-0">
                  <div className="flex flex-wrap items-center gap-1.5">
                    <EngineBadge engine={q.engine} />
                    <DiskBadge disk={q.storage_disk} />
                    <span className="text-slate-100 font-medium">
                      {familyTitle(st, q.family)} · {q.model}
                    </span>
                    <span
                      className={
                        selected ? "text-blue-300" : "text-emerald-300"
                      }
                    >
                      {stateLabel}
                    </span>
                    {q.origin === "retired" && (
                      <span className="text-amber-300">архивная</span>
                    )}
                    {q.origin === "orphan" && (
                      <span className="text-amber-300">неизвестная</span>
                    )}
                  </div>
                  <div className="text-slate-400 mt-0.5">
                    {q.size_on_disk_gb != null
                      ? `${q.size_on_disk_gb} ГБ на диске`
                      : "размер неизвестен"}
                    {q.ram_gb != null && ` · ОЗУ ~${q.ram_gb} ГБ`}
                    {q.installed_settings?.context &&
                      ` · ${ctxLabel(q.installed_settings.context)}`}
                    {q.installed_settings?.vision != null &&
                      (q.installed_settings.vision ? " · картинки" : " · текст")}
                    {q.installed_settings?.loop && " · Loop"}
                    {q.ram_mode && RAM_MODE[q.ram_mode]
                      ? ` · ${RAM_MODE[q.ram_mode]}`
                      : ""}
                  </div>
                  {tooOld && (
                    <div className="text-amber-300 mt-0.5">
                      Нужна Strata {q.min_version}+ — обновите на вкладке «Движки»
                    </div>
                  )}
                </div>
                <div className="flex flex-wrap items-center gap-2">
                  {!selected && q.loadable && (
                    <button
                      type="button"
                      className={btnSecondary}
                      disabled={busy || tooOld}
                      title={q.load_blocker ?? undefined}
                      aria-label={`Загрузить ${q.id}`}
                      onClick={() => void loadModel(q)}
                    >
                      Загрузить
                    </button>
                  )}
                  {q.supported && (
                    <button
                      type="button"
                      className={btnSecondary}
                      disabled={
                        busy ||
                        (selected && running) ||
                        (q.storage_disk !== "extra" && !extraAvailable)
                      }
                      title={
                        selected && running
                          ? "Остановите сервер или выберите другую модель перед переносом"
                          : q.storage_disk !== "extra" && !extraAvailable
                            ? (extraDisk?.reason ?? "Дополнительный диск не смонтирован")
                            : q.storage_disk === "extra"
                              ? "Перенести модель на основной NVMe"
                              : "Перенести модель на дополнительный NVMe"
                      }
                      onClick={() =>
                        void moveDisk(
                          q,
                          q.storage_disk === "extra" ? "primary" : "extra",
                        )
                      }
                    >
                      {movingId === q.id
                        ? "Перенос…"
                        : q.storage_disk === "extra"
                          ? "На основной"
                          : "На доп. диск"}
                    </button>
                  )}
                  {!selected && q.deletable && (
                    <QuantDelete
                      model={q.id}
                      sizeGb={q.size_on_disk_gb}
                      onDeleted={onStatus}
                    />
                  )}
                </div>
              </div>
            );
          })}
        </div>
      )}

      {/* Частично скачанные / остаточные файлы на диске */}
      {partials.length > 0 && (
        <div className="rounded border border-amber-900/60 bg-amber-950/20 p-2.5 space-y-1.5 text-xs">
          <div className="text-amber-200 font-medium">
            Незавершённые / остаточные файлы на диске
          </div>
          {partials.map((q) => (
            <div
              key={q.id}
              className="flex flex-wrap items-center justify-between gap-2 text-slate-300"
            >
              <span>
                {familyTitle(st, q.family)} · {q.model} —{" "}
                {q.partial_on_disk_gb} ГБ (не установлена)
              </span>
              <button
                type="button"
                className="text-amber-300 hover:text-amber-200 disabled:opacity-50"
                disabled={busy}
                onClick={() => void cleanupPartial(q)}
              >
                Очистить остатки
              </button>
            </div>
          ))}
        </div>
      )}

      {/* Компактная строка параметров выбранной модели */}
      {params && !notCreated && (
        <div className="flex flex-wrap items-center gap-3 border-t border-slate-800 pt-3 text-xs">
          <span className="font-medium text-slate-300">
            Параметры {st.desired.id}:
          </span>
          <label className="flex items-center gap-1.5 text-slate-300">
            Контекст
            <select
              className={`${select} !w-auto`}
              value={params.context}
              onChange={(e) =>
                setParams({ ...params, context: Number(e.target.value) })
              }
            >
              {st.contexts.map((c) => (
                <option key={c} value={c}>
                  {ctxLabel(c)}
                </option>
              ))}
            </select>
          </label>
          <label className="flex items-center gap-1.5 text-slate-300">
            <input
              type="checkbox"
              checked={currentSupportsVision ? params.vision : false}
              disabled={!currentSupportsVision}
              onChange={(e) =>
                setParams({ ...params, vision: e.target.checked })
              }
            />
            {currentSupportsVision ? "Картинки (~1,2 ГБ VRAM)" : "Только текст"}
          </label>
          {currentSupportsLoop && (
            <label
              className="flex items-center gap-1.5 text-indigo-300"
              title={
                st.runtime.loop_file_present
                  ? "Технология Strata Loop (2 прохода глубины для всей модели; адаптер ~147 МБ скачан)"
                  : "Технология Strata Loop (2 прохода глубины для всей модели; адаптер ~147 МБ скачается автоматически)"
              }
            >
              <input
                type="checkbox"
                checked={params.loop}
                onChange={(e) =>
                  setParams({ ...params, loop: e.target.checked })
                }
              />
              Loop (2 прохода, +ум)
            </label>
          )}
          <button
            type="button"
            className={btnPrimary}
            disabled={busy || !paramsChanged}
            onClick={() => void applyParams()}
          >
            Применить к {st.desired.id}
          </button>
        </div>
      )}
    </div>
  );
}
