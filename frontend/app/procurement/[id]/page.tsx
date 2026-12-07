"use client";

import { getApiBaseUrl } from "@/lib/api-base";
import { apiFetch, mutFetch } from "@/lib/auth";
import { tz } from "@/lib/user-time";
import Link from "next/link";
import { useParams, useRouter } from "next/navigation";
import { useCallback, useEffect, useMemo, useState } from "react";

const API = getApiBaseUrl();

interface PurchaseRequestItem {
  name: string;
  qty: number;
  unit: string;
  target_price?: number | null;
  canonical_item_id?: string | null;
}

interface PurchaseRequestDetail {
  id: string;
  title: string;
  requested_by: string;
  status: string;
  items: PurchaseRequestItem[];
  deadline: string | null;
  notes: string | null;
  compare_session_id: string | null;
  approval_id: string | null;
  created_at: string;
  updated_at: string;
}

interface SupplierOption {
  id: string;
  name: string;
  inn: string | null;
  contact_email: string | null;
}

interface CompareSessionOption {
  id: string;
  name: string;
  status: string;
}

interface EditableItem {
  name: string;
  qty: string;
  unit: string;
  target_price: string;
  canonical_item_id?: string | null;
}

const WORKFLOW_STEPS = [
  { key: "draft", label: "Черновик" },
  { key: "approved", label: "Одобрена" },
  { key: "rfq_sent", label: "КП отправлен" },
  { key: "offers_received", label: "КП получены" },
  { key: "completed", label: "Завершена" },
] as const;

const STATUS_LABELS: Record<string, string> = {
  draft: "Черновик",
  approved: "Одобрена",
  rfq_sent: "КП отправлен",
  offers_received: "КП получены",
  completed: "Завершена",
  cancelled: "Отменена",
};

const STATUS_COLORS: Record<string, string> = {
  draft: "bg-slate-700 text-slate-200 border-slate-600",
  approved: "bg-blue-900/60 text-blue-200 border-blue-700/60",
  rfq_sent: "bg-amber-900/50 text-amber-200 border-amber-700/60",
  offers_received: "bg-indigo-900/60 text-indigo-200 border-indigo-700/60",
  completed: "bg-emerald-900/60 text-emerald-200 border-emerald-700/60",
  cancelled: "bg-red-900/50 text-red-200 border-red-700/60",
};

function formatApiError(data: unknown, fallback: string): string {
  if (!data || typeof data !== "object") return fallback;
  const detail = (data as { detail?: unknown }).detail;
  if (typeof detail === "string" && detail.trim()) return detail;
  if (Array.isArray(detail)) {
    const msgs = detail
      .map((entry) =>
        entry && typeof entry === "object" && "msg" in entry
          ? String((entry as { msg: unknown }).msg)
          : String(entry),
      )
      .filter(Boolean);
    if (msgs.length > 0) return msgs.join("; ");
  }
  return fallback;
}

function toDatetimeLocal(iso: string | null | undefined): string {
  if (!iso) return "";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "";
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

function fmtMoney(n: number): string {
  return n.toLocaleString("ru-RU", {
    minimumFractionDigits: 0,
    maximumFractionDigits: 2,
  });
}

export default function PurchaseRequestDetailPage() {
  const params = useParams();
  const router = useRouter();
  const id = String(params.id ?? "");

  const [request, setRequest] = useState<PurchaseRequestDetail | null>(null);
  const [loading, setLoading] = useState(true);
  const [notFound, setNotFound] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [successMsg, setSuccessMsg] = useState<string | null>(null);

  // Editable fields
  const [title, setTitle] = useState("");
  const [deadline, setDeadline] = useState("");
  const [notes, setNotes] = useState("");
  const [compareSessionId, setCompareSessionId] = useState("");
  const [items, setItems] = useState<EditableItem[]>([]);
  const [saving, setSaving] = useState(false);
  const [transitioning, setTransitioning] = useState(false);

  // Suppliers & Compare sessions
  const [suppliers, setSuppliers] = useState<SupplierOption[]>([]);
  const [compareSessions, setCompareSessions] = useState<CompareSessionOption[]>([]);
  const [showRfqPanel, setShowRfqPanel] = useState(false);
  const [selectedSupplierIds, setSelectedSupplierIds] = useState<Set<string>>(new Set());
  const [rfqNote, setRfqNote] = useState("");
  const [sendingRfq, setSendingRfq] = useState(false);
  const [rfqResult, setRfqResult] = useState<{
    draftCount: number;
    supplierCount: number;
  } | null>(null);

  // Delete confirmation
  const [confirmPermanentDelete, setConfirmPermanentDelete] = useState(false);
  const [deleting, setDeleting] = useState(false);

  const hydrateForm = useCallback((data: PurchaseRequestDetail) => {
    setTitle(data.title ?? "");
    setDeadline(toDatetimeLocal(data.deadline));
    setNotes(data.notes ?? "");
    setCompareSessionId(data.compare_session_id ?? "");
    setItems(
      (data.items ?? []).map((it) => ({
        name: it.name ?? "",
        qty: String(it.qty ?? 1),
        unit: it.unit ?? "шт.",
        target_price:
          it.target_price != null && !Number.isNaN(Number(it.target_price))
            ? String(it.target_price)
            : "",
        canonical_item_id: it.canonical_item_id ?? null,
      })),
    );
  }, []);

  const loadData = useCallback(async () => {
    if (!id) return;
    setLoading(true);
    setError(null);
    setNotFound(false);
    try {
      const [reqRes, supRes, cmpRes] = await Promise.all([
        apiFetch(`${API}/api/purchase-requests/${id}`),
        apiFetch(`${API}/api/suppliers?role=supplier`).catch(() => null),
        apiFetch(`${API}/api/compare`).catch(() => null),
      ]);

      if (reqRes.status === 404) {
        setNotFound(true);
        setRequest(null);
        return;
      }
      if (!reqRes.ok) {
        const errData = await reqRes.json().catch(() => null);
        setError(formatApiError(errData, `Ошибка загрузки заявки (${reqRes.status})`));
        return;
      }
      const data: PurchaseRequestDetail = await reqRes.json();
      setRequest(data);
      hydrateForm(data);

      if (supRes && supRes.ok) {
        const sData = await supRes.json().catch(() => []);
        setSuppliers(Array.isArray(sData) ? sData : (sData.items ?? []));
      }
      if (cmpRes && cmpRes.ok) {
        const cData = await cmpRes.json().catch(() => []);
        setCompareSessions(Array.isArray(cData) ? cData : (cData.items ?? []));
      }
    } catch {
      setError("Не удалось загрузить данные заявки");
    } finally {
      setLoading(false);
    }
  }, [id, hydrateForm]);

  useEffect(() => {
    loadData();
  }, [loadData]);

  const plannedTotal = useMemo(() => {
    return items.reduce((acc, it) => {
      const q = Number(it.qty);
      const p = Number(it.target_price);
      if (Number.isFinite(q) && Number.isFinite(p) && q > 0 && p > 0) {
        return acc + q * p;
      }
      return acc;
    }, 0);
  }, [items]);

  const currentStepIndex = useMemo(() => {
    if (!request) return 0;
    return WORKFLOW_STEPS.findIndex((s) => s.key === request.status);
  }, [request]);

  function addItemRow() {
    setItems((prev) => [
      ...prev,
      { name: "", qty: "1", unit: "шт.", target_price: "", canonical_item_id: null },
    ]);
  }

  function updateItemRow(idx: number, field: keyof EditableItem, value: string) {
    setItems((prev) =>
      prev.map((row, i) => (i === idx ? { ...row, [field]: value } : row)),
    );
  }

  function removeItemRow(idx: number) {
    setItems((prev) => prev.filter((_, i) => i !== idx));
  }

  async function handleSave() {
    if (!request) return;
    const validItems = items
      .filter((it) => it.name.trim())
      .map((it) => ({
        name: it.name.trim(),
        qty: Math.max(0.001, Number(it.qty) || 1),
        unit: it.unit.trim() || "шт.",
        target_price:
          it.target_price.trim() !== "" && Number.isFinite(Number(it.target_price))
            ? Number(it.target_price)
            : null,
        canonical_item_id: it.canonical_item_id ?? null,
      }));
    if (!title.trim() || validItems.length === 0) {
      setError("Укажите название заявки и хотя бы одну позицию");
      return;
    }

    setSaving(true);
    setError(null);
    setSuccessMsg(null);
    try {
      const res = await mutFetch(`${API}/api/purchase-requests/${request.id}`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          title: title.trim(),
          deadline: deadline ? new Date(deadline).toISOString() : null,
          notes: notes.trim() || null,
          compare_session_id: compareSessionId || null,
          items: validItems,
        }),
      });
      if (!res.ok) {
        const errData = await res.json().catch(() => null);
        setError(formatApiError(errData, "Не удалось сохранить изменения"));
        return;
      }
      const updated: PurchaseRequestDetail = await res.json();
      setRequest(updated);
      hydrateForm(updated);
      setSuccessMsg("Изменения сохранены");
    } catch {
      setError("Ошибка сети при сохранении");
    } finally {
      setSaving(false);
    }
  }

  async function transitionStatus(nextStatus: string) {
    if (!request) return;
    setTransitioning(true);
    setError(null);
    setSuccessMsg(null);
    try {
      const res = await mutFetch(`${API}/api/purchase-requests/${request.id}`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ status: nextStatus }),
      });
      if (!res.ok) {
        const errData = await res.json().catch(() => null);
        setError(formatApiError(errData, "Не удалось сменить статус"));
        return;
      }
      const updated: PurchaseRequestDetail = await res.json();
      setRequest(updated);
      setSuccessMsg(`Статус обновлён: ${STATUS_LABELS[nextStatus] ?? nextStatus}`);
    } catch {
      setError("Ошибка сети при смене статуса");
    } finally {
      setTransitioning(false);
    }
  }

  async function handleCancel() {
    if (!request) return;
    setDeleting(true);
    setError(null);
    setSuccessMsg(null);
    try {
      const res = await mutFetch(`${API}/api/purchase-requests/${request.id}`, {
        method: "DELETE",
      });
      if (!res.ok) {
        const errData = await res.json().catch(() => null);
        setError(formatApiError(errData, "Не удалось отменить заявку"));
        return;
      }
      await loadData();
      setSuccessMsg("Заявка переведена в статус «Отменена»");
    } catch {
      setError("Ошибка сети при отмене заявки");
    } finally {
      setDeleting(false);
    }
  }

  async function handlePermanentDelete() {
    if (!request) return;
    setDeleting(true);
    setError(null);
    try {
      const res = await mutFetch(
        `${API}/api/purchase-requests/${request.id}?permanent=true`,
        { method: "DELETE" },
      );
      if (!res.ok) {
        const errData = await res.json().catch(() => null);
        setError(formatApiError(errData, "Не удалось удалить заявку"));
        return;
      }
      router.push("/procurement");
    } catch {
      setError("Ошибка сети при удалении заявки");
    } finally {
      setDeleting(false);
    }
  }

  function toggleSupplier(sid: string) {
    setSelectedSupplierIds((prev) => {
      const next = new Set(prev);
      if (next.has(sid)) next.delete(sid);
      else next.add(sid);
      return next;
    });
  }

  async function handleSendRfq() {
    if (!request || selectedSupplierIds.size === 0) return;
    setSendingRfq(true);
    setError(null);
    setRfqResult(null);
    try {
      const res = await mutFetch(
        `${API}/api/purchase-requests/${request.id}/send-rfq`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            supplier_ids: Array.from(selectedSupplierIds),
            custom_note: rfqNote.trim() || null,
          }),
        },
      );
      if (!res.ok) {
        const errData = await res.json().catch(() => null);
        setError(formatApiError(errData, "Не удалось сформировать запросы КП"));
        return;
      }
      const data = await res.json();
      setRfqResult({
        draftCount: Array.isArray(data.draft_email_ids)
          ? data.draft_email_ids.length
          : 0,
        supplierCount: data.supplier_count ?? selectedSupplierIds.size,
      });
      setShowRfqPanel(false);
      await loadData();
    } catch {
      setError("Ошибка сети при формировании черновиков КП");
    } finally {
      setSendingRfq(false);
    }
  }

  if (loading) {
    return (
      <div className="p-6 max-w-6xl mx-auto text-sm text-slate-400">
        Загрузка заявки на закупку...
      </div>
    );
  }

  if (notFound || !request) {
    return (
      <div className="p-6 max-w-4xl mx-auto">
        <Link
          href="/procurement"
          className="text-sm text-indigo-400 hover:text-indigo-300 inline-block mb-4"
        >
          ← Вернуться в Закупки
        </Link>
        <div className="bg-slate-800 border border-slate-700 rounded-lg p-8 text-center">
          <p className="text-slate-200 font-medium mb-2">Заявка на закупку не найдена</p>
          <p className="text-xs text-slate-400">
            Возможно, она была удалена или указан неверный идентификатор.
          </p>
        </div>
      </div>
    );
  }

  const isFromTooling =
    (request.notes ?? "").toLowerCase().includes("сапр тп") ||
    (request.notes ?? "").toLowerCase().includes("дефицит") ||
    request.title.toLowerCase().includes("инструмент");

  return (
    <div className="p-4 sm:p-6 max-w-6xl mx-auto space-y-5">
      {/* Breadcrumb & header */}
      <div className="flex flex-col gap-3 sm:flex-row sm:items-start sm:justify-between">
        <div className="min-w-0">
          <Link
            href="/procurement"
            className="text-xs text-slate-400 hover:text-slate-200 inline-block mb-2"
          >
            ← Закупки / Заявки на закупку
          </Link>
          <div className="flex flex-wrap items-center gap-2">
            <span
              className={`px-2.5 py-0.5 rounded text-xs font-medium border ${STATUS_COLORS[request.status] ?? "bg-slate-700 text-slate-200 border-slate-600"}`}
            >
              {STATUS_LABELS[request.status] ?? request.status}
            </span>
            {isFromTooling && (
              <span className="px-2 py-0.5 rounded text-[11px] font-medium bg-cyan-900/50 text-cyan-200 border border-cyan-700/50">
                САПР ТП / Дефицит инструмента
              </span>
            )}
            <span className="text-xs text-slate-400">
              Автор: {request.requested_by} · Создана{" "}
              {new Date(request.created_at).toLocaleDateString("ru-RU", {
                timeZone: tz(),
              })}
            </span>
          </div>
          <h1 className="text-xl font-semibold text-slate-100 mt-1.5 break-words">
            {request.title}
          </h1>
        </div>

        {/* Workflow action buttons */}
        <div className="flex flex-wrap gap-2 shrink-0">
          {request.status === "draft" && (
            <button
              type="button"
              onClick={() => transitionStatus("approved")}
              disabled={transitioning}
              className="px-3 py-1.5 text-xs font-medium bg-blue-600 hover:bg-blue-500 text-white rounded disabled:opacity-50"
            >
              Одобрить заявку
            </button>
          )}
          {(request.status === "draft" || request.status === "approved") && (
            <button
              type="button"
              onClick={() => setShowRfqPanel((v) => !v)}
              className="px-3 py-1.5 text-xs font-medium bg-amber-600 hover:bg-amber-500 text-white rounded"
            >
              Отправить запрос КП (RFQ)
            </button>
          )}
          {request.status === "rfq_sent" && (
            <button
              type="button"
              onClick={() => transitionStatus("offers_received")}
              disabled={transitioning}
              className="px-3 py-1.5 text-xs font-medium bg-indigo-600 hover:bg-indigo-500 text-white rounded disabled:opacity-50"
            >
              Отметить: КП получены
            </button>
          )}
          {(request.status === "offers_received" ||
            request.status === "approved" ||
            request.status === "rfq_sent") && (
            <button
              type="button"
              onClick={() => transitionStatus("completed")}
              disabled={transitioning}
              className="px-3 py-1.5 text-xs font-medium bg-emerald-600 hover:bg-emerald-500 text-white rounded disabled:opacity-50"
            >
              Завершить закупку
            </button>
          )}
          {request.status === "cancelled" && (
            <button
              type="button"
              onClick={() => transitionStatus("draft")}
              disabled={transitioning}
              className="px-3 py-1.5 text-xs font-medium bg-slate-700 hover:bg-slate-600 text-slate-100 rounded disabled:opacity-50"
            >
              Вернуть в черновик
            </button>
          )}
        </div>
      </div>

      {/* 5-step workflow progress bar */}
      <div className="bg-slate-800/80 border border-slate-700 rounded-lg p-3">
        {request.status === "cancelled" ? (
          <div className="flex items-center justify-between text-xs text-red-300">
            <span>Заявка отменена. Вы можете вернуть её в черновик или удалить навсегда.</span>
          </div>
        ) : (
          <div className="grid grid-cols-2 sm:grid-cols-5 gap-2">
            {WORKFLOW_STEPS.map((step, idx) => {
              const isActive = idx === currentStepIndex;
              const isDone = currentStepIndex >= 0 && idx < currentStepIndex;
              return (
                <div
                  key={step.key}
                  className={`flex items-center gap-2 px-2.5 py-2 rounded border text-xs ${
                    isActive
                      ? "bg-indigo-900/50 border-indigo-500 text-indigo-100 font-medium"
                      : isDone
                        ? "bg-emerald-900/30 border-emerald-700/60 text-emerald-200"
                        : "bg-slate-900/50 border-slate-700 text-slate-400"
                  }`}
                >
                  <span
                    className={`w-5 h-5 rounded-full flex items-center justify-center text-[11px] shrink-0 ${
                      isActive
                        ? "bg-indigo-500 text-white"
                        : isDone
                          ? "bg-emerald-600 text-white"
                          : "bg-slate-700 text-slate-300"
                    }`}
                  >
                    {isDone ? "✓" : idx + 1}
                  </span>
                  <span className="truncate">{step.label}</span>
                </div>
              );
            })}
          </div>
        )}
      </div>

      {/* Alerts */}
      {error && (
        <div className="px-4 py-2.5 bg-red-900/30 border border-red-700/60 rounded-lg text-sm text-red-300">
          {error}
        </div>
      )}
      {successMsg && (
        <div className="px-4 py-2.5 bg-emerald-900/30 border border-emerald-700/60 rounded-lg text-sm text-emerald-300">
          {successMsg}
        </div>
      )}
      {rfqResult && (
        <div className="px-4 py-3 bg-amber-900/30 border border-amber-700/60 rounded-lg text-sm text-amber-200 flex flex-wrap items-center justify-between gap-2">
          <span>
            Сформировано черновиков писем КП: <strong>{rfqResult.draftCount}</strong>{" "}
            для {rfqResult.supplierCount} поставщ. Статус переведён в «КП отправлен».
          </span>
          <Link
            href="/email"
            className="px-3 py-1 bg-amber-600 hover:bg-amber-500 text-white rounded text-xs font-medium"
          >
            Открыть черновики в Почте →
          </Link>
        </div>
      )}

      {/* RFQ Dispatch Panel */}
      {showRfqPanel && (
        <div className="bg-slate-800 border border-amber-700/50 rounded-lg p-4 space-y-3">
          <div className="flex items-center justify-between">
            <h2 className="text-sm font-semibold text-amber-200">
              Отправка запроса коммерческого предложения (RFQ) поставщикам
            </h2>
            <button
              type="button"
              onClick={() => setShowRfqPanel(false)}
              className="text-xs text-slate-400 hover:text-slate-200"
            >
              Скрыть
            </button>
          </div>
          {suppliers.length === 0 ? (
            <p className="text-xs text-slate-400">
              Список поставщиков пуст. Добавьте поставщиков в разделе{" "}
              <Link href="/suppliers" className="text-indigo-400 underline">
                Поставщики
              </Link>
              .
            </p>
          ) : (
            <div className="grid sm:grid-cols-2 gap-2 max-h-56 overflow-y-auto pr-1">
              {suppliers.map((sup) => {
                const checked = selectedSupplierIds.has(sup.id);
                return (
                  <label
                    key={sup.id}
                    className={`flex items-start gap-2.5 p-2.5 rounded border cursor-pointer text-xs transition-colors ${
                      checked
                        ? "bg-amber-900/30 border-amber-600 text-slate-100"
                        : "bg-slate-900/50 border-slate-700 text-slate-300 hover:border-slate-600"
                    }`}
                  >
                    <input
                      type="checkbox"
                      checked={checked}
                      onChange={() => toggleSupplier(sup.id)}
                      className="mt-0.5 accent-amber-500"
                    />
                    <div className="min-w-0">
                      <div className="font-medium truncate">{sup.name}</div>
                      <div className="text-[11px] text-slate-400 truncate">
                        {sup.inn ? `ИНН ${sup.inn}` : "ИНН не указан"} ·{" "}
                        {sup.contact_email || "Email не указан"}
                      </div>
                    </div>
                  </label>
                );
              })}
            </div>
          )}
          <div>
            <label className="block text-xs text-slate-400 mb-1">
              Дополнительный комментарий в письмо КП (опционально)
            </label>
            <textarea
              value={rfqNote}
              onChange={(e) => setRfqNote(e.target.value)}
              rows={2}
              placeholder="Укажите требования к срокам поставки, НДС, сертификатам..."
              className="w-full px-3 py-2 bg-slate-900/70 border border-slate-700 rounded text-xs text-slate-100 focus:outline-none focus:border-amber-500"
            />
          </div>
          <div className="flex items-center justify-between gap-2 pt-1">
            <span className="text-xs text-slate-400">
              Выбрано поставщиков: {selectedSupplierIds.size}
            </span>
            <button
              type="button"
              onClick={handleSendRfq}
              disabled={sendingRfq || selectedSupplierIds.size === 0}
              className="px-4 py-1.5 text-xs font-medium bg-amber-600 hover:bg-amber-500 text-white rounded disabled:opacity-50"
            >
              {sendingRfq
                ? "Формирование черновиков..."
                : "Сформировать черновики писем КП"}
            </button>
          </div>
        </div>
      )}

      {/* Metadata & Linked Compare Session */}
      <div className="grid lg:grid-cols-3 gap-4">
        <div className="lg:col-span-2 bg-slate-800 border border-slate-700 rounded-lg p-4 space-y-3">
          <h2 className="text-sm font-semibold text-slate-200">Реквизиты заявки</h2>
          <div>
            <label className="block text-xs text-slate-400 mb-1">Название заявки</label>
            <input
              value={title}
              onChange={(e) => setTitle(e.target.value)}
              className="w-full px-3 py-2 bg-slate-900/70 border border-slate-700 rounded text-sm text-slate-100 focus:outline-none focus:border-indigo-500"
            />
          </div>
          <div className="grid sm:grid-cols-2 gap-3">
            <div>
              <label className="block text-xs text-slate-400 mb-1">Срок подачи КП</label>
              <input
                type="datetime-local"
                value={deadline}
                onChange={(e) => setDeadline(e.target.value)}
                className="w-full px-3 py-2 bg-slate-900/70 border border-slate-700 rounded text-sm text-slate-100 focus:outline-none focus:border-indigo-500"
              />
            </div>
            <div>
              <label className="block text-xs text-slate-400 mb-1">
                Связанная сессия сравнения КП
              </label>
              <div className="flex gap-2">
                <select
                  value={compareSessionId}
                  onChange={(e) => setCompareSessionId(e.target.value)}
                  className="flex-1 min-w-0 px-3 py-2 bg-slate-900/70 border border-slate-700 rounded text-sm text-slate-100 focus:outline-none focus:border-indigo-500"
                >
                  <option value="">— не привязана —</option>
                  {compareSessions.map((cs) => (
                    <option key={cs.id} value={cs.id}>
                      {cs.name} ({cs.status})
                    </option>
                  ))}
                </select>
                {compareSessionId && (
                  <Link
                    href={`/compare/${compareSessionId}`}
                    className="px-3 py-2 bg-slate-700 hover:bg-slate-600 text-slate-100 rounded text-xs whitespace-nowrap flex items-center"
                  >
                    Открыть КП
                  </Link>
                )}
              </div>
            </div>
          </div>
          <div>
            <label className="block text-xs text-slate-400 mb-1">Примечания</label>
            <textarea
              value={notes}
              onChange={(e) => setNotes(e.target.value)}
              rows={2}
              className="w-full px-3 py-2 bg-slate-900/70 border border-slate-700 rounded text-sm text-slate-100 focus:outline-none focus:border-indigo-500"
            />
          </div>
        </div>

        {/* Budget & Danger Zone */}
        <div className="bg-slate-800 border border-slate-700 rounded-lg p-4 flex flex-col justify-between gap-4">
          <div className="space-y-2">
            <h2 className="text-sm font-semibold text-slate-200">Сводка бюджета</h2>
            <div className="p-3 rounded bg-slate-900/70 border border-slate-700">
              <div className="text-xs text-slate-400">Плановый бюджет заявки</div>
              <div className="text-2xl font-bold text-slate-100 mt-0.5">
                {fmtMoney(plannedTotal)} ₽
              </div>
              <div className="text-xs text-slate-400 mt-1">
                Позиций в спецификации: {items.length}
              </div>
            </div>
          </div>

          <div className="border-t border-slate-700 pt-3 space-y-2">
            {(request.status === "draft" || request.status === "approved") && (
              <button
                type="button"
                onClick={handleCancel}
                disabled={deleting}
                className="w-full py-1.5 text-xs bg-slate-700 hover:bg-slate-600 text-slate-200 rounded disabled:opacity-50"
              >
                Отменить заявку
              </button>
            )}
            {!confirmPermanentDelete ? (
              <button
                type="button"
                onClick={() => setConfirmPermanentDelete(true)}
                className="w-full py-1.5 text-xs bg-red-950/60 hover:bg-red-900/60 border border-red-800/60 text-red-300 rounded"
              >
                Удалить заявку навсегда
              </button>
            ) : (
              <div className="p-2.5 bg-red-950/70 border border-red-700 rounded space-y-2">
                <p className="text-xs text-red-200">
                  Удалить заявку без возможности восстановления?
                </p>
                <div className="flex gap-2">
                  <button
                    type="button"
                    onClick={handlePermanentDelete}
                    disabled={deleting}
                    className="flex-1 py-1 text-xs bg-red-600 hover:bg-red-500 text-white rounded disabled:opacity-50"
                  >
                    {deleting ? "Удаление..." : "Да, удалить"}
                  </button>
                  <button
                    type="button"
                    onClick={() => setConfirmPermanentDelete(false)}
                    className="px-3 py-1 text-xs bg-slate-700 text-slate-200 rounded"
                  >
                    Нет
                  </button>
                </div>
              </div>
            )}
          </div>
        </div>
      </div>

      {/* Editable Items Table */}
      <div className="bg-slate-800 border border-slate-700 rounded-lg p-4 space-y-3">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <h2 className="text-sm font-semibold text-slate-200">
            Спецификация позиций ({items.length})
          </h2>
          <button
            type="button"
            onClick={addItemRow}
            className="px-3 py-1.5 text-xs bg-slate-700 hover:bg-slate-600 text-indigo-300 rounded"
          >
            + Добавить позицию
          </button>
        </div>

        <div className="overflow-x-auto">
          <table className="w-full text-sm border-collapse min-w-[640px]">
            <thead>
              <tr className="border-b border-slate-700 text-left text-xs text-slate-400">
                <th className="py-2 pr-2 font-medium w-8">#</th>
                <th className="py-2 px-2 font-medium">Наименование</th>
                <th className="py-2 px-2 font-medium w-24">Кол-во</th>
                <th className="py-2 px-2 font-medium w-24">Ед. изм.</th>
                <th className="py-2 px-2 font-medium w-32">Целевая цена, ₽</th>
                <th className="py-2 px-2 font-medium text-right w-32">Сумма, ₽</th>
                <th className="py-2 pl-2 w-10" />
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-700/60">
              {items.map((row, idx) => {
                const q = Number(row.qty) || 0;
                const p = Number(row.target_price) || 0;
                const lineSum = q > 0 && p > 0 ? q * p : 0;
                return (
                  <tr key={idx}>
                    <td className="py-2 pr-2 text-xs text-slate-400">{idx + 1}</td>
                    <td className="py-2 px-2">
                      <input
                        value={row.name}
                        onChange={(e) => updateItemRow(idx, "name", e.target.value)}
                        placeholder="Наименование позиции"
                        className="w-full px-2.5 py-1.5 bg-slate-900/70 border border-slate-700 rounded text-xs text-slate-100 focus:outline-none focus:border-indigo-500"
                      />
                    </td>
                    <td className="py-2 px-2">
                      <input
                        type="number"
                        min="0"
                        step="0.001"
                        value={row.qty}
                        onChange={(e) => updateItemRow(idx, "qty", e.target.value)}
                        className="w-full px-2 py-1.5 bg-slate-900/70 border border-slate-700 rounded text-xs text-slate-100 focus:outline-none focus:border-indigo-500"
                      />
                    </td>
                    <td className="py-2 px-2">
                      <input
                        value={row.unit}
                        onChange={(e) => updateItemRow(idx, "unit", e.target.value)}
                        className="w-full px-2 py-1.5 bg-slate-900/70 border border-slate-700 rounded text-xs text-slate-100 focus:outline-none focus:border-indigo-500"
                      />
                    </td>
                    <td className="py-2 px-2">
                      <input
                        type="number"
                        min="0"
                        step="0.01"
                        value={row.target_price}
                        onChange={(e) =>
                          updateItemRow(idx, "target_price", e.target.value)
                        }
                        placeholder="0.00"
                        className="w-full px-2 py-1.5 bg-slate-900/70 border border-slate-700 rounded text-xs text-slate-100 focus:outline-none focus:border-indigo-500"
                      />
                    </td>
                    <td className="py-2 px-2 text-right font-mono text-xs text-slate-200">
                      {lineSum > 0 ? fmtMoney(lineSum) : "—"}
                    </td>
                    <td className="py-2 pl-2 text-center">
                      <button
                        type="button"
                        onClick={() => removeItemRow(idx)}
                        title="Удалить позицию"
                        className="text-slate-400 hover:text-red-400 text-xs px-1.5 py-1"
                      >
                        ✕
                      </button>
                    </td>
                  </tr>
                );
              })}
              {items.length === 0 && (
                <tr>
                  <td colSpan={7} className="py-6 text-center text-xs text-slate-400">
                    Позиций пока нет — нажмите «+ Добавить позицию».
                  </td>
                </tr>
              )}
            </tbody>
          </table>
        </div>

        <div className="flex items-center justify-between pt-2 border-t border-slate-700">
          <div className="text-xs text-slate-400">
            Итого плановый бюджет:{" "}
            <span className="text-sm font-semibold text-slate-100">
              {fmtMoney(plannedTotal)} ₽
            </span>
          </div>
          <button
            type="button"
            onClick={handleSave}
            disabled={saving}
            className="px-4 py-2 text-sm font-medium bg-indigo-600 hover:bg-indigo-500 text-white rounded disabled:opacity-50"
          >
            {saving ? "Сохранение..." : "Сохранить изменения"}
          </button>
        </div>
      </div>
    </div>
  );
}
