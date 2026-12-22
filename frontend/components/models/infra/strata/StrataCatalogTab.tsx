"use client";

import { useState } from "react";
import { useToast } from "@/components/ui/primitives/Toast";
import { input, select } from "@/components/ui/primitives/tokens";
import {
  strataInstall,
  strataLoad,
  strataRefreshCatalog,
  strataStopInstall,
} from "@/lib/models/api";
import type {
  StorageDiskId,
  StrataEngine,
  StrataQuant,
  StrataRecommendedSettings,
  StrataStatus,
} from "@/lib/models/types";
import {
  btnSecondary,
  ctxLabel,
  DiskBadge,
  EngineBadge,
  engineDisplayName,
  errText,
  olderThan,
  QuantDelete,
  RAM_MODE,
  StorageDiskPicker,
} from "./shared";

function formatRecommendedHint(
  rec?: StrataRecommendedSettings | null,
): string | null {
  if (!rec) return null;
  const parts: string[] = [];
  if (rec.context) parts.push(ctxLabel(rec.context));
  if (rec.vision) parts.push("картинки");
  if (rec.loop) parts.push("Loop");
  const temp = rec.sampling?.temperature;
  if (typeof temp === "number") parts.push(`T=${temp}`);
  if (rec.thinking_enabled === false) {
    parts.push("без рассуждений");
  } else if (rec.thinking_level) {
    parts.push(`effort=${rec.thinking_level}`);
  }
  return parts.length ? parts.join(" · ") : null;
}

const PRIMARY_QUANT_SOURCES = new Set([
  "Официальные (.strata)",
  "Maya",
  "FITQ",
]);

const QUANT_SOURCE_ORDER = [
  "Официальные (.strata)",
  "Maya",
  "FITQ",
  "Unsloth GGUF",
  "GSQ-RCO GGUF",
  "GSQ-RCO",
  "GGUF",
  "EXL3",
  "NVFP4",
  "Gyro",
];

function quantSourceRank(source: string): number {
  const idx = QUANT_SOURCE_ORDER.indexOf(source);
  return idx === -1 ? QUANT_SOURCE_ORDER.length : idx;
}

interface CatalogSection {
  key: string;
  family: string;
  title: string;
  about: string;
  engine: StrataEngine;
  items: StrataQuant[];
  minGb: number | null;
  maxGb: number | null;
  installedCount: number;
  hasSelected: boolean;
  hasDownloading: boolean;
  hasRecommended: boolean;
  supportsVision: boolean;
  supportsLoop: boolean;
  isPrimaryGroup: boolean;
}

function formatSizeRange(
  minGb: number | null,
  maxGb: number | null,
): string | null {
  if (minGb == null || maxGb == null) return null;
  const lo = Math.round(minGb);
  const hi = Math.round(maxGb);
  return lo === hi ? `${lo} ГБ` : `${lo}–${hi} ГБ`;
}

function initialSectionKey(st: StrataStatus): string {
  const desired = st.quants.find((q) => q.id === st.desired.id);
  if (desired) {
    const famItems = st.quants.filter((q) => q.family === desired.family);
    const distinctGroups = new Set(
      famItems.map((q) => (q.model_group ?? "").trim()),
    );
    if (distinctGroups.size > 1) {
      return `${desired.family}::${(desired.model_group ?? "").trim() || "__primary__"}`;
    }
    return `${desired.family}::__single__`;
  }
  return `${st.desired.family}::__single__`;
}

export function StrataCatalogTab({
  st,
  onStatus,
}: {
  st: StrataStatus;
  params?: { context: number; vision: boolean; loop?: boolean } | null;
  onStatus: (s: StrataStatus) => void;
}) {
  const toast = useToast();
  const [busy, setBusy] = useState(false);
  const [search, setSearch] = useState("");
  const [engineFilter, setEngineFilter] = useState<"all" | StrataEngine>("all");
  const [onlyFits, setOnlyFits] = useState(false);
  const [showArchived, setShowArchived] = useState(false);
  const [targetDisk, setTargetDisk] = useState<StorageDiskId>("primary");
  const extraAvailable =
    st.storage_disks?.find((d) => d.id === "extra")?.available ?? false;
  const effectiveDisk: StorageDiskId =
    targetDisk === "extra" && !extraAvailable ? "primary" : targetDisk;
  const selectedDiskFreeGb =
    st.storage_disks?.find((d) => d.id === effectiveDisk)?.free_gb ??
    st.disk_free_gb;
  const [expanded, setExpanded] = useState<Set<string>>(() => {
    // By default expand the section containing the currently selected model.
    return new Set([initialSectionKey(st), st.desired.family]);
  });
  const [expandedSubGroups, setExpandedSubGroups] = useState<Set<string>>(
    () => new Set(),
  );

  const installer = st.installer;
  const downloading =
    installer?.stage === "downloading" ? installer.variant : null;
  const notCreated = st.phase === "not_created";

  const toggleSection = (key: string) => {
    setExpanded((prev) => {
      const next = new Set(prev);
      if (next.has(key)) next.delete(key);
      else next.add(key);
      return next;
    });
  };

  const toggleSubGroup = (key: string) => {
    setExpandedSubGroups((prev) => {
      const next = new Set(prev);
      if (next.has(key)) next.delete(key);
      else next.add(key);
      return next;
    });
  };

  const refreshCatalog = async () => {
    setBusy(true);
    const prevFamilies = new Set(st.families.map((f) => f.family));
    try {
      const result = await strataRefreshCatalog();
      const nextStatus = await (await import("@/lib/models/api")).strataStatus();
      onStatus(nextStatus);
      const addedFamilies =
        result.added_families?.length
          ? result.added_families
          : nextStatus.families
              .map((f) => f.family)
              .filter((fid) => !prevFamilies.has(fid));
      if (addedFamilies.length > 0) {
        setExpanded((prev) => {
          const next = new Set(prev);
          for (const fid of addedFamilies) {
            next.add(fid);
            next.add(`${fid}::__single__`);
            for (const q of nextStatus.quants) {
              if (q.family === fid) {
                next.add(
                  `${fid}::${(q.model_group ?? "").trim() || "__primary__"}`,
                );
              }
            }
          }
          return next;
        });
      }
      const totalFamilies = result.total_families ?? nextStatus.families.length;
      const totalVariants = result.total_variants ?? nextStatus.quants.length;
      const engineUpdates: string[] = [];
      if (nextStatus.server?.update_available) {
        engineUpdates.push(
          `Strata ${nextStatus.server.latest?.version ?? ""}`.trim(),
        );
      }
      if (nextStatus.maya_server?.update_available) {
        engineUpdates.push(
          `Project Maya ${nextStatus.maya_server.latest?.version ?? ""}`.trim(),
        );
      }
      if (nextStatus.seppia_server?.update_available) {
        engineUpdates.push(
          `Seppia ${nextStatus.seppia_server.latest?.version ?? ""}`.trim(),
        );
      }
      if (result.added === 0 && result.updated === 0 && result.retired === 0) {
        const parts = [`${totalFamilies} семейств, ${totalVariants} вариантов`];
        if (engineUpdates.length > 0) {
          parts.push(
            `Доступно обновление ${engineUpdates.join(" и ")} на вкладке «Движки»`,
          );
        }
        toast.ok("Каталог моделей актуален", parts.join(" · "));
      } else {
        const parts = [
          `Новых: ${result.added}; обновлено: ${result.updated}; снято с публикации: ${result.retired}`,
        ];
        if (addedFamilies.length > 0) {
          parts.push(`Добавлены: ${addedFamilies.join(", ")}`);
        }
        parts.push(`Всего: ${totalFamilies} семейств, ${totalVariants} вариантов`);
        toast.ok("Каталог моделей обновлён", parts.join(" · "));
      }
    } catch (e) {
      toast.error("Каталог не обновлён; прежний список сохранён", errText(e));
    } finally {
      setBusy(false);
    }
  };

  const loadModel = async (q: StrataQuant) => {
    setBusy(true);
    try {
      const r = await strataLoad(q.id);
      onStatus(r.status);
      const recHint = formatRecommendedHint(
        r.recommended_applied ?? q.recommended_settings,
      );
      toast.ok(
        `Выбрана ${q.id}`,
        (r.restarted
          ? "Модель загружается (1–3 мин)"
          : "Загрузится при следующем включении") +
          (recHint ? ` · Рек. параметры: ${recHint}` : ""),
      );
    } catch (e) {
      toast.error("Модель не загружена", errText(e));
    } finally {
      setBusy(false);
    }
  };

  const download = async (q: StrataQuant) => {
    setBusy(true);
    const rec = q.recommended_settings;
    try {
      const r = await strataInstall({
        id: q.id,
        context: rec?.context,
        vision: rec?.vision,
        loop: rec?.loop,
        storage: effectiveDisk,
      });
      onStatus(r.status);
      const recHint = formatRecommendedHint(r.recommended_applied ?? rec);
      toast.ok(
        `Скачивание ${q.id} началось`,
        (recHint ? `Параметры: ${recHint}. ` : "") +
          "Работа сервера не прерывается; при остановке скачивание продолжится с места разрыва",
      );
    } catch (e) {
      toast.error("Скачивание не запущено", errText(e));
    } finally {
      setBusy(false);
    }
  };

  const stopDownload = async () => {
    setBusy(true);
    try {
      const r = await strataStopInstall();
      onStatus(r.status);
      toast.ok("Скачивание остановлено", "Повторный запуск продолжит");
    } catch (e) {
      toast.error("Не удалось остановить", errText(e));
    } finally {
      setBusy(false);
    }
  };

  const query = search.trim().toLowerCase();
  const visibleQuants = st.quants.filter((q) => {
    const eng = q.engine ?? "strata";
    if (engineFilter !== "all" && eng !== engineFilter) return false;
    if (onlyFits && q.fits_ram === false) return false;
    const isArchived =
      q.origin === "retired" || q.origin === "orphan" || !q.supported;
    if (!showArchived && isArchived && !q.installed) return false;
    if (query) {
      const fam = st.families.find((f) => f.family === q.family);
      const hay =
        `${q.id} ${q.model} ${q.label} ${q.model_group ?? ""} ${q.quant_source ?? ""} ${fam?.title ?? ""}`.toLowerCase();
      if (!hay.includes(query)) return false;
    }
    return true;
  });

  const archivedCount = st.quants.filter(
    (q) =>
      !q.installed &&
      (q.origin === "retired" || q.origin === "orphan" || !q.supported),
  ).length;

  const familyGroups = st.quants.some((q) => q.origin === "orphan")
    ? [
        ...st.families,
        {
          family: "legacy",
          title: "Локальные конфигурации",
          about: "вне официального каталога",
          catalog_key: "",
          engine: "strata" as StrataEngine,
        },
      ]
    : st.families;

  return (
    <div className="space-y-3">
      {/* Панель поиска и фильтров */}
      <StorageDiskPicker
        disks={st.storage_disks}
        value={effectiveDisk}
        onChange={setTargetDisk}
        disabled={busy || !!downloading}
      />
      <div className="flex flex-wrap items-center gap-2 text-xs">
        <input
          type="search"
          placeholder="Поиск модели или кванта…"
          className={`${input} !w-48 !py-1 text-xs`}
          value={search}
          onChange={(e) => setSearch(e.target.value)}
        />
        <select
          aria-label="Фильтр по движку"
          className={`${select} !w-auto !py-1 text-xs`}
          value={engineFilter}
          onChange={(e) =>
            setEngineFilter(e.target.value as "all" | StrataEngine)
          }
        >
          <option value="all">Все движки</option>
          <option value="strata">Только Strata</option>
          <option value="maya">Только Project Maya</option>
          <option value="seppia">Только Seppia</option>
        </select>
        <label className="flex items-center gap-1.5 text-slate-300">
          <input
            type="checkbox"
            checked={onlyFits}
            onChange={(e) => setOnlyFits(e.target.checked)}
          />
          Помещаются в память
        </label>
        {archivedCount > 0 && (
          <label className="flex items-center gap-1.5 text-slate-400">
            <input
              type="checkbox"
              checked={showArchived}
              onChange={(e) => setShowArchived(e.target.checked)}
            />
            Архивные / неподтверждённые ({archivedCount})
          </label>
        )}
        <button
          type="button"
          className={`${btnSecondary} ml-auto`}
          disabled={
            busy ||
            (notCreated &&
              !st.maya_server?.installed &&
              !st.seppia_server?.installed)
          }
          title={
            notCreated &&
            !st.maya_server?.installed &&
            !st.seppia_server?.installed
              ? "Сначала установите Strata, Project Maya или Seppia"
              : "Обновить список моделей и технологий из установленных образов Strata, Project Maya и Seppia"
          }
          onClick={() => void refreshCatalog()}
        >
          {busy ? "Обновляю…" : "Обновить модели"}
        </button>
      </div>

      {st.catalog.stale && (
        <div className="text-xs text-amber-300">
          Каталог Strata/Maya/Seppia устарел относительно образа — нажмите «Обновить модели».
        </div>
      )}
      {st.catalog.last_error && (
        <div className="text-xs text-amber-300">
          Последняя ошибка каталога: {st.catalog.last_error}
        </div>
      )}
      {(st.server?.update_available ||
        st.maya_server?.update_available ||
        st.seppia_server?.update_available) && (
        <div className="rounded border border-sky-800/70 bg-sky-950/30 px-2.5 py-1.5 text-xs text-sky-200">
          Доступна новая версия движка (
          {[
            st.server?.update_available
              ? `Strata ${st.server.latest?.version ?? ""}`.trim()
              : null,
            st.maya_server?.update_available
              ? `Project Maya ${st.maya_server.latest?.version ?? ""}`.trim()
              : null,
            st.seppia_server?.update_available
              ? `Seppia ${st.seppia_server.latest?.version ?? ""}`.trim()
              : null,
          ]
            .filter(Boolean)
            .join(", ")}
          ) — обновите её на вкладке «Движки», чтобы скачать новые модели.
        </div>
      )}

      {/* Семейства / отдельные модели в виде компактных аккордеонов */}
      <div className="space-y-1.5">
        {(() => {
          const sections: CatalogSection[] = [];
          for (const fam of familyGroups) {
            const famItems = visibleQuants.filter(
              (q) => q.family === fam.family,
            );
            if (!famItems.length) continue;
            const grouped = new Map<string, StrataQuant[]>();
            for (const q of famItems) {
              const g = (q.model_group ?? "").trim();
              const list = grouped.get(g) ?? [];
              list.push(q);
              grouped.set(g, list);
            }
            const splitByGroup = grouped.size > 1;
            for (const [groupName, rawItems] of grouped.entries()) {
              const sortedItems = [...rawItems].sort((a, b) => {
                const da = a.download_gb ?? Number.POSITIVE_INFINITY;
                const db = b.download_gb ?? Number.POSITIVE_INFINITY;
                if (da !== db) return da - db;
                return a.id.localeCompare(b.id);
              });
              const sizes = sortedItems
                .map((q) => q.download_gb)
                .filter((x): x is number => typeof x === "number" && x > 0);
              const isPrimaryGroup = !groupName;
              const secKey = splitByGroup
                ? `${fam.family}::${groupName || "__primary__"}`
                : `${fam.family}::__single__`;
              const secTitle = splitByGroup
                ? groupName || fam.title
                : fam.title;
              const supportsVision = sortedItems.some(
                (q) => q.supports_vision !== false,
              );
              sections.push({
                key: secKey,
                family: fam.family,
                title: secTitle,
                about: isPrimaryGroup ? fam.about : fam.title,
                engine: (fam.engine ?? "strata") as StrataEngine,
                items: sortedItems,
                minGb: sizes.length ? Math.min(...sizes) : null,
                maxGb: sizes.length ? Math.max(...sizes) : null,
                installedCount: sortedItems.filter((q) => q.installed).length,
                hasSelected: sortedItems.some((q) => q.id === st.desired.id),
                hasDownloading: sortedItems.some((q) => q.id === downloading),
                hasRecommended: sortedItems.some(
                  (q) => q.recommended_settings?.recommended,
                ),
                supportsVision:
                  fam.supports_vision === false ? false : supportsVision,
                supportsLoop:
                  isPrimaryGroup && fam.family === "qwen4-35b-a3b",
                isPrimaryGroup,
              });
            }
          }
          sections.sort((a, b) => {
            const rank = (s: CatalogSection) =>
              s.hasSelected || s.hasDownloading
                ? 0
                : s.installedCount > 0
                  ? 1
                  : s.hasRecommended
                    ? 2
                    : 3;
            const d = rank(a) - rank(b);
            if (d !== 0) return d;
            return a.title.localeCompare(b.title);
          });

          const renderQuantCard = (
            q: StrataQuant,
            showSourcePill: boolean,
          ) => {
            const selected = q.id === st.desired.id;
            const isDownloading = downloading === q.id;
            const tooOld =
              q.engine === "maya"
                ? olderThan(st.maya_server?.current?.version, q.min_version)
                : q.engine === "seppia"
                  ? olderThan(st.seppia_server?.current?.version, q.min_version)
                  : olderThan(st.server?.current?.version, q.min_version);
            const engineMissing =
              q.engine === "maya"
                ? !st.maya_server?.installed
                : q.engine === "seppia"
                  ? !st.seppia_server?.installed
                  : notCreated;
            const recHint = formatRecommendedHint(q.recommended_settings);
            return (
              <div
                key={q.id}
                className={`flex flex-wrap items-start gap-2 rounded border p-2 text-xs min-w-0 ${
                  selected
                    ? "border-blue-600 bg-blue-950/30"
                    : "border-slate-700/80"
                }`}
              >
                <div className="flex-1 min-w-0">
                  <div className="text-slate-100 font-medium">
                    {q.label}
                    {showSourcePill && q.quant_source && (
                      <span className="ml-1.5 text-[10px] px-1.5 py-0.5 rounded bg-slate-800 text-slate-300 border border-slate-700/80 font-normal">
                        {q.quant_source}
                      </span>
                    )}
                    {q.recommended_settings?.recommended && (
                      <span className="ml-1.5 text-[10px] px-1.5 py-0.5 rounded bg-indigo-950 text-indigo-300 border border-indigo-800/60 font-normal">
                        рекомендуется
                      </span>
                    )}
                    {selected && (
                      <span className="ml-1.5 text-blue-300 font-normal">
                        выбрана
                      </span>
                    )}
                    {q.installed && !selected && (
                      <span className="ml-1.5 text-emerald-300 font-normal">
                        скачана
                      </span>
                    )}
                    {q.installed && q.storage_disk && (
                      <span className="ml-1.5 inline-block align-middle">
                        <DiskBadge disk={q.storage_disk} />
                      </span>
                    )}
                    {q.origin === "retired" && (
                      <span className="ml-1.5 text-amber-300 font-normal">
                        архивная
                      </span>
                    )}
                  </div>
                  <div className="text-slate-400 mt-0.5">
                    {isDownloading
                      ? installer?.substage === "verifying"
                        ? "проверка SHA-256…"
                        : installer?.substage === "configuring"
                          ? "настройка конфигурации…"
                          : `скачивается: ${installer?.size_on_disk_gb != null ? `${installer.size_on_disk_gb} из ~${Math.round(installer.disk_need_gb ?? q.disk_need_gb ?? 0)} ГБ` : "подготовка…"}${installer?.progress_pct != null ? ` (${installer.progress_pct}%)` : ""}`
                      : q.installed
                        ? `на диске ${q.size_on_disk_gb ?? "?"} ГБ`
                        : `~${q.download_gb} ГБ (диск ~${Math.round(q.disk_need_gb ?? 0)} ГБ)`}
                    {q.ram_gb != null && ` · ОЗУ ~${q.ram_gb} ГБ`}
                    {q.ram_mode &&
                      RAM_MODE[q.ram_mode] &&
                      ` · ${RAM_MODE[q.ram_mode]}`}
                  </div>
                  {isDownloading && (
                    <div
                      role="progressbar"
                      aria-valuenow={installer?.progress_pct ?? undefined}
                      aria-valuemin={0}
                      aria-valuemax={100}
                      className="h-1.5 w-full rounded bg-slate-800 overflow-hidden mt-1.5"
                    >
                      {installer?.progress_pct != null ? (
                        <div
                          className="h-full bg-amber-500 transition-all duration-500"
                          style={{
                            width: `${Math.max(1, Math.min(100, installer.progress_pct))}%`,
                          }}
                        />
                      ) : (
                        <div className="h-full w-1/5 bg-amber-500/70 animate-pulse" />
                      )}
                    </div>
                  )}
                  {recHint && (
                    <div className="text-[11px] text-slate-500 mt-0.5">
                      Рек.: {recHint}
                    </div>
                  )}
                  {tooOld && (
                    <div className="text-amber-300">
                      нужна {engineDisplayName(q.engine)} {q.min_version}+
                    </div>
                  )}
                  {q.fits_ram === false && (
                    <div className="text-amber-300">
                      не помещается в ОЗУ/VRAM (будет streaming с диска)
                    </div>
                  )}
                  {!q.installed &&
                    selectedDiskFreeGb != null &&
                    q.disk_need_gb != null &&
                    selectedDiskFreeGb < q.disk_need_gb + 20 && (
                      <div className="text-amber-300">
                        мало места на выбранном диске (нужно ~
                        {Math.round(q.disk_need_gb + 20)} ГБ, свободно{" "}
                        {Math.round(selectedDiskFreeGb)} ГБ)
                      </div>
                    )}
                  {q.unsupported_reason && (
                    <div className="text-amber-300">
                      {q.unsupported_reason}
                    </div>
                  )}
                </div>
                <div className="flex flex-wrap items-center gap-1.5">
                  {q.installed && !selected && q.loadable && (
                    <button
                      type="button"
                      className={btnSecondary}
                      disabled={busy || tooOld}
                      aria-label={`Загрузить ${q.id}`}
                      onClick={() => void loadModel(q)}
                    >
                      Загрузить
                    </button>
                  )}
                  {!q.installed && !isDownloading && (
                    <button
                      type="button"
                      className={btnSecondary}
                      disabled={
                        busy ||
                        !!downloading ||
                        tooOld ||
                        engineMissing ||
                        !q.downloadable
                      }
                      title={
                        engineMissing
                          ? `Сначала установите ${engineDisplayName(q.engine)} на вкладке «Движки»`
                          : (q.download_blocker ??
                            (downloading
                              ? `Сейчас скачивается ${downloading}`
                              : "Скачать без простоя"))
                      }
                      aria-label={`Скачать ${q.id}`}
                      onClick={() => void download(q)}
                    >
                      Скачать
                    </button>
                  )}
                  {isDownloading && (
                    <button
                      type="button"
                      className={btnSecondary}
                      disabled={busy}
                      onClick={() => void stopDownload()}
                    >
                      Остановить
                    </button>
                  )}
                  {q.installed && !selected && q.deletable && (
                    <QuantDelete
                      model={q.id}
                      sizeGb={q.size_on_disk_gb}
                      onDeleted={onStatus}
                    />
                  )}
                </div>
              </div>
            );
          };

          return sections.map((sec) => {
            const isOpen =
              expanded.has(sec.key) ||
              expanded.has(sec.family) ||
              query.length > 0;
            const sizeRange = formatSizeRange(sec.minGb, sec.maxGb);
            const subMap = new Map<string, StrataQuant[]>();
            for (const q of sec.items) {
              const src = q.quant_source?.trim() || "Варианты";
              const list = subMap.get(src) ?? [];
              list.push(q);
              subMap.set(src, list);
            }
            const subGroups = [...subMap.entries()].sort(([a], [b]) => {
              const d = quantSourceRank(a) - quantSourceRank(b);
              if (d !== 0) return d;
              return a.localeCompare(b);
            });
            const hasMultipleSources = subGroups.length > 1;

            return (
              <div
                key={sec.key}
                className="rounded border border-slate-800 bg-slate-900/30 overflow-hidden"
              >
                <button
                  type="button"
                  aria-expanded={isOpen}
                  onClick={() => {
                    if (expanded.has(sec.family) && !expanded.has(sec.key)) {
                      setExpanded((prev) => {
                        const next = new Set(prev);
                        next.delete(sec.family);
                        return next;
                      });
                    } else {
                      toggleSection(sec.key);
                    }
                  }}
                  className="w-full flex flex-wrap items-center gap-2 px-3 py-2 text-left text-xs hover:bg-slate-800/40 transition-colors"
                >
                  <span className="text-slate-400 w-3">
                    {isOpen ? "▾" : "▸"}
                  </span>
                  <EngineBadge engine={sec.engine} />
                  <span className="font-medium text-slate-100">
                    {sec.title}
                  </span>
                  {sizeRange && (
                    <span className="text-[10px] px-1.5 py-0.5 rounded bg-slate-800/90 text-slate-300 border border-slate-700/70">
                      {sizeRange}
                    </span>
                  )}
                  {sec.supportsLoop && (
                    <span
                      className="text-[10px] px-1.5 py-0.5 rounded bg-indigo-950 text-indigo-300 border border-indigo-800/60"
                      title="Поддерживает Strata Loop (2 прохода глубины)"
                    >
                      Loop
                    </span>
                  )}
                  {!sec.supportsVision && (
                    <span className="text-[10px] px-1.5 py-0.5 rounded bg-slate-800 text-slate-400">
                      текст
                    </span>
                  )}
                  {sec.installedCount > 0 && (
                    <span className="text-[10px] px-1.5 py-0.5 rounded bg-emerald-950 text-emerald-300">
                      скачано: {sec.installedCount}
                    </span>
                  )}
                  {!isOpen && sec.hasRecommended && (
                    <span className="text-[10px] px-1.5 py-0.5 rounded bg-indigo-950/70 text-indigo-300 border border-indigo-800/50">
                      рекомендуется
                    </span>
                  )}
                  <span className="text-slate-500 truncate flex-1 min-w-0">
                    {sec.about}
                  </span>
                  <span className="text-slate-500 shrink-0">
                    {sec.items.length} вар.
                  </span>
                </button>

                {isOpen && (
                  <div className="p-2 border-t border-slate-800/60 space-y-2.5">
                    {hasMultipleSources ? (
                      subGroups.map(([src, groupItems]) => {
                        const subKey = `${sec.key}::src::${src}`;
                        const hasImportant = groupItems.some(
                          (q) =>
                            q.installed ||
                            q.id === st.desired.id ||
                            q.id === downloading,
                        );
                        const defaultCollapsed =
                          !PRIMARY_QUANT_SOURCES.has(src) &&
                          groupItems.length > 6 &&
                          !hasImportant &&
                          query.length === 0;
                        const subOpen =
                          !defaultCollapsed || expandedSubGroups.has(subKey);
                        return (
                          <div key={subKey} className="space-y-1.5">
                            <button
                              type="button"
                              aria-expanded={subOpen}
                              onClick={() => toggleSubGroup(subKey)}
                              className="flex items-center gap-1.5 text-[11px] font-medium text-slate-300 hover:text-slate-100"
                            >
                              <span className="text-slate-500">
                                {subOpen ? "▾" : "▸"}
                              </span>
                              <span>
                                {src} ({groupItems.length})
                              </span>
                              {!subOpen && (
                                <span className="text-slate-500 font-normal">
                                  показать варианты
                                </span>
                              )}
                            </button>
                            {subOpen && (
                              <div className="grid grid-cols-1 sm:grid-cols-2 gap-2">
                                {groupItems.map((q) =>
                                  renderQuantCard(q, false),
                                )}
                              </div>
                            )}
                          </div>
                        );
                      })
                    ) : (
                      <div className="grid grid-cols-1 sm:grid-cols-2 gap-2">
                        {sec.items.map((q) => renderQuantCard(q, true))}
                      </div>
                    )}
                  </div>
                )}
              </div>
            );
          });
        })()}
      </div>
    </div>
  );
}
