"use client";

import { useEffect, useState } from "react";
import Link from "next/link";
import clsx from "clsx";
import { Check, ExternalLink, Link2, Search, X } from "lucide-react";
import { apiFetch, mutFetch } from "@/lib/auth";

export interface AssignTarget {
  kind: "equipment" | "tooling";
  id: string;
  name: string;
  code?: string | null;
  resourceType?: string;
  taper?: string | null;
}

interface RegistryPlanRow {
  id: string;
  product_name: string;
  product_code: string | null;
  plan_scope: string;
  operations_count: number;
  readiness_pct?: number;
}

interface StudioOpRow {
  id: string;
  operation_code: string | null;
  sequence_no: number;
  name: string;
  department_code: string | null;
  machine_name?: string | null;
  machine_code?: string | null;
  machine_taper?: string | null;
  fixture_name?: string | null;
}

export function AssignToPlanModal({
  target,
  onClose,
  onAssigned,
}: {
  target: AssignTarget | null;
  onClose: () => void;
  onAssigned?: () => void;
}) {
  const [plans, setPlans] = useState<RegistryPlanRow[]>([]);
  const [planSearch, setPlanSearch] = useState("");
  const [selectedPlanId, setSelectedPlanId] = useState<string | null>(null);
  const [ops, setOps] = useState<StudioOpRow[]>([]);
  const [selectedOpIds, setSelectedOpIds] = useState<string[]>([]);
  const [loadingPlans, setLoadingPlans] = useState(false);
  const [loadingOps, setLoadingOps] = useState(false);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [donePlanId, setDonePlanId] = useState<string | null>(null);

  useEffect(() => {
    if (!target) return;
    setSelectedPlanId(null);
    setOps([]);
    setSelectedOpIds([]);
    setError(null);
    setDonePlanId(null);
    setLoadingPlans(true);
    apiFetch("/api/technology/process-plans/registry")
      .then((r) => (r.ok ? r.json() : apiFetch("/api/technology/process-plans?page_size=50").then((r2) => (r2.ok ? r2.json() : { items: [] }))))
      .then((d) => setPlans(d.items ?? []))
      .catch(() => setPlans([]))
      .finally(() => setLoadingPlans(false));
  }, [target]);

  useEffect(() => {
    if (!selectedPlanId) {
      setOps([]);
      setSelectedOpIds([]);
      return;
    }
    setLoadingOps(true);
    apiFetch(`/api/technology/process-plans/${selectedPlanId}/studio`)
      .then((r) => (r.ok ? r.json() : null))
      .then((d) => setOps(d?.operations ?? []))
      .catch(() => setOps([]))
      .finally(() => setLoadingOps(false));
  }, [selectedPlanId]);

  if (!target) return null;

  const filteredPlans = plans.filter((p) => {
    if (!planSearch.trim()) return true;
    const q = planSearch.toLowerCase();
    return (
      p.product_name.toLowerCase().includes(q) ||
      (p.product_code ?? "").toLowerCase().includes(q)
    );
  });

  const toggleOp = (opId: string) => {
    setSelectedOpIds((prev) =>
      prev.includes(opId) ? prev.filter((x) => x !== opId) : [...prev, opId],
    );
  };

  const handleAssign = async () => {
    if (!selectedPlanId || selectedOpIds.length === 0) return;
    setSaving(true);
    setError(null);
    try {
      const endpoint =
        target.kind === "equipment"
          ? `/api/equipment/resources/${target.id}/assign-to-operation`
          : `/api/tooling/items/${target.id}/assign-to-operation`;

      for (const opId of selectedOpIds) {
        const res = await mutFetch(endpoint, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ operation_id: opId }),
        });
        if (!res.ok) {
          throw new Error(`HTTP ${res.status}: ${await res.text()}`);
        }
      }
      setDonePlanId(selectedPlanId);
      onAssigned?.();
    } catch (e) {
      setError(`Не удалось привязать к операции: ${String(e)}`);
    } finally {
      setSaving(false);
    }
  };

  return (
    <div className="fixed inset-0 z-50 bg-black/70 backdrop-blur-xs flex items-center justify-center p-4">
      <div
        role="dialog"
        aria-modal="true"
        aria-label="Привязать к технологическому процессу"
        className="bg-slate-900 border border-slate-700 rounded-xl w-full max-w-3xl max-h-[88vh] flex flex-col shadow-2xl overflow-hidden"
      >
        <div className="px-5 py-3.5 border-b border-slate-800 flex items-center justify-between gap-3 bg-slate-950/60">
          <div className="min-w-0">
            <div className="flex items-center gap-2 text-xs text-blue-400 font-medium">
              <Link2 className="w-3.5 h-3.5" />
              Привязка к технологическому процессу
            </div>
            <h2 className="text-sm font-semibold text-white truncate mt-0.5">
              {target.code ? `[${target.code}] ` : ""}
              {target.name}
            </h2>
          </div>
          <button
            type="button"
            onClick={onClose}
            aria-label="Закрыть окно"
            className="p-1.5 rounded-lg text-slate-400 hover:text-white hover:bg-slate-800"
          >
            <X className="w-4 h-4" />
          </button>
        </div>

        <div className="flex-1 overflow-y-auto p-5 space-y-4">
          {error && (
            <div className="bg-red-950/60 border border-red-500/40 text-red-200 text-xs px-3 py-2 rounded-lg">
              {error}
            </div>
          )}

          {donePlanId ? (
            <div className="bg-emerald-950/50 border border-emerald-500/40 rounded-xl p-5 text-center space-y-3">
              <div className="w-10 h-10 rounded-full bg-emerald-500/20 text-emerald-300 flex items-center justify-center mx-auto">
                <Check className="w-5 h-5" />
              </div>
              <div className="text-sm font-semibold text-white">
                Привязка выполнена ({selectedOpIds.length} опер.)
              </div>
              <p className="text-xs text-slate-300">
                Позиция «{target.name}» добавлена в выбранные операции техпроцесса и учтена в ведомости оснащения (ВО).
              </p>
              <div className="flex items-center justify-center gap-2 pt-1">
                <Link
                  href={`/technology/${donePlanId}?op=${selectedOpIds[0]}`}
                  className="inline-flex items-center gap-1.5 px-4 py-2 bg-blue-600 hover:bg-blue-500 text-white rounded-lg text-xs font-semibold"
                >
                  Открыть в Студии ТП
                  <ExternalLink className="w-3.5 h-3.5" />
                </Link>
                <button
                  type="button"
                  onClick={onClose}
                  className="px-4 py-2 bg-slate-800 hover:bg-slate-700 text-slate-200 rounded-lg text-xs"
                >
                  Закрыть
                </button>
              </div>
            </div>
          ) : (
            <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
              {/* Step 1: Process Plan */}
              <div className="border border-slate-800 rounded-lg bg-slate-950/50 flex flex-col overflow-hidden">
                <div className="px-3 py-2 border-b border-slate-800 text-xs font-semibold text-slate-300 flex items-center justify-between">
                  <span>1. Выберите техпроцесс</span>
                  <span className="text-slate-500 font-normal">{filteredPlans.length}</span>
                </div>
                <div className="p-2 border-b border-slate-800/80">
                  <div className="relative">
                    <Search className="w-3.5 h-3.5 text-slate-500 absolute left-2.5 top-1/2 -translate-y-1/2" />
                    <input
                      value={planSearch}
                      onChange={(e) => setPlanSearch(e.target.value)}
                      placeholder="Поиск по изделию или коду..."
                      className="w-full bg-slate-900 border border-slate-700 text-slate-200 rounded-md pl-8 pr-2.5 py-1.5 text-xs focus:outline-none focus:border-blue-500"
                    />
                  </div>
                </div>
                <div className="max-h-72 overflow-y-auto divide-y divide-slate-800/60">
                  {loadingPlans ? (
                    <div className="p-4 text-xs text-slate-400 text-center">Загрузка реестра ТП...</div>
                  ) : filteredPlans.length === 0 ? (
                    <div className="p-4 text-xs text-slate-500 text-center">Техпроцессы не найдены</div>
                  ) : (
                    filteredPlans.map((p) => (
                      <button
                        key={p.id}
                        type="button"
                        onClick={() => setSelectedPlanId(p.id)}
                        className={clsx(
                          "w-full text-left px-3 py-2 text-xs transition-colors",
                          selectedPlanId === p.id
                            ? "bg-blue-600/20 text-white border-l-2 border-blue-500"
                            : "text-slate-300 hover:bg-slate-800/60",
                        )}
                      >
                        <div className="font-medium truncate">{p.product_name}</div>
                        <div className="flex items-center justify-between text-[11px] text-slate-400 mt-0.5 font-mono">
                          <span className="truncate">{p.product_code || "б/н"}</span>
                          <span>{p.operations_count ?? 0} опер.</span>
                        </div>
                      </button>
                    ))
                  )}
                </div>
              </div>

              {/* Step 2: Operations */}
              <div className="border border-slate-800 rounded-lg bg-slate-950/50 flex flex-col overflow-hidden">
                <div className="px-3 py-2 border-b border-slate-800 text-xs font-semibold text-slate-300 flex items-center justify-between">
                  <span>2. Выберите операции (можно несколько)</span>
                  {selectedOpIds.length > 0 && (
                    <span className="text-blue-400">Выбрано: {selectedOpIds.length}</span>
                  )}
                </div>
                <div className="max-h-80 overflow-y-auto divide-y divide-slate-800/60 flex-1">
                  {!selectedPlanId ? (
                    <div className="p-6 text-xs text-slate-500 text-center">
                      Сначала выберите техпроцесс слева
                    </div>
                  ) : loadingOps ? (
                    <div className="p-6 text-xs text-slate-400 text-center">Загрузка операций...</div>
                  ) : ops.length === 0 ? (
                    <div className="p-6 text-xs text-slate-500 text-center">В этом ТП пока нет операций</div>
                  ) : (
                    ops.map((op) => {
                      const checked = selectedOpIds.includes(op.id);
                      const taperMatch =
                        target.taper && op.machine_taper && target.taper.toUpperCase() === op.machine_taper.toUpperCase();
                      return (
                        <label
                          key={op.id}
                          className={clsx(
                            "flex items-start gap-2.5 px-3 py-2 text-xs cursor-pointer transition-colors",
                            checked ? "bg-blue-600/15 text-white" : "text-slate-300 hover:bg-slate-800/60",
                          )}
                        >
                          <input
                            type="checkbox"
                            checked={checked}
                            onChange={() => toggleOp(op.id)}
                            className="mt-0.5 rounded border-slate-600 bg-slate-900 text-blue-500"
                          />
                          <div className="min-w-0 flex-1">
                            <div className="flex items-center gap-1.5">
                              <span className="font-mono text-blue-400 font-semibold">
                                {op.operation_code || String(op.sequence_no).padStart(3, "0")}
                              </span>
                              <span className="font-medium truncate">{op.name}</span>
                            </div>
                            <div className="text-[11px] text-slate-400 mt-0.5 flex flex-wrap gap-x-2 gap-y-0.5">
                              <span>{op.department_code || "Ц02"}</span>
                              {op.machine_name && (
                                <span className="truncate">Станок: {op.machine_code || op.machine_name}</span>
                              )}
                              {op.fixture_name && (
                                <span className="truncate text-slate-500">Осн.: {op.fixture_name}</span>
                              )}
                              {taperMatch && (
                                <span className="text-emerald-400 font-medium">✓ Конус {op.machine_taper}</span>
                              )}
                            </div>
                          </div>
                        </label>
                      );
                    })
                  )}
                </div>
              </div>
            </div>
          )}
        </div>

        {!donePlanId && (
          <div className="px-5 py-3 border-t border-slate-800 bg-slate-950/60 flex items-center justify-end gap-2">
            <button
              type="button"
              onClick={onClose}
              className="px-3.5 py-1.5 rounded-lg text-xs text-slate-300 hover:bg-slate-800"
            >
              Отмена
            </button>
            <button
              type="button"
              disabled={!selectedPlanId || selectedOpIds.length === 0 || saving}
              onClick={handleAssign}
              className="px-4 py-1.5 rounded-lg text-xs font-semibold bg-blue-600 hover:bg-blue-500 disabled:opacity-40 text-white"
            >
              {saving ? "Сохранение..." : `Привязать (${selectedOpIds.length})`}
            </button>
          </div>
        )}
      </div>
    </div>
  );
}
