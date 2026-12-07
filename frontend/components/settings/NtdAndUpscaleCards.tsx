"use client";

import { useEffect, useState } from "react";
import Link from "next/link";
import { getApiBaseUrl } from "@/lib/api-base";
import { mutFetch } from "@/lib/auth";
import { tz } from "@/lib/user-time";
import UpscaleSettingsCard from "@/components/cad/UpscaleSettingsCard";
import { SectionCard } from "@/components/settings/settings-ui";
import type { NtdControlConfig } from "@/components/settings/settings-types";

const API = getApiBaseUrl();

export function NtdAndUpscaleCards() {
  const [ntdConfig, setNtdConfig] = useState<NtdControlConfig | null>(null);
  const [ntdSaving, setNtdSaving] = useState(false);
  const [ntdSaved, setNtdSaved] = useState(false);
  const [ntdError, setNtdError] = useState<string | null>(null);

  useEffect(() => {
    void fetch(`${API}/api/settings/ntd-control`)
      .then((r) => (r.ok ? r.json() : null))
      .then(setNtdConfig)
      .catch(() => setNtdConfig(null));
  }, []);

  async function handleSaveNtdConfig(mode: NtdControlConfig["mode"]) {
    setNtdSaving(true);
    setNtdError(null);
    try {
      const r = await mutFetch(`${API}/api/settings/ntd-control`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ mode, updated_by: "user" }),
      });
      if (!r.ok) throw new Error(await r.text());
      setNtdConfig(await r.json());
      setNtdSaved(true);
      setTimeout(() => setNtdSaved(false), 2000);
    } catch (e) {
      setNtdError(`Не удалось сохранить режим: ${String(e)}`);
    } finally {
      setNtdSaving(false);
    }
  }

  return (
    <div className="space-y-6">
      {/* Quick links to standalone reference databases */}
      <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
        <Link
          href="/settings/ntd"
          className="flex items-center justify-between rounded-lg border border-border bg-card px-4 py-3 hover:bg-muted/40 transition-colors"
        >
          <div>
            <div className="text-sm font-semibold text-foreground">
              База НТД
            </div>
            <div className="text-xs text-muted-foreground">
              Нормативные документы, пункты и требования
            </div>
          </div>
          <span className="text-sm text-primary shrink-0">Открыть →</span>
        </Link>
        <Link
          href="/settings/norm-cards"
          className="flex items-center justify-between rounded-lg border border-border bg-card px-4 py-3 hover:bg-muted/40 transition-colors"
        >
          <div>
            <div className="text-sm font-semibold text-foreground">
              Карты норм и ОКПД2
            </div>
            <div className="text-xs text-muted-foreground">
              Нормы расхода и справочник позиций
            </div>
          </div>
          <span className="text-sm text-primary shrink-0">Открыть →</span>
        </Link>
      </div>

      {/* NTD control mode */}
      <SectionCard
        title="Нормоконтроль НТД"
        subtitle="Проверка документов по базе НТД — вручную или автоматически после обработки."
        action={
          ntdSaved ? (
            <span className="pt-1 text-xs text-emerald-400">Сохранено</span>
          ) : undefined
        }
      >
        {ntdError && (
          <p className="mb-3 rounded-md border border-red-500/30 bg-red-500/10 px-3 py-2 text-xs text-red-300">
            {ntdError}
          </p>
        )}
        <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
          {[
            {
              mode: "manual" as const,
              title: "Вручную",
              desc: 'Кнопка «Проверить на соответствие НТД» в карточке документа.',
            },
            {
              mode: "auto" as const,
              title: "Автоматически",
              desc: "Нормоконтроль запускается после извлечения данных, без авто-правок.",
            },
          ].map(({ mode, title, desc }) => (
            <button
              key={mode}
              type="button"
              onClick={() => void handleSaveNtdConfig(mode)}
              disabled={ntdSaving}
              className={`rounded-md border p-4 text-left transition disabled:opacity-50 ${
                ntdConfig?.mode === mode
                  ? "border-blue-500 bg-blue-950/30"
                  : "border-slate-700 bg-slate-900/40 hover:border-slate-500"
              }`}
            >
              <span className="block text-sm font-semibold text-slate-100">
                {title}
              </span>
              <span className="mt-1 block text-xs text-slate-400">{desc}</span>
            </button>
          ))}
        </div>
        <p className="mt-3 text-xs text-slate-400">
          Текущий режим:{" "}
          {ntdConfig?.mode === "auto" ? "автоматический" : "ручной"}
          {ntdConfig?.updated_at
            ? ` · обновлено ${new Date(ntdConfig.updated_at).toLocaleString(
                "ru-RU",
                { timeZone: tz() },
              )}`
            : ""}
        </p>
      </SectionCard>

      {/* Drawing upscale before digitization */}
      <UpscaleSettingsCard />
    </div>
  );
}
