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
    // By default expand the family of the currently selected model.
    return new Set([st.desired.family]);
  });

  const installer = st.installer;
  const downloading =
    installer?.stage === "downloading" ? installer.variant : null;
  const notCreated = st.phase === "not_created";

  const toggleFamily = (family: string) => {
    setExpanded((prev) => {
      const next = new Set(prev);
      if (next.has(family)) next.delete(family);
      else next.add(family);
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
          for (const fid of addedFamilies) next.add(fid);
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
      const hay = `${q.id} ${q.model} ${q.label} ${fam?.title ?? ""}`.toLowerCase();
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
          disabled={busy || (notCreated && !st.maya_server?.installed)}
          title={
            notCreated && !st.maya_server?.installed
              ? "Сначала установите Strata или Project Maya"
              : "Обновить список моделей и технологий из установленных образов Strata и Project Maya"
          }
          onClick={() => void refreshCatalog()}
        >
          {busy ? "Обновляю…" : "Обновить модели"}
        </button>
      </div>

      {st.catalog.stale && (
        <div className="text-xs text-amber-300">
          Каталог Strata/Maya устарел относительно образа — нажмите «Обновить модели».
        </div>
      )}
      {st.catalog.last_error && (
        <div className="text-xs text-amber-300">
          Последняя ошибка каталога: {st.catalog.last_error}
        </div>
      )}
      {(st.server?.update_available || st.maya_server?.update_available) && (
        <div className="rounded border border-sky-800/70 bg-sky-950/30 px-2.5 py-1.5 text-xs text-sky-200">
          Доступна новая версия движка (
          {[
            st.server?.update_available
              ? `Strata ${st.server.latest?.version ?? ""}`.trim()
              : null,
            st.maya_server?.update_available
              ? `Project Maya ${st.maya_server.latest?.version ?? ""}`.trim()
              : null,
          ]
            .filter(Boolean)
            .join(", ")}
          ) — обновите её на вкладке «Движки», чтобы скачать новые модели.
        </div>
      )}

      {/* Семейства в виде компактных аккордеонов */}
      <div className="space-y-1.5">
        {familyGroups.map((fam) => {
          const items = visibleQuants.filter((q) => q.family === fam.family);
          if (!items.length) return null;
          const isOpen = expanded.has(fam.family) || query.length > 0;
          const installedCount = items.filter((q) => q.installed).length;
          return (
            <div
              key={fam.family}
              className="rounded border border-slate-800 bg-slate-900/30 overflow-hidden"
            >
              <button
                type="button"
                aria-expanded={isOpen}
                onClick={() => toggleFamily(fam.family)}
                className="w-full flex flex-wrap items-center gap-2 px-3 py-2 text-left text-xs hover:bg-slate-800/40 transition-colors"
              >
                <span className="text-slate-400 w-3">
                  {isOpen ? "▾" : "▸"}
                </span>
                <EngineBadge engine={fam.engine} />
                <span className="font-medium text-slate-100">{fam.title}</span>
                {fam.family === "qwen4-35b-a3b" && (
                  <span
                    className="text-[10px] px-1.5 py-0.5 rounded bg-indigo-950 text-indigo-300 border border-indigo-800/60"
                    title="Поддерживает Strata Loop (2 прохода глубины)"
                  >
                    Loop
                  </span>
                )}
                {fam.supports_vision === false && (
                  <span className="text-[10px] px-1.5 py-0.5 rounded bg-slate-800 text-slate-400">
                    текст
                  </span>
                )}
                {installedCount > 0 && (
                  <span className="text-[10px] px-1.5 py-0.5 rounded bg-emerald-950 text-emerald-300">
                    скачано: {installedCount}
                  </span>
                )}
                <span className="text-slate-500 truncate flex-1 min-w-0">
                  {fam.about}
                </span>
                <span className="text-slate-500 shrink-0">
                  {items.length} вар.
                </span>
              </button>

              {isOpen && (
                <div className="p-2 pt-0 grid grid-cols-1 sm:grid-cols-2 gap-2 border-t border-slate-800/60">
                  {items.map((q) => {
                    const selected = q.id === st.desired.id;
                    const isDownloading = downloading === q.id;
                    const tooOld =
                      q.engine === "maya"
                        ? olderThan(st.maya_server?.current?.version, q.min_version)
                        : olderThan(st.server?.current?.version, q.min_version);
                    const engineMissing =
                      q.engine === "maya"
                        ? !st.maya_server?.installed
                        : notCreated;
                    const recHint = formatRecommendedHint(q.recommended_settings);
                    return (
                      <div
                        key={q.id}
                        className={`flex flex-wrap items-start gap-2 rounded border p-2 text-xs min-w-0 mt-2 ${
                          selected
                            ? "border-blue-600 bg-blue-950/30"
                            : "border-slate-700/80"
                        }`}
                      >
                        <div className="flex-1 min-w-0">
                          <div className="text-slate-100 font-medium">
                            {q.label}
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
                              нужна {q.engine === "maya" ? "Project Maya" : "Strata"}{" "}
                              {q.min_version}+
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
                                  ? q.engine === "maya"
                                    ? "Сначала установите Project Maya на вкладке «Движки»"
                                    : "Сначала установите Strata на вкладке «Движки»"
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
                  })}
                </div>
              )}
            </div>
          );
        })}
      </div>
    </div>
  );
}
