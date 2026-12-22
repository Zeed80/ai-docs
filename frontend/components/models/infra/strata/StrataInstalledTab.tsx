"use client";

import { useEffect, useRef, useState } from "react";
import { useToast } from "@/components/ui/primitives/Toast";
import { input, select } from "@/components/ui/primitives/tokens";
import {
  strataCancelUpdateAllModels,
  strataCleanupPartial,
  strataConfig,
  strataLoad,
  strataMoveQuantDisk,
  strataRuntime,
  strataUpdateAllModels,
  strataUpdateModel,
} from "@/lib/models/api";
import type { StorageDiskId, StrataQuant, StrataStatus } from "@/lib/models/types";
import {
  btnPrimary,
  btnSecondary,
  ctxLabel,
  DiskBadge,
  EngineBadge,
  engineDisplayName,
  errText,
  familyTitle,
  olderThan,
  QuantDelete,
  RAM_MODE,
} from "./shared";

const DRAFTING_LABELS: Record<string, string> = {
  auto: "auto (рекомендуется)",
  on: "Включён",
  off: "Выключен",
  none: "none (выключен)",
  mtp: "MTP (драфтер)",
  hybrid: "Hybrid (DFlash2 + MTP)",
  dflash2: "DFlash 2 (блочный драфтер)",
  dspark: "DSpark (драфтер DeepSeek/MiniMax)",
  suffix: "Suffix (повтор из контекста)",
  lookup: "Lookup (повтор из контекста)",
  "mtp+lookup": "MTP + Lookup (макс. скорость)",
  "dspark+lookup": "DSpark + Lookup (макс. скорость)",
};

const KV_TYPE_LABELS: Record<string, string> = {
  f16: "FP16 / BF16 (полная точность)",
  bf16: "BF16 (полная точность)",
  fp8: "FP8 (компактный KV-кэш)",
  int8: "INT8 (сжатый 8-бит KV)",
  q8: "Q8 / INT8 (вдвое меньше VRAM на 128K–256K)",
  q4: "Q4 (минимум VRAM для длинного контекста)",
  seal4: "SealKV 4-bit (сбалансированный)",
  seal42: "SealKV 4.2-bit (высокая точность)",
  seal3: "SealKV 3-bit (больше контекст)",
  seal2: "SealKV 2-bit (макс. контекст до 1M)",
  k8v4: "K8V4 (гибридный KV 8/4-бит)",
  tq4: "TQ4 (сжатие 4-бит)",
  tq3: "TQ3 (сжатие 3-бит)",
};

function draftingOptionLabel(mode: string, isStrataNemo: boolean): string {
  if (isStrataNemo && mode === "mtp") {
    return "DMTP-5 (драфтер, +1 ГБ)";
  }
  return DRAFTING_LABELS[mode] ?? mode;
}

const TELEMETRY_LABELS: Record<string, string> = {
  service: "Движок",
  engine_kind: "Ядро",
  backend: "Ускорение",
  kv: "KV-кэш",
  gpu_experts: "Эксперты в VRAM",
  ram_experts: "Эксперты в ОЗУ",
  total_experts: "Всего экспертов",
  experts_gpu: "Эксперты в VRAM",
  turbo_ssd: "Turbo SSD",
  vision: "Vision",
  state: "Состояние",
  uptime_s: "Аптайм",
  kv_cap: "Лимит KV (K)",
  model: "Модель",
  kv_used_tokens: "KV занято (ток.)",
  kv_max_tokens: "KV лимит (ток.)",
  batch_size: "Батч",
  decode_tok_s: "Decode (ток/с)",
  prefill_tok_s: "Prefill (ток/с)",
};

function formatTelemetryValue(key: string, v: unknown): string {
  if (v === null || v === undefined) return "—";
  if (key === "uptime_s" && typeof v === "number" && Number.isFinite(v)) {
    const sec = Math.max(0, Math.round(v));
    const m = Math.floor(sec / 60);
    const s = sec % 60;
    return m > 0 ? `${m} мин ${s} с` : `${s} с`;
  }
  if (typeof v === "boolean") return v ? "да" : "нет";
  if (typeof v === "object") return JSON.stringify(v);
  return String(v);
}

export function StrataInstalledTab({
  st,
  setParams,
  onStatus,
  onOpenCatalog,
  onSwitchToStrata,
  focusModelId,
}: {
  st: StrataStatus;
  params?: { context: number; vision: boolean; loop: boolean } | null;
  setParams?: (p: { context: number; vision: boolean; loop: boolean }) => void;
  onStatus: (s: StrataStatus) => void;
  onOpenCatalog: () => void;
  onSwitchToStrata?: () => void;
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
  const outdated = installed.filter((q) => q.file_update_available);
  const bulk = st.bulk_update;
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
          : "Модель выбрана — нажмите «Включить на GPU», чтобы запустить движок") +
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

  const updateAllModels = async (onlyOutdated: boolean) => {
    setBusy(true);
    try {
      const r = await strataUpdateAllModels(onlyOutdated);
      onStatus(r.status);
      toast.ok(
        onlyOutdated
          ? "Запущено обновление устаревших файлов"
          : "Запущено обновление файлов всех моделей",
        `В очереди: ${r.bulk_update?.total ?? 0}`,
      );
    } catch (e) {
      toast.error("Не удалось запустить очередь обновления", errText(e));
    } finally {
      setBusy(false);
    }
  };

  const cancelBulkUpdate = async () => {
    setBusy(true);
    try {
      const r = await strataCancelUpdateAllModels();
      onStatus(r.status);
      toast.ok("Очередь обновления отменена");
    } catch (e) {
      toast.error("Не удалось отменить очередь", errText(e));
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="space-y-3">
      {installed.length > 0 && (
        <div className="flex flex-wrap items-center justify-between gap-2 text-xs">
          <div className="text-slate-400">
            Установлено: <span className="text-slate-200">{installed.length}</span>
            {outdated.length > 0 && (
              <span className="ml-2 text-amber-300">
                · Есть обновления файлов: {outdated.length}
              </span>
            )}
          </div>
          <div className="flex flex-wrap items-center gap-2">
            {outdated.length > 0 && (
              <button
                type="button"
                className={btnSecondary}
                disabled={busy || Boolean(bulk?.running) || st.installer?.stage === "downloading"}
                onClick={() => void updateAllModels(true)}
              >
                Обновить устаревшие ({outdated.length})
              </button>
            )}
            <button
              type="button"
              className={btnSecondary}
              disabled={busy || Boolean(bulk?.running) || st.installer?.stage === "downloading"}
              onClick={() => void updateAllModels(false)}
            >
              Обновить файлы всех моделей
            </button>
          </div>
        </div>
      )}

      {bulk?.running && (
        <div className="rounded border border-blue-800/70 bg-blue-950/30 p-2.5 text-xs flex flex-wrap items-center justify-between gap-2">
          <div className="text-blue-200">
            Очередь обновления файлов:{" "}
            <span className="font-mono">
              {bulk.completed.length}/{bulk.total}
            </span>
            {bulk.current && (
              <span className="ml-2 text-slate-300">
                сейчас: <span className="font-mono text-white">{bulk.current}</span>
              </span>
            )}
            {bulk.failed.length > 0 && (
              <span className="ml-2 text-amber-300">
                ошибок: {bulk.failed.length}
              </span>
            )}
          </div>
          <button
            type="button"
            className={btnSecondary}
            disabled={busy}
            onClick={() => void cancelBulkUpdate()}
          >
            Отменить очередь
          </button>
        </div>
      )}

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
                : q.engine === "seppia"
                  ? olderThan(st.seppia_server?.current?.version, q.min_version)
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
                      {q.file_update_available && (
                        <span
                          className="text-[10px] px-1.5 py-0.5 rounded bg-amber-950/70 text-amber-300 border border-amber-800/60"
                          title={q.file_update_reason ?? "Рекомендуется обновить вспомогательные файлы"}
                        >
                          Обновление файлов
                        </span>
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
                      {q.installed_settings?.vision &&
                        q.installed_settings?.vision_device &&
                        ` (Vision: ${q.installed_settings.vision_device.toUpperCase()})`}
                      {typeof q.installed_settings?.sampling?.temperature ===
                        "number" &&
                        ` · T=${q.installed_settings.sampling.temperature}`}
                      {q.installed_settings?.thinking_enabled === false
                        ? " · без рассуждений"
                        : q.installed_settings?.thinking_level
                          ? ` · effort=${q.installed_settings.thinking_level}`
                          : ""}
                      {q.installed_settings?.loop && " · Loop"}
                      {q.engine === "seppia" &&
                        q.installed_settings?.kv_type &&
                        ` · KV: ${q.installed_settings.kv_type.toUpperCase()}`}
                      {q.engine === "seppia" &&
                        q.installed_settings?.drafting &&
                        ` · драфтер: ${q.installed_settings.drafting}`}
                      {typeof q.installed_settings?.parallel === "number" &&
                        q.installed_settings.parallel > 1 &&
                        ` · ${q.installed_settings.parallel} паралл.`}
                      {q.ram_mode && RAM_MODE[q.ram_mode]
                        ? ` · ${RAM_MODE[q.ram_mode]}`
                        : ""}
                    </div>
                    {tooOld && (
                      <div className="text-amber-300 mt-0.5">
                        Нужна {engineDisplayName(q.engine)} {q.min_version}+ —
                        обновите на вкладке «Движки»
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
                    {selected &&
                      st.owner !== "strata" &&
                      !st.down_while_owner &&
                      onSwitchToStrata && (
                        <button
                          type="button"
                          className={btnPrimary}
                          disabled={busy || tooOld}
                          aria-label={`Включить ${engineDisplayName(q.engine)} для ${q.id}`}
                          onClick={onSwitchToStrata}
                        >
                          Включить на GPU
                        </button>
                      )}
                    {(!selected || st.down_while_owner) && q.loadable && (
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
  const isMayaNemo = q.family === "maya_nemochonk";
  const isStrataNemo = q.family === "nemochonk";
  const isMayaQwen4 = q.family === "maya_qwen4";
  const isSeppia = q.engine === "seppia";
  const supportsLoop = Boolean(q.supports_loop || isQwen4);
  const inst = q.installed_settings;
  const rec = q.recommended_settings;
  const contextChoices =
    q.context_choices && q.context_choices.length > 0
      ? q.context_choices
      : st.contexts;

  const baseContext =
    inst?.context ??
    (selected
      ? st.desired.context
      : (q.context_choices?.[0] ?? st.contexts[0] ?? 32768));
  const baseVision =
    inst?.vision ?? (selected ? st.desired.vision : supportsVision);
  const baseLoop = Boolean(
    inst?.loop ??
      (selected ? st.desired.loop : false) ??
      st.runtime.qwen4_loop ??
      false,
  );
  const baseSampling = inst?.sampling ?? rec?.sampling ?? {};
  const baseTemp =
    typeof baseSampling.temperature === "number" ? baseSampling.temperature : 1.0;
  const baseTopP =
    typeof baseSampling.top_p === "number" ? baseSampling.top_p : 0.95;
  const baseTopK =
    typeof baseSampling.top_k === "number" ? baseSampling.top_k : 0;
  const baseMinP =
    typeof baseSampling.min_p === "number" ? baseSampling.min_p : 0;
  const supportsMinP =
    inst?.supports_min_p !== undefined
      ? inst.supports_min_p
      : q.family !== "ling-3.2-air" && q.family !== "maya_ling";
  const thinkingLevels =
    inst?.thinking_levels && inst.thinking_levels.length > 0
      ? inst.thinking_levels
      : rec?.thinking_levels && rec.thinking_levels.length > 0
        ? rec.thinking_levels
        : ["low", "medium", "high"];
  const baseThinkingEnabled =
    inst?.thinking_enabled ?? rec?.thinking_enabled ?? true;
  const baseThinkingLevel =
    inst?.thinking_level ?? rec?.thinking_level ?? thinkingLevels[0] ?? "high";
  const baseThinkingMode = baseThinkingEnabled ? baseThinkingLevel : "off";
  const baseThinkingBudget =
    typeof inst?.thinking_budget === "number"
      ? inst.thinking_budget
      : typeof rec?.thinking_budget === "number"
        ? rec.thinking_budget
        : 0;
  type VisionDeviceChoice = "gpu" | "cpu" | "auto" | "dynamic" | "resident";
  const visionDeviceChoices =
    inst?.vision_device_choices ??
    (isMayaNemo
      ? ["gpu", "cpu"]
      : isSeppia && supportsVision
        ? ["auto", "dynamic", "resident"]
        : []);
  const baseVisionDevice: VisionDeviceChoice =
    (inst?.vision_device as VisionDeviceChoice | undefined) ??
    (rec?.vision_device as VisionDeviceChoice | undefined) ??
    (isMayaQwen4 ? "cpu" : isSeppia ? "auto" : "gpu");
  const supportsVramReserve = Boolean(
    inst?.supports_vram_reserve || isMayaNemo || isSeppia,
  );
  const baseVramReserveGb =
    typeof inst?.vram_reserve_gb === "number"
      ? inst.vram_reserve_gb
      : typeof rec?.vram_reserve_gb === "number"
        ? rec.vram_reserve_gb
        : isMayaNemo
          ? 2.5
          : 0;
  const supportsKvType = Boolean(
    inst?.supports_kv_type || isMayaNemo || isSeppia,
  );
  const kvTypeChoices =
    inst?.kv_type_choices && inst.kv_type_choices.length > 0
      ? inst.kv_type_choices
      : supportsKvType
        ? isSeppia
          ? ["int8", "fp8", "seal4", "seal42", "seal3", "seal2", "bf16"]
          : ["f16", "q8"]
        : [];
  const baseKvType: string =
    inst?.kv_type ?? rec?.kv_type ?? (isSeppia ? "int8" : "f16");
  const draftingChoices = inst?.drafting_choices ?? [];
  const baseDrafting =
    inst?.drafting ?? rec?.drafting ?? (isMayaNemo || isStrataNemo ? "off" : "auto");
  const parallelChoices =
    inst?.parallel_choices && inst.parallel_choices.length > 0
      ? inst.parallel_choices
      : [1];
  const parallelMax =
    typeof inst?.parallel_max === "number"
      ? inst.parallel_max
      : Math.max(1, ...parallelChoices);
  const baseParallel =
    typeof inst?.parallel === "number"
      ? inst.parallel
      : typeof rec?.parallel === "number"
        ? rec.parallel
        : 1;

  const baseQwen4Effort = st.runtime.qwen4_effort ?? "high";
  const baseQwen4MtpMode = st.runtime.qwen4_mtp_mode ?? "auto";
  const baseLing32MtpMode = st.runtime.ling32_mtp_mode ?? "auto";
  const baseLing32VisionDevice = st.runtime.ling32_vision_device ?? "gpu";
  const baseLing32VisionMaxPixels = st.runtime.ling32_vision_max_pixels ?? 4194304;
  const baseLing32Thinking = st.runtime.ling32_thinking ?? "on";
  const baseLing32TurboSsd = st.runtime.ling32_turbo_ssd ?? true;

  const [context, setContext] = useState<number>(baseContext);
  const [vision, setVision] = useState<boolean>(baseVision);
  const [loop, setLoop] = useState<boolean>(baseLoop);
  const [temperature, setTemperature] = useState<number>(baseTemp);
  const [topP, setTopP] = useState<number>(baseTopP);
  const [topK, setTopK] = useState<number>(baseTopK);
  const [minP, setMinP] = useState<number>(baseMinP);
  const [thinkingMode, setThinkingMode] = useState<string>(baseThinkingMode);
  const [thinkingBudget, setThinkingBudget] = useState<number>(baseThinkingBudget);
  const [visionDevice, setVisionDevice] =
    useState<VisionDeviceChoice>(baseVisionDevice);
  const [vramReserveGb, setVramReserveGb] = useState<number>(baseVramReserveGb);
  const [kvType, setKvType] = useState<string>(baseKvType);
  const [drafting, setDrafting] = useState<string>(baseDrafting);
  const [parallel, setParallel] = useState<number>(baseParallel);
  const [resetPending, setResetPending] = useState<boolean>(false);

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
    setTemperature(baseTemp);
    setTopP(baseTopP);
    setTopK(baseTopK);
    setMinP(baseMinP);
    setThinkingMode(baseThinkingMode);
    setThinkingBudget(baseThinkingBudget);
    setVisionDevice(baseVisionDevice);
    setVramReserveGb(baseVramReserveGb);
    setKvType(baseKvType);
    setDrafting(baseDrafting);
    setParallel(baseParallel);
    setResetPending(false);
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
    baseTemp,
    baseTopP,
    baseTopK,
    baseMinP,
    baseThinkingMode,
    baseThinkingBudget,
    baseVisionDevice,
    baseVramReserveGb,
    baseKvType,
    baseDrafting,
    baseParallel,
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
  const tempChanged = Math.abs(temperature - baseTemp) > 1e-6;
  const topPChanged = Math.abs(topP - baseTopP) > 1e-6;
  const topKChanged = topK !== baseTopK;
  const minPChanged = supportsMinP && Math.abs(minP - baseMinP) > 1e-6;
  const thinkingChanged = thinkingMode !== baseThinkingMode;
  const budgetChanged = thinkingBudget !== baseThinkingBudget;
  const visionDevChanged =
    !isLing32 && visionDeviceChoices.length > 0 && visionDevice !== baseVisionDevice;
  const vramReserveChanged =
    supportsVramReserve && Math.abs(vramReserveGb - baseVramReserveGb) > 1e-6;
  const kvChanged = supportsKvType && kvType !== baseKvType;
  const draftingChanged = draftingChoices.length > 0 && drafting !== baseDrafting;
  const effectiveParallel = supportsLoop && loop ? 1 : parallel;
  const parallelChanged =
    parallelMax > 1 && !(supportsLoop && loop) && parallel !== baseParallel;

  const modelParamsChanged =
    resetPending ||
    tempChanged ||
    topPChanged ||
    topKChanged ||
    minPChanged ||
    thinkingChanged ||
    budgetChanged ||
    visionDevChanged ||
    vramReserveChanged ||
    kvChanged ||
    draftingChanged ||
    parallelChanged;

  const configChanged =
    context !== baseContext ||
    effectiveVision !== effectiveBaseVision ||
    (supportsLoop && loop !== baseLoop) ||
    modelParamsChanged;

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

  const budgetPresets = [0, 4096, 8192, 16384, 32768, 65536, 131072];
  const budgetOptions = budgetPresets.includes(thinkingBudget)
    ? budgetPresets
    : [...budgetPresets, thinkingBudget].sort((a, b) => a - b);

  const saveSettings = async () => {
    setBusy(true);
    try {
      let latestStatus = st;
      let restarted = false;
      if (configChanged) {
        const cfgPayload: Parameters<typeof strataConfig>[0] = {
          model: q.id,
          context,
          vision: effectiveVision,
          loop: supportsLoop ? loop : false,
        };
        if (resetPending) {
          cfgPayload.reset_recommended = true;
        } else {
          if (tempChanged) cfgPayload.temperature = temperature;
          if (topPChanged) cfgPayload.top_p = topP;
          if (topKChanged) cfgPayload.top_k = topK;
          if (minPChanged) cfgPayload.min_p = minP;
          if (thinkingChanged) {
            if (thinkingMode === "off") {
              cfgPayload.thinking_enabled = false;
            } else {
              cfgPayload.thinking_enabled = true;
              cfgPayload.thinking_level = thinkingMode;
            }
          }
          if (budgetChanged) cfgPayload.thinking_budget = thinkingBudget;
          if (visionDevChanged) cfgPayload.vision_device = visionDevice;
          if (vramReserveChanged) cfgPayload.vram_reserve_gb = vramReserveGb;
          if (kvChanged) cfgPayload.kv_type = kvType;
          if (draftingChanged) cfgPayload.drafting = drafting;
          if (parallelChanged) cfgPayload.parallel = parallel;
        }
        const r = await strataConfig(cfgPayload);
        latestStatus = r.status;
        restarted = restarted || r.restarted;
      }
      if (runtimeChanged) {
        const r = await strataRuntime(runtimePatch);
        latestStatus = r.status;
        restarted = restarted || r.restarted;
      }
      onStatus(latestStatus);
      setResetPending(false);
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

  const resetToRecommended = () => {
    if (!rec) return;
    if (rec.context) setContext(rec.context);
    setVision(supportsVision ? Boolean(rec.vision) : false);
    if (supportsLoop) setLoop(Boolean(rec.loop));
    const rs = rec.sampling ?? {};
    if (typeof rs.temperature === "number") setTemperature(rs.temperature);
    if (typeof rs.top_p === "number") setTopP(rs.top_p);
    setTopK(typeof rs.top_k === "number" ? rs.top_k : 0);
    setMinP(typeof rs.min_p === "number" ? rs.min_p : 0);
    setThinkingMode(
      rec.thinking_enabled === false
        ? "off"
        : (rec.thinking_level ?? thinkingLevels[0] ?? "high"),
    );
    setThinkingBudget(
      typeof rec.thinking_budget === "number" ? rec.thinking_budget : 0,
    );
    if (rec.vision_device) setVisionDevice(rec.vision_device);
    if (typeof rec.vram_reserve_gb === "number")
      setVramReserveGb(rec.vram_reserve_gb);
    if (rec.kv_type) setKvType(rec.kv_type);
    if (rec.drafting) setDrafting(rec.drafting);
    setParallel(typeof rec.parallel === "number" ? rec.parallel : 1);
    setResetPending(true);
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
            {typeof rec.parallel === "number" && rec.parallel > 1
              ? ` · ${rec.parallel} паралл.`
              : ""}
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

        {parallelMax > 1 ? (
          <div className="flex flex-wrap items-center gap-1.5 text-slate-300">
            <span>Параллельные агенты</span>
            <select
              aria-label="Параллельные агенты (пресет)"
              className={`${select} !w-auto`}
              disabled={supportsLoop && loop}
              value={
                parallelChoices.includes(effectiveParallel)
                  ? String(effectiveParallel)
                  : "custom"
              }
              onChange={(e) => {
                if (e.target.value !== "custom") {
                  setResetPending(false);
                  setParallel(Number(e.target.value));
                }
              }}
            >
              {parallelChoices.map((c) => (
                <option key={c} value={String(c)}>
                  {c === 1 ? "1 — по очереди" : `${c}`}
                </option>
              ))}
              {!parallelChoices.includes(effectiveParallel) && (
                <option value="custom">Своё ({effectiveParallel})</option>
              )}
            </select>
            <input
              type="number"
              aria-label="Параллельные агенты"
              min={1}
              max={parallelMax}
              step={1}
              disabled={supportsLoop && loop}
              className={`${input} !w-16 !py-1 text-xs font-mono`}
              value={effectiveParallel}
              onChange={(e) => {
                const raw = e.target.value;
                if (raw === "") return;
                const v = Math.floor(Number(raw));
                if (!Number.isNaN(v)) {
                  setResetPending(false);
                  setParallel(Math.max(1, Math.min(parallelMax, v)));
                }
              }}
            />
            <span className="text-[11px] text-slate-500">
              {supportsLoop && loop ? "Loop: 1 слот" : `1–${parallelMax}`}
            </span>
          </div>
        ) : (
          <span className="text-[11px] px-2 py-1 rounded border border-slate-800 bg-slate-950/50 text-slate-400">
            Параллельные агенты: 1 (ограничение движка)
          </span>
        )}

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

      {/* Основные параметры генерации и рассуждений (для всех моделей Strata и Project Maya) */}
      <div className="rounded border border-slate-800/80 bg-slate-950/30 p-2.5 space-y-2">
        <div className="font-medium text-slate-200">
          Параметры генерации и рассуждений
        </div>
        <div className="flex flex-wrap items-center gap-3">
          <label className="flex items-center gap-1.5 text-slate-300">
            Температура
            <input
              type="number"
              aria-label="Температура"
              min={0}
              max={2}
              step={0.05}
              className={`${input} !w-20 !py-1 text-xs font-mono`}
              value={temperature}
              onChange={(e) => {
                const v = Number(e.target.value);
                if (!Number.isNaN(v)) {
                  setResetPending(false);
                  setTemperature(v);
                }
              }}
            />
          </label>
          <label className="flex items-center gap-1.5 text-slate-300">
            Top-P
            <input
              type="number"
              aria-label="Top-P"
              min={0.05}
              max={1}
              step={0.01}
              className={`${input} !w-20 !py-1 text-xs font-mono`}
              value={topP}
              onChange={(e) => {
                const v = Number(e.target.value);
                if (!Number.isNaN(v)) {
                  setResetPending(false);
                  setTopP(v);
                }
              }}
            />
          </label>
          <label
            className="flex items-center gap-1.5 text-slate-300"
            title="0 = выключен"
          >
            Top-K
            <input
              type="number"
              aria-label="Top-K"
              min={0}
              max={q.engine === "maya" || isSeppia ? 256 : 64}
              step={1}
              className={`${input} !w-20 !py-1 text-xs font-mono`}
              value={topK}
              onChange={(e) => {
                const v = Number(e.target.value);
                if (!Number.isNaN(v)) {
                  setResetPending(false);
                  setTopK(Math.max(0, Math.round(v)));
                }
              }}
            />
          </label>
          {supportsMinP && (
            <label
              className="flex items-center gap-1.5 text-slate-300"
              title="0 = выключен"
            >
              Min-P
              <input
                type="number"
                aria-label="Min-P"
                min={0}
                max={1}
                step={0.005}
                className={`${input} !w-20 !py-1 text-xs font-mono`}
                value={minP}
                onChange={(e) => {
                  const v = Number(e.target.value);
                  if (!Number.isNaN(v)) {
                    setResetPending(false);
                    setMinP(v);
                  }
                }}
              />
            </label>
          )}
          <label className="flex items-center gap-1.5 text-slate-300">
            Уровень рассуждений
            <select
              aria-label="Уровень рассуждений"
              className={`${select} !w-auto`}
              value={thinkingMode}
              onChange={(e) => {
                setResetPending(false);
                setThinkingMode(e.target.value);
              }}
            >
              <option value="off">off (выключены)</option>
              {thinkingLevels.map((lvl) => (
                <option key={lvl} value={lvl}>
                  {lvl}
                </option>
              ))}
            </select>
          </label>
          <label className="flex items-center gap-1.5 text-slate-300">
            Лимит рассуждений
            <select
              aria-label="Лимит рассуждений"
              className={`${select} !w-auto`}
              value={thinkingBudget}
              onChange={(e) => {
                setResetPending(false);
                setThinkingBudget(Number(e.target.value));
              }}
            >
              {budgetOptions.map((b) => (
                <option key={b} value={b}>
                  {b === 0 ? "По умолчанию / без лимита" : `${ctxLabel(b)} ток.`}
                </option>
              ))}
            </select>
          </label>
        </div>
      </div>

      {/* Ускорители (MTP / драфтинг), Vision и память GPU */}
      {(supportsVramReserve ||
        supportsKvType ||
        draftingChoices.length > 0 ||
        (supportsVision && effectiveVision && !isLing32)) && (
        <div className="rounded border border-slate-800/80 bg-slate-950/30 p-2.5 space-y-2">
          <div className="font-medium text-slate-200">
            Ускорители (MTP / драфтинг), Vision и память GPU
          </div>
          <div className="flex flex-wrap items-center gap-3">
            {supportsVision && effectiveVision && !isLing32 && (
              visionDeviceChoices.length > 0 ? (
                <label className="flex items-center gap-1.5 text-slate-300">
                  {isSeppia ? "Режим Vision" : "Устройство Vision"}
                  <select
                    aria-label={isSeppia ? "Режим Vision" : "Устройство Vision"}
                    className={`${select} !w-auto`}
                    value={visionDevice}
                    onChange={(e) => {
                      const v = e.target.value as VisionDeviceChoice;
                      setResetPending(false);
                      setVisionDevice(v);
                      if (isMayaNemo && v === "gpu" && vramReserveGb < 2.0) {
                        setVramReserveGb(2.5);
                      }
                    }}
                  >
                    {visionDeviceChoices.includes("gpu") && (
                      <option value="gpu">GPU (CUDA — быстро, рекомендуется)</option>
                    )}
                    {visionDeviceChoices.includes("cpu") && (
                      <option value="cpu">CPU (медленно, экономит VRAM)</option>
                    )}
                    {visionDeviceChoices.includes("auto") && (
                      <option value="auto">
                        {isSeppia
                          ? "auto (по умолчанию)"
                          : "auto"}
                      </option>
                    )}
                    {visionDeviceChoices.includes("dynamic") && (
                      <option value="dynamic">
                        dynamic (подгрузка в VRAM по запросу)
                      </option>
                    )}
                    {visionDeviceChoices.includes("resident") && (
                      <option value="resident">
                        resident (всегда в VRAM)
                      </option>
                    )}
                  </select>
                </label>
              ) : (
                <span
                  className={`text-[11px] px-2 py-1 rounded border ${
                    isMayaQwen4
                      ? "bg-amber-950/40 text-amber-200 border-amber-800/60"
                      : "bg-emerald-950/40 text-emerald-300 border-emerald-800/60"
                  }`}
                >
                  {isMayaQwen4
                    ? "Vision: CPU (в maya-qwen4moe нет GPU-ядра; для GPU Vision используйте Qwen4 на Strata)"
                    : "Vision: GPU (CUDA, встроен в движок)"}
                </span>
              )
            )}
            {supportsVramReserve && (
              <label
                className="flex items-center gap-1.5 text-slate-300"
                title="Свободная видеопамять, оставляемая на GPU под Vision и CUDA-графы (--reserve-gb)"
              >
                Резерв VRAM (ГБ)
                <input
                  type="number"
                  aria-label="Резерв VRAM (ГБ)"
                  min={0}
                  max={16}
                  step={0.1}
                  className={`${input} !w-20 !py-1 text-xs font-mono`}
                  value={vramReserveGb}
                  onChange={(e) => {
                    const v = Number(e.target.value);
                    if (!Number.isNaN(v)) {
                      setResetPending(false);
                      setVramReserveGb(Math.max(0, v));
                    }
                  }}
                />
              </label>
            )}
            {supportsKvType && (
              <label className="flex items-center gap-1.5 text-slate-300">
                KV-кэш
                <select
                  aria-label="KV-кэш"
                  className={`${select} !w-auto`}
                  value={kvType}
                  onChange={(e) => {
                    setResetPending(false);
                    setKvType(e.target.value);
                  }}
                >
                  {kvTypeChoices.map((kv) => (
                    <option key={kv} value={kv}>
                      {KV_TYPE_LABELS[kv] ?? kv.toUpperCase()}
                    </option>
                  ))}
                </select>
              </label>
            )}
            {!supportsKvType && q.family === "deepseek41" && (
              <div
                className="flex items-center gap-1.5 text-slate-300"
                title="Движок maya-ds4 хранит сжатый MLA KV-кэш сразу в FP4 (~1.1 КБ на токен: контекст 256K занимает всего ~280 МБ VRAM, 1M — ~1.1 ГБ), поэтому ручной выбор формата KV не требуется"
              >
                <span>KV-кэш:</span>
                <span className="px-2 py-0.5 rounded bg-emerald-950/60 border border-emerald-800/60 text-emerald-300 font-medium">
                  MLA FP4 (встроенный, ~1.1 КБ/токен)
                </span>
              </div>
            )}
            {draftingChoices.length > 0 && !isLing32 && (
              <label className="flex items-center gap-1.5 text-slate-300">
                Драфтинг (MTP)
                <select
                  aria-label="Драфтинг (MTP)"
                  className={`${select} !w-auto`}
                  value={drafting}
                  onChange={(e) => {
                    setResetPending(false);
                    setDrafting(e.target.value);
                  }}
                >
                  {draftingChoices.map((d) => (
                    <option key={d} value={d}>
                      {draftingOptionLabel(d, isStrataNemo)}
                    </option>
                  ))}
                </select>
              </label>
            )}
          </div>
          {isMayaNemo && effectiveVision && (
            <div className="text-[11px] text-slate-400">
              NemoChonk выделяет ~0.8 ГБ временной VRAM при обработке картинки. Резерв{" "}
              <code className="text-slate-200">≥ 2.5 ГБ</code> гарантирует работу Vision на GPU без сброса на CPU; при контексте 256K также можно включить <code className="text-slate-200">KV-кэш = Q8</code>.
            </div>
          )}
          {isStrataNemo && (
            <div className="text-[11px] text-slate-400">
              Для NemoChonk в Strata доступны драфтер{" "}
              <code className="text-slate-200">DMTP-5 (+1 ГБ)</code> (при включении скачается автоматически при запуске) и{" "}
              <code className="text-slate-200">KV-кэш = Q8 / Q4</code> для длинного контекста.
            </div>
          )}
          {isSeppia && (
            <div className="text-[11px] text-slate-400">
              Seppia поддерживает сжатый KV-кэш{" "}
              <code className="text-slate-200">SealKV</code> (до 1M контекста),{" "}
              <code className="text-slate-200">K8V4 / TQ4 / TQ3</code>, драфтеры{" "}
              <code className="text-slate-200">DFlash2 / Hybrid / MTP / DSpark / Suffix</code> и до 64 параллельных слотов.
            </div>
          )}
        </div>
      )}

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
            Телеметрия движка
          </div>
          <div className="flex flex-wrap gap-x-4 gap-y-1 text-slate-400">
            {Object.entries(st.engine_telemetry).map(([k, v]) => (
              <span key={k}>
                <span className="text-slate-500">
                  {TELEMETRY_LABELS[k] ?? k}:
                </span>{" "}
                <code className="text-slate-200">
                  {formatTelemetryValue(k, v)}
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
