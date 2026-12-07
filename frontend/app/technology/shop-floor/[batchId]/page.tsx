"use client";

import { useState, useEffect, use, useCallback } from "react";
import Link from "next/link";
import clsx from "clsx";
import { apiFetch, mutFetch } from "@/lib/auth";

interface ShopFloorStep {
  id: string;
  sequence_no: number;
  operation_name: string;
  status: string;
  good_qty: number | null;
  scrap_qty: number;
  operator_name: string | null;
  defect_reason: string | null;
  transitions: Array<{ no: number; text: string; dim: string | null }>;
  tooling: Array<{ name: string; code: string | null; status: string }>;
  cnc_programs: Array<{ id?: string; program_number: string; controller: string | null }>;
}

interface ShopFloorData {
  batch: {
    id: string;
    batch_number: string;
    qr_token: string;
    order_code: string | null;
    batch_qty: number;
    good_qty_current: number;
    scrap_qty_total: number;
    status: string;
  };
  plan: {
    id: string | null;
    product_name: string;
    product_code: string | null;
    material: string | null;
    estd_litera: string;
  };
  steps: ShopFloorStep[];
}

const STEP_BADGE: Record<string, { label: string; cls: string }> = {
  pending: { label: "Ожидает", cls: "bg-zinc-800 text-zinc-300" },
  in_progress: { label: "В работе", cls: "bg-blue-600/25 text-blue-300" },
  completed: { label: "Выполнено ✓", cls: "bg-emerald-600/25 text-emerald-300" },
  qc_passed: { label: "Принято ОТК ✓", cls: "bg-emerald-600/35 text-emerald-200" },
  scrap_reported: { label: "Зафиксирован брак", cls: "bg-red-600/25 text-red-300" },
};

export default function ShopFloorBatchPage({
  params,
}: {
  params: Promise<{ batchId: string }>;
}) {
  const { batchId } = use(params);
  const [data, setData] = useState<ShopFloorData | null>(null);
  const [operatorName, setOperatorName] = useState("");
  const [scrapInput, setScrapInput] = useState<Record<string, string>>({});
  const [defectReason, setDefectReason] = useState<Record<string, string>>({});
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(async () => {
    setError(null);
    try {
      const r = await apiFetch(`/api/technology/shop-floor/${batchId}`);
      if (!r.ok) throw new Error(`HTTP ${r.status}`);
      setData(await r.json());
    } catch (e) {
      setError(`Не удалось открыть маршрутный лист: ${String(e)}`);
    } finally {
      setLoading(false);
    }
  }, [batchId]);

  useEffect(() => {
    load();
  }, [load]);

  const sendReport = async (
    stepId: string,
    action: "start" | "complete" | "qc_pass" | "report_scrap",
  ) => {
    if (!data) return;
    const scrap = Number(scrapInput[stepId] || 0);
    const r = await mutFetch(
      `/api/technology/shop-floor/${data.batch.qr_token}/steps/${stepId}/report`,
      {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          action,
          scrap_qty: scrap,
          good_qty: Math.max(0, data.batch.good_qty_current - scrap),
          operator_name: operatorName.trim() || "Оператор цеха",
          defect_reason: defectReason[stepId]?.trim() || null,
        }),
      },
    );
    if (!r.ok) {
      setError(`Ошибка отметки операции: HTTP ${r.status}`);
      return;
    }
    await load();
  };

  if (loading) {
    return <div className="p-6 text-center text-zinc-400 text-sm">Открытие паспорта партии...</div>;
  }
  if (!data) {
    return <div className="p-6 text-center text-red-300 text-sm">{error || "Партия не найдена"}</div>;
  }

  return (
    <div className="p-3 sm:p-5 max-w-2xl mx-auto space-y-4">
      {/* Mobile-first Shop Floor Header */}
      <div className="bg-zinc-900 border border-white/10 rounded-xl p-4 space-y-2">
        <div className="flex items-center justify-between gap-2 text-xs">
          <span className="font-mono px-2 py-0.5 rounded bg-blue-600/20 text-blue-300 font-bold">
            {data.batch.batch_number}
          </span>
          {data.plan.id && (
            <Link href={`/technology/${data.plan.id}`} className="text-zinc-400 hover:text-white">
              Открыть ТП →
            </Link>
          )}
        </div>
        <h1 className="text-lg font-bold text-white leading-tight">{data.plan.product_name}</h1>
        <div className="flex flex-wrap gap-3 text-xs text-zinc-400">
          <span>Код: <strong className="font-mono text-zinc-200">{data.plan.product_code || "—"}</strong></span>
          <span>Материал: <strong className="text-zinc-200">{data.plan.material || "—"}</strong></span>
        </div>
        <div className="grid grid-cols-3 gap-2 pt-2">
          <div className="bg-zinc-950 rounded-lg p-2 text-center">
            <div className="text-[10px] text-zinc-400">Запуск</div>
            <div className="text-base font-mono font-bold text-white">{data.batch.batch_qty}</div>
          </div>
          <div className="bg-zinc-950 rounded-lg p-2 text-center">
            <div className="text-[10px] text-zinc-400">Годных</div>
            <div className="text-base font-mono font-bold text-emerald-400">{data.batch.good_qty_current}</div>
          </div>
          <div className="bg-zinc-950 rounded-lg p-2 text-center">
            <div className="text-[10px] text-zinc-400">Брак</div>
            <div className="text-base font-mono font-bold text-red-400">{data.batch.scrap_qty_total}</div>
          </div>
        </div>
        <input
          value={operatorName}
          onChange={(e) => setOperatorName(e.target.value)}
          aria-label="ФИО исполнителя или контролёра ОТК"
          placeholder="Ваше ФИО / табельный № (для отметки операции)..."
          className="w-full bg-zinc-800 border border-white/10 text-white rounded-lg px-3 py-2 text-sm mt-1"
        />
      </div>

      {error && (
        <div className="bg-red-950/60 border border-red-500/40 text-red-200 text-xs px-3 py-2 rounded-lg">
          {error}
        </div>
      )}

      {/* Steps */}
      <div className="space-y-3">
        {data.steps.map((step) => {
          const badge = STEP_BADGE[step.status] ?? STEP_BADGE.pending;
          return (
            <div
              key={step.id}
              className="bg-zinc-900 border border-white/10 rounded-xl p-4 space-y-3"
            >
              <div className="flex items-start justify-between gap-2">
                <div>
                  <span className="font-mono text-xs text-blue-400 mr-1.5">
                    {String(step.sequence_no).padStart(3, "0")}
                  </span>
                  <span className="font-semibold text-white text-sm">{step.operation_name}</span>
                </div>
                <span className={clsx("text-xs px-2 py-0.5 rounded shrink-0", badge.cls)}>
                  {badge.label}
                </span>
              </div>

              {step.transitions.length > 0 && (
                <div className="bg-zinc-950/70 rounded-lg p-2.5 text-xs space-y-1 text-zinc-300">
                  {step.transitions.map((t) => (
                    <div key={t.no}>
                      <span className="font-mono text-blue-400 mr-1">{t.no}.</span>
                      {t.text}
                      {t.dim && <span className="ml-1.5 font-mono text-emerald-300">[{t.dim}]</span>}
                    </div>
                  ))}
                </div>
              )}

              {step.tooling.length > 0 && (
                <div className="flex flex-wrap gap-1.5 text-[11px]">
                  {step.tooling.map((tl, idx) => (
                    <span key={idx} className="px-2 py-0.5 rounded bg-zinc-800 text-zinc-200">
                      🔧 {tl.name}
                    </span>
                  ))}
                </div>
              )}

              {step.cnc_programs.length > 0 && (
                <div className="flex flex-wrap items-center gap-2 text-xs font-mono">
                  <span className="text-cyan-300">УП ЧПУ:</span>
                  {step.cnc_programs.map((c, idx) =>
                    c.id ? (
                      <a
                        key={c.id}
                        href={`/api/technology/cnc-programs/${c.id}/download`}
                        className="px-2 py-0.5 rounded bg-cyan-600/20 hover:bg-cyan-600/35 text-cyan-200 border border-cyan-500/30"
                      >
                        ⬇ {c.program_number} {c.controller ? `(${c.controller})` : ""}
                      </a>
                    ) : (
                      <span key={idx} className="text-cyan-200">
                        {c.program_number}
                      </span>
                    ),
                  )}
                </div>
              )}

              {/* Large touch-friendly shop-floor action buttons */}
              <div className="flex flex-wrap gap-2 pt-2 border-t border-white/5">
                {step.status === "pending" && (
                  <button
                    type="button"
                    onClick={() => sendReport(step.id, "start")}
                    className="flex-1 py-2.5 px-3 bg-blue-600 hover:bg-blue-500 text-white rounded-lg text-sm font-semibold"
                  >
                    ▶ Принять в работу
                  </button>
                )}
                {(step.status === "pending" || step.status === "in_progress") && (
                  <>
                    <button
                      type="button"
                      onClick={() => sendReport(step.id, "complete")}
                      className="flex-1 py-2.5 px-3 bg-emerald-600 hover:bg-emerald-500 text-white rounded-lg text-sm font-semibold"
                    >
                      ✓ Сдать операцию
                    </button>
                    <div className="w-full flex gap-2 mt-1">
                      <input
                        type="number"
                        min={0}
                        placeholder="Брак шт."
                        value={scrapInput[step.id] ?? ""}
                        onChange={(e) =>
                          setScrapInput((prev) => ({ ...prev, [step.id]: e.target.value }))
                        }
                        className="w-24 bg-zinc-800 border border-white/10 text-white rounded-lg px-2.5 py-2 text-xs font-mono"
                      />
                      <input
                        placeholder="Причина брака (если есть)"
                        value={defectReason[step.id] ?? ""}
                        onChange={(e) =>
                          setDefectReason((prev) => ({ ...prev, [step.id]: e.target.value }))
                        }
                        className="flex-1 bg-zinc-800 border border-white/10 text-white rounded-lg px-2.5 py-2 text-xs"
                      />
                    </div>
                  </>
                )}
                {step.status === "completed" && (
                  <button
                    type="button"
                    onClick={() => sendReport(step.id, "qc_pass")}
                    className="flex-1 py-2 bg-emerald-700 hover:bg-emerald-600 text-white rounded-lg text-xs font-semibold"
                  >
                    Штамп ОТК: Принято
                  </button>
                )}
              </div>
            </div>
          );
        })}
      </div>
    </div>
  );
}
