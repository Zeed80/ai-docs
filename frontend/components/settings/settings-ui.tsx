"use client";

// Shared settings form primitives (extracted from app/settings/page.tsx, ARCH-02).
import type { ReactNode } from "react";
import { useEffect, useState } from "react";
import { isGpuBarEnabled, setGpuBarEnabled } from "@/components/gpu-status-bar";
import { useAgentName } from "@/lib/agent-name";

export const inputCls =
  "w-full rounded-md border border-slate-600 bg-slate-900 px-3 py-2 text-sm text-slate-200 focus:outline-none focus:ring-2 focus:ring-blue-500 disabled:opacity-50";
export const selectCls =
  "w-full rounded-md border border-slate-600 bg-slate-900 px-3 py-2 text-sm text-slate-200 focus:outline-none focus:ring-2 focus:ring-blue-500";
export const btnPrimary =
  "px-4 py-2 bg-blue-600 text-white text-sm rounded-lg hover:bg-blue-700 disabled:opacity-50 transition-colors";
export const btnSecondary =
  "px-4 py-2 bg-slate-700 text-slate-100 text-sm rounded-lg hover:bg-slate-600 disabled:opacity-50 transition-colors";

export function fmtBytes(b: number) {
  if (b >= 1e9) return (b / 1e9).toFixed(1) + " GB";
  if (b >= 1e6) return (b / 1e6).toFixed(0) + " MB";
  return b + " B";
}

// A list from the API, or empty: an error body is an object, and .map/.filter
// on it took the whole settings page down («agentTasks.filter is not a
// function»).
export function asList<T>(value: unknown): T[] {
  return Array.isArray(value) ? (value as T[]) : [];
}

export function unwrapProposalValue(value: unknown): unknown {
  if (
    value &&
    typeof value === "object" &&
    !Array.isArray(value) &&
    Object.keys(value).length === 1 &&
    "value" in value
  ) {
    return (value as { value: unknown }).value;
  }
  return value;
}

export function formatProposalValue(value: unknown): string {
  const unwrapped = unwrapProposalValue(value);
  if (unwrapped === null || unwrapped === undefined) return "null";
  if (typeof unwrapped === "string") return unwrapped;
  return JSON.stringify(unwrapped, null, 2);
}

export function Field({
  label,
  hint,
  children,
}: {
  label: string;
  hint?: string;
  children: ReactNode;
}) {
  return (
    <div>
      <label className="block text-sm font-medium text-slate-300 mb-1">
        {label}
      </label>
      {children}
      {hint && <p className="mt-1 text-xs text-slate-400">{hint}</p>}
    </div>
  );
}

export function SectionCard({
  title,
  subtitle,
  action,
  children,
}: {
  title: ReactNode;
  subtitle?: string;
  action?: ReactNode;
  children?: ReactNode;
}) {
  return (
    <section className="bg-slate-800 border border-slate-700 rounded-lg p-6">
      <div className="flex items-start justify-between gap-4 mb-4">
        <div>
          <h2 className="text-lg font-semibold">{title}</h2>
          {subtitle && (
            <p className="mt-1 text-sm text-slate-400">{subtitle}</p>
          )}
        </div>
        {action}
      </div>
      {children}
    </section>
  );
}

export function GpuBarToggleCard() {
  const agentName = useAgentName();
  const [enabled, setEnabled] = useState(true);
  useEffect(() => {
    setEnabled(isGpuBarEnabled());
  }, []);
  return (
    <SectionCard
      title="Телеметрия GPU и CPU"
      subtitle={`Компактные строки с загрузкой, температурами, частотой, VRAM и мощностью над окном агента «${agentName}»; клик по мощности GPU или частоте CPU открывает управление лимитами. Настройка хранится в этом браузере.`}
    >
      <label className="flex items-center gap-2 text-sm text-slate-200">
        <input
          type="checkbox"
          checked={enabled}
          onChange={(e) => {
            setEnabled(e.target.checked);
            setGpuBarEnabled(e.target.checked);
          }}
        />
        Показывать телеметрию GPU и CPU над окном агента
      </label>
    </SectionCard>
  );
}

export function SaveRow({
  saving,
  saved,
  onSave,
  onReset,
  saveLabel = "Сохранить",
}: {
  saving: boolean;
  saved: boolean;
  onSave: () => void;
  onReset?: () => void;
  saveLabel?: string;
}) {
  return (
    <div className="flex items-center gap-3 pt-2">
      <button onClick={onSave} disabled={saving} className={btnPrimary}>
        {saving ? "Сохранение..." : saved ? "Сохранено ✓" : saveLabel}
      </button>
      {onReset && (
        <button onClick={onReset} disabled={saving} className={btnSecondary}>
          Сбросить
        </button>
      )}
    </div>
  );
}
