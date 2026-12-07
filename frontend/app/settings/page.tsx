"use client";

import { useEffect } from "react";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { useAgentName } from "@/lib/agent-name";
import { useHasRole } from "@/lib/rbac";
import { ConfigProposalCard } from "@/components/settings/ConfigProposalCard";
import { AgentControlPlanePanel } from "@/components/settings/agent/AgentControlPlanePanel";
import { useAgentConfigForm } from "@/components/settings/use-agent-config";
import {
  Field,
  SectionCard,
  SettingsPageHeader,
  StickySaveBar,
  formatProposalValue,
  inputCls,
  selectCls,
} from "@/components/settings/settings-ui";

export default function AgentSettingsPage() {
  const router = useRouter();
  const agentName = useAgentName();
  const isAdmin = useHasRole("admin");

  // Preserve legacy ?tab= deep links from old bookmarks and internal links.
  useEffect(() => {
    const requested = new URLSearchParams(window.location.search).get("tab");
    if (requested === "memory") {
      router.replace("/settings/memory");
    } else if (requested === "data") {
      router.replace("/settings/normalization");
    } else if (requested === "email") {
      router.replace("/settings/channels?tab=email");
    } else if (requested === "system") {
      router.replace(
        isAdmin ? "/settings/channels?tab=telegram" : "/settings/interface",
      );
    }
  }, [router, isAdmin]);

  const {
    agentConfig,
    setAgentConfig,
    controlPlane,
    proposals,
    loading,
    isDirty,
    saving,
    saved,
    error,
    setError,
    autoproposeSaving,
    autoproposeError,
    saveProcedureAutopropose,
    saveAgentConfig,
    resetAgentConfig,
    decideProposal,
    reloadAll,
  } = useAgentConfigForm();

  return (
    <div className="max-w-4xl space-y-6">
      <SettingsPageHeader
        title={`Поведение агента «${agentName}»`}
        subtitle="Включение, уровень автономии, проверка результатов и активные очереди решений."
        actions={
          isAdmin ? (
            <Link
              href="/settings/models"
              className="rounded-md border border-border px-3 py-1.5 text-xs font-medium text-foreground hover:bg-muted/50 transition-colors"
            >
              Выбор моделей →
            </Link>
          ) : undefined
        }
      />

      {error && (
        <div
          role="alert"
          className="flex items-start gap-3 rounded-md border border-red-500/40 bg-red-500/10 px-3 py-2 text-sm text-red-300"
        >
          <span className="flex-1">Не сохранено: {error}</span>
          <button
            type="button"
            onClick={() => setError(null)}
            className="text-red-400 hover:text-red-200"
            aria-label="Скрыть сообщение об ошибке"
          >
            ×
          </button>
        </div>
      )}

      {/* Pending protected config proposals surface right at the top */}
      {proposals.length > 0 && (
        <div className="rounded-lg border border-amber-800/60 bg-amber-950/20 p-4">
          <div className="text-sm font-medium text-amber-200">
            Ожидают подтверждения защищенные настройки
          </div>
          <div className="mt-2 space-y-2">
            {proposals.slice(0, 5).map((proposal) => (
              <ConfigProposalCard
                key={proposal.id}
                proposal={proposal}
                busy={saving}
                format={formatProposalValue}
                onDecide={(approved) => void decideProposal(proposal.id, approved)}
              />
            ))}
          </div>
        </div>
      )}

      {loading ? (
        <div className="py-12 text-center text-sm text-slate-400">
          Загрузка конфигурации агента…
        </div>
      ) : agentConfig ? (
        <>
          {/* Core behavior & autonomy */}
          <SectionCard
            title="Основные параметры и автономия"
            subtitle="Определяет, как агент ведёт задачи, запрашивает подтверждения и предлагает новые процедуры."
          >
            <div className="space-y-4">
              <label className="flex items-start gap-2.5 text-sm text-slate-200 cursor-pointer">
                <input
                  type="checkbox"
                  className="mt-0.5"
                  checked={agentConfig.enabled}
                  onChange={(e) =>
                    setAgentConfig({
                      ...agentConfig,
                      enabled: e.target.checked,
                    })
                  }
                />
                <span>
                  Включить встроенного агента
                  <span className="block text-xs text-slate-400">
                    Без агента не идут ходы в чате и новая фоновая работа
                    (расписания, планы). Уже начатые действия завершаются.
                  </span>
                </span>
              </label>

              <div className="grid grid-cols-1 gap-4 sm:grid-cols-3">
                <Field
                  label="Имя сотрудника"
                  hint="Используется в системном промпте и шапке"
                >
                  <input
                    className={inputCls}
                    value={agentConfig.agent_name}
                    onChange={(e) =>
                      setAgentConfig({
                        ...agentConfig,
                        agent_name: e.target.value,
                      })
                    }
                  />
                </Field>

                <Field
                  label="Режим автономии"
                  hint="В режиме «Полная свобода» все подтверждения отключены; иначе защищённые действия идут через карточку"
                >
                  <select
                    className={selectCls}
                    value={agentConfig.autonomy_mode}
                    onChange={(e) =>
                      setAgentConfig({
                        ...agentConfig,
                        autonomy_mode: e.target.value,
                      })
                    }
                  >
                    <option value="draft_approval">Draft + approval</option>
                    <option value="auto_safe_changes">Auto safe changes</option>
                    <option value="max_autonomy">Max autonomy</option>
                  </select>
                </Field>

                <Field
                  label="Режим прав"
                  hint="Какие инструменты агент может запускать без блокировки"
                >
                  <select
                    className={selectCls}
                    value={agentConfig.permission_mode}
                    onChange={(e) =>
                      setAgentConfig({
                        ...agentConfig,
                        permission_mode: e.target.value,
                      })
                    }
                  >
                    <option value="read_only">Read-only</option>
                    <option value="workspace_write">Workspace write</option>
                    <option value="danger_full_access">
                      Полная свобода (без блокировок и подтверждений)
                    </option>
                  </select>
                </Field>
              </div>

              <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                <label className="flex items-start gap-3 rounded-md border border-slate-700 bg-slate-900/50 p-3 cursor-pointer">
                  <input
                    type="checkbox"
                    className="mt-0.5"
                    checked={agentConfig.safe_auto_apply_enabled}
                    onChange={(e) =>
                      setAgentConfig({
                        ...agentConfig,
                        safe_auto_apply_enabled: e.target.checked,
                      })
                    }
                  />
                  <span className="text-sm text-slate-200">
                    Auto-apply безопасных изменений
                  </span>
                </label>

                <label className="flex items-start gap-3 rounded-md border border-slate-700 bg-slate-900/50 p-3 cursor-pointer">
                  <input
                    type="checkbox"
                    className="mt-0.5"
                    checked={agentConfig.audit_enabled}
                    onChange={(e) =>
                      setAgentConfig({
                        ...agentConfig,
                        audit_enabled: e.target.checked,
                      })
                    }
                  />
                  <span className="text-sm text-slate-200">
                    Проверять результат аудитором
                  </span>
                </label>
              </div>

              {/* Instant-save procedure auto-propose flag */}
              <label className="flex items-start gap-2.5 rounded-md border border-slate-700/80 bg-slate-900/40 p-3 text-sm text-slate-200 cursor-pointer">
                <input
                  type="checkbox"
                  className="mt-0.5"
                  checked={Boolean(agentConfig.procedure_autopropose_enabled)}
                  disabled={autoproposeSaving}
                  onChange={(e) =>
                    void saveProcedureAutopropose(e.target.checked)
                  }
                />
                <span>
                  Предлагать процедуры после многошаговой работы
                  <span className="block text-xs text-slate-400">
                    После выполненного поручения агент в фоне решает, стоит ли
                    записать порядок работы. Предложение ждёт вашего решения в
                    «Процедурах»; сохраняется сразу по клику.
                  </span>
                  {autoproposeError && (
                    <span role="alert" className="block text-xs text-red-300">
                      {autoproposeError}
                    </span>
                  )}
                </span>
              </label>
            </div>
          </SectionCard>

          {/* Operational queues, tasks & collapsible 24h runtime */}
          <AgentControlPlanePanel
            controlPlane={controlPlane}
            onRefreshControlPlane={reloadAll}
          />

          {/* Advanced collapsible section */}
          <details
            open={Boolean(agentConfig.system_prompt)}
            className="rounded-lg border border-slate-700 bg-slate-800"
          >
            <summary className="cursor-pointer px-6 py-4 text-sm font-semibold text-slate-100 select-none">
              Расширенные настройки (сжатие контекста, системный промпт, Backend
              URL)
            </summary>
            <div className="space-y-5 border-t border-slate-700 px-6 py-5">
              {/* Context compression */}
              <div className="space-y-3">
                <h3 className="text-sm font-semibold text-slate-200">
                  Сжатие контекста
                </h3>
                <label className="flex items-center gap-2.5 text-sm text-slate-300 cursor-pointer">
                  <input
                    type="checkbox"
                    className="h-4 w-4 rounded border-slate-600 bg-slate-900"
                    checked={agentConfig.context_compression_enabled}
                    onChange={(e) =>
                      setAgentConfig({
                        ...agentConfig,
                        context_compression_enabled: e.target.checked,
                      })
                    }
                  />
                  <span>Включить автоматическое сжатие длинной истории</span>
                </label>
                {agentConfig.context_compression_enabled && (
                  <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
                    <Field
                      label="Порог сжатия"
                      hint="Доля контекстного окна (0.50–0.98)"
                    >
                      <input
                        className={`${inputCls} max-w-xs`}
                        type="number"
                        min={0.5}
                        max={0.98}
                        step={0.05}
                        value={agentConfig.context_compression_threshold}
                        onChange={(e) =>
                          setAgentConfig({
                            ...agentConfig,
                            context_compression_threshold: Number(
                              e.target.value,
                            ),
                          })
                        }
                      />
                    </Field>
                    <Field
                      label="Модель для сжатия"
                      hint="Пусто = основная модель агента"
                    >
                      <p className="pt-2 text-sm text-slate-300">
                        {agentConfig.compression_model ? (
                          <span className="font-mono">
                            {agentConfig.compression_model}
                          </span>
                        ) : (
                          <span className="text-slate-400">
                            основная модель агента
                          </span>
                        )}
                        {isAdmin && (
                          <>
                            {" "}
                            ·{" "}
                            <Link
                              href="/settings/models"
                              className="text-blue-400 hover:underline"
                            >
                              изменить в моделях
                            </Link>
                          </>
                        )}
                      </p>
                    </Field>
                  </div>
                )}
              </div>

              {/* Backend URL */}
              <div className="border-t border-slate-700/70 pt-4">
                <Field
                  label="Backend URL"
                  hint="Внутренний URL FastAPI-бэкенда для вызова инструментов"
                >
                  <input
                    className={`${inputCls} max-w-md font-mono text-xs`}
                    value={agentConfig.backend_url}
                    onChange={(e) =>
                      setAgentConfig({
                        ...agentConfig,
                        backend_url: e.target.value,
                      })
                    }
                  />
                </Field>
              </div>

              {/* System prompt */}
              <div className="border-t border-slate-700/70 pt-4">
                <Field
                  label="Системный промпт"
                  hint="Переопределяет базовый промпт из aiagent/prompts/base.md. Оставьте пустым для базового."
                >
                  <textarea
                    className={`${inputCls} h-32 font-mono text-xs`}
                    value={agentConfig.system_prompt ?? ""}
                    onChange={(e) =>
                      setAgentConfig({
                        ...agentConfig,
                        system_prompt: e.target.value || null,
                      })
                    }
                    placeholder="Пусто: используется базовый промпт aiagent/prompts/base.md"
                  />
                </Field>
              </div>
            </div>
          </details>

          <StickySaveBar
            isDirty={isDirty}
            saving={saving}
            saved={saved}
            error={error}
            onSave={() => void saveAgentConfig()}
            onReset={() => void resetAgentConfig()}
            saveLabel="Сохранить настройки агента"
          />
        </>
      ) : (
        <div className="rounded-lg border border-slate-700 bg-slate-800 p-6 text-sm text-slate-400">
          Не удалось загрузить конфигурацию агента.
        </div>
      )}
    </div>
  );
}
