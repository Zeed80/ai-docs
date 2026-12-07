"use client";

import { useCallback, useEffect, useState } from "react";
import { getApiBaseUrl } from "@/lib/api-base";
import { mutFetch } from "@/lib/auth";
import { useAgentConfigForm } from "@/components/settings/use-agent-config";
import {
  Field,
  SectionCard,
  SettingsPageHeader,
  StickySaveBar,
  asList,
  btnPrimary,
  btnSecondary,
  inputCls,
} from "@/components/settings/settings-ui";
import {
  GRAPH_INSIGHT_LABELS,
  GRAPH_INTERVAL_PRESETS,
  formatGraphDate,
  type EmbeddingProfile,
  type EmbeddingStats,
  type GraphAnalyticsSettingsState,
  type GraphInsight,
  type GraphStats,
} from "@/components/settings/settings-types";

const API = getApiBaseUrl();

export default function MemoryAndGraphSettingsPage() {
  const {
    agentConfig,
    setAgentConfig,
    isDirty,
    saving,
    saved,
    error,
    saveAgentConfig,
    resetAgentConfig,
  } = useAgentConfigForm();

  const [embeddingProfile, setEmbeddingProfile] =
    useState<EmbeddingProfile | null>(null);
  const [embeddingStats, setEmbeddingStats] = useState<EmbeddingStats | null>(
    null,
  );
  const [rebuildingEmbeddings, setRebuildingEmbeddings] = useState(false);
  const [indexingEmbeddings, setIndexingEmbeddings] = useState(false);
  const [rebuildMessage, setRebuildMessage] = useState<string | null>(null);

  const [graphStats, setGraphStats] = useState<GraphStats | null>(null);
  const [graphInsights, setGraphInsights] = useState<GraphInsight[]>([]);
  const [graphSettings, setGraphSettings] =
    useState<GraphAnalyticsSettingsState | null>(null);
  const [graphBusy, setGraphBusy] = useState<"rebuild" | "settings" | null>(
    null,
  );
  const [graphMessage, setGraphMessage] = useState<string | null>(null);

  const loadEmbeddingStats = useCallback(async () => {
    try {
      const r = await fetch(`${API}/api/memory/embeddings/stats`);
      setEmbeddingStats(r.ok ? await r.json() : null);
    } catch {
      setEmbeddingStats(null);
    }
  }, []);

  useEffect(() => {
    void (async () => {
      await Promise.all([
        fetch(`${API}/api/ai/embedding-profile`)
          .then((r) => (r.ok ? r.json() : null))
          .then(setEmbeddingProfile)
          .catch(() => setEmbeddingProfile(null)),
        loadEmbeddingStats(),
        fetch(`${API}/api/admin/graph/stats`)
          .then((r) => (r.ok ? r.json() : null))
          .then(setGraphStats)
          .catch(() => setGraphStats(null)),
        fetch(`${API}/api/admin/graph/insights`)
          .then((r) => (r.ok ? r.json() : []))
          .then((d) => setGraphInsights(asList(d)))
          .catch(() => setGraphInsights([])),
        fetch(`${API}/api/admin/graph/settings`)
          .then((r) => (r.ok ? r.json() : null))
          .then(setGraphSettings)
          .catch(() => setGraphSettings(null)),
      ]);
    })();
  }, [loadEmbeddingStats]);

  async function handleRebuildEmbeddings() {
    setRebuildingEmbeddings(true);
    setRebuildMessage(null);
    try {
      const r = await mutFetch(`${API}/api/memory/embeddings/rebuild-active`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          content_types: ["document_chunk", "evidence_span"],
          limit: 1000,
          mark_stale_existing: true,
        }),
      });
      const data = await r.json();
      setRebuildMessage(
        `Создано записей: ${data.created}; stale: ${data.stale_marked}`,
      );
      await loadEmbeddingStats();
    } catch {
      setRebuildMessage("Не удалось подготовить переиндексацию");
    } finally {
      setRebuildingEmbeddings(false);
    }
  }

  async function handleIndexEmbeddings() {
    setIndexingEmbeddings(true);
    setRebuildMessage(null);
    try {
      const r = await mutFetch(`${API}/api/memory/embeddings/index-active`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ statuses: ["queued", "stale"], limit: 100 }),
      });
      const data = await r.json();
      setRebuildMessage(
        `Qdrant: indexed ${data.indexed}; failed ${data.failed}`,
      );
      await loadEmbeddingStats();
    } catch {
      setRebuildMessage("Не удалось индексировать embeddings в Qdrant");
    } finally {
      setIndexingEmbeddings(false);
    }
  }

  async function handleRebuildGraph() {
    setGraphBusy("rebuild");
    setGraphMessage(null);
    try {
      const r = await mutFetch(`${API}/api/admin/graph/rebuild`, {
        method: "POST",
      });
      if (!r.ok) throw new Error(`HTTP ${r.status}`);
      const res = await r.json();
      setGraphMessage(
        `Пересборка графа запущена в фоне (задача ${res.task_id}). Обновите страницу через пару минут.`,
      );
    } catch {
      setGraphMessage("Не удалось запустить пересборку графа");
    } finally {
      setGraphBusy(null);
    }
  }

  async function handleSaveGraphSettings(next: GraphAnalyticsSettingsState) {
    setGraphBusy("settings");
    setGraphMessage(null);
    try {
      const r = await mutFetch(`${API}/api/admin/graph/settings`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(next),
      });
      if (!r.ok) throw new Error(`HTTP ${r.status}`);
      setGraphSettings(await r.json());
      setGraphMessage("Настройки графовой аналитики сохранены.");
    } catch {
      setGraphMessage("Не удалось сохранить настройки графовой аналитики");
    } finally {
      setGraphBusy(null);
    }
  }

  return (
    <div className="max-w-4xl space-y-6">
      <SettingsPageHeader
        title="Память и граф знаний"
        subtitle="Долговременный контекст диалога, векторный индекс Qdrant и фоновая аналитика графа связей."
      />

      {/* Dialog memory */}
      {agentConfig && (
        <SectionCard
          title="Память диалога"
          subtitle="Агент автоматически использует гибридный поиск по SQL, Qdrant, графу связей и истории чата."
        >
          <div className="space-y-4">
            <label className="flex items-center gap-2 text-sm text-slate-200 cursor-pointer">
              <input
                type="checkbox"
                checked={agentConfig.memory_enabled}
                onChange={(e) =>
                  setAgentConfig({
                    ...agentConfig,
                    memory_enabled: e.target.checked,
                  })
                }
              />
              Подключать память к каждому запросу
            </label>

            <Field
              label="Макс. сообщений в истории"
              hint="Старые сообщения обрезаются сверху (4–200)"
            >
              <input
                className={`${inputCls} max-w-xs`}
                type="number"
                min={4}
                max={200}
                value={agentConfig.max_history_messages}
                onChange={(e) =>
                  setAgentConfig({
                    ...agentConfig,
                    max_history_messages: Number(e.target.value),
                  })
                }
              />
            </Field>
          </div>
        </SectionCard>
      )}

      {/* Vector memory */}
      <SectionCard
        title="Векторная память (Qdrant)"
        subtitle="Активный embedding profile определяет коллекцию, размерность и модель индексации."
        action={
          <div className="flex flex-wrap gap-2">
            <button
              type="button"
              onClick={() => void handleRebuildEmbeddings()}
              disabled={rebuildingEmbeddings}
              className={btnSecondary}
            >
              {rebuildingEmbeddings ? "Готовлю…" : "Подготовить records"}
            </button>
            <button
              type="button"
              onClick={() => void handleIndexEmbeddings()}
              disabled={indexingEmbeddings}
              className={btnPrimary}
            >
              {indexingEmbeddings ? "Индексирую…" : "Индексировать в Qdrant"}
            </button>
          </div>
        }
      >
        <div className="grid grid-cols-1 gap-3 sm:grid-cols-3">
          {[
            {
              label: "Модель",
              value:
                embeddingStats?.active_model ??
                embeddingProfile?.model_key ??
                "—",
            },
            {
              label: "Коллекция",
              value:
                embeddingStats?.active_collection ??
                embeddingProfile?.collection_name ??
                "—",
            },
            {
              label: "Записей",
              value: embeddingStats ? String(embeddingStats.total) : "—",
            },
          ].map(({ label, value }) => (
            <div key={label} className="rounded-md bg-slate-900/50 p-3">
              <p className="text-xs text-slate-400">{label}</p>
              <p className="mt-1 break-all font-mono text-sm text-slate-200">
                {value}
              </p>
            </div>
          ))}
        </div>
        {embeddingStats && (
          <p className="mt-3 text-xs text-slate-400">
            Статусы:{" "}
            {Object.entries(embeddingStats.counts_by_status ?? {})
              .map(([s, c]) => `${s}: ${c}`)
              .join(" · ") || "нет записей"}
          </p>
        )}
        {rebuildMessage && (
          <p className="mt-3 text-xs text-slate-300">{rebuildMessage}</p>
        )}
      </SectionCard>

      {/* Graph analytics */}
      <SectionCard
        title="Графовая аналитика"
        subtitle="Фоновый анализ связей между поставщиками, счетами и документами. Результат кэшируется для агента."
        action={
          <button
            type="button"
            onClick={() => void handleRebuildGraph()}
            disabled={graphBusy === "rebuild"}
            className={btnSecondary}
          >
            {graphBusy === "rebuild" ? "Запускаю…" : "Пересобрать граф"}
          </button>
        }
      >
        <div className="grid grid-cols-2 gap-3 sm:grid-cols-4">
          {[
            { label: "Узлов", value: graphStats?.nodes ?? "—" },
            { label: "Связей", value: graphStats?.edges ?? "—" },
            { label: "Insights", value: graphStats?.insight_count ?? "—" },
            {
              label: "Последний прогон",
              value: formatGraphDate(graphStats?.last_run_at ?? null),
            },
          ].map(({ label, value }) => (
            <div key={label} className="rounded-md bg-slate-900/50 p-3">
              <p className="text-xs text-slate-400">{label}</p>
              <p className="mt-1 break-all font-mono text-sm text-slate-200">
                {value}
              </p>
            </div>
          ))}
        </div>

        {graphSettings && (
          <div className="mt-4 flex flex-wrap items-center gap-4 rounded-md bg-slate-900/50 p-3">
            <label className="flex items-center gap-2 text-sm text-slate-300 cursor-pointer">
              <input
                type="checkbox"
                checked={graphSettings.enabled}
                disabled={graphBusy === "settings"}
                onChange={(e) =>
                  void handleSaveGraphSettings({
                    ...graphSettings,
                    enabled: e.target.checked,
                  })
                }
              />
              Включена
            </label>
            <label className="flex items-center gap-2 text-sm text-slate-300">
              Интервал пересчёта:
              <select
                className="rounded-md border border-slate-700 bg-slate-900 px-2 py-1 text-sm text-slate-200"
                value={graphSettings.interval_seconds}
                disabled={graphBusy === "settings" || !graphSettings.enabled}
                onChange={(e) =>
                  void handleSaveGraphSettings({
                    ...graphSettings,
                    interval_seconds: Number(e.target.value),
                  })
                }
              >
                {GRAPH_INTERVAL_PRESETS.map((p) => (
                  <option key={p.seconds} value={p.seconds}>
                    {p.label}
                  </option>
                ))}
              </select>
            </label>
          </div>
        )}

        {graphMessage && (
          <p className="mt-3 text-xs text-slate-300">{graphMessage}</p>
        )}

        <div className="mt-4 overflow-x-auto rounded-md border border-slate-800">
          <table className="w-full text-sm">
            <thead className="bg-slate-900/70 text-slate-400">
              <tr>
                <th className="px-3 py-2 text-left font-medium">Тип</th>
                <th className="px-3 py-2 text-left font-medium">Заголовок</th>
                <th className="px-3 py-2 text-left font-medium">Описание</th>
              </tr>
            </thead>
            <tbody>
              {graphInsights.length === 0 ? (
                <tr>
                  <td
                    colSpan={3}
                    className="px-3 py-6 text-center text-slate-400"
                  >
                    Пока нет данных — фоновая аналитика ещё не запускалась либо
                    граф пуст.
                  </td>
                </tr>
              ) : (
                graphInsights.map((i) => (
                  <tr
                    key={i.id}
                    className="border-t border-slate-800 align-top"
                  >
                    <td className="whitespace-nowrap px-3 py-2 text-xs text-slate-400">
                      {GRAPH_INSIGHT_LABELS[i.insight_type] ?? i.insight_type}
                    </td>
                    <td className="px-3 py-2 font-medium text-slate-200">
                      {i.title}
                    </td>
                    <td className="px-3 py-2 text-slate-400">{i.summary}</td>
                  </tr>
                ))
              )}
            </tbody>
          </table>
        </div>
      </SectionCard>

      {agentConfig && isDirty && (
        <StickySaveBar
          isDirty={isDirty}
          saving={saving}
          saved={saved}
          error={error}
          onSave={() => void saveAgentConfig()}
          onReset={() => void resetAgentConfig()}
          saveLabel="Сохранить настройки памяти"
        />
      )}
    </div>
  );
}
