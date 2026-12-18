"use client";

import { useEffect, useRef, useState } from "react";
import { useToast } from "@/components/ui/primitives/Toast";
import { select } from "@/components/ui/primitives/tokens";
import {
  strataCleanupPartial,
  strataConfig,
  strataLoad,
  strataMoveQuantDisk,
  strataRuntime,
  strataUpdateModel,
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
  setParams,
  onStatus,
  onOpenCatalog,
  focusModelId,
}: {
  st: StrataStatus;
  params?: { context: number; vision: boolean; loop: boolean } | null;
  setParams?: (p: { context: number; vision: boolean; loop: boolean }) => void;
  onStatus: (s: StrataStatus) => void;
  onOpenCatalog: () => void;
  focusModelId?: string | null;
}) {
  const toast = useToast();
  const [busy, setBusy] = useState(false);
  const [movingId, setMovingId] = useState<string | null>(null);
  const [expandedId, setExpandedId] = useState<string | null>(
    st.desired.id || null,
  );
  const appliedFocusRef = useRef<string | null>(null);
  const initializedDesiredRef = useRef<boolean>(Boolean(st.desired.id));
  const extraDisk = st.storage_disks?.find((d) => d.id === "extra");
  const extraAvailable = extraDisk?.available ?? false;

  const installed = st.quants.filter((q) => q.installed);
  const partials = st.quants.filter(
    (q) => !q.installed && q.partial_on_disk_gb != null && q.partial_on_disk_gb > 0,
  );
  const running = st.container === "running";

  useEffect(() => {
    if (focusModelId) {
      if (appliedFocusRef.current === focusModelId) return;
      const needle = focusModelId.toLowerCase();
      const match =
        installed.find((q) => q.id === focusModelId) ??
        installed.find((q) => q.family === focusModelId) ??
        installed.find((q) => q.catalog_key === focusModelId) ??
        installed.find((q) => q.id.toLowerCase().includes(needle));
      if (match) {
        appliedFocusRef.current = focusModelId;
        setExpandedId(match.id);
      }
    } else if (
      !initializedDesiredRef.current &&
      expandedId === null &&
      st.desired.id
    ) {
      initializedDesiredRef.current = true;
      setExpandedId(st.desired.id);
    }
  }, [focusModelId, installed, expandedId, st.desired.id]);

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

  const updateModelFiles = async (q: StrataQuant) => {
    setBusy(true);
    try {
      const r = await strataUpdateModel(q.id);
      onStatus(r.status);
      toast.ok(
        `Обновление файлов ${q.id} запущено`,
        "Проверяются веса, новый MTP-драфтер и конфигурация Strata (без повторного скачивания модели)",
      );
    } catch (e) {
      toast.error("Не удалось обновить файлы модели", errText(e));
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
            const expanded = expandedId === q.id;
            const tooOld =
              q.engine === "maya"
                ? olderThan(st.maya_server?.current?.version, q.min_version)
                : olderThan(st.server?.current?.version, q.min_version);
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
                className={`rounded border px-3 py-2 text-xs space-y-2.5 ${
                  selected
                    ? "border-blue-600 bg-blue-950/30"
                    : "border-slate-700/80 bg-slate-900/30"
                }`}
              >
                <div className="flex flex-wrap items-center gap-2">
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
                        Нужна {q.engine === "maya" ? "Project Maya" : "Strata"}{" "}
                        {q.min_version}+ — обновите на вкладке «Движки»
                      </div>
                    )}
                  </div>
                  <div className="flex flex-wrap items-center gap-2">
                    <button
                      type="button"
                      className={btnSecondary}
                      aria-expanded={expanded}
                      aria-label={`Настройки ${q.id}`}
                      onClick={() =>
                        setExpandedId((prev) => (prev === q.id ? null : q.id))
                      }
                    >
                      Настройки
                    </button>
                    <button
                      type="button"
                      className={btnSecondary}
                      disabled={busy || st.installer?.stage === "downloading"}
                      aria-label={`Обновить файлы ${q.id}`}
                      title="Проверить и докачать обновления файлов модели (новый MTP-драфтер, Vision, конфигурация Strata) без повторного скачивания весов"
                      onClick={() => void updateModelFiles(q)}
                    >
                      Обновить файлы
                    </button>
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

                {expanded && (
                  <InstalledModelSettingsPanel
                    key={q.id}
                    q={q}
                    st={st}
                    selected={selected}
                    busy={busy}
                    setBusy={setBusy}
                    setParams={setParams}
                    onStatus={onStatus}
                  />
                )}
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
    </div>
  );
}

function InstalledModelSettingsPanel({
  q,
  st,
  selected,
  busy,
  setBusy,
  setParams,
  onStatus,
}: {
  q: StrataQuant;
  st: StrataStatus;
  selected: boolean;
  busy: boolean;
  setBusy: (b: boolean) => void;
  setParams?: (p: { context: number; vision: boolean; loop: boolean }) => void;
  onStatus: (s: StrataStatus) => void;
}) {
  const toast = useToast();
  const supportsVision = q.supports_vision !== false;
  const isQwen4 = q.family === "qwen4-35b-a3b";
  const isLing32 = q.family === "ling-3.2-air";
  const supportsLoop = Boolean(q.supports_loop || isQwen4);
  const contextChoices =
    q.context_choices && q.context_choices.length > 0
      ? q.context_choices
      : st.contexts;

  const baseContext =
    q.installed_settings?.context ??
    (selected
      ? st.desired.context
      : (q.context_choices?.[0] ?? st.contexts[0] ?? 32768));
  const baseVision =
    q.installed_settings?.vision ??
    (selected ? st.desired.vision : supportsVision);
  const baseLoop = Boolean(
    q.installed_settings?.loop ??
      (selected ? st.desired.loop : false) ??
      st.runtime.qwen4_loop ??
      false,
  );
  const baseQwen4Effort = st.runtime.qwen4_effort ?? "high";
  const baseQwen4MtpMode = st.runtime.qwen4_mtp_mode ?? "auto";
  const baseLing32MtpMode = st.runtime.ling32_mtp_mode ?? "auto";
  const baseLing32VisionDevice = st.runtime.ling32_vision_device ?? "auto";
  const baseLing32VisionMaxPixels = st.runtime.ling32_vision_max_pixels ?? 4194304;
  const baseLing32Thinking = st.runtime.ling32_thinking ?? "on";
  const baseLing32TurboSsd = st.runtime.ling32_turbo_ssd ?? true;

  const [context, setContext] = useState<number>(baseContext);
  const [vision, setVision] = useState<boolean>(baseVision);
  const [loop, setLoop] = useState<boolean>(baseLoop);
  const [qwen4Effort, setQwen4Effort] = useState<
    "off" | "low" | "high" | "xhigh"
  >(baseQwen4Effort);
  const [qwen4MtpMode, setQwen4MtpMode] = useState<"auto" | "on" | "off">(
    baseQwen4MtpMode,
  );
  const [ling32MtpMode, setLing32MtpMode] = useState<"auto" | "on" | "off">(
    baseLing32MtpMode,
  );
  const [ling32VisionDevice, setLing32VisionDevice] = useState<
    "auto" | "gpu" | "cpu"
  >(baseLing32VisionDevice);
  const [ling32VisionMaxPixels, setLing32VisionMaxPixels] = useState<number>(
    baseLing32VisionMaxPixels,
  );
  const [ling32Thinking, setLing32Thinking] = useState<"on" | "off">(
    baseLing32Thinking,
  );
  const [ling32TurboSsd, setLing32TurboSsd] =
    useState<boolean>(baseLing32TurboSsd);

  useEffect(() => {
    setContext(baseContext);
    setVision(baseVision);
    setLoop(baseLoop);
    setQwen4Effort(baseQwen4Effort);
    setQwen4MtpMode(baseQwen4MtpMode);
    setLing32MtpMode(baseLing32MtpMode);
    setLing32VisionDevice(baseLing32VisionDevice);
    setLing32VisionMaxPixels(baseLing32VisionMaxPixels);
    setLing32Thinking(baseLing32Thinking);
    setLing32TurboSsd(baseLing32TurboSsd);
  }, [
    q.id,
    baseContext,
    baseVision,
    baseLoop,
    baseQwen4Effort,
    baseQwen4MtpMode,
    baseLing32MtpMode,
    baseLing32VisionDevice,
    baseLing32VisionMaxPixels,
    baseLing32Thinking,
    baseLing32TurboSsd,
  ]);

  const effectiveVision = supportsVision ? vision : false;
  const effectiveBaseVision = supportsVision ? baseVision : false;
  const configChanged =
    context !== baseContext ||
    effectiveVision !== effectiveBaseVision ||
    (supportsLoop && loop !== baseLoop);

  const runtimePatch: Parameters<typeof strataRuntime>[0] = {};
  if (isQwen4) {
    if (qwen4Effort !== baseQwen4Effort) {
      runtimePatch.qwen4_effort = qwen4Effort;
    }
    if (qwen4MtpMode !== baseQwen4MtpMode) {
      runtimePatch.qwen4_mtp_mode = qwen4MtpMode;
    }
  }
  if (isLing32) {
    if (ling32MtpMode !== baseLing32MtpMode) {
      runtimePatch.ling32_mtp_mode = ling32MtpMode;
    }
    if (ling32VisionDevice !== baseLing32VisionDevice) {
      runtimePatch.ling32_vision_device = ling32VisionDevice;
    }
    if (ling32VisionMaxPixels !== baseLing32VisionMaxPixels) {
      runtimePatch.ling32_vision_max_pixels = ling32VisionMaxPixels;
    }
    if (ling32Thinking !== baseLing32Thinking) {
      runtimePatch.ling32_thinking = ling32Thinking;
    }
    if (ling32TurboSsd !== baseLing32TurboSsd) {
      runtimePatch.ling32_turbo_ssd = ling32TurboSsd;
    }
  }
  const runtimeChanged = Object.keys(runtimePatch).length > 0;
  const anyChanged = configChanged || runtimeChanged;

  const options = contextChoices.includes(context)
    ? contextChoices
    : [context, ...contextChoices];

  const saveSettings = async () => {
    setBusy(true);
    try {
      let latestStatus = st;
      let restarted = false;
      if (configChanged) {
        const r = await strataConfig({
          model: q.id,
          context,
          vision: effectiveVision,
          loop: supportsLoop ? loop : false,
        });
        latestStatus = r.status;
        restarted = restarted || r.restarted;
      }
      if (runtimeChanged) {
        const r = await strataRuntime(runtimePatch);
        latestStatus = r.status;
        restarted = restarted || r.restarted;
      }
      onStatus(latestStatus);
      if (q.id === latestStatus.desired.id && setParams) {
        setParams({
          context: latestStatus.desired.context,
          vision: latestStatus.desired.vision,
          loop: Boolean(latestStatus.desired.loop ?? false),
        });
      }
      toast.ok(
        "Настройки модели сохранены",
        restarted
          ? "Сервер перенастраивается и перезапускается"
          : "Применятся при следующем включении",
      );
    } catch (e) {
      toast.error("Не удалось сохранить настройки", errText(e));
    } finally {
      setBusy(false);
    }
  };

  const rec = q.recommended_settings;
  const resetToRecommended = () => {
    if (!rec) return;
    if (rec.context) setContext(rec.context);
    setVision(supportsVision ? Boolean(rec.vision) : false);
    if (supportsLoop) setLoop(Boolean(rec.loop));
    const rt = rec.runtime ?? {};
    if (isQwen4) {
      if (
        rt.qwen4_effort === "off" ||
        rt.qwen4_effort === "low" ||
        rt.qwen4_effort === "high" ||
        rt.qwen4_effort === "xhigh"
      ) {
        setQwen4Effort(rt.qwen4_effort);
      }
      if (
        rt.qwen4_mtp_mode === "auto" ||
        rt.qwen4_mtp_mode === "on" ||
        rt.qwen4_mtp_mode === "off"
      ) {
        setQwen4MtpMode(rt.qwen4_mtp_mode);
      }
    }
    if (isLing32) {
      if (
        rt.ling32_mtp_mode === "auto" ||
        rt.ling32_mtp_mode === "on" ||
        rt.ling32_mtp_mode === "off"
      ) {
        setLing32MtpMode(rt.ling32_mtp_mode);
      }
      if (
        rt.ling32_vision_device === "auto" ||
        rt.ling32_vision_device === "gpu" ||
        rt.ling32_vision_device === "cpu"
      ) {
        setLing32VisionDevice(rt.ling32_vision_device);
      }
      if (typeof rt.ling32_vision_max_pixels === "number") {
        setLing32VisionMaxPixels(rt.ling32_vision_max_pixels);
      }
      if (rt.ling32_thinking === "on" || rt.ling32_thinking === "off") {
        setLing32Thinking(rt.ling32_thinking);
      }
      if (typeof rt.ling32_turbo_ssd === "boolean") {
        setLing32TurboSsd(rt.ling32_turbo_ssd);
      }
    }
  };

  return (
    <div className="border-t border-slate-800/80 pt-2.5 space-y-2.5">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="font-medium text-slate-200">
          Настройки модели {familyTitle(st, q.family)} · {q.model}
        </div>
        {rec && (
          <div className="text-[11px] text-slate-400">
            Рекомендуется: {ctxLabel(rec.context)}
            {rec.vision ? " · картинки" : " · текст"}
            {rec.loop ? " · Loop" : ""}
            {typeof rec.sampling?.temperature === "number"
              ? ` · T=${rec.sampling.temperature}`
              : ""}
            {rec.thinking_level ? ` · effort=${rec.thinking_level}` : ""}
          </div>
        )}
      </div>

      <div className="flex flex-wrap items-center gap-3">
        <label className="flex items-center gap-1.5 text-slate-300">
          Контекст
          <select
            className={`${select} !w-auto`}
            value={context}
            onChange={(e) => setContext(Number(e.target.value))}
          >
            {options.map((c) => (
              <option key={c} value={c}>
                {ctxLabel(c)}
              </option>
            ))}
          </select>
        </label>

        <label className="flex items-center gap-1.5 text-slate-300">
          <input
            type="checkbox"
            checked={effectiveVision}
            disabled={!supportsVision}
            onChange={(e) => setVision(e.target.checked)}
          />
          {supportsVision ? "Картинки (~1,2 ГБ VRAM)" : "Только текст"}
        </label>

        {supportsLoop && (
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
              checked={loop}
              onChange={(e) => setLoop(e.target.checked)}
            />
            Loop (2 прохода, +ум)
            {st.runtime.loop_active ? (
              <span className="text-[10px] px-1.5 py-0.5 rounded bg-emerald-950 text-emerald-300">
                активен
              </span>
            ) : st.runtime.loop_file_present ? (
              <span className="text-[10px] px-1.5 py-0.5 rounded bg-blue-950 text-blue-300">
                адаптер скачан (~147 МБ)
              </span>
            ) : null}
          </label>
        )}
      </div>

      {isQwen4 && (
        <div className="rounded border border-indigo-800/70 bg-indigo-950/20 p-2.5 space-y-2">
          <div className="font-medium text-indigo-200">
            Ускорение и рассуждения Qwen4-35B-A3B
          </div>
          <div className="flex flex-wrap items-center gap-3">
            <label className="flex items-center gap-1.5 text-slate-300">
              Рассуждения (effort)
              <select
                className={`${select} !w-auto`}
                value={qwen4Effort}
                onChange={(e) =>
                  setQwen4Effort(
                    e.target.value as "off" | "low" | "high" | "xhigh",
                  )
                }
              >
                <option value="high">high (по умолчанию)</option>
                <option value="xhigh">xhigh (максимум)</option>
                <option value="low">low (быстрее)</option>
                <option value="off">off (без рассуждений)</option>
              </select>
            </label>
            <label className="flex items-center gap-1.5 text-slate-300">
              MTP-драфтер
              <select
                className={`${select} !w-auto`}
                value={qwen4MtpMode}
                onChange={(e) =>
                  setQwen4MtpMode(e.target.value as "auto" | "on" | "off")
                }
              >
                <option value="auto">auto (рекомендуется)</option>
                <option value="on">on (принудительно)</option>
                <option value="off">off (выключен)</option>
              </select>
            </label>
          </div>
          <div className="text-[11px] text-slate-400">
            Чтобы скачать новый MTP-драфтер Qwen от 07.12.2026, нажмите «Обновить файлы» на карточке модели.
          </div>
        </div>
      )}

      {isLing32 && (
        <div className="rounded border border-blue-800/70 bg-blue-950/20 p-2.5 space-y-2">
          <div className="font-medium text-blue-200">
            Ускорение Ling-3.2-Air (104B/124B MoE)
          </div>
          <div className="flex flex-wrap items-center gap-3">
            <label className="flex items-center gap-1.5 text-slate-300">
              MTP-драфтер
              <select
                className={`${select} !w-auto`}
                value={ling32MtpMode}
                onChange={(e) =>
                  setLing32MtpMode(e.target.value as "auto" | "on" | "off")
                }
              >
                <option value="auto">auto (рекомендуется)</option>
                <option value="on">on (принудительно)</option>
                <option value="off">
                  off (выключен — больше слотов в VRAM)
                </option>
              </select>
            </label>
            <label className="flex items-center gap-1.5 text-slate-300">
              Устройство Vision
              <select
                className={`${select} !w-auto`}
                value={ling32VisionDevice}
                onChange={(e) =>
                  setLing32VisionDevice(
                    e.target.value as "auto" | "gpu" | "cpu",
                  )
                }
              >
                <option value="auto">auto (по умолчанию)</option>
                <option value="cpu">
                  cpu (+1.64 ГБ VRAM = +360 слотов экспертов)
                </option>
                <option value="gpu">gpu (быстрее для изображений)</option>
              </select>
            </label>
            <label className="flex items-center gap-1.5 text-slate-300">
              Разрешение Vision
              <select
                className={`${select} !w-auto`}
                value={ling32VisionMaxPixels}
                onChange={(e) =>
                  setLing32VisionMaxPixels(Number(e.target.value))
                }
              >
                <option value={4194304}>
                  4 Мп / 4098 ток. (без урезания)
                </option>
                <option value={2097152}>2 Мп (~2048 ток.)</option>
                <option value={1000000}>1 Мп (~1000 ток., быстрее на CPU)</option>
              </select>
            </label>
            <label className="flex items-center gap-1.5 text-slate-300">
              Рассуждения
              <select
                className={`${select} !w-auto`}
                value={ling32Thinking}
                onChange={(e) =>
                  setLing32Thinking(e.target.value as "on" | "off")
                }
              >
                <option value="on">on (включены)</option>
                <option value="off">off (выключены)</option>
              </select>
            </label>
          </div>
          <label className="flex items-start gap-2 text-slate-300">
            <input
              type="checkbox"
              className="mt-0.5"
              checked={ling32TurboSsd}
              onChange={(e) => setLing32TurboSsd(e.target.checked)}
            />
            <span>
              Ускоренный SSD-стриминг (<code>--turbo-ssd</code>)
            </span>
          </label>
          <div className="text-[11px] text-slate-500 leading-relaxed">
            Совет: Tier C <code className="text-slate-300">ling-3.2-air-SQ-96</code>{" "}
            (88.7 ГБ, Vision + MTP) даёт максимальное качество со стримингом с диска; для полного размещения в памяти без подкачки на 24 ГБ VRAM + 59 ГБ ОЗУ выбирайте Project Maya{" "}
            <code className="text-slate-300">ling-3.2-air-maya-s</code> (36.9 ГБ) или{" "}
            <code className="text-slate-300">ling-3.2-air-maya-m</code> (46.0 ГБ).
          </div>
        </div>
      )}

      {selected && st.engine_telemetry && (
        <div className="rounded border border-slate-800/80 bg-slate-950/50 px-2.5 py-2 text-[11px] text-slate-300 space-y-1">
          <div className="font-medium text-emerald-300">
            Телеметрия движка (<code>/v1/status</code>)
          </div>
          <div className="flex flex-wrap gap-x-4 gap-y-1 text-slate-400">
            {Object.entries(st.engine_telemetry).map(([k, v]) => (
              <span key={k}>
                <span className="text-slate-500">{k}:</span>{" "}
                <code className="text-slate-200">
                  {v === null || v === undefined
                    ? "—"
                    : typeof v === "object"
                      ? JSON.stringify(v)
                      : String(v)}
                </code>
              </span>
            ))}
          </div>
        </div>
      )}

      <div className="flex flex-wrap items-center gap-2">
        <button
          type="button"
          className={btnPrimary}
          disabled={busy || !anyChanged}
          onClick={() => void saveSettings()}
        >
          Сохранить настройки
        </button>
        {rec && (
          <button
            type="button"
            className={btnSecondary}
            disabled={busy}
            onClick={resetToRecommended}
          >
            Сбросить к рекомендуемым
          </button>
        )}
      </div>
    </div>
  );
}
