"use client";

/**
 * Обратимое маскирование коммерческих данных (PiiTurnVault) при обращении к облачным LLM.
 *
 * Локальные модели всегда работают с полными данными без подмены. При включённом
 * переключателе облачные запросы проходят через Rust-движок PiiTurnVault: реквизиты
 * обратимо заменяются на токены и восстанавливаются в SSE-потоке ответа на лету.
 */

import { useEffect, useState } from "react";
import { getApiBaseUrl } from "@/lib/api-base";
import { csrfHeaders } from "@/lib/auth";
import { useToast } from "@/components/ui/primitives/Toast";
import { SectionCard } from "@/components/ui/primitives/SectionCard";

const API = getApiBaseUrl();
const URL = `${API}/api/providers/policy/pii-vault`;

type PiiVaultPolicy = {
  cloud_pii_vault_enabled: boolean;
  rust_fastcore_active: boolean;
  protected_entities: string[];
};

export function PiiVaultCard() {
  const toast = useToast();
  const [state, setState] = useState<PiiVaultPolicy | null>(null);
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    let alive = true;
    fetch(URL, { credentials: "include" })
      .then((r) => (r.ok ? r.json() : null))
      .then((body: PiiVaultPolicy | null) => {
        if (alive && body) setState(body);
      })
      .catch(() => {
        // Без карточки экран работает: это одна настройка, не весь раздел.
      });
    return () => {
      alive = false;
    };
  }, []);

  async function toggle(enabled: boolean) {
    setBusy(true);
    try {
      const r = await fetch(URL, {
        method: "PUT",
        credentials: "include",
        headers: { "Content-Type": "application/json", ...csrfHeaders() },
        body: JSON.stringify({ enabled }),
      });
      const body = await r.json().catch(() => ({}));
      if (!r.ok) {
        toast.error("Настройка PiiTurnVault не изменена", String(body.detail || r.status));
        return;
      }
      setState(body);
    } catch (e) {
      toast.error("Настройка PiiTurnVault не изменена", String(e));
    } finally {
      setBusy(false);
    }
  }

  if (!state) return null;

  const badge = state.rust_fastcore_active ? (
    <span className="rounded-full border border-emerald-500/30 bg-emerald-500/10 px-2 py-0.5 text-[11px] font-medium text-emerald-300">
      Rust PiiTurnVault · &lt;0.1 мс
    </span>
  ) : null;

  return (
    <SectionCard
      title="Защита данных при облачных запросах (PiiTurnVault)"
      actions={badge}
    >
      <label className="flex min-w-0 cursor-pointer items-start gap-3">
        <input
          type="checkbox"
          className="mt-1 shrink-0"
          checked={state.cloud_pii_vault_enabled}
          disabled={busy}
          onChange={(e) => void toggle(e.target.checked)}
          aria-describedby="pii-vault-hint"
        />
        <span className="min-w-0 text-sm text-slate-200">
          Обратимое маскирование реквизитов и контрагентов для облачных моделей
          <span
            id="pii-vault-hint"
            className="mt-1 block break-words text-xs text-slate-400"
          >
            Локальные модели (Ollama, Strata / Ling-3.2-Air, Project Maya, vLLM,
            llama.cpp) всегда работают с полными данными локально без
            маскирования. При обращении к облачным моделям (когда они включены
            оператором) PiiTurnVault автоматически и обратимо подменяет ИНН
            (проверка ФНС mod-11), КПП, расчётные счета (20 цифр), названия
            юрлиц, email и телефоны на токены ⟦PII_...⟧ и расшифровывает ответ
            в SSE-потоке на лету.
          </span>
        </span>
      </label>
    </SectionCard>
  );
}
