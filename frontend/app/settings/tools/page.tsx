"use client";

import { useCallback, useEffect, useState } from "react";
import { getApiBaseUrl } from "@/lib/api-base";
import { mutFetch } from "@/lib/auth";
import { useAgentConfigForm } from "@/components/settings/use-agent-config";
import { ConfigProposalCard } from "@/components/settings/ConfigProposalCard";
import {
  Field,
  SectionCard,
  SettingsPageHeader,
  StickySaveBar,
  asList,
  btnPrimary,
  btnSecondary,
  formatProposalValue,
  inputCls,
  selectCls,
} from "@/components/settings/settings-ui";
import type {
  AgentPlugin,
  AgentSkill,
} from "@/components/settings/settings-types";

const API = getApiBaseUrl();

export default function ToolsAndMcpSettingsPage() {
  const [skills, setSkills] = useState<AgentSkill[]>([]);
  const [skillsMode, setSkillsMode] = useState<"capabilities" | "registry">(
    "capabilities",
  );
  const [skillFilter, setSkillFilter] = useState("");
  const [onlyGated, setOnlyGated] = useState(false);

  const [plugins, setPlugins] = useState<AgentPlugin[]>([]);
  const [pluginBusy, setPluginBusy] = useState<string | null>(null);

  // Inline MCP server form (replaces legacy window.prompt dialogs)
  const [showAddMcp, setShowAddMcp] = useState(false);
  const [mcpName, setMcpName] = useState("");
  const [mcpTransport, setMcpTransport] = useState<"stdio" | "http">("stdio");
  const [mcpCommand, setMcpCommand] = useState("npx");
  const [mcpArgs, setMcpArgs] = useState("");
  const [mcpUrl, setMcpUrl] = useState("");

  const loadSkills = useCallback(async () => {
    try {
      const r = await fetch(`${API}/api/ai/agent-skills`);
      const d = await r.json();
      setSkills(asList(d?.skills));
      setSkillsMode(d?.mode === "capabilities" ? "capabilities" : "registry");
    } catch {
      setSkills([]);
    }
  }, []);

  const loadPlugins = useCallback(async () => {
    try {
      const r = await mutFetch(`${API}/api/agent/plugins`);
      setPlugins(r.ok ? asList(await r.json()) : []);
    } catch {
      setPlugins([]);
    }
  }, []);

  useEffect(() => {
    void Promise.all([loadSkills(), loadPlugins()]);
  }, [loadSkills, loadPlugins]);

  const {
    agentConfig,
    setAgentConfig,
    proposals,
    isDirty,
    saving,
    saved,
    error,
    saveAgentConfig,
    resetAgentConfig,
    decideProposal,
  } = useAgentConfigForm({ onAfterSave: loadSkills });

  async function togglePlugin(pluginKey: string, enable: boolean) {
    setPluginBusy(pluginKey);
    try {
      const action = enable ? "enable" : "disable";
      await mutFetch(`${API}/api/agent/plugins/${pluginKey}/${action}`, {
        method: "POST",
      });
      await loadPlugins();
    } finally {
      setPluginBusy(null);
    }
  }

  function updateAgentSkill(name: string, enabled: boolean) {
    if (!agentConfig) return;
    const exposed = new Set(agentConfig.exposed_skills);
    if (enabled) exposed.add(name);
    else exposed.delete(name);
    setAgentConfig({
      ...agentConfig,
      exposed_skills: Array.from(exposed).sort(),
    });
  }

  function updateAgentApprovalGate(name: string, enabled: boolean) {
    if (!agentConfig) return;
    const exposed = new Set(agentConfig.exposed_skills);
    const gates = new Set(agentConfig.approval_gates);
    if (enabled) {
      exposed.add(name);
      gates.add(name);
    } else {
      gates.delete(name);
    }
    setAgentConfig({
      ...agentConfig,
      exposed_skills: Array.from(exposed).sort(),
      approval_gates: Array.from(gates).sort(),
    });
  }

  function handleAddMcpServer(e: React.FormEvent) {
    e.preventDefault();
    if (!agentConfig || !mcpName.trim()) return;
    const entry =
      mcpTransport === "stdio"
        ? {
            name: mcpName.trim(),
            transport: "stdio" as const,
            command: mcpCommand.trim() || "npx",
            args: mcpArgs
              .trim()
              .split(/\s+/)
              .filter(Boolean),
          }
        : {
            name: mcpName.trim(),
            transport: "http" as const,
            url: mcpUrl.trim(),
          };
    setAgentConfig({
      ...agentConfig,
      mcp_servers: [...(agentConfig.mcp_servers ?? []), entry],
    });
    setMcpName("");
    setMcpArgs("");
    setMcpUrl("");
    setShowAddMcp(false);
  }

  const filteredSkills = skills.filter((skill) => {
    const needsApproval =
      skillsMode === "capabilities"
        ? skill.approval_required
        : Boolean(agentConfig?.approval_gates.includes(skill.name));
    if (onlyGated && !needsApproval) return false;
    const q = skillFilter.trim().toLowerCase();
    if (!q) return true;
    return (
      skill.name.toLowerCase().includes(q) ||
      (skill.description ?? "").toLowerCase().includes(q) ||
      (skill.path ?? "").toLowerCase().includes(q)
    );
  });

  const gatedCount = skills.filter((s) =>
    skillsMode === "capabilities"
      ? s.approval_required
      : Boolean(agentConfig?.approval_gates.includes(s.name)),
  ).length;

  return (
    <div className="max-w-4xl space-y-6">
      <SettingsPageHeader
        title="Инструменты, MCP и плагины"
        subtitle="Реестр возможностей агента, внешние MCP-серверы и подключённые плагины."
      />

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

      {/* Capabilities / Skills */}
      <SectionCard
        title={
          <span className="flex flex-wrap items-center gap-2">
            Инструменты (Skills)
            <span
              className={`rounded px-1.5 py-0.5 text-xs font-medium ${
                skillsMode === "capabilities"
                  ? "bg-blue-900/60 text-blue-300"
                  : "bg-slate-700 text-slate-400"
              }`}
            >
              {skillsMode}
            </span>
          </span>
        }
        subtitle={
          skillsMode === "capabilities"
            ? `Агент работает в режиме capabilities (${skills.length} инструментов, ${gatedCount} с подтверждением [GATE]).`
            : `Выбрано ${agentConfig?.exposed_skills.length ?? 0} из ${skills.length} · с подтверждением ${gatedCount}.`
        }
      >
        <div className="space-y-3">
          <div className="flex flex-wrap items-center gap-3">
            <input
              type="search"
              value={skillFilter}
              onChange={(e) => setSkillFilter(e.target.value)}
              placeholder="Поиск инструмента…"
              aria-label="Поиск инструмента"
              className="w-full sm:w-64 rounded-md border border-slate-600 bg-slate-900 px-3 py-1.5 text-xs text-slate-200 focus:outline-none focus:ring-2 focus:ring-blue-500"
            />
            <label className="inline-flex items-center gap-2 text-xs text-slate-300 cursor-pointer">
              <input
                type="checkbox"
                checked={onlyGated}
                onChange={(e) => setOnlyGated(e.target.checked)}
              />
              Только с подтверждением [GATE]
            </label>
          </div>

          <div className="max-h-80 overflow-auto rounded-md border border-slate-700">
            <table className="w-full text-left text-xs">
              <thead className="sticky top-0 bg-slate-900 text-slate-400">
                <tr>
                  {skillsMode === "registry" ? (
                    <>
                      <th className="w-16 px-3 py-2 font-medium">Агент</th>
                      <th className="w-20 px-3 py-2 font-medium">Подтв.</th>
                    </>
                  ) : (
                    <th className="w-20 px-3 py-2 font-medium">[GATE]</th>
                  )}
                  <th className="px-3 py-2 font-medium">
                    {skillsMode === "capabilities" ? "Capability" : "Tool"}
                  </th>
                  <th className="hidden px-3 py-2 font-medium md:table-cell">
                    Endpoint
                  </th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-800">
                {filteredSkills.length === 0 ? (
                  <tr>
                    <td
                      colSpan={skillsMode === "registry" ? 4 : 3}
                      className="px-3 py-6 text-center text-slate-400"
                    >
                      Инструменты не найдены
                    </td>
                  </tr>
                ) : (
                  filteredSkills.map((skill, index) => {
                    const isExposed =
                      skillsMode === "capabilities"
                        ? skill.enabled
                        : Boolean(agentConfig?.exposed_skills.includes(skill.name));
                    const needsApproval =
                      skillsMode === "capabilities"
                        ? skill.approval_required
                        : Boolean(agentConfig?.approval_gates.includes(skill.name));
                    return (
                      <tr
                        key={`${skill.name}-${index}`}
                        className="bg-slate-900/40 hover:bg-slate-900/70"
                      >
                        {skillsMode === "registry" ? (
                          <>
                            <td className="px-3 py-2">
                              <input
                                type="checkbox"
                                checked={isExposed}
                                onChange={(e) =>
                                  updateAgentSkill(skill.name, e.target.checked)
                                }
                              />
                            </td>
                            <td className="px-3 py-2">
                              <input
                                type="checkbox"
                                checked={needsApproval}
                                onChange={(e) =>
                                  updateAgentApprovalGate(
                                    skill.name,
                                    e.target.checked,
                                  )
                                }
                              />
                            </td>
                          </>
                        ) : (
                          <td className="px-3 py-2">
                            {needsApproval ? (
                              <span className="rounded bg-amber-900/50 px-1.5 py-0.5 text-amber-300">
                                GATE
                              </span>
                            ) : (
                              <span className="text-slate-500">—</span>
                            )}
                          </td>
                        )}
                        <td className="px-3 py-2">
                          <div className="font-mono text-slate-200">
                            {skill.name}
                          </div>
                          <div className="mt-0.5 text-slate-400">
                            {skill.description || "—"}
                          </div>
                        </td>
                        <td className="hidden px-3 py-2 font-mono text-slate-400 md:table-cell">
                          {skill.method} {skill.path}
                        </td>
                      </tr>
                    );
                  })
                )}
              </tbody>
            </table>
          </div>
        </div>
      </SectionCard>

      {/* MCP Servers */}
      <SectionCard
        title="MCP Серверы"
        subtitle="Model Context Protocol — подключение внешних инструментов (filesystem, postgres и др.)."
        action={
          <button
            type="button"
            onClick={() => setShowAddMcp((v) => !v)}
            className={btnSecondary}
          >
            {showAddMcp ? "Отмена" : "+ Добавить сервер"}
          </button>
        }
      >
        <div className="space-y-3">
          {showAddMcp && (
            <form
              onSubmit={handleAddMcpServer}
              className="space-y-3 rounded-md border border-slate-600 bg-slate-900/50 p-4"
            >
              <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                <Field label="Имя сервера">
                  <input
                    className={inputCls}
                    required
                    value={mcpName}
                    onChange={(e) => setMcpName(e.target.value)}
                    placeholder="filesystem"
                  />
                </Field>
                <Field label="Транспорт">
                  <select
                    className={selectCls}
                    value={mcpTransport}
                    onChange={(e) =>
                      setMcpTransport(e.target.value as "stdio" | "http")
                    }
                  >
                    <option value="stdio">stdio</option>
                    <option value="http">http</option>
                  </select>
                </Field>
              </div>
              {mcpTransport === "stdio" ? (
                <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                  <Field label="Команда">
                    <input
                      className={inputCls}
                      value={mcpCommand}
                      onChange={(e) => setMcpCommand(e.target.value)}
                      placeholder="npx"
                    />
                  </Field>
                  <Field label="Аргументы (через пробел)">
                    <input
                      className={inputCls}
                      value={mcpArgs}
                      onChange={(e) => setMcpArgs(e.target.value)}
                      placeholder="-y @modelcontextprotocol/server-filesystem /data"
                    />
                  </Field>
                </div>
              ) : (
                <Field label="URL сервера">
                  <input
                    className={inputCls}
                    required
                    value={mcpUrl}
                    onChange={(e) => setMcpUrl(e.target.value)}
                    placeholder="http://localhost:5173"
                  />
                </Field>
              )}
              <div className="flex items-center gap-2">
                <button type="submit" className={btnPrimary}>
                  Добавить в список
                </button>
              </div>
            </form>
          )}

          {!agentConfig || (agentConfig.mcp_servers ?? []).length === 0 ? (
            <p className="text-sm text-slate-400">
              Внешние MCP-серверы не добавлены.
            </p>
          ) : (
            <div className="space-y-2">
              {agentConfig.mcp_servers.map((srv, idx) => (
                <div
                  key={`${srv.name}-${idx}`}
                  className="flex items-start gap-3 rounded-md border border-slate-700 bg-slate-900/50 p-3"
                >
                  <div className="min-w-0 flex-1 space-y-1">
                    <div className="flex items-center gap-2">
                      <span className="text-sm font-medium text-slate-200">
                        {srv.name}
                      </span>
                      <span className="rounded bg-slate-700 px-1.5 py-0.5 text-xs text-slate-300">
                        {srv.transport}
                      </span>
                    </div>
                    <p className="truncate font-mono text-xs text-slate-400">
                      {srv.transport === "stdio"
                        ? [srv.command, ...(srv.args ?? [])].join(" ")
                        : srv.url}
                    </p>
                  </div>
                  <button
                    type="button"
                    className="shrink-0 text-xs text-red-400 hover:text-red-300"
                    onClick={() =>
                      setAgentConfig({
                        ...agentConfig,
                        mcp_servers: agentConfig.mcp_servers.filter(
                          (_, i) => i !== idx,
                        ),
                      })
                    }
                  >
                    Удалить
                  </button>
                </div>
              ))}
            </div>
          )}
        </div>
      </SectionCard>

      {/* Plugins */}
      <SectionCard
        title="Плагины"
        subtitle="Установленные модули расширения агента."
      >
        {plugins.length === 0 ? (
          <p className="text-sm text-slate-400">Плагины не установлены.</p>
        ) : (
          <ul className="divide-y divide-slate-700/70">
            {plugins.map((p) => (
              <li
                key={p.id}
                className="flex flex-wrap items-center justify-between gap-2 py-2.5 text-sm"
              >
                <div className="flex items-center gap-2 min-w-0">
                  <span
                    className={`h-2 w-2 rounded-full shrink-0 ${
                      p.enabled ? "bg-emerald-500" : "bg-slate-600"
                    }`}
                  />
                  <span className="truncate text-slate-200">{p.name}</span>
                  <span className="text-xs text-slate-400">v{p.version}</span>
                </div>
                <button
                  type="button"
                  disabled={pluginBusy === p.plugin_key}
                  onClick={() => void togglePlugin(p.plugin_key, !p.enabled)}
                  className={`rounded px-2.5 py-1 text-xs font-medium disabled:opacity-50 ${
                    p.enabled
                      ? "bg-red-900/40 text-red-300 hover:bg-red-900/60"
                      : "bg-emerald-900/40 text-emerald-300 hover:bg-emerald-900/60"
                  }`}
                >
                  {p.enabled ? "Отключить" : "Включить"}
                </button>
              </li>
            ))}
          </ul>
        )}
      </SectionCard>

      {agentConfig && (
        <StickySaveBar
          isDirty={isDirty}
          saving={saving}
          saved={saved}
          error={error}
          onSave={() => void saveAgentConfig()}
          onReset={() => void resetAgentConfig()}
          saveLabel="Сохранить настройки инструментов"
        />
      )}
    </div>
  );
}
