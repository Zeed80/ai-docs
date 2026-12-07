"use client";

import { useCallback, useEffect, useMemo, useState } from "react";
import { getApiBaseUrl } from "@/lib/api-base";
import { mutFetch } from "@/lib/auth";
import { broadcastAgentName } from "@/lib/agent-name";
import { asList } from "@/components/settings/settings-ui";
import type {
  AgentConfig,
  AgentConfigProposal,
  AgentControlPlaneStatus,
} from "@/components/settings/settings-types";

const API = getApiBaseUrl();

export function useAgentConfigForm(options?: {
  onAfterSave?: () => Promise<void> | void;
}) {
  const [agentConfig, setAgentConfig] = useState<AgentConfig | null>(null);
  const [baseline, setBaseline] = useState<AgentConfig | null>(null);
  const [controlPlane, setControlPlane] =
    useState<AgentControlPlaneStatus | null>(null);
  const [proposals, setProposals] = useState<AgentConfigProposal[]>([]);
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [saved, setSaved] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [autoproposeSaving, setAutoproposeSaving] = useState(false);
  const [autoproposeError, setAutoproposeError] = useState<string | null>(null);

  const loadAgentConfig = useCallback(async () => {
    try {
      const r = await fetch(`${API}/api/ai/agent-config`);
      const raw = await r.json();
      const data = r.ok && Array.isArray(raw?.approval_gates) ? raw : null;
      setAgentConfig(data);
      setBaseline(data);
    } catch {
      setAgentConfig(null);
      setBaseline(null);
    }
  }, []);

  const loadControlPlane = useCallback(async () => {
    try {
      const r = await fetch(`${API}/api/agent/control-plane/status`);
      setControlPlane(r.ok ? await r.json() : null);
    } catch {
      setControlPlane(null);
    }
  }, []);

  const loadProposals = useCallback(async () => {
    try {
      const r = await fetch(`${API}/api/agent/config/proposals?status=pending`);
      const data = await r.json();
      setProposals(asList(data));
    } catch {
      setProposals([]);
    }
  }, []);

  const reloadAll = useCallback(async () => {
    await Promise.all([
      loadAgentConfig(),
      loadControlPlane(),
      loadProposals(),
    ]);
  }, [loadAgentConfig, loadControlPlane, loadProposals]);

  useEffect(() => {
    let active = true;
    void reloadAll().finally(() => {
      if (active) setLoading(false);
    });
    return () => {
      active = false;
    };
  }, [reloadAll]);

  const isDirty = useMemo(() => {
    if (!agentConfig || !baseline) return false;
    return JSON.stringify(agentConfig) !== JSON.stringify(baseline);
  }, [agentConfig, baseline]);

  const saveProcedureAutopropose = useCallback(async (enabled: boolean) => {
    setAutoproposeSaving(true);
    setAutoproposeError(null);
    try {
      const r = await mutFetch(`${API}/api/ai/agent-config`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ procedure_autopropose_enabled: enabled }),
      });
      if (!r.ok) throw new Error(await r.text());
      const result = (await r.json()) as AgentConfig;
      const value = Boolean(result.procedure_autopropose_enabled);
      setAgentConfig((prev) =>
        prev ? { ...prev, procedure_autopropose_enabled: value } : prev,
      );
      setBaseline((prev) =>
        prev ? { ...prev, procedure_autopropose_enabled: value } : prev,
      );
    } catch (e) {
      setAutoproposeError(`Не сохранено: ${String(e)}`);
    } finally {
      setAutoproposeSaving(false);
    }
  }, []);

  const saveAgentConfig = useCallback(async () => {
    if (!agentConfig) return;
    setSaving(true);
    setError(null);
    try {
      const protectedSettings = new Set(
        controlPlane?.protected_settings ?? [],
      );
      const entries = Object.entries(agentConfig) as Array<
        [keyof AgentConfig, AgentConfig[keyof AgentConfig]]
      >;
      const safePatch: Partial<AgentConfig> = {};
      const protectedChanges: Array<
        [keyof AgentConfig, AgentConfig[keyof AgentConfig]]
      > = [];

      for (const [key, value] of entries) {
        const previous = baseline?.[key];
        if (JSON.stringify(previous) === JSON.stringify(value)) continue;
        if (protectedSettings.has(String(key))) {
          protectedChanges.push([key, value]);
        } else {
          safePatch[key] = value as never;
        }
      }

      let nextConfig = agentConfig;
      if (Object.keys(safePatch).length > 0) {
        const r = await mutFetch(`${API}/api/ai/agent-config`, {
          method: "PATCH",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(safePatch),
        });
        if (!r.ok) throw new Error(await r.text());
        nextConfig = await r.json();
      }

      for (const [key, value] of protectedChanges) {
        await mutFetch(`${API}/api/agent/config/proposals`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            setting_path: key,
            proposed_value: value,
            reason:
              "Изменение защищенной настройки из GUI. Требуется подтверждение, чтобы не ухудшить личность агента, память, аудит или контур безопасности.",
            risk_level:
              key === "system_prompt" ||
              key === "agent_name" ||
              key === "approval_gates"
                ? "critical"
                : "high",
            requested_by: "user",
          }),
        });
      }

      setAgentConfig(nextConfig);
      setBaseline(nextConfig);
      broadcastAgentName();
      await Promise.all([loadControlPlane(), loadProposals()]);
      if (options?.onAfterSave) await options.onAfterSave();
      setSaved(true);
      setTimeout(() => setSaved(false), 2000);
    } catch (e) {
      setError(
        e instanceof Error ? e.message : "Не удалось сохранить настройки агента",
      );
    } finally {
      setSaving(false);
    }
  }, [agentConfig, baseline, controlPlane, loadControlPlane, loadProposals, options]);

  const resetAgentConfig = useCallback(async () => {
    setSaving(true);
    setError(null);
    try {
      const r = await mutFetch(`${API}/api/ai/agent-config/reset`, {
        method: "POST",
      });
      if (!r.ok) throw new Error(await r.text());
      const data = await r.json();
      setAgentConfig(data);
      setBaseline(data);
      broadcastAgentName(data?.agent_name);
      await Promise.all([loadControlPlane(), loadProposals()]);
      if (options?.onAfterSave) await options.onAfterSave();
      setSaved(true);
      setTimeout(() => setSaved(false), 2000);
    } catch (e) {
      setError(`Не удалось сбросить настройки: ${String(e)}`);
    } finally {
      setSaving(false);
    }
  }, [loadControlPlane, loadProposals, options]);

  const decideProposal = useCallback(
    async (proposalId: string, approved: boolean) => {
      setSaving(true);
      setError(null);
      try {
        await mutFetch(`${API}/api/agent/config/proposals/${proposalId}/decide`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ approved, decided_by: "user" }),
        });
        await reloadAll();
        if (options?.onAfterSave) await options.onAfterSave();
      } catch (e) {
        setError(`Не удалось принять решение по предложению: ${String(e)}`);
      } finally {
        setSaving(false);
      }
    },
    [reloadAll, options],
  );

  return {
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
  };
}
