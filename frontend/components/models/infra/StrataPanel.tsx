"use client";

/**
 * Видеокарта: Ollama ⇄ Strata / Project Maya / Seppia.
 *
 * Компактная панель с вкладками вместо длинной простыни:
 * - «Установленные» — быстрое переключение между скачанными моделями и их параметры;
 * - «Каталог» — сворачиваемые семейства Strata, Project Maya и Seppia с поиском и фильтрами;
 * - «Движки» — установка, сборка, обновление и удаление Strata, Project Maya и Seppia;
 * - «Настройки и сеть» — простой, параллельность, запас ОЗУ и LAN-доступ.
 */

import { useCallback, useEffect, useRef, useState } from "react";
import { useVisibleInterval } from "@/lib/use-visible-interval";
import { useToast } from "@/components/ui/primitives/Toast";
import {
  card,
  cardHeader as cardH,
} from "@/components/ui/primitives/tokens";
import {
  strataInstall,
  strataLoad,
  strataSlotPlan,
  strataStatus,
  strataStopInstall,
  strataSwitch,
} from "@/lib/models/api";
import type {
  StrataEngine,
  StrataSlotPlanItem,
  StrataStatus,
} from "@/lib/models/types";
import {
  btnPrimary,
  btnSecondary,
  ctxLabel,
  EngineBadge,
  engineDisplayName,
  errText,
  PHASE,
} from "./strata/shared";
import { StrataCatalogTab } from "./strata/StrataCatalogTab";
import { StrataEnginesTab } from "./strata/StrataEnginesTab";
import { StrataInstalledTab } from "./strata/StrataInstalledTab";
import { StrataSettingsTab } from "./strata/StrataSettingsTab";
import { StrataSwitchDialog } from "./strata/StrataSwitchDialog";

const formatEta = (sec: number) => {
  if (sec < 60) return `${sec} с`;
  const m = Math.round(sec / 60);
  if (m < 60) return `${m} мин`;
  const h = Math.floor(m / 60);
  const rem = m % 60;
  return rem ? `${h} ч ${rem} мин` : `${h} ч`;
};

const CRASH_LINE_RE = /\[error\]|\berror:|\bruntimeerror\b|check failed|\bfatal\b/i;

function extractCrashDetail(lines: string[]): string | null {
  for (let i = lines.length - 1; i >= 0; i -= 1) {
    const line = lines[i]?.trim();
    if (line && CRASH_LINE_RE.test(line)) return line;
  }
  for (let i = lines.length - 1; i >= 0; i -= 1) {
    const line = lines[i]?.trim();
    if (line) return line;
  }
  return null;
}

type PanelTab = "installed" | "catalog" | "engines" | "settings";

export function StrataPanel() {
  const toast = useToast();
  const [st, setSt] = useState<StrataStatus | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [tab, setTab] = useState<PanelTab | null>(null);
  const [focusModel, setFocusModel] = useState<string | null>(null);
  const [urlScrollPending, setUrlScrollPending] = useState(false);
  const [confirm, setConfirm] = useState<"strata" | "ollama" | null>(null);
  const [plan, setPlan] = useState<StrataSlotPlanItem[] | null>(null);
  const [moveSlots, setMoveSlots] = useState<Set<string>>(new Set());
  const [restore, setRestore] = useState(true);
  const [params, setParams] = useState<{
    context: number;
    vision: boolean;
    loop: boolean;
  } | null>(null);
  const [loadingElapsedS, setLoadingElapsedS] = useState(0);
  const prevDownloadingRef = useRef<{ id: string; engine: StrataEngine } | null>(
    null,
  );
  const [justDownloaded, setJustDownloaded] = useState<{
    id: string;
    engine: StrataEngine;
  } | null>(null);

  const load = useCallback(async () => {
    try {
      const s = await strataStatus();
      setSt(s);
      setLoadError(null);
      setParams(
        (d) =>
          d ?? {
            context: s.desired.context,
            vision: s.desired.vision,
            loop: Boolean(s.desired.loop ?? s.runtime.qwen4_loop ?? false),
          },
      );
      setTab((prev) => {
        if (prev) return prev;
        if (
          s.phase === "not_created" &&
          !s.maya_server?.installed &&
          !s.seppia_server?.installed
        )
          return "engines";
        return s.quants.some((q) => q.installed) ? "installed" : "catalog";
      });
    } catch (e) {
      setLoadError(errText(e));
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  useEffect(() => {
    const sp =
      typeof window !== "undefined"
        ? new URLSearchParams(window.location.search)
        : null;
    if (sp?.get("strata") === "installed") {
      setTab("installed");
      setFocusModel(sp.get("model"));
      setUrlScrollPending(true);
    }
  }, []);

  useEffect(() => {
    if (!urlScrollPending || !st) return;
    setUrlScrollPending(false);
    document
      .getElementById("strata-panel")
      ?.scrollIntoView({ behavior: "smooth", block: "start" });
  }, [urlScrollPending, st]);

  const serverContext = st?.desired.context;
  const serverVision = st?.desired.vision;
  const serverLoop = Boolean(st?.desired.loop ?? st?.runtime.qwen4_loop ?? false);
  const serverModel = st?.desired.id;
  useEffect(() => {
    if (serverContext === undefined || serverVision === undefined) return;
    setParams({ context: serverContext, vision: serverVision, loop: serverLoop });
  }, [serverModel, serverContext, serverVision, serverLoop]);

  const active =
    st?.phase === "installing" ||
    st?.phase === "loading" ||
    st?.installer?.stage === "downloading" ||
    st?.server?.job?.stage === "building" ||
    st?.server?.job?.stage === "built" ||
    st?.maya_server?.job?.stage === "building" ||
    st?.maya_server?.job?.stage === "built" ||
    st?.seppia_server?.job?.stage === "building" ||
    st?.seppia_server?.job?.stage === "built";

  useVisibleInterval(() => void load(), active ? 5000 : 20000, {
    immediate: false,
  });

  useEffect(() => {
    if (st?.phase !== "loading") {
      setLoadingElapsedS(0);
      return;
    }
    setLoadingElapsedS(0);
    const timer = window.setInterval(() => {
      setLoadingElapsedS((s) => s + 1);
    }, 1000);
    return () => window.clearInterval(timer);
  }, [st?.phase]);

  useEffect(() => {
    if (st?.installer?.stage === "downloading" && st.installer.variant) {
      prevDownloadingRef.current = {
        id: st.installer.variant,
        engine: st.installer.engine ?? "strata",
      };
    } else if (st && prevDownloadingRef.current) {
      const finished = prevDownloadingRef.current;
      prevDownloadingRef.current = null;
      if (st.installed.includes(finished.id)) {
        setJustDownloaded(finished);
        toast.ok(
          `Модель ${finished.id} скачана`,
          "Можно сразу загрузить её на GPU",
        );
      }
    }
  }, [st, toast]);

  const activateDownloaded = async () => {
    if (!justDownloaded) return;
    const id = justDownloaded.id;
    setBusy(true);
    try {
      const r = await strataLoad(id);
      setSt(r.status);
      setJustDownloaded(null);
      setTab("installed");
      toast.ok(`Модель ${id} активирована`);
    } catch (e) {
      toast.error("Не удалось активировать модель", errText(e));
    } finally {
      setBusy(false);
    }
  };

  const openConfirm = async (target: "strata" | "ollama") => {
    setConfirm(target);
    if (target === "strata") {
      try {
        const p = await strataSlotPlan();
        setPlan(p);
        setMoveSlots(new Set(p.filter((i) => i.move).map((i) => i.slot)));
      } catch (e) {
        toast.error("Не удалось получить список слотов", errText(e));
      }
    }
  };

  const doSwitch = async () => {
    if (!confirm) return;
    setBusy(true);
    try {
      const r = await strataSwitch(
        confirm === "strata"
          ? { target: "strata", move_slots: [...moveSlots] }
          : { target: "ollama", restore_slots: restore },
      );
      setSt(r.status);
      setConfirm(null);
      if (confirm === "strata") {
        const engLabel = engineDisplayName(
          r.status.active_engine ?? r.status.desired.engine,
        );
        toast.ok(
          `Видеокарта отдана ${engLabel}`,
          `Перенесено слотов: ${r.moved.length}; выгружено из Ollama: ${r.ollama_unloaded.length}.`,
        );
      } else {
        toast.ok(
          "Видеокарта возвращена Ollama",
          `Возвращено слотов: ${r.restored.length}`,
        );
      }
    } catch (e) {
      toast.error("Переключение не выполнено", errText(e));
    } finally {
      setBusy(false);
    }
  };

  const restartStoppedOwner = async () => {
    setBusy(true);
    try {
      const r = await strataSwitch({ target: "strata", move_slots: [] });
      setSt(r.status);
      const engLabel = engineDisplayName(
        r.status.active_engine ?? r.status.desired.engine,
      );
      toast.ok(`Контейнер ${engLabel} запускается`);
    } catch (e) {
      toast.error("Не удалось запустить контейнер", errText(e));
    } finally {
      setBusy(false);
    }
  };

  const resumeDownload = async (variant: string) => {
    setBusy(true);
    const rec = st?.quants.find((item) => item.id === variant)?.recommended_settings;
    try {
      const r = await strataInstall({
        id: variant,
        context: rec?.context,
        vision: rec?.vision,
        loop: rec?.loop,
      });
      setSt(r.status);
      toast.ok(`Скачивание ${variant} продолжено`);
    } catch (e) {
      toast.error("Не удалось продолжить скачивание", errText(e));
    } finally {
      setBusy(false);
    }
  };

  const stopDownload = async () => {
    setBusy(true);
    try {
      const r = await strataStopInstall();
      setSt(r.status);
      toast.ok("Скачивание остановлено", "Повторный запуск продолжит");
    } catch (e) {
      toast.error("Не удалось остановить", errText(e));
    } finally {
      setBusy(false);
    }
  };

  if (!st) {
    return (
      <div id="strata-panel" className={card}>
        <div className={cardH}>
          <span className="text-sm font-medium text-slate-100">
            Видеокарта: Ollama ⇄ Strata / Project Maya / Seppia
          </span>
        </div>
        <div className="p-4 text-sm text-slate-400">
          {loadError ? `Статус Strata недоступен: ${loadError}` : "Загрузка..."}
        </div>
      </div>
    );
  }

  const owner = st.owner ?? "ollama";
  const installOnly = st.desired.install_only && st.container === "running";
  const phase = PHASE[st.phase];
  const current = st.quants.find((q) => q.id === st.desired.id);
  const needsDownload = !!current && !current.installed;
  const notCreated =
    st.phase === "not_created" &&
    !st.maya_server?.installed &&
    !st.seppia_server?.installed;
  const installedCount = st.quants.filter((q) => q.installed).length;
  const hasEngineBadge =
    st.server?.update_available ||
    st.maya_server?.update_available ||
    st.maya_server?.rebuild_needed ||
    st.seppia_server?.update_available ||
    !!st.server?.job ||
    !!st.maya_server?.job ||
    !!st.seppia_server?.job;
  const activeTab: PanelTab = tab ?? "installed";
  const activeEngine = st.active_engine ?? st.desired.engine ?? "strata";
  const activeEngineLabel = engineDisplayName(activeEngine);

  return (
    <div id="strata-panel" className={card}>
      {/* Компактная шапка: заголовок, статус, ресурсы */}
      <div className={`${cardH} flex-wrap gap-2`}>
        <div className="flex flex-wrap items-center gap-2">
          <span className="text-sm font-medium text-slate-100">
            Видеокарта: Ollama ⇄ Strata / Project Maya / Seppia
          </span>
          <span className={`text-xs px-2 py-0.5 rounded ${phase.cls}`}>
            {engineDisplayName(st.active_engine)}: {phase.text}
          </span>
          {st.desired.known && (
            <span className="text-xs text-slate-400 flex items-center gap-1.5">
              <EngineBadge engine={st.active_engine} />
              <span className="font-mono text-slate-200">{st.desired.id}</span>
              <span>· {ctxLabel(st.desired.context)}</span>
              {st.desired.loop && (
                <span className="text-indigo-300">· Loop</span>
              )}
            </span>
          )}
        </div>
        <div className="text-[11px] text-slate-400 ml-auto flex items-center gap-3">
          {st.ram_total_gb != null && (
            <span>ОЗУ: {st.ram_total_gb.toFixed(0)} ГБ</span>
          )}
          {st.disk_free_gb != null && (
            <span>Диск свободно: {st.disk_free_gb.toFixed(0)} ГБ</span>
          )}
        </div>
      </div>

      <div className="p-4 space-y-3">
        {/* Переключатель видеокарты */}
        <div className="flex flex-wrap items-center gap-3">
          <div
            role="radiogroup"
            aria-label="Кому отдана видеокарта"
            className="inline-flex rounded border border-slate-600 overflow-hidden"
          >
            {(["ollama", "strata"] as const).map((t) => (
              <button
                key={t}
                type="button"
                role="radio"
                aria-checked={owner === t}
                disabled={busy || notCreated || installOnly}
                onClick={() => owner !== t && void openConfirm(t)}
                className={`px-4 py-1.5 text-sm font-medium transition-colors ${
                  owner === t
                    ? "bg-blue-600 text-white"
                    : "bg-slate-800 text-slate-300 hover:bg-slate-700"
                } disabled:opacity-50`}
              >
                {t === "ollama" ? "Ollama" : engineDisplayName(st.active_engine)}
              </button>
            ))}
          </div>
          <span className="text-xs text-slate-400 min-w-0">
            {owner === "strata"
              ? "GPU отдана выбранной модели; ollama-cpu (векторизация) работает как обычно."
              : "Strata / Maya / Seppia выключены и не занимают VRAM и ОЗУ."}
          </span>
        </div>

        {/* Баннеры состояния / ошибок / активного скачивания */}
        {loadError && (
          <div className="rounded border border-amber-900 bg-amber-950/30 p-2 text-xs text-amber-200">
            Не удалось обновить статус; показаны последние данные: {loadError}
          </div>
        )}
        {st.down_while_owner && (() => {
          const crashDetail = extractCrashDetail(st.log_tail);
          return (
            <div className="text-xs text-red-200 bg-red-950/40 border border-red-900 rounded p-2.5 space-y-1.5">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <span>
                  Видеокарта отдана {activeEngineLabel}, но контейнер не работает.
                  Включите его снова или верните видеокарту Ollama.
                </span>
                <button
                  type="button"
                  className={btnPrimary}
                  disabled={busy}
                  onClick={() => void restartStoppedOwner()}
                >
                  Включить {activeEngineLabel}
                </button>
              </div>
              {crashDetail && (
                <div className="font-mono text-[11px] text-red-300 bg-red-950/60 border border-red-900/70 rounded px-2 py-1 break-all">
                  {crashDetail}
                </div>
              )}
            </div>
          );
        })()}
        {st.docker_error && (
          <div className="text-xs text-red-300">
            Docker недоступен: {st.docker_error}
          </div>
        )}
        {st.installer?.stage === "downloading" && (
          <div className="rounded border border-amber-900/70 bg-amber-950/20 p-2.5 space-y-2 text-xs">
            <div className="flex flex-wrap items-center justify-between gap-2 text-amber-200">
              <div className="flex flex-wrap items-center gap-x-2 gap-y-0.5">
                <EngineBadge engine={st.installer.engine ?? "strata"} />
                <span className="font-medium">
                  Скачивается {st.installer.variant}
                </span>
                {st.installer.substage === "verifying" ? (
                  <span>
                    {st.installer.size_on_disk_gb != null
                      ? `${st.installer.size_on_disk_gb} / ~${Math.round(st.installer.disk_need_gb ?? 0)} ГБ · Проверка SHA-256…`
                      : "Проверка SHA-256…"}
                  </span>
                ) : st.installer.substage === "configuring" ? (
                  <span>Настройка конфигурации…</span>
                ) : (
                  <>
                    <span>
                      {st.installer.size_on_disk_gb != null
                        ? `${st.installer.size_on_disk_gb} / ~${Math.round(st.installer.disk_need_gb ?? 0)} ГБ`
                        : "подготовка…"}
                      {st.installer.progress_pct != null &&
                        ` (${st.installer.progress_pct}%)`}
                    </span>
                    {st.installer.speed_mb_s != null &&
                      st.installer.speed_mb_s > 0 && (
                        <span className="text-amber-300/80">
                          ~{st.installer.speed_mb_s} МБ/с
                        </span>
                      )}
                    {st.installer.eta_s != null && st.installer.eta_s > 0 && (
                      <span className="text-amber-300/80">
                        · осталось ~{formatEta(st.installer.eta_s)}
                      </span>
                    )}
                  </>
                )}
              </div>
              <button
                type="button"
                className={btnSecondary}
                disabled={busy}
                onClick={() => void stopDownload()}
              >
                Остановить
              </button>
            </div>
            <div
              role="progressbar"
              aria-valuenow={st.installer.progress_pct ?? undefined}
              aria-valuemin={0}
              aria-valuemax={100}
              className="h-2 w-full rounded bg-slate-800 overflow-hidden"
            >
              {st.installer.substage === "verifying" ||
              st.installer.substage === "configuring" ? (
                <div className="h-full w-full bg-amber-400/75 animate-pulse" />
              ) : st.installer.progress_pct != null ? (
                <div
                  className="h-full bg-amber-500 transition-all duration-500"
                  style={{
                    width: `${Math.max(1, Math.min(100, st.installer.progress_pct))}%`,
                  }}
                />
              ) : (
                <div className="h-full w-1/5 bg-amber-500/70 animate-pulse" />
              )}
            </div>
            {st.installer.log_tail.length > 0 && (
              <pre className="text-[11px] font-mono bg-slate-950 border border-slate-800 rounded p-2 max-h-28 overflow-auto whitespace-pre-wrap break-all text-slate-400">
                {st.installer.log_tail.join("\n")}
              </pre>
            )}
          </div>
        )}
        {st.installer?.stage === "failed" && (
          <div className="rounded border border-red-900 bg-red-950/30 p-2.5 space-y-2 text-xs text-red-100">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <span className="flex flex-wrap items-center gap-1.5">
                <EngineBadge engine={st.installer.engine ?? "strata"} />
                <span>
                  Скачивание {st.installer.variant} прервалось (код{" "}
                  {st.installer.exit_code}). Повторный запуск продолжит с места
                  остановки.
                </span>
              </span>
              <div className="flex items-center gap-2">
                {st.installer.variant && (
                  <button
                    type="button"
                    className={btnPrimary}
                    disabled={busy}
                    onClick={() =>
                      void resumeDownload(st.installer?.variant ?? "")
                    }
                  >
                    Продолжить
                  </button>
                )}
                <button
                  type="button"
                  className={btnSecondary}
                  disabled={busy}
                  onClick={() => void stopDownload()}
                >
                  Закрыть
                </button>
              </div>
            </div>
            {st.installer.log_tail.length > 0 && (
              <pre className="text-[11px] font-mono bg-slate-950 border border-slate-800 rounded p-2 max-h-32 overflow-auto whitespace-pre-wrap break-all text-slate-400">
                {st.installer.log_tail.join("\n")}
              </pre>
            )}
          </div>
        )}

        {justDownloaded && (
          <div className="rounded border border-emerald-900/70 bg-emerald-950/20 p-2.5 flex flex-wrap items-center justify-between gap-2 text-xs text-emerald-100">
            <div className="flex flex-wrap items-center gap-2">
              <EngineBadge engine={justDownloaded.engine} />
              <span>
                Модель {justDownloaded.id} скачана и готова к запуску.
              </span>
            </div>
            <div className="flex items-center gap-2">
              <button
                type="button"
                className={btnPrimary}
                disabled={busy}
                onClick={() => void activateDownloaded()}
              >
                Активировать
              </button>
              <button
                type="button"
                className={btnSecondary}
                disabled={busy}
                onClick={() => setJustDownloaded(null)}
              >
                Закрыть
              </button>
            </div>
          </div>
        )}

        {confirm && (
          <StrataSwitchDialog
            st={st}
            confirm={confirm}
            busy={busy}
            plan={plan}
            moveSlots={moveSlots}
            setMoveSlots={setMoveSlots}
            restore={restore}
            setRestore={setRestore}
            current={current}
            needsDownload={needsDownload}
            onConfirm={() => void doSwitch()}
            onCancel={() => setConfirm(null)}
          />
        )}

        {!installOnly && st.phase === "loading" && (
          <div className="rounded border border-blue-900/70 bg-blue-950/20 p-2.5 space-y-2 text-xs">
            <div className="flex flex-wrap items-center justify-between gap-2 text-blue-200">
              <div className="flex flex-wrap items-center gap-x-2 gap-y-0.5">
                <EngineBadge
                  engine={st.loading_info?.engine ?? st.active_engine}
                />
                <span className="font-medium">Загружается {st.desired.id}</span>
                <span className="text-blue-300/90">
                  {st.loading_info?.stage_label ?? "Загрузка весов в VRAM/ОЗУ…"}
                </span>
                {st.loading_info?.progress_pct != null && (
                  <span>({st.loading_info.progress_pct}%)</span>
                )}
                {loadingElapsedS > 0 && (
                  <span className="text-blue-300/75">
                    ({formatEta(loadingElapsedS)})
                  </span>
                )}
              </div>
            </div>
            <div
              role="progressbar"
              aria-valuenow={st.loading_info?.progress_pct ?? undefined}
              aria-valuemin={0}
              aria-valuemax={100}
              className="h-2 w-full rounded bg-slate-800 overflow-hidden"
            >
              {st.loading_info?.progress_pct != null ? (
                <div
                  className="h-full bg-blue-500 transition-all duration-500"
                  style={{
                    width: `${Math.max(1, Math.min(100, st.loading_info.progress_pct))}%`,
                  }}
                />
              ) : (
                <div className="h-full w-1/3 bg-blue-500/75 animate-pulse" />
              )}
            </div>
          </div>
        )}

        {st.log_tail.length > 0 && (
          <pre className="text-[11px] leading-snug font-mono bg-slate-950 border border-slate-800 rounded p-2 max-h-36 overflow-auto whitespace-pre-wrap break-all text-slate-400">
            {st.log_tail.join("\n")}
          </pre>
        )}

        {/* Навигация по вкладкам */}
        <div
          role="tablist"
          aria-label="Разделы Strata"
          className="flex flex-wrap gap-1 border-b border-slate-800 pt-1"
        >
          {(
            [
              ["installed", `Установленные (${installedCount})`],
              ["catalog", "Каталог"],
              ["engines", "Движки"],
              ["settings", "Настройки и сеть"],
            ] as const
          ).map(([id, label]) => (
            <button
              key={id}
              type="button"
              role="tab"
              aria-selected={activeTab === id}
              onClick={() => setTab(id)}
              className={`px-3 py-1.5 text-xs font-medium border-b-2 transition-colors ${
                activeTab === id
                  ? "border-blue-500 text-slate-100"
                  : "border-transparent text-slate-400 hover:text-slate-200"
              }`}
            >
              {label}
              {id === "engines" && hasEngineBadge && (
                <span className="ml-1.5 inline-block w-1.5 h-1.5 rounded-full bg-emerald-400 align-middle" />
              )}
            </button>
          ))}
        </div>

        {/* Содержимое активной вкладки */}
        {activeTab === "installed" && (
          <StrataInstalledTab
            st={st}
            params={params}
            setParams={setParams}
            onStatus={setSt}
            onOpenCatalog={() => setTab("catalog")}
            onSwitchToStrata={() => void openConfirm("strata")}
            focusModelId={focusModel}
          />
        )}
        {activeTab === "catalog" && (
          <StrataCatalogTab st={st} params={params} onStatus={setSt} />
        )}
        {activeTab === "engines" && (
          <StrataEnginesTab st={st} onStatus={setSt} />
        )}
        {activeTab === "settings" && (
          <StrataSettingsTab st={st} onStatus={setSt} />
        )}
      </div>
    </div>
  );
}
