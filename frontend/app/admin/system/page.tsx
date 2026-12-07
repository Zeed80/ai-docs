"use client";

import { useEffect, useState } from "react";
import { getApiBaseUrl } from "@/lib/api-base";
import { mutFetch } from "@/lib/auth";
import { ProtectedRoute } from "@/components/auth/protected-route";

const API = getApiBaseUrl();

interface SystemStatus {
  db: string;
  redis: string;
  celery: string;
  ai_providers: Record<string, string>;
  active_users_count: number;
  pending_approvals_count: number;
}

function StatusBadge({ value }: { value: string }) {
  const ok = value === "ok";
  return (
    <span
      className={`inline-flex items-center px-2 py-0.5 rounded text-xs font-medium ${ok ? "bg-green-100 text-green-800 dark:bg-green-900 dark:text-green-200" : "bg-red-100 text-red-800 dark:bg-red-900 dark:text-red-200"}`}
    >
      {ok ? "ОК" : value}
    </span>
  );
}

function StatCard({ label, value }: { label: string; value: string | number }) {
  return (
    <div className="rounded-lg border border-border bg-card p-4">
      <p className="text-sm text-muted-foreground">{label}</p>
      <p className="mt-1 text-2xl font-bold">{value}</p>
    </div>
  );
}

function SystemContent() {
  const [status, setStatus] = useState<SystemStatus | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  const [purgeConfirm, setPurgeConfirm] = useState("");
  const [purgeBusy, setPurgeBusy] = useState(false);
  const [purgeMessage, setPurgeMessage] = useState<string | null>(null);

  const [whPurgeConfirm, setWhPurgeConfirm] = useState("");
  const [whPurgeBusy, setWhPurgeBusy] = useState(false);
  const [whPurgeMessage, setWhPurgeMessage] = useState<string | null>(null);

  async function handleDevelopmentPurge() {
    if (purgeConfirm !== "DELETE ALL DOCUMENT DATA") return;
    if (!confirm("Полностью удалить все документы и связанные записи БД?"))
      return;
    setPurgeBusy(true);
    setPurgeMessage(null);
    try {
      const r = await mutFetch(`${API}/api/documents/dev/purge-all`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ confirm: purgeConfirm, delete_files: true }),
      });
      if (!r.ok) throw new Error(await r.text());
      const data = await r.json();
      setPurgeMessage(
        `Очистка выполнена: найдено ${data.documents_seen}, удалено ${data.deleted}`,
      );
      setPurgeConfirm("");
    } catch (e) {
      const detail = e instanceof Error ? e.message : "";
      setPurgeMessage(
        detail
          ? `Не удалось выполнить полную очистку: ${detail}`
          : "Не удалось выполнить полную очистку",
      );
    } finally {
      setPurgeBusy(false);
    }
  }

  async function handleWarehousePurge() {
    if (whPurgeConfirm !== "DELETE ALL WAREHOUSE DATA") return;
    if (!confirm("Полностью очистить склад (остатки, движения, приёмки)?"))
      return;
    setWhPurgeBusy(true);
    setWhPurgeMessage(null);
    try {
      const r = await mutFetch(`${API}/api/documents/dev/purge-warehouse`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ confirm: whPurgeConfirm }),
      });
      if (!r.ok) throw new Error(await r.text());
      const data = await r.json();
      setWhPurgeMessage(`Склад очищен: удалено записей ${data.deleted}`);
      setWhPurgeConfirm("");
    } catch (e) {
      const detail = e instanceof Error ? e.message : "";
      setWhPurgeMessage(
        detail
          ? `Не удалось очистить склад: ${detail}`
          : "Не удалось очистить склад",
      );
    } finally {
      setWhPurgeBusy(false);
    }
  }

  useEffect(() => {
    fetch(`${API}/api/admin/system-status`, { credentials: "include" })
      .then((r) => {
        if (!r.ok) throw new Error(`HTTP ${r.status}`);
        return r.json();
      })
      .then(setStatus)
      .catch((e) => setError(e.message))
      .finally(() => setLoading(false));
  }, []);

  if (loading)
    return <div className="text-muted-foreground text-sm">Загрузка...</div>;
  if (error)
    return <div className="text-destructive text-sm">Ошибка: {error}</div>;
  if (!status) return null;

  return (
    <div className="space-y-6">
      <div className="grid grid-cols-2 gap-4 sm:grid-cols-4">
        <StatCard
          label="Активных пользователей"
          value={status.active_users_count}
        />
        <StatCard
          label="Ожидают решения"
          value={status.pending_approvals_count}
        />
      </div>

      <div className="rounded-lg border border-border bg-card p-4 space-y-3">
        <h2 className="text-sm font-semibold">Состояние системы</h2>
        <div className="grid grid-cols-2 gap-3 text-sm sm:grid-cols-4">
          <div className="flex items-center justify-between gap-2">
            <span className="text-muted-foreground">База данных</span>
            <StatusBadge value={status.db} />
          </div>
          <div className="flex items-center justify-between gap-2">
            <span className="text-muted-foreground">Redis</span>
            <StatusBadge value={status.redis} />
          </div>
          <div className="flex items-center justify-between gap-2">
            <span className="text-muted-foreground">Celery</span>
            <StatusBadge value={status.celery} />
          </div>
        </div>
        {Object.keys(status.ai_providers).length > 0 && (
          <div>
            <p className="text-xs text-muted-foreground mb-2">AI-провайдеры</p>
            <div className="flex flex-wrap gap-2">
              {Object.entries(status.ai_providers).map(([name, val]) => (
                <div key={name} className="flex items-center gap-1.5">
                  <span className="text-xs">{name}</span>
                  <StatusBadge value={val} />
                </div>
              ))}
            </div>
          </div>
        )}
      </div>

      {/* Danger zone moved out of regular user settings */}
      <details className="rounded-lg border border-red-900/60 bg-red-950/15">
        <summary className="cursor-pointer px-4 py-3 text-sm font-semibold text-red-200 select-none">
          Опасная зона — очистка данных
        </summary>
        <div className="space-y-4 border-t border-red-900/50 p-4">
          <section className="rounded-lg border border-red-900 bg-red-950/20 p-4">
            <h3 className="text-base font-semibold text-red-100">
              Полная очистка документов
            </h3>
            <p className="mt-1 text-xs text-red-200/80">
              Удаляет все документы, файлы и связанные записи: извлечения,
              память, граф знаний, НТД-проверки, счета, техпроцессы, BOM,
              поставщиков и склад (остатки, движения, приёмки).
            </p>
            <div className="mt-3 flex flex-col gap-2 sm:flex-row">
              <input
                value={purgeConfirm}
                onChange={(e) => setPurgeConfirm(e.target.value)}
                placeholder='Введите "DELETE ALL DOCUMENT DATA"'
                className="flex-1 rounded-md border border-red-900 bg-slate-950 px-3 py-2 text-sm text-slate-100"
              />
              <button
                type="button"
                onClick={() => void handleDevelopmentPurge()}
                disabled={
                  purgeBusy || purgeConfirm !== "DELETE ALL DOCUMENT DATA"
                }
                className="rounded-md bg-red-700 px-4 py-2 text-sm text-white hover:bg-red-600 disabled:opacity-50"
              >
                {purgeBusy ? "Очищаю..." : "Очистить всё"}
              </button>
            </div>
            {purgeMessage && (
              <p className="mt-2 text-xs text-red-100">{purgeMessage}</p>
            )}
          </section>

          <section className="rounded-lg border border-red-900 bg-red-950/20 p-4">
            <h3 className="text-base font-semibold text-red-100">
              Полная очистка склада
            </h3>
            <p className="mt-1 text-xs text-red-200/80">
              Удаляет только складские данные: остатки (номенклатуру), движения
              и приёмки. Документы и каталог нормализации не затрагиваются.
            </p>
            <div className="mt-3 flex flex-col gap-2 sm:flex-row">
              <input
                value={whPurgeConfirm}
                onChange={(e) => setWhPurgeConfirm(e.target.value)}
                placeholder='Введите "DELETE ALL WAREHOUSE DATA"'
                className="flex-1 rounded-md border border-red-900 bg-slate-950 px-3 py-2 text-sm text-slate-100"
              />
              <button
                type="button"
                onClick={() => void handleWarehousePurge()}
                disabled={
                  whPurgeBusy || whPurgeConfirm !== "DELETE ALL WAREHOUSE DATA"
                }
                className="rounded-md bg-red-700 px-4 py-2 text-sm text-white hover:bg-red-600 disabled:opacity-50"
              >
                {whPurgeBusy ? "Очищаю..." : "Очистить склад"}
              </button>
            </div>
            {whPurgeMessage && (
              <p className="mt-2 text-xs text-red-100">{whPurgeMessage}</p>
            )}
          </section>
        </div>
      </details>
    </div>
  );
}

export default function AdminSystemPage() {
  return (
    <ProtectedRoute requiredRoles={["admin"]}>
      <SystemContent />
    </ProtectedRoute>
  );
}
