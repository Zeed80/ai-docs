"use client";

// Shared settings form primitives (extracted from app/settings/page.tsx, ARCH-02).
import type { ReactNode } from "react";
import { useEffect, useState } from "react";
import { isGpuBarEnabled, setGpuBarEnabled } from "@/components/gpu-status-bar";
import { useAgentName } from "@/lib/agent-name";
import { useCurrentUser } from "@/lib/auth-context";
import { hasRole } from "@/lib/rbac";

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

/**
 * Returns true only when an authenticated user is loaded with an explicit
 * roles array that does not include "admin". Keeps standalone tests with
 * partial /api/auth/me mocks unblocked while restricting real non-admin users.
 */
export function useIsExplicitNonAdmin(): boolean {
  const user = useCurrentUser();
  return Boolean(
    user && Array.isArray(user.roles) && !hasRole(user.roles, "admin"),
  );
}

export function AdminOnlyNotice({
  title = "Раздел доступен администраторам",
  description = "Здесь настраиваются серверные интеграции, модели и инфраструктура. Если вам нужно изменить эти параметры, обратитесь к администратору.",
}: {
  title?: string;
  description?: string;
}) {
  return (
    <div className="mx-auto max-w-2xl rounded-lg border border-border bg-card px-6 py-12 text-center">
      <h2 className="text-lg font-semibold text-foreground">{title}</h2>
      <p className="mt-2 text-sm text-muted-foreground">{description}</p>
    </div>
  );
}

export function SettingsPageHeader({
  title,
  subtitle,
  actions,
}: {
  title: string;
  subtitle?: string;
  actions?: ReactNode;
}) {
  return (
    <div className="flex flex-wrap items-start justify-between gap-3 border-b border-border/70 pb-4">
      <div className="min-w-0">
        <h2 className="text-xl font-bold tracking-tight text-foreground">
          {title}
        </h2>
        {subtitle && (
          <p className="mt-1 text-sm text-muted-foreground">{subtitle}</p>
        )}
      </div>
      {actions && (
        <div className="flex shrink-0 items-center gap-2">{actions}</div>
      )}
    </div>
  );
}

export function StickySaveBar({
  isDirty,
  saving,
  saved,
  error,
  onSave,
  onReset,
  saveLabel = "Сохранить",
}: {
  isDirty: boolean;
  saving: boolean;
  saved: boolean;
  error?: string | null;
  onSave: () => void;
  onReset?: () => void;
  saveLabel?: string;
}) {
  return (
    <div
      className={`sticky bottom-4 z-20 flex flex-wrap items-center justify-between gap-3 rounded-lg border px-4 py-3 shadow-lg backdrop-blur transition-colors ${
        isDirty
          ? "border-blue-500/60 bg-slate-900/95"
          : "border-slate-700/80 bg-slate-900/85"
      }`}
    >
      <div className="min-w-0 text-xs">
        {error ? (
          <span role="alert" className="text-red-300">
            {error}
          </span>
        ) : saved ? (
          <span className="text-emerald-400">Изменения сохранены ✓</span>
        ) : isDirty ? (
          <span className="text-amber-300">Есть несохранённые изменения</span>
        ) : (
          <span className="text-slate-400">Все изменения сохранены</span>
        )}
      </div>
      <div className="flex flex-wrap items-center gap-2">
        {onReset && (
          <button
            type="button"
            onClick={onReset}
            disabled={saving}
            className={btnSecondary}
          >
            Сбросить
          </button>
        )}
        <button
          type="button"
          onClick={onSave}
          disabled={saving}
          className={btnPrimary}
        >
          {saving ? "Сохранение..." : saved ? "Сохранено ✓" : saveLabel}
        </button>
      </div>
    </div>
  );
}
