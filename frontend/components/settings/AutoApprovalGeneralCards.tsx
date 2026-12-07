"use client";

import { useEffect, useState } from "react";
import { getApiBaseUrl } from "@/lib/api-base";
import { mutFetch } from "@/lib/auth";
import { SectionCard } from "@/components/settings/settings-ui";
import type { AiConfig } from "@/components/settings/settings-types";

const API = getApiBaseUrl();

interface ApprovalPolicy {
  enabled: boolean;
  trust_threshold: number;
  max_amount: number | null;
}

export function AutoApprovalGeneralCards() {
  // Stage 1: OCR confidence & field verification (/api/ai/config)
  const [config, setConfig] = useState<AiConfig | null>(null);
  const [configError, setConfigError] = useState<string | null>(null);
  const [configSaving, setConfigSaving] = useState(false);
  const [configSaved, setConfigSaved] = useState(false);

  // Stage 2: Supplier Trust Score policy (/api/approvals/policy)
  const [policy, setPolicy] = useState<ApprovalPolicy>({
    enabled: false,
    trust_threshold: 0.85,
    max_amount: null,
  });
  const [policySaving, setPolicySaving] = useState(false);
  const [policySaved, setPolicySaved] = useState(false);
  const [policyError, setPolicyError] = useState<string | null>(null);

  useEffect(() => {
    void fetch(`${API}/api/ai/config`, { credentials: "include" })
      .then(async (r) => {
        if (!r.ok) throw new Error(`сервер ответил ${r.status}`);
        setConfig(await r.json());
        setConfigError(null);
      })
      .catch((e) => {
        setConfig(null);
        setConfigError(String(e));
      });

    void fetch(`${API}/api/approvals/policy`, { credentials: "include" })
      .then((r) => (r.ok ? r.json() : null))
      .then((d) => {
        if (d && typeof d.enabled === "boolean") {
          setPolicy(d);
        }
      })
      .catch(() => {
        // Keep defaults if unavailable
      });
  }, []);

  async function handleSaveAutoApprove(patch: Partial<AiConfig>) {
    if (!config) return;
    setConfigSaving(true);
    try {
      const r = await mutFetch(`${API}/api/ai/config`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(patch),
      });
      if (!r.ok) throw new Error(await r.text());
      setConfig(await r.json());
      setConfigError(null);
      setConfigSaved(true);
      setTimeout(() => setConfigSaved(false), 2000);
    } catch (e) {
      setConfigError(String(e));
    } finally {
      setConfigSaving(false);
    }
  }

  async function saveApprovalPolicy() {
    setPolicySaving(true);
    setPolicySaved(false);
    setPolicyError(null);
    try {
      const r = await mutFetch(`${API}/api/approvals/policy`, {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(policy),
      });
      if (!r.ok) throw new Error(`HTTP ${r.status}`);
      setPolicySaved(true);
      setTimeout(() => setPolicySaved(false), 2000);
    } catch (e) {
      setPolicyError(`Не удалось сохранить политику: ${String(e)}`);
    } finally {
      setPolicySaving(false);
    }
  }

  return (
    <div className="space-y-6">
      {/* Pipeline overview banner */}
      <div className="rounded-lg border border-border bg-muted/30 px-4 py-3 text-xs text-muted-foreground">
        <span className="font-medium text-foreground">
          Порядок автоматического утверждения:
        </span>{" "}
        1) проверка достоверности извлечённых полей и контрольных сумм → 2)
        проверка Trust Score поставщика и лимита суммы → 3) индивидуальные
        правила ниже.
      </div>

      {/* Stage 1: Confidence threshold */}
      <SectionCard
        title="1. Достоверность распознавания счетов и документов"
        subtitle="Счёт утверждается без участия человека, если достоверность значимых полей не ниже порога и контрольные суммы ИНН/счетов сходятся."
        action={
          configSaved ? (
            <span className="pt-1 text-xs text-emerald-400">Сохранено</span>
          ) : undefined
        }
      >
        {configError && (
          <p className="mb-3 rounded-md border border-red-500/30 bg-red-500/10 px-3 py-2 text-xs text-red-300">
            Настройки достоверности недоступны: {configError}
          </p>
        )}
        {config && (
          <div className="space-y-5">
            <label className="flex items-center gap-3 cursor-pointer">
              <input
                type="checkbox"
                checked={config.auto_verify_enabled}
                disabled={configSaving}
                onChange={(e) =>
                  void handleSaveAutoApprove({
                    auto_verify_enabled: e.target.checked,
                  })
                }
                className="h-4 w-4"
              />
              <span className="text-sm text-slate-200">
                Включить авто-утверждение по достоверности полей
              </span>
            </label>

            <div>
              <div className="mb-1 flex items-center justify-between">
                <label
                  htmlFor="auto-approve-confidence-range"
                  className="text-sm text-slate-200"
                >
                  Порог достоверности
                </label>
                <span className="font-mono text-sm text-blue-300">
                  {Math.round(
                    (config.auto_approve_confidence_threshold ?? 0.95) * 100,
                  )}
                  %
                </span>
              </div>
              <input
                id="auto-approve-confidence-range"
                type="range"
                min={50}
                max={99}
                step={1}
                value={Math.round(
                  (config.auto_approve_confidence_threshold ?? 0.95) * 100,
                )}
                disabled={configSaving || !config.auto_verify_enabled}
                onChange={(e) =>
                  setConfig({
                    ...config,
                    auto_approve_confidence_threshold:
                      Number(e.target.value) / 100,
                  })
                }
                onMouseUp={(e) =>
                  void handleSaveAutoApprove({
                    auto_approve_confidence_threshold:
                      Number((e.target as HTMLInputElement).value) / 100,
                  })
                }
                onPointerUp={(e) =>
                  void handleSaveAutoApprove({
                    auto_approve_confidence_threshold:
                      Number((e.target as HTMLInputElement).value) / 100,
                  })
                }
                onKeyUp={(e) =>
                  void handleSaveAutoApprove({
                    auto_approve_confidence_threshold:
                      Number((e.target as HTMLInputElement).value) / 100,
                  })
                }
                className="w-full accent-blue-500"
              />
              <p className="mt-1 text-xs text-slate-400">
                Выше порог — больше счетов уходит на ручную проверку; ниже —
                больше утверждается автоматически.
              </p>
            </div>

            <div className="border-t border-slate-700/70 pt-4">
              <div className="mb-2 text-sm font-medium text-slate-200">
                Автоутверждение по типам документов
              </div>
              <div className="grid grid-cols-2 gap-2 sm:grid-cols-3">
                {(
                  [
                    ["invoice", "Счета"],
                    ["contract", "Договоры"],
                    ["act", "Акты"],
                    ["waybill", "Накладные"],
                    ["letter", "Письма"],
                    ["commercial_offer", "КП"],
                  ] as const
                ).map(([key, label]) => {
                  const map = config.auto_approve_doc_types ?? {};
                  const checked = map[key] ?? true;
                  return (
                    <label
                      key={key}
                      className="flex items-center gap-2 rounded border border-slate-700 bg-slate-900/60 px-2.5 py-1.5 text-xs text-slate-200 cursor-pointer"
                    >
                      <input
                        type="checkbox"
                        checked={checked}
                        disabled={configSaving || !config.auto_verify_enabled}
                        onChange={(e) => {
                          const next = { ...map, [key]: e.target.checked };
                          void handleSaveAutoApprove({
                            auto_approve_doc_types: next,
                          });
                        }}
                      />
                      <span>{label}</span>
                    </label>
                  );
                })}
              </div>
            </div>

            <div className="border-t border-slate-700/70 pt-4">
              <div className="mb-1 text-sm font-medium text-slate-200">
                Поля, не блокирующие автоутверждение
              </div>
              <p className="mb-2 text-xs text-slate-400">
                Низкая уверенность по отмеченным полям не отправит счёт на
                ручную проверку.
              </p>
              <div className="flex flex-wrap gap-2">
                {(
                  [
                    ["supplier.bank_bik", "БИК поставщика"],
                    ["supplier.bank_account", "Р/с поставщика"],
                    ["supplier.corr_account", "Корр. счёт"],
                    ["subtotal", "Сумма без НДС"],
                    ["tax_amount", "НДС"],
                    ["lines", "Позиции товаров"],
                  ] as const
                ).map(([fieldKey, label]) => {
                  const ignored = config.auto_approve_ignored_fields ?? [];
                  const isIgnored = ignored.includes(fieldKey);
                  return (
                    <label
                      key={fieldKey}
                      className="flex items-center gap-1.5 rounded border border-slate-700 bg-slate-900/60 px-2.5 py-1 text-xs text-slate-300 cursor-pointer"
                    >
                      <input
                        type="checkbox"
                        checked={isIgnored}
                        disabled={configSaving || !config.auto_verify_enabled}
                        onChange={(e) => {
                          const next = e.target.checked
                            ? Array.from(new Set([...ignored, fieldKey]))
                            : ignored.filter((f) => f !== fieldKey);
                          void handleSaveAutoApprove({
                            auto_approve_ignored_fields: next,
                          });
                        }}
                      />
                      <span>{label}</span>
                    </label>
                  );
                })}
              </div>
            </div>
          </div>
        )}
      </SectionCard>

      {/* Stage 2: Trust Score policy */}
      <SectionCard
        title="2. Доверие к поставщику (Trust Score)"
        subtitle="Счета от проверенных поставщиков с высоким Trust Score утверждаются автоматически в пределах лимита суммы."
      >
        <div className="space-y-4">
          {policyError && (
            <p className="rounded-md border border-red-500/30 bg-red-500/10 px-3 py-2 text-xs text-red-300">
              {policyError}
            </p>
          )}
          <label className="flex items-center gap-3 cursor-pointer">
            <input
              type="checkbox"
              checked={policy.enabled}
              onChange={(e) =>
                setPolicy((p) => ({ ...p, enabled: e.target.checked }))
              }
              className="h-4 w-4 accent-blue-500"
            />
            <span className="text-sm text-slate-200">
              Включить автоутверждение по Trust Score
            </span>
          </label>

          <div className="flex flex-wrap items-center gap-4">
            <label
              htmlFor="trust-score-threshold-range"
              className="w-44 shrink-0 text-xs text-slate-300"
            >
              Минимальный Trust Score
            </label>
            <input
              id="trust-score-threshold-range"
              type="range"
              min={0}
              max={1}
              step={0.05}
              value={policy.trust_threshold}
              onChange={(e) =>
                setPolicy((p) => ({
                  ...p,
                  trust_threshold: Number(e.target.value),
                }))
              }
              disabled={!policy.enabled}
              className="min-w-[140px] flex-1 accent-blue-500 disabled:opacity-40"
            />
            <span className="w-10 text-right font-mono text-sm text-slate-200">
              {(policy.trust_threshold * 100).toFixed(0)}%
            </span>
          </div>

          <div className="flex flex-wrap items-center gap-4">
            <label
              htmlFor="trust-score-max-amount"
              className="w-44 shrink-0 text-xs text-slate-300"
            >
              Макс. сумма счёта (₽)
            </label>
            <input
              id="trust-score-max-amount"
              type="number"
              value={policy.max_amount ?? ""}
              onChange={(e) =>
                setPolicy((p) => ({
                  ...p,
                  max_amount: e.target.value ? Number(e.target.value) : null,
                }))
              }
              disabled={!policy.enabled}
              placeholder="Без ограничения"
              className="w-44 rounded border border-slate-600 bg-slate-900 px-3 py-1.5 text-sm text-slate-200 placeholder-slate-500 outline-none focus:border-blue-400 disabled:opacity-40"
            />
          </div>

          <div className="flex items-center gap-3">
            <button
              type="button"
              onClick={() => void saveApprovalPolicy()}
              disabled={policySaving}
              className="rounded bg-blue-600 px-4 py-1.5 text-sm text-white hover:bg-blue-700 disabled:opacity-50"
            >
              {policySaving ? "Сохраняю…" : "Сохранить политику Trust Score"}
            </button>
            {policySaved && (
              <span className="text-xs text-emerald-400">Сохранено ✓</span>
            )}
          </div>
        </div>
      </SectionCard>
    </div>
  );
}
