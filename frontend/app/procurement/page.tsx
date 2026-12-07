"use client";

import { getApiBaseUrl } from "@/lib/api-base";
import { apiFetch, mutFetch } from "@/lib/auth";
import { tz } from "@/lib/user-time";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { useCallback, useEffect, useMemo, useState } from "react";

const API = getApiBaseUrl();

interface PurchaseRequestItem {
  name: string;
  qty: number;
  unit: string;
  target_price?: number | null;
}

interface PurchaseRequest {
  id: string;
  title: string;
  requested_by: string;
  status: string;
  items: PurchaseRequestItem[];
  deadline?: string | null;
  notes?: string | null;
  compare_session_id?: string | null;
  created_at: string;
}

interface SupplierContract {
  id: string;
  supplier_id: string;
  supplier_name?: string | null;
  contract_number: string | null;
  start_date: string | null;
  end_date: string | null;
  status: string;
  payment_terms: string | null;
  delivery_terms: string | null;
  credit_limit: number | null;
  currency: string;
  notes: string | null;
  created_at: string;
}

interface SupplierOption {
  id: string;
  name: string;
  inn: string | null;
}

interface CompareSession {
  id: string;
  name: string;
  status: string;
  invoice_ids: string[];
  created_at: string;
}

const STATUS_LABELS: Record<string, string> = {
  draft: "Черновик",
  approved: "Одобрена",
  rfq_sent: "КП отправлен",
  offers_received: "КП получены",
  completed: "Завершена",
  cancelled: "Отменена",
};

const STATUS_COLORS: Record<string, string> = {
  draft: "bg-slate-700 text-slate-200",
  approved: "bg-blue-900/70 text-blue-200",
  rfq_sent: "bg-amber-900/60 text-amber-200",
  offers_received: "bg-indigo-900/70 text-indigo-200",
  completed: "bg-emerald-900/70 text-emerald-200",
  cancelled: "bg-red-900/60 text-red-200",
};

const CONTRACT_STATUS_LABELS: Record<string, string> = {
  active: "Действует",
  expired: "Истёк",
  terminated: "Расторгнут",
};

const CONTRACT_STATUS_COLORS: Record<string, string> = {
  active: "bg-emerald-900/60 text-emerald-200",
  expired: "bg-amber-900/60 text-amber-200",
  terminated: "bg-red-900/60 text-red-200",
};

const COMPARE_STATUS_LABELS: Record<string, string> = {
  draft: "Черновик",
  aligned: "Выровнено",
  decided: "Решение принято",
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

function calcRequestTotal(items: PurchaseRequestItem[] | undefined): number {
  if (!Array.isArray(items)) return 0;
  return items.reduce((sum, it) => {
    const q = Number(it.qty);
    const p = Number(it.target_price);
    if (Number.isFinite(q) && Number.isFinite(p) && q > 0 && p > 0) {
      return sum + q * p;
    }
    return sum;
  }, 0);
}

function fmtMoney(n: number): string {
  return n.toLocaleString("ru-RU", {
    minimumFractionDigits: 0,
    maximumFractionDigits: 2,
  });
}

function formatDate(d: string | null | undefined): string {
  if (!d) return "—";
  const dt = new Date(d);
  if (Number.isNaN(dt.getTime())) return "—";
  return dt.toLocaleDateString("ru-RU", {
    timeZone: tz(),
    day: "2-digit",
    month: "2-digit",
    year: "numeric",
  });
}

function isFromTooling(req: PurchaseRequest): boolean {
  const n = (req.notes ?? "").toLowerCase();
  const t = (req.title ?? "").toLowerCase();
  return n.includes("сапр тп") || n.includes("дефицит") || t.includes("инструмент");
}

interface CreateRequestModalProps {
  onClose: () => void;
  onCreated: () => void;
}

function CreateRequestModal({ onClose, onCreated }: CreateRequestModalProps) {
  const [title, setTitle] = useState("");
  const [deadline, setDeadline] = useState("");
  const [notes, setNotes] = useState("");
  const [items, setItems] = useState([
    { name: "", qty: "1", unit: "шт.", target_price: "" },
  ]);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");

  function addItem() {
    setItems((prev) => [
      ...prev,
      { name: "", qty: "1", unit: "шт.", target_price: "" },
    ]);
  }

  function updateItem(i: number, field: string, value: string) {
    setItems((prev) =>
      prev.map((item, idx) => (idx === i ? { ...item, [field]: value } : item)),
    );
  }

  function removeItem(i: number) {
    setItems((prev) => prev.filter((_, idx) => idx !== i));
  }

  async function handleSubmit(e: React.FormEvent) {
    e.preventDefault();
    if (!title.trim() || items.every((it) => !it.name.trim())) {
      setError("Заполните название и хотя бы одну позицию");
      return;
    }
    setLoading(true);
    setError("");
    try {
      const payload = {
        title: title.trim(),
        deadline: deadline ? new Date(deadline).toISOString() : null,
        notes: notes.trim() || null,
        items: items
          .filter((it) => it.name.trim())
          .map((it) => ({
            name: it.name.trim(),
            qty: Math.max(0.001, Number(it.qty) || 1),
            unit: it.unit.trim() || "шт.",
            target_price:
              it.target_price.trim() !== "" && Number.isFinite(Number(it.target_price))
                ? Number(it.target_price)
                : null,
          })),
      };
      const res = await mutFetch(`${API}/api/purchase-requests`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      if (!res.ok) {
        const d = await res.json().catch(() => null);
        setError(formatApiError(d, "Ошибка создания заявки"));
        return;
      }
      onCreated();
    } catch {
      setError("Ошибка сети");
    } finally {
      setLoading(false);
    }
  }

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-black/60 p-4"
      onClick={onClose}
    >
      <div
        className="bg-slate-800 border border-slate-700 rounded-lg p-6 w-full max-w-2xl max-h-[90vh] overflow-y-auto"
        onClick={(e) => e.stopPropagation()}
      >
        <h2 className="text-lg font-semibold text-slate-100 mb-4">
          Новая заявка на закупку
        </h2>
        {error && (
          <div className="mb-3 px-3 py-2 bg-red-900/30 border border-red-700/50 rounded text-red-300 text-xs">
            {error}
          </div>
        )}
        <form onSubmit={handleSubmit} className="space-y-4">
          <div>
            <label className="block text-xs text-slate-400 mb-1">
              Название заявки
            </label>
            <input
              value={title}
              onChange={(e) => setTitle(e.target.value)}
              className="w-full px-3 py-2 bg-slate-700 rounded text-sm text-slate-100 border border-slate-600 focus:outline-none focus:border-indigo-500"
              placeholder="Закупка твердосплавного инструмента и оснастки"
            />
          </div>
          <div>
            <label className="block text-xs text-slate-400 mb-1">
              Срок подачи КП
            </label>
            <input
              type="datetime-local"
              value={deadline}
              onChange={(e) => setDeadline(e.target.value)}
              className="w-full px-3 py-2 bg-slate-700 rounded text-sm text-slate-100 border border-slate-600 focus:outline-none focus:border-indigo-500"
            />
          </div>
          <div>
            <div className="flex items-center justify-between mb-2">
              <label className="text-xs text-slate-400">Позиции</label>
              <button
                type="button"
                onClick={addItem}
                className="text-xs text-indigo-400 hover:text-indigo-300"
              >
                + добавить
              </button>
            </div>
            <div className="space-y-2">
              {items.map((item, i) => (
                <div key={i} className="grid grid-cols-12 gap-2 items-center">
                  <input
                    value={item.name}
                    onChange={(e) => updateItem(i, "name", e.target.value)}
                    placeholder="Наименование"
                    className="col-span-5 px-2 py-1.5 bg-slate-700 rounded text-sm text-slate-100 border border-slate-600 focus:outline-none focus:border-indigo-500"
                  />
                  <input
                    type="number"
                    value={item.qty}
                    onChange={(e) => updateItem(i, "qty", e.target.value)}
                    min="0"
                    step="0.001"
                    className="col-span-2 px-2 py-1.5 bg-slate-700 rounded text-sm text-slate-100 border border-slate-600 focus:outline-none focus:border-indigo-500"
                  />
                  <input
                    value={item.unit}
                    onChange={(e) => updateItem(i, "unit", e.target.value)}
                    placeholder="шт."
                    className="col-span-2 px-2 py-1.5 bg-slate-700 rounded text-sm text-slate-100 border border-slate-600 focus:outline-none focus:border-indigo-500"
                  />
                  <input
                    type="number"
                    value={item.target_price}
                    onChange={(e) => updateItem(i, "target_price", e.target.value)}
                    placeholder="Цена, ₽"
                    className="col-span-2 px-2 py-1.5 bg-slate-700 rounded text-sm text-slate-100 border border-slate-600 focus:outline-none focus:border-indigo-500"
                  />
                  <button
                    type="button"
                    onClick={() => removeItem(i)}
                    className="col-span-1 text-slate-400 hover:text-red-400 text-center"
                  >
                    ✕
                  </button>
                </div>
              ))}
            </div>
          </div>
          <div>
            <label className="block text-xs text-slate-400 mb-1">
              Примечания
            </label>
            <textarea
              value={notes}
              onChange={(e) => setNotes(e.target.value)}
              rows={2}
              className="w-full px-3 py-2 bg-slate-700 rounded text-sm text-slate-100 border border-slate-600 focus:outline-none focus:border-indigo-500"
            />
          </div>
          <div className="flex gap-3 pt-2">
            <button
              type="submit"
              disabled={loading}
              className="flex-1 py-2 bg-indigo-600 text-white rounded text-sm font-medium hover:bg-indigo-500 disabled:opacity-50"
            >
              {loading ? "Создание..." : "Создать заявку"}
            </button>
            <button
              type="button"
              onClick={onClose}
              className="px-4 py-2 text-slate-400 hover:text-slate-200 text-sm"
            >
              Отмена
            </button>
          </div>
        </form>
      </div>
    </div>
  );
}

interface CreateContractModalProps {
  suppliers: SupplierOption[];
  onClose: () => void;
  onCreated: () => void;
}

function CreateContractModal({
  suppliers,
  onClose,
  onCreated,
}: CreateContractModalProps) {
  const [supplierId, setSupplierId] = useState("");
  const [contractNumber, setContractNumber] = useState("");
  const [startDate, setStartDate] = useState("");
  const [endDate, setEndDate] = useState("");
  const [paymentTerms, setPaymentTerms] = useState("");
  const [deliveryTerms, setDeliveryTerms] = useState("");
  const [creditLimit, setCreditLimit] = useState("");
  const [currency, setCurrency] = useState("RUB");
  const [notes, setNotes] = useState("");
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");

  async function handleSubmit(e: React.FormEvent) {
    e.preventDefault();
    if (!supplierId) {
      setError("Выберите поставщика");
      return;
    }
    setLoading(true);
    setError("");
    try {
      const res = await mutFetch(`${API}/api/supplier-contracts`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          supplier_id: supplierId,
          contract_number: contractNumber.trim() || null,
          start_date: startDate ? new Date(startDate).toISOString() : null,
          end_date: endDate ? new Date(endDate).toISOString() : null,
          payment_terms: paymentTerms.trim() || null,
          delivery_terms: deliveryTerms.trim() || null,
          credit_limit:
            creditLimit.trim() !== "" && Number.isFinite(Number(creditLimit))
              ? Number(creditLimit)
              : null,
          currency,
          notes: notes.trim() || null,
        }),
      });
      if (!res.ok) {
        const d = await res.json().catch(() => null);
        setError(formatApiError(d, "Ошибка создания договора"));
        return;
      }
      onCreated();
    } catch {
      setError("Ошибка сети");
    } finally {
      setLoading(false);
    }
  }

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-black/60 p-4"
      onClick={onClose}
    >
      <div
        className="bg-slate-800 border border-slate-700 rounded-lg p-6 w-full max-w-xl max-h-[90vh] overflow-y-auto"
        onClick={(e) => e.stopPropagation()}
      >
        <h2 className="text-lg font-semibold text-slate-100 mb-4">
          Новый договор с поставщиком
        </h2>
        {error && (
          <div className="mb-3 px-3 py-2 bg-red-900/30 border border-red-700/50 rounded text-red-300 text-xs">
            {error}
          </div>
        )}
        <form onSubmit={handleSubmit} className="space-y-3">
          <div>
            <label className="block text-xs text-slate-400 mb-1">Поставщик</label>
            <select
              value={supplierId}
              onChange={(e) => setSupplierId(e.target.value)}
              className="w-full px-3 py-2 bg-slate-700 rounded text-sm text-slate-100 border border-slate-600 focus:outline-none focus:border-indigo-500"
            >
              <option value="">— выберите поставщика —</option>
              {suppliers.map((s) => (
                <option key={s.id} value={s.id}>
                  {s.name} {s.inn ? `(ИНН ${s.inn})` : ""}
                </option>
              ))}
            </select>
          </div>
          <div className="grid sm:grid-cols-2 gap-3">
            <div>
              <label className="block text-xs text-slate-400 mb-1">
                Номер договора
              </label>
              <input
                value={contractNumber}
                onChange={(e) => setContractNumber(e.target.value)}
                placeholder="ДП-2026/01"
                className="w-full px-3 py-2 bg-slate-700 rounded text-sm text-slate-100 border border-slate-600 focus:outline-none focus:border-indigo-500"
              />
            </div>
            <div>
              <label className="block text-xs text-slate-400 mb-1">Валюта</label>
              <select
                value={currency}
                onChange={(e) => setCurrency(e.target.value)}
                className="w-full px-3 py-2 bg-slate-700 rounded text-sm text-slate-100 border border-slate-600 focus:outline-none focus:border-indigo-500"
              >
                <option value="RUB">RUB (₽)</option>
                <option value="USD">USD ($)</option>
                <option value="EUR">EUR (€)</option>
                <option value="CNY">CNY (¥)</option>
              </select>
            </div>
          </div>
          <div className="grid sm:grid-cols-2 gap-3">
            <div>
              <label className="block text-xs text-slate-400 mb-1">Дата начала</label>
              <input
                type="date"
                value={startDate}
                onChange={(e) => setStartDate(e.target.value)}
                className="w-full px-3 py-2 bg-slate-700 rounded text-sm text-slate-100 border border-slate-600 focus:outline-none focus:border-indigo-500"
              />
            </div>
            <div>
              <label className="block text-xs text-slate-400 mb-1">
                Дата окончания
              </label>
              <input
                type="date"
                value={endDate}
                onChange={(e) => setEndDate(e.target.value)}
                className="w-full px-3 py-2 bg-slate-700 rounded text-sm text-slate-100 border border-slate-600 focus:outline-none focus:border-indigo-500"
              />
            </div>
          </div>
          <div className="grid sm:grid-cols-2 gap-3">
            <div>
              <label className="block text-xs text-slate-400 mb-1">
                Условия оплаты
              </label>
              <input
                value={paymentTerms}
                onChange={(e) => setPaymentTerms(e.target.value)}
                placeholder="Отсрочка 30 дней"
                className="w-full px-3 py-2 bg-slate-700 rounded text-sm text-slate-100 border border-slate-600 focus:outline-none focus:border-indigo-500"
              />
            </div>
            <div>
              <label className="block text-xs text-slate-400 mb-1">
                Кредитный лимит
              </label>
              <input
                type="number"
                value={creditLimit}
                onChange={(e) => setCreditLimit(e.target.value)}
                placeholder="1000000"
                className="w-full px-3 py-2 bg-slate-700 rounded text-sm text-slate-100 border border-slate-600 focus:outline-none focus:border-indigo-500"
              />
            </div>
          </div>
          <div>
            <label className="block text-xs text-slate-400 mb-1">
              Условия поставки
            </label>
            <input
              value={deliveryTerms}
              onChange={(e) => setDeliveryTerms(e.target.value)}
              placeholder="Склад покупателя / DDP"
              className="w-full px-3 py-2 bg-slate-700 rounded text-sm text-slate-100 border border-slate-600 focus:outline-none focus:border-indigo-500"
            />
          </div>
          <div>
            <label className="block text-xs text-slate-400 mb-1">Примечания</label>
            <textarea
              value={notes}
              onChange={(e) => setNotes(e.target.value)}
              rows={2}
              className="w-full px-3 py-2 bg-slate-700 rounded text-sm text-slate-100 border border-slate-600 focus:outline-none focus:border-indigo-500"
            />
          </div>
          <div className="flex gap-3 pt-2">
            <button
              type="submit"
              disabled={loading}
              className="flex-1 py-2 bg-indigo-600 text-white rounded text-sm font-medium hover:bg-indigo-500 disabled:opacity-50"
            >
              {loading ? "Сохранение..." : "Создать договор"}
            </button>
            <button
              type="button"
              onClick={onClose}
              className="px-4 py-2 text-slate-400 hover:text-slate-200 text-sm"
            >
              Отмена
            </button>
          </div>
        </form>
      </div>
    </div>
  );
}

export default function ProcurementPage() {
  const router = useRouter();
  const [activeTab, setActiveTab] = useState<"requests" | "contracts" | "compare">(
    "requests",
  );
  const [requests, setRequests] = useState<PurchaseRequest[]>([]);
  const [contracts, setContracts] = useState<SupplierContract[]>([]);
  const [suppliers, setSuppliers] = useState<SupplierOption[]>([]);
  const [compareSessions, setCompareSessions] = useState<CompareSession[]>([]);

  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [statusFilter, setStatusFilter] = useState<string>("");
  const [search, setSearch] = useState("");
  const [selectedIds, setSelectedIds] = useState<Set<string>>(new Set());
  const [busyBulk, setBusyBulk] = useState(false);

  const [showCreateRequest, setShowCreateRequest] = useState(false);
  const [showCreateContract, setShowCreateContract] = useState(false);

  const loadRequests = useCallback(async () => {
    setLoading(true);
    setLoadError(null);
    try {
      const params = new URLSearchParams();
      if (statusFilter) params.set("status", statusFilter);
      const res = await apiFetch(`${API}/api/purchase-requests?${params}`);
      if (!res.ok) {
        const d = await res.json().catch(() => null);
        setLoadError(formatApiError(d, `Ошибка загрузки заявок (${res.status})`));
        setRequests([]);
        return;
      }
      const data = await res.json();
      setRequests(Array.isArray(data) ? data : (data.items ?? []));
    } catch {
      setLoadError("Не удалось подключиться к серверу");
      setRequests([]);
    } finally {
      setLoading(false);
    }
  }, [statusFilter]);

  const loadSideData = useCallback(async () => {
    const [cmpRes, ctrRes, supRes] = await Promise.all([
      apiFetch(`${API}/api/compare`).catch(() => null),
      apiFetch(`${API}/api/supplier-contracts`).catch(() => null),
      apiFetch(`${API}/api/suppliers?role=supplier`).catch(() => null),
    ]);
    if (cmpRes && cmpRes.ok) {
      const data = await cmpRes.json().catch(() => []);
      setCompareSessions(Array.isArray(data) ? data : (data.items ?? []));
    }
    if (ctrRes && ctrRes.ok) {
      const data = await ctrRes.json().catch(() => ({ items: [] }));
      setContracts(Array.isArray(data) ? data : (data.items ?? []));
    }
    if (supRes && supRes.ok) {
      const data = await supRes.json().catch(() => ({ items: [] }));
      setSuppliers(Array.isArray(data) ? data : (data.items ?? []));
    }
  }, []);

  useEffect(() => {
    loadRequests();
  }, [loadRequests]);

  useEffect(() => {
    loadSideData();
  }, [loadSideData]);

  const filteredRequests = useMemo(() => {
    const q = search.trim().toLowerCase();
    if (!q) return requests;
    return requests.filter(
      (req) =>
        req.title.toLowerCase().includes(q) ||
        req.requested_by.toLowerCase().includes(q) ||
        (req.notes ?? "").toLowerCase().includes(q) ||
        (req.items ?? []).some((it) => it.name.toLowerCase().includes(q)),
    );
  }, [requests, search]);

  const kpi = useMemo(() => {
    const activeCount = requests.filter((r) =>
      ["draft", "approved", "rfq_sent", "offers_received"].includes(r.status),
    ).length;
    const totalBudget = requests
      .filter((r) => r.status !== "cancelled")
      .reduce((acc, r) => acc + calcRequestTotal(r.items), 0);
    const activeContracts = contracts.filter((c) => c.status === "active").length;
    return {
      totalRequests: requests.length,
      activeCount,
      totalBudget,
      activeContracts,
      compareCount: compareSessions.length,
    };
  }, [requests, contracts, compareSessions]);

  function toggleSelect(id: string) {
    setSelectedIds((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  }

  function toggleSelectAll() {
    if (
      filteredRequests.length > 0 &&
      filteredRequests.every((r) => selectedIds.has(r.id))
    ) {
      setSelectedIds(new Set());
    } else {
      setSelectedIds(new Set(filteredRequests.map((r) => r.id)));
    }
  }

  async function quickApprove(id: string) {
    const res = await mutFetch(`${API}/api/purchase-requests/${id}`, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ status: "approved" }),
    });
    if (res.ok) {
      await loadRequests();
    }
  }

  async function deleteSingleRequest(id: string, title: string) {
    if (!window.confirm(`Удалить заявку «${title}» навсегда?`)) return;
    const res = await mutFetch(
      `${API}/api/purchase-requests/${id}?permanent=true`,
      { method: "DELETE" },
    );
    if (res.ok) {
      setSelectedIds((prev) => {
        const next = new Set(prev);
        next.delete(id);
        return next;
      });
      await loadRequests();
    }
  }

  async function handleBulkApprove() {
    if (selectedIds.size === 0) return;
    setBusyBulk(true);
    try {
      await Promise.all(
        Array.from(selectedIds).map((id) =>
          mutFetch(`${API}/api/purchase-requests/${id}`, {
            method: "PATCH",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ status: "approved" }),
          }),
        ),
      );
      setSelectedIds(new Set());
      await loadRequests();
    } finally {
      setBusyBulk(false);
    }
  }

  async function handleBulkDelete() {
    if (selectedIds.size === 0) return;
    if (
      !window.confirm(
        `Удалить выбранные заявки (${selectedIds.size} шт.) навсегда?`,
      )
    ) {
      return;
    }
    setBusyBulk(true);
    try {
      const res = await mutFetch(`${API}/api/purchase-requests/bulk-delete`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          ids: Array.from(selectedIds),
          permanent: true,
        }),
      });
      if (res.ok) {
        setSelectedIds(new Set());
        await loadRequests();
      }
    } finally {
      setBusyBulk(false);
    }
  }

  async function updateContractStatus(id: string, status: string) {
    const res = await mutFetch(`${API}/api/supplier-contracts/${id}`, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ status }),
    });
    if (res.ok) await loadSideData();
  }

  async function deleteContract(id: string) {
    if (!window.confirm("Удалить договор с поставщиком?")) return;
    const res = await mutFetch(`${API}/api/supplier-contracts/${id}`, {
      method: "DELETE",
    });
    if (res.ok) await loadSideData();
  }

  return (
    <div className="p-4 sm:p-6 max-w-7xl mx-auto space-y-5">
      {/* Header */}
      <div className="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
        <div>
          <h1 className="text-xl font-semibold text-slate-100">
            Управление закупками
          </h1>
          <p className="text-xs text-slate-400 mt-0.5">
            Заявки на закупку, запросы КП (RFQ), договоры с поставщиками и сравнение предложений
          </p>
        </div>
        <div className="flex flex-wrap gap-2">
          {activeTab === "contracts" ? (
            <button
              type="button"
              onClick={() => setShowCreateContract(true)}
              className="px-4 py-2 bg-indigo-600 text-white rounded-md text-sm font-medium hover:bg-indigo-500"
            >
              + Новый договор
            </button>
          ) : activeTab === "compare" ? (
            <Link
              href="/compare"
              className="px-4 py-2 bg-indigo-600 text-white rounded-md text-sm font-medium hover:bg-indigo-500"
            >
              + Новое сравнение КП
            </Link>
          ) : (
            <button
              type="button"
              onClick={() => setShowCreateRequest(true)}
              className="px-4 py-2 bg-indigo-600 text-white rounded-md text-sm font-medium hover:bg-indigo-500"
            >
              + Создать заявку
            </button>
          )}
        </div>
      </div>

      {/* KPI Strip */}
      <div className="grid grid-cols-2 lg:grid-cols-5 gap-3">
        <div className="bg-slate-800/90 border border-slate-700 rounded-lg p-3">
          <div className="text-xs text-slate-400">Всего заявок</div>
          <div className="text-xl font-semibold text-slate-100 mt-0.5">
            {kpi.totalRequests}
          </div>
        </div>
        <div className="bg-slate-800/90 border border-slate-700 rounded-lg p-3">
          <div className="text-xs text-slate-400">В работе</div>
          <div className="text-xl font-semibold text-blue-300 mt-0.5">
            {kpi.activeCount}
          </div>
        </div>
        <div className="bg-slate-800/90 border border-slate-700 rounded-lg p-3">
          <div className="text-xs text-slate-400">Плановый бюджет</div>
          <div className="text-xl font-semibold text-emerald-300 mt-0.5 truncate">
            {fmtMoney(kpi.totalBudget)} ₽
          </div>
        </div>
        <div className="bg-slate-800/90 border border-slate-700 rounded-lg p-3">
          <div className="text-xs text-slate-400">Активных договоров</div>
          <div className="text-xl font-semibold text-slate-100 mt-0.5">
            {kpi.activeContracts}
          </div>
        </div>
        <div className="col-span-2 lg:col-span-1 bg-slate-800/90 border border-slate-700 rounded-lg p-3">
          <div className="text-xs text-slate-400">Сессий сравнения КП</div>
          <div className="text-xl font-semibold text-indigo-300 mt-0.5">
            {kpi.compareCount}
          </div>
        </div>
      </div>

      {/* Tabs */}
      <div className="flex flex-wrap gap-1 border-b border-slate-700 pb-2">
        <button
          type="button"
          onClick={() => setActiveTab("requests")}
          className={`px-3.5 py-1.5 rounded-md text-xs font-medium transition-colors ${
            activeTab === "requests"
              ? "bg-indigo-600 text-white"
              : "text-slate-400 hover:text-slate-200 hover:bg-slate-800"
          }`}
        >
          Заявки на закупку ({requests.length})
        </button>
        <button
          type="button"
          onClick={() => setActiveTab("contracts")}
          className={`px-3.5 py-1.5 rounded-md text-xs font-medium transition-colors ${
            activeTab === "contracts"
              ? "bg-indigo-600 text-white"
              : "text-slate-400 hover:text-slate-200 hover:bg-slate-800"
          }`}
        >
          Договоры с поставщиками ({contracts.length})
        </button>
        <button
          type="button"
          onClick={() => setActiveTab("compare")}
          className={`px-3.5 py-1.5 rounded-md text-xs font-medium transition-colors ${
            activeTab === "compare"
              ? "bg-indigo-600 text-white"
              : "text-slate-400 hover:text-slate-200 hover:bg-slate-800"
          }`}
        >
          Сравнение КП ({compareSessions.length})
        </button>
      </div>

      {/* TAB 1: PURCHASE REQUESTS */}
      {activeTab === "requests" && (
        <div className="space-y-4">
          <div className="flex flex-col sm:flex-row gap-3 sm:items-center sm:justify-between">
            <div className="flex flex-wrap gap-1.5">
              {[
                "",
                "draft",
                "approved",
                "rfq_sent",
                "offers_received",
                "completed",
                "cancelled",
              ].map((s) => (
                <button
                  key={s}
                  type="button"
                  onClick={() => setStatusFilter(s)}
                  className={`px-2.5 py-1.5 rounded text-xs font-medium transition-colors ${
                    statusFilter === s
                      ? "bg-indigo-600 text-white"
                      : "bg-slate-800 text-slate-400 hover:text-slate-200"
                  }`}
                >
                  {s === "" ? "Все" : (STATUS_LABELS[s] ?? s)}
                </button>
              ))}
            </div>
            <input
              type="search"
              value={search}
              onChange={(e) => setSearch(e.target.value)}
              placeholder="Поиск по названию, позиции, автору..."
              className="w-full sm:w-72 px-3 py-1.5 bg-slate-800 border border-slate-700 rounded text-xs text-slate-100 placeholder-slate-400 focus:outline-none focus:border-indigo-500"
            />
          </div>

          {selectedIds.size > 0 && (
            <div className="flex flex-wrap items-center justify-between gap-2 px-4 py-2.5 bg-indigo-950/60 border border-indigo-700/60 rounded-lg text-xs">
              <span className="text-indigo-200">
                Выбрано заявок: <strong>{selectedIds.size}</strong>
              </span>
              <div className="flex flex-wrap gap-2">
                <button
                  type="button"
                  onClick={handleBulkApprove}
                  disabled={busyBulk}
                  className="px-3 py-1 bg-blue-600 hover:bg-blue-500 text-white rounded disabled:opacity-50"
                >
                  Одобрить выбранные
                </button>
                <button
                  type="button"
                  onClick={handleBulkDelete}
                  disabled={busyBulk}
                  className="px-3 py-1 bg-red-600 hover:bg-red-500 text-white rounded disabled:opacity-50"
                >
                  Удалить выбранные
                </button>
                <button
                  type="button"
                  onClick={() => setSelectedIds(new Set())}
                  className="px-2 py-1 text-slate-300 hover:text-white"
                >
                  Снять выбор
                </button>
              </div>
            </div>
          )}

          {loadError && (
            <div className="px-4 py-3 bg-red-900/30 border border-red-700/60 rounded-lg text-sm text-red-300">
              {loadError}
            </div>
          )}

          {loading ? (
            <p className="text-slate-400 text-sm py-8 text-center">Загрузка...</p>
          ) : filteredRequests.length === 0 ? (
            <div className="text-center py-14 bg-slate-800/40 border border-slate-700/60 rounded-lg text-slate-400">
              <p className="text-sm">Заявок на закупку нет</p>
              <button
                type="button"
                onClick={() => setShowCreateRequest(true)}
                className="mt-4 px-4 py-2 bg-indigo-600 text-white rounded-md text-sm hover:bg-indigo-500"
              >
                Создать первую заявку
              </button>
            </div>
          ) : (
            <div className="bg-slate-800 border border-slate-700 rounded-lg overflow-hidden">
              <div className="overflow-x-auto">
                <table className="w-full text-sm border-collapse min-w-[760px]">
                  <thead>
                    <tr className="bg-slate-900/60 border-b border-slate-700 text-left text-xs text-slate-400">
                      <th className="py-2.5 px-3 w-8">
                        <input
                          type="checkbox"
                          aria-label="Выбрать все заявки"
                          checked={
                            filteredRequests.length > 0 &&
                            filteredRequests.every((r) => selectedIds.has(r.id))
                          }
                          onChange={toggleSelectAll}
                          className="accent-indigo-500"
                        />
                      </th>
                      <th className="py-2.5 px-3 font-medium">Заявка и позиции</th>
                      <th className="py-2.5 px-3 font-medium w-32">Статус</th>
                      <th className="py-2.5 px-3 font-medium text-right w-32">
                        Бюджет, ₽
                      </th>
                      <th className="py-2.5 px-3 font-medium w-32">Срок / Дата</th>
                      <th className="py-2.5 px-3 font-medium text-right w-48">
                        Действия
                      </th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-slate-700/60">
                    {filteredRequests.map((req) => {
                      const total = calcRequestTotal(req.items);
                      const checked = selectedIds.has(req.id);
                      return (
                        <tr
                          key={req.id}
                          className={`hover:bg-slate-700/30 transition-colors ${checked ? "bg-indigo-950/30" : ""}`}
                        >
                          <td className="py-3 px-3 align-top">
                            <input
                              type="checkbox"
                              aria-label={`Выбрать заявку ${req.title}`}
                              checked={checked}
                              onChange={() => toggleSelect(req.id)}
                              className="mt-1 accent-indigo-500"
                            />
                          </td>
                          <td className="py-3 px-3 align-top">
                            <div className="flex flex-wrap items-center gap-2">
                              <Link
                                href={`/procurement/${req.id}`}
                                className="text-sm font-medium text-slate-100 hover:text-indigo-300"
                              >
                                {req.title}
                              </Link>
                              {isFromTooling(req) && (
                                <span className="px-1.5 py-0.5 rounded text-[10px] font-medium bg-cyan-900/50 text-cyan-200 border border-cyan-700/50">
                                  САПР ТП
                                </span>
                              )}
                            </div>
                            <div className="text-xs text-slate-400 mt-0.5">
                              Автор: {req.requested_by} · {(req.items ?? []).length}{" "}
                              поз.
                            </div>
                            {(req.items ?? []).length > 0 && (
                              <div className="mt-1.5 flex flex-wrap gap-1">
                                {req.items.slice(0, 3).map((item, i) => (
                                  <span
                                    key={i}
                                    className="px-2 py-0.5 bg-slate-900/70 border border-slate-700 rounded text-[11px] text-slate-300"
                                  >
                                    {item.name} — {item.qty} {item.unit}
                                  </span>
                                ))}
                                {req.items.length > 3 && (
                                  <span className="px-2 py-0.5 bg-slate-900/70 rounded text-[11px] text-slate-400">
                                    +{req.items.length - 3} ещё
                                  </span>
                                )}
                              </div>
                            )}
                          </td>
                          <td className="py-3 px-3 align-top">
                            <span
                              className={`inline-block px-2 py-0.5 rounded text-xs font-medium ${STATUS_COLORS[req.status] ?? "bg-slate-700 text-slate-300"}`}
                            >
                              {STATUS_LABELS[req.status] ?? req.status}
                            </span>
                          </td>
                          <td className="py-3 px-3 align-top text-right font-mono text-xs text-slate-200">
                            {total > 0 ? `${fmtMoney(total)} ₽` : "—"}
                          </td>
                          <td className="py-3 px-3 align-top text-xs text-slate-400">
                            <div>{formatDate(req.created_at)}</div>
                            {req.deadline && (
                              <div className="text-amber-300/90 text-[11px]">
                                КП до {formatDate(req.deadline)}
                              </div>
                            )}
                          </td>
                          <td className="py-3 px-3 align-top text-right">
                            <div className="flex justify-end gap-1.5 flex-wrap">
                              <Link
                                href={`/procurement/${req.id}`}
                                className="px-2.5 py-1 text-xs bg-indigo-600/80 hover:bg-indigo-600 text-white rounded"
                              >
                                Открыть
                              </Link>
                              {req.status === "draft" && (
                                <button
                                  type="button"
                                  onClick={() => quickApprove(req.id)}
                                  className="px-2.5 py-1 text-xs bg-slate-700 hover:bg-blue-700 text-slate-200 rounded"
                                >
                                  Одобрить
                                </button>
                              )}
                              <button
                                type="button"
                                onClick={() =>
                                  deleteSingleRequest(req.id, req.title)
                                }
                                title="Удалить заявку"
                                className="px-2 py-1 text-xs bg-slate-700 hover:bg-red-700 text-slate-300 hover:text-white rounded"
                              >
                                ✕
                              </button>
                            </div>
                          </td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              </div>
            </div>
          )}
        </div>
      )}

      {/* TAB 2: SUPPLIER CONTRACTS */}
      {activeTab === "contracts" && (
        <div className="space-y-4">
          {contracts.length === 0 ? (
            <div className="text-center py-14 bg-slate-800/40 border border-slate-700/60 rounded-lg text-slate-400">
              <p className="text-sm">Договоры с поставщиками пока не добавлены</p>
              <button
                type="button"
                onClick={() => setShowCreateContract(true)}
                className="mt-4 px-4 py-2 bg-indigo-600 text-white rounded-md text-sm hover:bg-indigo-500"
              >
                + Добавить договор
              </button>
            </div>
          ) : (
            <div className="bg-slate-800 border border-slate-700 rounded-lg overflow-hidden">
              <div className="overflow-x-auto">
                <table className="w-full text-sm border-collapse min-w-[720px]">
                  <thead>
                    <tr className="bg-slate-900/60 border-b border-slate-700 text-left text-xs text-slate-400">
                      <th className="py-2.5 px-3 font-medium">Номер</th>
                      <th className="py-2.5 px-3 font-medium">Поставщик</th>
                      <th className="py-2.5 px-3 font-medium">Статус</th>
                      <th className="py-2.5 px-3 font-medium">Оплата / Поставка</th>
                      <th className="py-2.5 px-3 font-medium text-right">Лимит</th>
                      <th className="py-2.5 px-3 font-medium">Срок действия</th>
                      <th className="py-2.5 px-3 font-medium text-right">
                        Действия
                      </th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-slate-700/60">
                    {contracts.map((c) => (
                      <tr key={c.id} className="hover:bg-slate-700/30">
                        <td className="py-3 px-3 text-xs font-medium text-slate-100">
                          {c.contract_number || "б/н"}
                        </td>
                        <td className="py-3 px-3 text-xs text-slate-200">
                          <Link
                            href={`/suppliers/${c.supplier_id}`}
                            className="hover:text-indigo-300"
                          >
                            {c.supplier_name || c.supplier_id.slice(0, 8)}
                          </Link>
                        </td>
                        <td className="py-3 px-3">
                          <span
                            className={`px-2 py-0.5 rounded text-xs font-medium ${CONTRACT_STATUS_COLORS[c.status] ?? "bg-slate-700 text-slate-300"}`}
                          >
                            {CONTRACT_STATUS_LABELS[c.status] ?? c.status}
                          </span>
                        </td>
                        <td className="py-3 px-3 text-xs text-slate-300">
                          <div>{c.payment_terms || "—"}</div>
                          {c.delivery_terms && (
                            <div className="text-slate-400 text-[11px]">
                              {c.delivery_terms}
                            </div>
                          )}
                        </td>
                        <td className="py-3 px-3 text-right font-mono text-xs text-slate-200">
                          {c.credit_limit != null
                            ? `${fmtMoney(c.credit_limit)} ${c.currency}`
                            : "—"}
                        </td>
                        <td className="py-3 px-3 text-xs text-slate-400">
                          {formatDate(c.start_date)} — {formatDate(c.end_date)}
                        </td>
                        <td className="py-3 px-3 text-right">
                          <div className="flex justify-end gap-1.5">
                            <select
                              aria-label="Статус договора"
                              value={c.status}
                              onChange={(e) =>
                                updateContractStatus(c.id, e.target.value)
                              }
                              className="px-2 py-1 text-xs bg-slate-700 border border-slate-600 rounded text-slate-200"
                            >
                              <option value="active">Действует</option>
                              <option value="expired">Истёк</option>
                              <option value="terminated">Расторгнут</option>
                            </select>
                            <button
                              type="button"
                              onClick={() => deleteContract(c.id)}
                              title="Удалить договор"
                              className="px-2 py-1 text-xs bg-slate-700 hover:bg-red-700 text-slate-300 hover:text-white rounded"
                            >
                              ✕
                            </button>
                          </div>
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </div>
          )}
        </div>
      )}

      {/* TAB 3: COMPARE KP */}
      {activeTab === "compare" && (
        <div className="space-y-3">
          {compareSessions.length === 0 ? (
            <div className="text-center py-14 bg-slate-800/40 border border-slate-700/60 rounded-lg text-slate-400">
              <p className="text-sm">Сессий сравнения КП пока нет</p>
              <Link
                href="/compare"
                className="inline-block mt-4 px-4 py-2 bg-indigo-600 text-white rounded-md text-sm hover:bg-indigo-500"
              >
                Перейти к сравнению КП
              </Link>
            </div>
          ) : (
            <div className="grid gap-2">
              {compareSessions.map((s) => (
                <button
                  key={s.id}
                  type="button"
                  onClick={() => router.push(`/compare/${s.id}`)}
                  className="w-full text-left flex flex-wrap items-center gap-4 bg-slate-800 border border-slate-700 rounded-lg px-4 py-3 hover:border-slate-500 transition-colors"
                >
                  <span className="text-sm font-medium text-slate-200 flex-1 min-w-[200px]">
                    {s.name}
                  </span>
                  <span className="text-xs text-slate-400">
                    {(s.invoice_ids ?? []).length} КП
                  </span>
                  <span
                    className={`text-xs px-2 py-0.5 rounded-full ${
                      s.status === "decided"
                        ? "bg-green-900/40 text-green-400"
                        : s.status === "aligned"
                          ? "bg-blue-900/40 text-blue-400"
                          : "bg-slate-700 text-slate-300"
                    }`}
                  >
                    {COMPARE_STATUS_LABELS[s.status] ?? s.status}
                  </span>
                  <span className="text-xs text-slate-400">
                    {formatDate(s.created_at)}
                  </span>
                </button>
              ))}
            </div>
          )}
        </div>
      )}

      {showCreateRequest && (
        <CreateRequestModal
          onClose={() => setShowCreateRequest(false)}
          onCreated={() => {
            setShowCreateRequest(false);
            loadRequests();
          }}
        />
      )}

      {showCreateContract && (
        <CreateContractModal
          suppliers={suppliers}
          onClose={() => setShowCreateContract(false)}
          onCreated={() => {
            setShowCreateContract(false);
            loadSideData();
          }}
        />
      )}
    </div>
  );
}
