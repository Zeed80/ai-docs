"use client";

import { useCallback, useEffect, useState } from "react";
import { getApiBaseUrl } from "@/lib/api-base";
import { mutFetch } from "@/lib/auth";
import { tz } from "@/lib/user-time";
import { asList, SectionCard } from "@/components/settings/settings-ui";
import type {
  AgentControlPlaneStatus,
  AgentCron,
  AgentRuntimeStatus,
  AgentTask,
  AgentTeam,
  CapabilityProposal,
  LearningRule,
  MemoryFact,
  MemoryPromotionEvaluation,
} from "@/components/settings/settings-types";

const API = getApiBaseUrl();

const DONE_TASK_STATUSES = [
  "completed",
  "failed",
  "rejected",
  "stopped",
  "done",
];

const DONE_CAPABILITY_STATUSES = ["promoted", "rejected", "rolled_back"];

const CAPABILITY_STATUS_COLOR: Record<string, string> = {
  draft: "text-slate-400 bg-slate-800",
  sandbox_ready: "text-blue-300 bg-blue-900/50",
  approved: "text-emerald-300 bg-emerald-950",
  promoted: "text-violet-300 bg-violet-950",
  rejected: "text-red-400 bg-red-950",
};

export function AgentControlPlanePanel({
  controlPlane,
  onRefreshControlPlane,
}: {
  controlPlane: AgentControlPlaneStatus | null;
  onRefreshControlPlane: () => Promise<void>;
}) {
  const [agentRuntime, setAgentRuntime] = useState<AgentRuntimeStatus | null>(
    null,
  );
  const [capabilityProposals, setCapabilityProposals] = useState<
    CapabilityProposal[]
  >([]);
  const [agentTasks, setAgentTasks] = useState<AgentTask[]>([]);
  const [agentTeams, setAgentTeams] = useState<AgentTeam[]>([]);
  const [agentCrons, setAgentCrons] = useState<AgentCron[]>([]);
  const [memoryPromotions, setMemoryPromotions] = useState<MemoryFact[]>([]);
  const [memoryPromotionEvaluations, setMemoryPromotionEvaluations] = useState<
    Record<string, MemoryPromotionEvaluation>
  >({});
  const [webSources, setWebSources] = useState<MemoryFact[]>([]);
  const [learningRules, setLearningRules] = useState<LearningRule[]>([]);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const loadRuntime = useCallback(async () => {
    try {
      const r = await fetch(`${API}/api/agent/runtime/status`);
      const data = await r.json();
      setAgentRuntime(
        r.ok && data?.counters && data?.models && data?.memory ? data : null,
      );
    } catch {
      setAgentRuntime(null);
    }
  }, []);

  const loadCapabilityProposals = useCallback(async () => {
    try {
      const r = await fetch(`${API}/api/agent/capabilities`);
      const data = await r.json();
      setCapabilityProposals(asList(data));
    } catch {
      setCapabilityProposals([]);
    }
  }, []);

  const loadWorkRegistry = useCallback(async () => {
    try {
      const [tasksR, teamsR, cronsR, promotionsR, sourcesR, learningRulesR] =
        await Promise.all([
          fetch(`${API}/api/agent/tasks`),
          fetch(`${API}/api/agent/teams`),
          fetch(`${API}/api/agent/cron`),
          fetch(`${API}/api/memory/promotions?status=pending`),
          fetch(`${API}/api/memory/sources?status=proposed`),
          fetch(`${API}/api/technology/learning-rules?status=proposed`),
        ]);
      setAgentTasks(tasksR.ok ? asList(await tasksR.json()) : []);
      setAgentTeams(teamsR.ok ? asList(await teamsR.json()) : []);
      setAgentCrons(cronsR.ok ? asList(await cronsR.json()) : []);
      setMemoryPromotions(
        promotionsR.ok ? asList(await promotionsR.json()) : [],
      );
      setWebSources(sourcesR.ok ? asList(await sourcesR.json()) : []);
      const learningPayload = learningRulesR.ok
        ? await learningRulesR.json()
        : { items: [] };
      setLearningRules(asList(learningPayload?.items));
    } catch {
      // Keep previous state on transient error
    }
  }, []);

  useEffect(() => {
    void Promise.all([
      loadRuntime(),
      loadCapabilityProposals(),
      loadWorkRegistry(),
    ]);
  }, [loadRuntime, loadCapabilityProposals, loadWorkRegistry]);

  async function toggleCron(cronId: string, enable: boolean) {
    setBusy(true);
    setError(null);
    try {
      await mutFetch(`${API}/api/agent/cron/${cronId}`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ enabled: enable }),
      });
      await loadWorkRegistry();
    } catch (e) {
      setError(
        e instanceof Error ? e.message : "Не удалось обновить расписание",
      );
    } finally {
      setBusy(false);
    }
  }

  async function decideAgentTask(taskId: string, approved: boolean) {
    setBusy(true);
    setError(null);
    try {
      const response = await mutFetch(
        `${API}/api/agent/tasks/${taskId}/decide`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ approved, decided_by: "user" }),
        },
      );
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      await Promise.all([onRefreshControlPlane(), loadWorkRegistry()]);
    } catch (e) {
      setError(
        e instanceof Error ? e.message : "Не удалось принять решение по задаче",
      );
    } finally {
      setBusy(false);
    }
  }

  async function runAgentTask(taskId: string) {
    setBusy(true);
    setError(null);
    try {
      const response = await mutFetch(`${API}/api/agent/tasks/${taskId}/run`, {
        method: "POST",
      });
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      await Promise.all([
        onRefreshControlPlane(),
        loadRuntime(),
        loadWorkRegistry(),
      ]);
    } catch (e) {
      setError(
        e instanceof Error ? e.message : "Не удалось запустить задачу",
      );
    } finally {
      setBusy(false);
    }
  }

  async function evaluateMemoryPromotion(factId: string) {
    setBusy(true);
    setError(null);
    try {
      const response = await fetch(
        `${API}/api/memory/promotions/${factId}/evaluate`,
      );
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      const evaluation = await response.json();
      setMemoryPromotionEvaluations((prev) => ({
        ...prev,
        [factId]: evaluation,
      }));
    } catch (e) {
      setError(
        e instanceof Error ? e.message : "Не удалось проверить факт памяти",
      );
    } finally {
      setBusy(false);
    }
  }

  async function decideMemoryPromotion(factId: string, approved: boolean) {
    setBusy(true);
    setError(null);
    try {
      const response = await mutFetch(
        `${API}/api/memory/promotions/${factId}/decide`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ approved, decided_by: "user" }),
        },
      );
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      await Promise.all([
        onRefreshControlPlane(),
        loadRuntime(),
        loadWorkRegistry(),
      ]);
    } catch (e) {
      setError(
        e instanceof Error ? e.message : "Не удалось обновить память",
      );
    } finally {
      setBusy(false);
    }
  }

  async function decideWebSource(sourceId: string, approved: boolean) {
    setBusy(true);
    setError(null);
    try {
      const response = await mutFetch(
        `${API}/api/memory/sources/${sourceId}/decide`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ approved, decided_by: "user" }),
        },
      );
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      await Promise.all([
        onRefreshControlPlane(),
        loadRuntime(),
        loadWorkRegistry(),
      ]);
    } catch (e) {
      setError(
        e instanceof Error ? e.message : "Не удалось обновить источник",
      );
    } finally {
      setBusy(false);
    }
  }

  async function decideLearningRule(ruleId: string, approved: boolean) {
    setBusy(true);
    setError(null);
    try {
      const response = approved
        ? await mutFetch(
            `${API}/api/technology/learning-rules/${ruleId}/activate`,
            {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({ activated_by: "user" }),
            },
          )
        : await mutFetch(
            `${API}/api/technology/learning-rules/${ruleId}/reject`,
            {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({ rejected_by: "user" }),
            },
          );
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      await Promise.all([
        onRefreshControlPlane(),
        loadRuntime(),
        loadWorkRegistry(),
      ]);
    } catch (e) {
      setError(
        e instanceof Error
          ? e.message
          : "Не удалось обновить правило обучения",
      );
    } finally {
      setBusy(false);
    }
  }

  const activeTasks = agentTasks.filter(
    (t) => !DONE_TASK_STATUSES.includes(t.status ?? ""),
  );
  const openCapabilities = capabilityProposals.filter(
    (p) => !DONE_CAPABILITY_STATUSES.includes(p.status),
  );
  const doneCapabilities = capabilityProposals.filter((p) =>
    DONE_CAPABILITY_STATUSES.includes(p.status),
  );

  const activeQueuesCount =
    activeTasks.length +
    memoryPromotions.length +
    webSources.length +
    learningRules.length +
    openCapabilities.length;

  const activeCrons = agentCrons.filter((c) => c.enabled).length;

  return (
    <SectionCard
      title="Очереди, расписание и статус"
      subtitle="Активные задачи и предложения агента появляются сразу; статистика за 24 ч и пустые очереди свёрнуты."
    >
      <div className="space-y-4">
        {error && (
          <div
            role="alert"
            className="rounded-md border border-red-800/60 bg-red-950/30 px-3 py-2 text-xs text-red-200"
          >
            {error}
          </div>
        )}

        {/* Active tasks */}
        {activeTasks.length > 0 && (
          <div className="rounded-md border border-slate-700 bg-slate-900/50 p-3 text-xs">
            <div className="flex items-center justify-between">
              <span className="font-medium text-slate-100">Задачи агента</span>
              <span className="rounded bg-slate-800 px-1.5 py-0.5 text-slate-400">
                {activeTasks.length}
              </span>
            </div>
            <ul className="mt-2 space-y-1.5">
              {activeTasks.slice(0, 5).map((t) => (
                <li
                  key={t.id}
                  className="flex flex-wrap items-center gap-2 text-slate-300"
                >
                  <span
                    className={`h-1.5 w-1.5 rounded-full shrink-0 ${
                      t.status === "completed"
                        ? "bg-green-500"
                        : t.status === "failed"
                          ? "bg-red-500"
                          : "bg-yellow-500"
                    }`}
                  />
                  <span className="min-w-0 flex-1 truncate">{t.objective}</span>
                  <span className="shrink-0 text-slate-400">{t.role}</span>
                  {t.status === "proposed" && (
                    <span className="flex items-center gap-1.5 shrink-0">
                      <button
                        type="button"
                        disabled={busy}
                        onClick={() => void decideAgentTask(t.id, true)}
                        className="rounded bg-emerald-900/40 px-1.5 py-0.5 text-[10px] text-emerald-300 hover:bg-emerald-900/60 disabled:opacity-50"
                      >
                        Разрешить
                      </button>
                      <button
                        type="button"
                        disabled={busy}
                        onClick={() => void decideAgentTask(t.id, false)}
                        className="rounded bg-slate-800 px-1.5 py-0.5 text-[10px] text-slate-300 hover:bg-slate-700 disabled:opacity-50"
                      >
                        Отклонить
                      </button>
                    </span>
                  )}
                  {t.status === "created" && (
                    <button
                      type="button"
                      disabled={busy}
                      onClick={() => void runAgentTask(t.id)}
                      className="rounded bg-blue-900/40 px-1.5 py-0.5 text-[10px] text-blue-300 hover:bg-blue-900/60 disabled:opacity-50"
                    >
                      Запуск
                    </button>
                  )}
                </li>
              ))}
              {activeTasks.length > 5 && (
                <li className="text-slate-400">
                  …ещё {activeTasks.length - 5}
                </li>
              )}
            </ul>
          </div>
        )}

        {/* Pending review queues */}
        {(memoryPromotions.length > 0 ||
          webSources.length > 0 ||
          learningRules.length > 0) && (
          <div className="grid grid-cols-1 gap-3 lg:grid-cols-3">
            {memoryPromotions.length > 0 && (
              <div className="rounded-md border border-emerald-800/50 bg-emerald-950/20 p-3 text-xs">
                <div className="flex items-center justify-between">
                  <span className="text-sm font-medium text-emerald-200">
                    Memory promotions
                  </span>
                  <span className="rounded bg-emerald-900/50 px-1.5 py-0.5 text-emerald-200">
                    {memoryPromotions.length} ожидают
                  </span>
                </div>
                <div className="mt-2 space-y-2">
                  {memoryPromotions.slice(0, 5).map((fact) => {
                    const evaluation = memoryPromotionEvaluations[fact.id];
                    return (
                      <div
                        key={fact.id}
                        className="rounded border border-emerald-900/60 bg-slate-950/40 p-3"
                      >
                        <div className="flex flex-wrap items-start justify-between gap-2">
                          <div className="min-w-0">
                            <div className="truncate font-medium text-emerald-100">
                              {fact.title}
                            </div>
                            <div className="mt-1 line-clamp-2 text-slate-400">
                              {fact.summary}
                            </div>
                            {evaluation && (
                              <div
                                className={`mt-2 inline-flex rounded px-1.5 py-0.5 ${
                                  evaluation.passed
                                    ? "bg-emerald-900/50 text-emerald-200"
                                    : "bg-red-950 text-red-300"
                                }`}
                              >
                                {evaluation.passed
                                  ? "checks passed"
                                  : evaluation.diagnostics.join(", ")}
                              </div>
                            )}
                          </div>
                          <div className="flex flex-wrap justify-end gap-1.5">
                            <button
                              type="button"
                              disabled={busy}
                              onClick={() =>
                                void evaluateMemoryPromotion(fact.id)
                              }
                              className="rounded bg-slate-800 px-2 py-1 text-xs text-slate-200 hover:bg-slate-700 disabled:opacity-50"
                            >
                              Проверить
                            </button>
                            <button
                              type="button"
                              disabled={busy}
                              onClick={() =>
                                void decideMemoryPromotion(fact.id, true)
                              }
                              className="rounded bg-emerald-700 px-2 py-1 text-xs text-white hover:bg-emerald-600 disabled:opacity-50"
                            >
                              Разрешить
                            </button>
                            <button
                              type="button"
                              disabled={busy}
                              onClick={() =>
                                void decideMemoryPromotion(fact.id, false)
                              }
                              className="rounded bg-slate-700 px-2 py-1 text-xs text-slate-100 hover:bg-slate-600 disabled:opacity-50"
                            >
                              Отклонить
                            </button>
                          </div>
                        </div>
                      </div>
                    );
                  })}
                </div>
              </div>
            )}

            {webSources.length > 0 && (
              <div className="rounded-md border border-cyan-800/50 bg-cyan-950/20 p-3 text-xs">
                <div className="flex items-center justify-between">
                  <span className="text-sm font-medium text-cyan-200">
                    Web sources
                  </span>
                  <span className="rounded bg-cyan-900/50 px-1.5 py-0.5 text-cyan-200">
                    {webSources.length} ожидают
                  </span>
                </div>
                <div className="mt-2 space-y-2">
                  {webSources.slice(0, 5).map((source) => {
                    const url = String(source.metadata?.url ?? "");
                    const sourceType = String(
                      source.metadata?.source_type ?? "source",
                    );
                    return (
                      <div
                        key={source.id}
                        className="rounded border border-cyan-900/60 bg-slate-950/40 p-3"
                      >
                        <div className="flex flex-wrap items-start justify-between gap-2">
                          <div className="min-w-0">
                            <div className="flex flex-wrap items-center gap-2">
                              <span className="truncate font-medium text-cyan-100">
                                {source.title}
                              </span>
                              <span className="rounded bg-cyan-900/50 px-1.5 py-0.5 text-cyan-200">
                                {sourceType}
                              </span>
                            </div>
                            <div className="mt-1 truncate text-slate-400">
                              {url || source.summary}
                            </div>
                          </div>
                          <div className="flex flex-wrap justify-end gap-1.5">
                            <button
                              type="button"
                              disabled={busy}
                              onClick={() =>
                                void decideWebSource(source.id, true)
                              }
                              className="rounded bg-emerald-700 px-2 py-1 text-xs text-white hover:bg-emerald-600 disabled:opacity-50"
                            >
                              Разрешить
                            </button>
                            <button
                              type="button"
                              disabled={busy}
                              onClick={() =>
                                void decideWebSource(source.id, false)
                              }
                              className="rounded bg-slate-700 px-2 py-1 text-xs text-slate-100 hover:bg-slate-600 disabled:opacity-50"
                            >
                              Отклонить
                            </button>
                          </div>
                        </div>
                      </div>
                    );
                  })}
                </div>
              </div>
            )}

            {learningRules.length > 0 && (
              <div className="rounded-md border border-violet-800/50 bg-violet-950/20 p-3 text-xs">
                <div className="flex items-center justify-between">
                  <span className="text-sm font-medium text-violet-200">
                    Learning rules
                  </span>
                  <span className="rounded bg-violet-900/50 px-1.5 py-0.5 text-violet-200">
                    {learningRules.length} ожидают
                  </span>
                </div>
                <div className="mt-2 space-y-2">
                  {learningRules.slice(0, 5).map((rule) => (
                    <div
                      key={rule.id}
                      className="rounded border border-violet-900/60 bg-slate-950/40 p-3"
                    >
                      <div className="flex flex-wrap items-start justify-between gap-2">
                        <div className="min-w-0">
                          <div className="flex flex-wrap items-center gap-2">
                            <span className="truncate font-medium text-violet-100">
                              {rule.field_name}
                            </span>
                            <span className="rounded bg-violet-900/50 px-1.5 py-0.5 text-violet-200">
                              {rule.rule_type}
                            </span>
                          </div>
                          <div className="mt-1 line-clamp-2 text-slate-400">
                            {rule.replacement_value ||
                              rule.match_old_value ||
                              rule.entity_type}
                          </div>
                          <div className="mt-1 text-slate-400">
                            confidence {rule.confidence} · {rule.occurrences}{" "}
                            cases
                          </div>
                        </div>
                        <div className="flex flex-wrap justify-end gap-1.5">
                          <button
                            type="button"
                            disabled={busy}
                            onClick={() =>
                              void decideLearningRule(rule.id, true)
                            }
                            className="rounded bg-emerald-700 px-2 py-1 text-xs text-white hover:bg-emerald-600 disabled:opacity-50"
                          >
                            Активировать
                          </button>
                          <button
                            type="button"
                            disabled={busy}
                            onClick={() =>
                              void decideLearningRule(rule.id, false)
                            }
                            className="rounded bg-slate-700 px-2 py-1 text-xs text-slate-100 hover:bg-slate-600 disabled:opacity-50"
                          >
                            Отклонить
                          </button>
                        </div>
                      </div>
                    </div>
                  ))}
                </div>
              </div>
            )}
          </div>
        )}

        {/* E48: Read-only capability gap reports */}
        {openCapabilities.length > 0 && (
          <div className="rounded-md border border-blue-800/50 bg-blue-950/20 p-3">
            <div className="flex items-center justify-between">
              <span className="text-sm font-medium text-blue-200">
                Нехватка возможностей — отчёты агента
              </span>
              <span className="rounded bg-blue-900/50 px-1.5 py-0.5 text-xs text-blue-300">
                {openCapabilities.length}
              </span>
            </div>
            <p className="mt-1 text-xs text-slate-400">
              Только для чтения. Генерация инструментов агентом снята (E48):
              недостающее делает разработчик обычным выпуском, разовая работа с
              кодом идёт шагом-скриптом рабочего заказа.
            </p>
            <div className="mt-2 space-y-2">
              {openCapabilities.slice(0, 5).map((proposal) => (
                <div
                  key={proposal.id}
                  className="rounded border border-blue-900/60 bg-slate-950/40 p-3 text-xs"
                >
                  <div className="flex flex-wrap items-center gap-1.5">
                    <span className="font-medium text-blue-100">
                      {proposal.title}
                    </span>
                    <span
                      className={`rounded px-1.5 py-0.5 text-[10px] ${
                        CAPABILITY_STATUS_COLOR[proposal.status] ??
                        "text-slate-400 bg-slate-800"
                      }`}
                    >
                      {proposal.status}
                    </span>
                    <span className="rounded bg-slate-800 px-1.5 py-0.5 text-[10px] text-slate-300">
                      {proposal.risk_level}
                    </span>
                  </div>
                  <div className="mt-1 line-clamp-2 text-slate-400">
                    {proposal.missing_capability}
                  </div>
                </div>
              ))}
            </div>
          </div>
        )}

        {/* Collapsible telemetry, cron schedule, teams and history */}
        <details className="rounded-md border border-slate-700/80 bg-slate-900/40">
          <summary className="flex flex-wrap items-center justify-between gap-2 cursor-pointer px-3 py-2.5 text-xs text-slate-300 select-none">
            <span>
              {activeQueuesCount === 0
                ? "Очереди пусты · "
                : `Требуют внимания: ${activeQueuesCount} · `}
              Расписание: {activeCrons}/{agentCrons.length}
              {agentRuntime
                ? ` · LLM 24ч: ${agentRuntime.counters.llm_calls_24h} · Ошибок 24ч: ${agentRuntime.counters.errors_24h}`
                : ""}
            </span>
            <span className="text-slate-400">Сводка 24 ч и расписание ▾</span>
          </summary>

          <div className="space-y-3 border-t border-slate-700/60 p-3 text-xs">
            {/* Runtime & Control Plane counters */}
            <div className="grid grid-cols-1 gap-3 lg:grid-cols-3">
              {controlPlane && (
                <div className="rounded-md border border-slate-700 bg-slate-900/50 p-3">
                  <div className="font-medium text-slate-100">Control Plane</div>
                  <div className="mt-2 grid grid-cols-2 gap-1 text-slate-400">
                    <div>Задачи: {controlPlane.tasks_open}</div>
                    <div>Предложено: {controlPlane.tasks_proposed ?? 0}</div>
                    <div>В работе: {controlPlane.tasks_running ?? 0}</div>
                    <div>
                      Плагины: {controlPlane.plugins_enabled}/
                      {controlPlane.plugins_total}
                    </div>
                    <div>Факты памяти: {controlPlane.memory_facts_total}</div>
                    <div>
                      На проверке: {controlPlane.memory_promotions_pending ?? 0}
                    </div>
                  </div>
                </div>
              )}

              {agentRuntime && (
                <div className="rounded-md border border-slate-700 bg-slate-900/50 p-3">
                  <div className="font-medium text-slate-100">
                    Agent runtime (24 ч)
                  </div>
                  <div className="mt-2 grid grid-cols-2 gap-1 text-slate-400">
                    <div>LLM: {agentRuntime.counters.llm_calls_24h}</div>
                    <div>Tools: {agentRuntime.counters.tool_calls_24h}</div>
                    <div>Errors: {agentRuntime.counters.errors_24h}</div>
                    <div>
                      Avg: {agentRuntime.counters.avg_llm_duration_ms_24h ?? "—"} ms
                    </div>
                  </div>
                  {agentRuntime.counters.last_error && (
                    <div
                      className={`mt-2 line-clamp-2 rounded p-2 ${
                        agentRuntime.counters.errors_24h > 0
                          ? "bg-red-950/40 text-red-200"
                          : "bg-slate-800/60 text-slate-400"
                      }`}
                      title={agentRuntime.counters.last_error}
                    >
                      {agentRuntime.counters.errors_24h > 0
                        ? "Последняя ошибка: "
                        : "Последняя ошибка (старше 24 ч): "}
                      {agentRuntime.counters.last_error_at
                        ? `${new Date(
                            agentRuntime.counters.last_error_at,
                          ).toLocaleString("ru", { timeZone: tz() })} — `
                        : ""}
                      {agentRuntime.counters.last_error}
                    </div>
                  )}
                </div>
              )}

              {agentRuntime && (
                <div className="rounded-md border border-slate-700 bg-slate-900/50 p-3">
                  <div className="font-medium text-slate-100">Memory stack</div>
                  <div className="mt-2 grid grid-cols-2 gap-1 text-slate-400">
                    <div>
                      Episodic: {agentRuntime.memory.episodic_facts_total}
                    </div>
                    <div>Pinned: {agentRuntime.memory.pinned_facts_total}</div>
                    <div>Graph: {agentRuntime.memory.graph_nodes_total}</div>
                    <div>Chunks: {agentRuntime.memory.chunks_total}</div>
                    <div>
                      Embeddings: {agentRuntime.memory.embeddings_total}
                    </div>
                    <div>Qdrant: {agentRuntime.memory.qdrant_points ?? "—"}</div>
                  </div>
                </div>
              )}
            </div>

            {/* Cron & Teams */}
            <div className="grid grid-cols-1 gap-3 lg:grid-cols-2">
              <div className="rounded-md border border-slate-700 bg-slate-900/50 p-3">
                <div className="flex items-center justify-between">
                  <span className="font-medium text-slate-100">
                    Расписание (Cron)
                  </span>
                  <span className="rounded bg-slate-800 px-1.5 py-0.5 text-slate-400">
                    {activeCrons}/{agentCrons.length}
                  </span>
                </div>
                {agentCrons.length === 0 ? (
                  <div className="mt-2 text-slate-400">Задания не настроены</div>
                ) : (
                  <ul className="mt-2 space-y-1.5">
                    {agentCrons.map((c) => (
                      <li key={c.id} className="flex items-center gap-2">
                        <span
                          className={`h-1.5 w-1.5 rounded-full shrink-0 ${
                            c.enabled ? "bg-green-500" : "bg-slate-600"
                          }`}
                        />
                        <span className="truncate text-slate-300">
                          {c.description || c.prompt.slice(0, 40)}
                        </span>
                        <span className="ml-auto shrink-0 font-mono text-slate-400">
                          {c.schedule}
                        </span>
                        <button
                          type="button"
                          disabled={busy}
                          className={`rounded px-1.5 py-0.5 text-[10px] ${
                            c.enabled
                              ? "bg-red-900/40 text-red-300 hover:bg-red-900/60"
                              : "bg-green-900/40 text-green-300 hover:bg-green-900/60"
                          }`}
                          onClick={() => void toggleCron(c.id, !c.enabled)}
                        >
                          {c.enabled ? "Пауза" : "Запуск"}
                        </button>
                      </li>
                    ))}
                  </ul>
                )}
              </div>

              <div className="rounded-md border border-slate-700 bg-slate-900/50 p-3">
                <div className="flex items-center justify-between">
                  <span className="font-medium text-slate-100">
                    Команды агентов
                  </span>
                  <span className="rounded bg-slate-800 px-1.5 py-0.5 text-slate-400">
                    {agentTeams.length}
                  </span>
                </div>
                {agentTeams.length === 0 ? (
                  <div className="mt-2 text-slate-400">Команды не созданы</div>
                ) : (
                  <ul className="mt-2 space-y-1">
                    {agentTeams.map((t) => (
                      <li
                        key={t.id}
                        className="flex items-center gap-2 text-slate-300"
                      >
                        <span className="truncate">{t.name}</span>
                        {t.purpose && (
                          <span className="ml-auto shrink-0 truncate text-slate-400 max-w-[140px]">
                            {t.purpose}
                          </span>
                        )}
                      </li>
                    ))}
                  </ul>
                )}
              </div>
            </div>

            {doneCapabilities.length > 0 && (
              <div className="rounded-md border border-slate-700/50 bg-slate-900/30 p-2.5 text-slate-400">
                <span className="font-medium">История отчётов:</span>{" "}
                {doneCapabilities.slice(0, 3).map((p) => p.title).join(" · ")}
              </div>
            )}
          </div>
        </details>
      </div>
    </SectionCard>
  );
}
