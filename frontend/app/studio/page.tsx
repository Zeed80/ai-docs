"use client";

import { useTranslations } from "next-intl";
import { useRouter } from "next/navigation";
import { useCallback, useEffect, useRef, useState } from "react";

import GenerationDetail from "@/components/studio/GenerationDetail";
import GenerationGallery from "@/components/studio/GenerationGallery";
import LoraTrainingPanel from "@/components/studio/LoraTrainingPanel";
import StudioComposer from "@/components/studio/StudioComposer";
import StudioQueuePanel from "@/components/studio/StudioQueuePanel";
import WorkflowPanel from "@/components/studio/WorkflowPanel";
import { HelpTooltip } from "@/components/help/help-tooltip";
import { getApiBaseUrl } from "@/lib/api-base";
import { gpuStatus } from "@/lib/lora-api";
import { unwrapList } from "@/lib/typed-api";
import {
  clearFailedGenerations,
  deleteGeneration,
  Generation,
  getStudioJob,
  getGeneration,
  getStudioQueueStats,
  listGenerations,
  listStudioQueue,
  StudioJob,
  StudioJobKind,
  StudioQueueStats,
} from "@/lib/studio-api";

type Tab = "studio" | "queue" | "workflows" | "lora";

export default function StudioPage() {
  const t = useTranslations("studio");
  const [items, setItems] = useState<Generation[]>([]);
  const [jobs, setJobs] = useState<StudioJob[]>([]);
  const [queueStats, setQueueStats] = useState<StudioQueueStats | null>(null);
  const [queueStatusFilter, setQueueStatusFilter] = useState("");
  const [queueKindFilter, setQueueKindFilter] = useState<StudioJobKind | "">(
    "",
  );
  const [queueMineOnly, setQueueMineOnly] = useState(false);
  const router = useRouter();
  const [selected, setSelected] = useState<Generation | null>(null);
  const [tab, setTab] = useState<Tab>("studio");
  const [mobilePane, setMobilePane] = useState<"compose" | "results">(
    "compose",
  );
  // The vectorize CAD editor is a full editing surface and lives at its own
  // route now (/cad/[id]) — a finished digitization OPENS there instead of
  // squeezing into the studio's detail overlay/sidebar.
  const openGeneration = useCallback(
    (g: Generation) => {
      if (g.operation === "vectorize" && g.status === "done") {
        router.push(`/cad/${g.id}`);
        return;
      }
      setSelected(g);
    },
    [router],
  );
  const [error, setError] = useState<string | null>(null);
  const [gpuBusy, setGpuBusy] = useState(false);
  const pollRef = useRef<ReturnType<typeof setInterval> | null>(null);

  const load = useCallback(async () => {
    try {
      const data = unwrapList<Generation>(await listGenerations());
      const queue = unwrapList<StudioJob>(
        await listStudioQueue({
          status: queueStatusFilter,
          kind: queueKindFilter,
          mine: queueMineOnly,
          limit: 120,
        }),
      );
      setItems(data);
      setJobs(queue);
      getStudioQueueStats()
        .then(setQueueStats)
        .catch(() => setQueueStats(null));
      setError(null);
      // Keep the open detail fresh.
      setSelected((cur) =>
        cur ? (data.find((g) => g.id === cur.id) ?? null) : cur,
      );
    } catch (e) {
      setError(String((e as Error).message || e));
    }
  }, [queueKindFilter, queueMineOnly, queueStatusFilter]);

  const onDelete = useCallback(
    async (g: Generation) => {
      try {
        await deleteGeneration(g.id);
        setSelected((cur) => (cur?.id === g.id ? null : cur));
        await load();
      } catch (e) {
        setError(String((e as Error).message || e));
      }
    },
    [load],
  );

  const onClearFailed = useCallback(async () => {
    try {
      await clearFailedGenerations();
      await load();
    } catch (e) {
      setError(String((e as Error).message || e));
    }
  }, [load]);

  const failedCount = items.filter((g) => g.status === "failed").length;
  const activeJobs = jobs.some((j) =>
    ["queued", "waiting_resource", "running", "cancel_requested"].includes(
      j.status,
    ),
  );

  useEffect(() => {
    void load();
  }, [load]);

  useEffect(() => {
    const url = `${getApiBaseUrl()}/api/studio/queue/events`;
    let source: EventSource | null = null;
    try {
      source = new EventSource(url, { withCredentials: true });
      source.addEventListener("queue", () => void load());
      source.addEventListener("error", () => {
        source?.close();
        source = null;
      });
    } catch {
      source = null;
    }
    return () => {
      source?.close();
    };
  }, [load]);

  // Poll while any generation is still running.
  useEffect(() => {
    const pending = items.some(
      (g) => g.status === "queued" || g.status === "running",
    );
    if ((pending || activeJobs) && !pollRef.current) {
      pollRef.current = setInterval(load, 2500);
    } else if (!pending && !activeJobs && pollRef.current) {
      clearInterval(pollRef.current);
      pollRef.current = null;
    }
    return () => {
      if (pollRef.current) {
        clearInterval(pollRef.current);
        pollRef.current = null;
      }
    };
  }, [items, activeJobs, load]);

  // GPU-lock banner: LoRA training makes local ComfyUI/Ollama unavailable
  // for every studio user, not just the run's owner.
  useEffect(() => {
    let alive = true;
    const check = () =>
      gpuStatus()
        .then((s) => alive && setGpuBusy(!!s.training_lock))
        .catch(() => undefined);
    void check();
    const id = setInterval(check, 30000);
    return () => {
      alive = false;
      clearInterval(id);
    };
  }, []);

  // Deep-link from a push notification: /studio?id=...
  useEffect(() => {
    const params = new URLSearchParams(window.location.search);
    const jobId = params.get("job");
    if (jobId) {
      getStudioJob(jobId)
        .then((job) => {
          if (job.generation_id) return getGeneration(job.generation_id);
          setTab("queue");
          return null;
        })
        .then((g) => {
          if (g) {
            setMobilePane("results");
            setSelected(g);
          }
        })
        .catch(() => undefined);
      return;
    }
    const id = params.get("id");
    if (id) {
      getGeneration(id)
        .then((g) => {
          setMobilePane("results");
          setSelected(g);
        })
        .catch(() => undefined);
    }
  }, []);

  const activeCount = jobs.filter((j) =>
    ["queued", "waiting_resource", "running", "cancel_requested"].includes(
      j.status,
    ),
  ).length;
  const pendingGens = items.filter(
    (g) => g.status === "queued" || g.status === "running",
  ).length;
  const mobileActiveCount = Math.max(activeCount, pendingGens);

  return (
    <div className="flex flex-col h-full min-w-0 max-w-full overflow-x-hidden">
      <div className="px-3 sm:px-6 py-2.5 sm:py-4 border-b border-white/10 bg-zinc-900/60 flex flex-col gap-2 sm:flex-row sm:items-center sm:justify-between min-w-0">
        <div className="min-w-0">
          <div className="flex items-center gap-2 min-w-0">
            <h1 className="text-base sm:text-xl font-semibold text-white truncate">
              {t("title")}
            </h1>
            <HelpTooltip
              compact
              title={t("help_title")}
              description={t("help_description")}
              bullets={[t("help_tip_1"), t("help_tip_2")]}
              articleId="studio-lora"
            />
          </div>
          <p className="text-xs text-zinc-400 hidden sm:block">
            {t("subtitle")}
          </p>
        </div>
        <div className="flex gap-1 overflow-x-auto -mx-3 px-3 sm:mx-0 sm:px-0 min-w-0">
          <button
            onClick={() => setTab("studio")}
            className={`shrink-0 px-2.5 py-1 sm:px-3 sm:py-1.5 rounded text-xs sm:text-sm ${
              tab === "studio"
                ? "bg-white/10 text-white"
                : "text-zinc-400 hover:text-white"
            }`}
          >
            {t("tab_studio")}
          </button>
          <button
            onClick={() => setTab("queue")}
            className={`shrink-0 px-2.5 py-1 sm:px-3 sm:py-1.5 rounded text-xs sm:text-sm ${
              tab === "queue"
                ? "bg-white/10 text-white"
                : "text-zinc-400 hover:text-white"
            }`}
          >
            {t("tab_queue")}
          </button>
          <button
            onClick={() => setTab("workflows")}
            className={`shrink-0 px-2.5 py-1 sm:px-3 sm:py-1.5 rounded text-xs sm:text-sm ${
              tab === "workflows"
                ? "bg-white/10 text-white"
                : "text-zinc-400 hover:text-white"
            }`}
          >
            {t("tab_workflows")}
          </button>
          <button
            onClick={() => setTab("lora")}
            className={`shrink-0 px-2.5 py-1 sm:px-3 sm:py-1.5 rounded text-xs sm:text-sm ${
              tab === "lora"
                ? "bg-white/10 text-white"
                : "text-zinc-400 hover:text-white"
            }`}
          >
            {t("tab_lora")}
          </button>
          <a
            href="/settings/comfyui"
            className="shrink-0 px-2.5 py-1 sm:px-3 sm:py-1.5 rounded text-xs sm:text-sm text-zinc-400 hover:text-white"
          >
            {t("tab_settings")}
          </a>
        </div>
      </div>

      {gpuBusy && (
        <div className="mx-3 sm:mx-6 mt-2.5 text-xs text-amber-300 bg-amber-500/10 rounded p-2 break-words">
          GPU занят обучением LoRA — локальные ИИ-функции (генерация, правка,
          очистка) временно недоступны. Облачные маршруты работают.
        </div>
      )}

      {error && (
        <div className="mx-3 sm:mx-6 mt-2.5 text-xs text-red-400 bg-red-500/10 rounded p-2 break-words">
          {error}
        </div>
      )}

      {tab === "queue" ? (
        <div className="flex-1 min-w-0 overflow-y-auto overflow-x-hidden p-3 sm:p-4">
          <div className="mx-auto max-w-3xl min-w-0">
            <StudioQueuePanel
              jobs={jobs}
              stats={queueStats}
              filterStatus={queueStatusFilter}
              filterKind={queueKindFilter}
              onlyMine={queueMineOnly}
              isOperator={!!queueStats}
              onFilterChange={(next) => {
                setQueueStatusFilter(next.status ?? "");
                setQueueKindFilter(next.kind ?? "");
                setQueueMineOnly(!!next.mine);
              }}
              onChanged={load}
              onOpenGeneration={(id) => {
                getGeneration(id)
                  .then(openGeneration)
                  .catch(() => undefined);
              }}
            />
          </div>
          {selected && (
            <div className="fixed inset-0 z-[92] overflow-y-auto overflow-x-hidden bg-zinc-950/98 px-3 pb-[max(1rem,env(safe-area-inset-bottom))] pt-[max(0.75rem,env(safe-area-inset-top))] xl:left-auto xl:w-[420px] xl:border-l xl:border-white/10 xl:p-4">
              <GenerationDetail
                gen={selected}
                onChanged={load}
                onClose={() => setSelected(null)}
              />
            </div>
          )}
        </div>
      ) : tab === "workflows" ? (
        <div className="flex-1 min-h-0 min-w-0 overflow-hidden">
          <WorkflowPanel />
        </div>
      ) : tab === "lora" ? (
        <div className="flex-1 min-h-0 min-w-0 overflow-y-auto overflow-x-hidden">
          <LoraTrainingPanel />
        </div>
      ) : (
        <div className="flex flex-1 flex-col min-h-0 min-w-0">
          {/* Mobile 1-tap switcher between Composer ("Параметры") and Gallery
              ("Результаты") so users never have to scroll 2000px to see output. */}
          <div className="lg:hidden px-3 pt-2.5 pb-1 shrink-0">
            <div className="grid grid-cols-2 gap-1 rounded-lg bg-white/5 p-1">
              <button
                type="button"
                onClick={() => setMobilePane("compose")}
                className={`px-2.5 py-1.5 rounded-md text-xs font-medium transition ${
                  mobilePane === "compose"
                    ? "bg-sky-600 text-white"
                    : "text-zinc-300 hover:bg-white/10"
                }`}
              >
                {t("mobile_tab_compose")}
              </button>
              <button
                type="button"
                onClick={() => setMobilePane("results")}
                className={`flex items-center justify-center gap-1.5 px-2.5 py-1.5 rounded-md text-xs font-medium transition ${
                  mobilePane === "results"
                    ? "bg-sky-600 text-white"
                    : "text-zinc-300 hover:bg-white/10"
                }`}
              >
                {mobileActiveCount > 0 && (
                  <span className="h-2 w-2 rounded-full bg-emerald-400 animate-pulse shrink-0" />
                )}
                <span>{t("mobile_tab_results")}</span>
                <span className="rounded-full bg-black/25 px-1.5 py-0.5 text-[10px] leading-none">
                  {items.length}
                </span>
              </button>
            </div>
          </div>

          <div className="flex-1 min-h-0 min-w-0 overflow-y-auto overflow-x-hidden lg:overflow-hidden grid grid-cols-1 lg:grid-cols-[360px_minmax(0,1fr)]">
            <div
              className={`${
                mobilePane === "compose" ? "block" : "hidden"
              } lg:block min-w-0 max-w-full border-b lg:border-b-0 lg:border-r border-white/10 lg:overflow-y-auto p-3 sm:p-4`}
            >
              <StudioComposer
                onSubmitted={() => {
                  if (
                    typeof window !== "undefined" &&
                    window.innerWidth < 1024
                  ) {
                    setMobilePane("results");
                  }
                  void load();
                }}
                generatedSources={items.filter(
                  (g) => g.status === "done" && g.has_result,
                )}
              />
            </div>
            <div
              className={`${
                mobilePane === "results" ? "grid" : "hidden"
              } lg:grid min-w-0 max-w-full lg:overflow-y-auto p-3 sm:p-4 grid-cols-1 2xl:grid-cols-[minmax(0,1fr)_400px] gap-4 content-start`}
            >
              <div className="min-w-0 max-w-full">
                {mobileActiveCount > 0 && (
                  <div className="lg:hidden mb-2.5 flex items-center justify-between gap-2 rounded-lg border border-sky-500/30 bg-sky-500/10 px-3 py-2 text-xs text-sky-200">
                    <span className="flex items-center gap-2 min-w-0 truncate">
                      <span className="h-2 w-2 shrink-0 rounded-full bg-sky-400 animate-pulse" />
                      {t("mobile_queue_active", { count: mobileActiveCount })}
                    </span>
                    <button
                      type="button"
                      onClick={() => setTab("queue")}
                      className="shrink-0 rounded bg-sky-500/20 px-2 py-1 text-[11px] font-medium text-sky-100 hover:bg-sky-500/30"
                    >
                      {t("mobile_open_queue")}
                    </button>
                  </div>
                )}
                <div className="hidden lg:block mb-4">
                  <StudioQueuePanel
                    jobs={jobs}
                    stats={queueStats}
                    filterStatus={queueStatusFilter}
                    filterKind={queueKindFilter}
                    onlyMine={queueMineOnly}
                    isOperator={!!queueStats}
                    onFilterChange={(next) => {
                      setQueueStatusFilter(next.status ?? "");
                      setQueueKindFilter(next.kind ?? "");
                      setQueueMineOnly(!!next.mine);
                    }}
                    onChanged={load}
                    onOpenGeneration={(id) => {
                      getGeneration(id)
                        .then((g) => setSelected(g))
                        .catch(() => undefined);
                    }}
                  />
                </div>
                {failedCount > 0 && (
                  <div className="flex justify-end mb-2">
                    <button
                      onClick={onClearFailed}
                      className="text-xs text-red-300 hover:text-red-200"
                    >
                      Очистить ошибочные ({failedCount})
                    </button>
                  </div>
                )}
                <GenerationGallery
                  items={items}
                  selectedId={selected?.id ?? null}
                  onSelect={openGeneration}
                  onDelete={onDelete}
                />
                {items.length === 0 && (
                  <div className="lg:hidden mt-3 flex justify-center">
                    <button
                      type="button"
                      onClick={() => setMobilePane("compose")}
                      className="rounded-lg bg-sky-600 px-3.5 py-2 text-xs font-medium text-white hover:bg-sky-500"
                    >
                      {t("mobile_empty_cta")}
                    </button>
                  </div>
                )}
              </div>
              {selected && (
                // Mobile & medium desktop: a full-screen overlay so the actions
                // (open/save/share/accept/iterate) are never cramped when the side
                // panels are open. Wide desktop (2xl): the inline side panel.
                <div className="fixed inset-0 z-[92] overflow-y-auto overflow-x-hidden bg-zinc-950/98 px-3 pb-[max(1rem,env(safe-area-inset-bottom))] pt-[max(0.75rem,env(safe-area-inset-top))] 2xl:static 2xl:z-auto 2xl:overflow-visible 2xl:rounded-lg 2xl:border 2xl:border-white/10 2xl:bg-zinc-900/40 2xl:p-4 2xl:h-fit">
                  <GenerationDetail
                    gen={selected}
                    onChanged={load}
                    onClose={() => setSelected(null)}
                  />
                </div>
              )}
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
