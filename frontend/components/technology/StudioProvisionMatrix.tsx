"use client";

import Link from "next/link";
import clsx from "clsx";
import { Factory, Ruler, ShoppingCart, Wrench } from "lucide-react";

interface MatrixOp {
  id: string;
  operation_code: string | null;
  sequence_no: number;
  name: string;
  machine_resource_id: string | null;
  machine_name?: string | null;
  machine_code?: string | null;
  fixture_resource_id: string | null;
  fixture_name?: string | null;
  fixture_code?: string | null;
  tsht_k_minutes: number | null;
}

interface MatrixToolLink {
  id: string;
  operation_id: string;
  role: string;
  display_name: string;
  iso_or_gost_code: string | null;
  provision_status: string;
  required_qty_per_batch: number;
  supplier_hint: string | null;
}

export function StudioProvisionMatrix({
  operations,
  toolingLinks,
  onOrderDeficit,
}: {
  operations: MatrixOp[];
  toolingLinks: MatrixToolLink[];
  onOrderDeficit: () => void;
}) {
  const opMap = new Map(operations.map((o) => [o.id, o]));

  // Aggregate machines & load
  const machineAgg = new Map<
    string,
    { code: string | null; name: string; ops: string[]; totalMin: number }
  >();
  const fixtureAgg = new Map<string, { code: string | null; name: string; ops: string[] }>();

  for (const op of operations) {
    const code = op.operation_code || String(op.sequence_no).padStart(3, "0");
    if (op.machine_resource_id && op.machine_name) {
      const cur = machineAgg.get(op.machine_resource_id) ?? {
        code: op.machine_code ?? null,
        name: op.machine_name,
        ops: [],
        totalMin: 0,
      };
      cur.ops.push(`${code} ${op.name}`);
      cur.totalMin += op.tsht_k_minutes ?? 0;
      machineAgg.set(op.machine_resource_id, cur);
    }
    if (op.fixture_resource_id && op.fixture_name) {
      const cur = fixtureAgg.get(op.fixture_resource_id) ?? {
        code: op.fixture_code ?? null,
        name: op.fixture_name,
        ops: [],
      };
      cur.ops.push(`${code} ${op.name}`);
      fixtureAgg.set(op.fixture_resource_id, cur);
    }
  }

  const cuttingLinks = toolingLinks.filter((l) => l.role !== "measuring");
  const kipLinks = toolingLinks.filter((l) => l.role === "measuring");
  const deficitCount = cuttingLinks.filter((l) => l.provision_status !== "in_stock").length;

  return (
    <div className="grid grid-cols-1 lg:grid-cols-2 gap-4 text-xs">
      {/* Machines & Load */}
      <div className="bg-slate-900 border border-slate-800 rounded-xl overflow-hidden">
        <div className="px-4 py-2.5 border-b border-slate-800 flex items-center justify-between bg-slate-950/60">
          <span className="font-semibold text-white inline-flex items-center gap-1.5">
            <Factory className="w-3.5 h-3.5 text-blue-400" />
            Задействованные станки ({machineAgg.size})
          </span>
          <Link href="/equipment" className="text-blue-400 hover:text-blue-300 text-[11px]">
            Открыть /equipment →
          </Link>
        </div>
        <div className="overflow-x-auto">
          <table className="w-full text-left">
            <thead className="bg-slate-950 text-slate-400 border-b border-slate-800 text-[11px]">
              <tr>
                <th className="px-3 py-2">Станок</th>
                <th className="px-3 py-2">Операции ТП</th>
                <th className="px-3 py-2 text-right">Нагрузка</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-800">
              {Array.from(machineAgg.values()).map((m, i) => (
                <tr key={i}>
                  <td className="px-3 py-2">
                    <div className="text-white font-medium">{m.name}</div>
                    {m.code && <div className="font-mono text-[10px] text-blue-300">{m.code}</div>}
                  </td>
                  <td className="px-3 py-2 text-slate-400">{m.ops.join(", ")}</td>
                  <td className="px-3 py-2 text-right font-mono text-emerald-300 whitespace-nowrap">
                    {m.totalMin.toFixed(1)} мин/шт.
                  </td>
                </tr>
              ))}
              {machineAgg.size === 0 && (
                <tr>
                  <td colSpan={3} className="px-3 py-6 text-center text-slate-500">
                    Станки ещё не привязаны — нажмите «⚡ Автоподбор парка» сверху.
                  </td>
                </tr>
              )}
            </tbody>
          </table>
        </div>
      </div>

      {/* Fixtures & KIP */}
      <div className="bg-slate-900 border border-slate-800 rounded-xl overflow-hidden">
        <div className="px-4 py-2.5 border-b border-slate-800 flex items-center justify-between bg-slate-950/60">
          <span className="font-semibold text-white inline-flex items-center gap-1.5">
            <Ruler className="w-3.5 h-3.5 text-cyan-400" />
            Оснастка ({fixtureAgg.size}) и КИП ({kipLinks.length})
          </span>
        </div>
        <div className="divide-y divide-slate-800">
          {Array.from(fixtureAgg.values()).map((fx, i) => (
            <div key={`fx-${i}`} className="px-3.5 py-2 flex items-center justify-between gap-2">
              <div>
                <span className="px-1.5 py-0.5 rounded bg-violet-500/15 text-violet-300 text-[10px] mr-2">
                  Оснастка
                </span>
                <span className="text-white font-medium">{fx.name}</span>
              </div>
              <span className="text-[11px] text-slate-400 truncate max-w-[180px]">{fx.ops.join(", ")}</span>
            </div>
          ))}
          {kipLinks.map((k) => {
            const op = opMap.get(k.operation_id);
            return (
              <div key={k.id} className="px-3.5 py-2 flex items-center justify-between gap-2">
                <div>
                  <span className="px-1.5 py-0.5 rounded bg-cyan-500/15 text-cyan-300 text-[10px] mr-2">
                    КИП
                  </span>
                  <span className="text-white font-medium">{k.display_name}</span>
                </div>
                <span className="font-mono text-[11px] text-slate-400">
                  Оп. {op?.operation_code || op?.sequence_no || "—"}
                </span>
              </div>
            );
          })}
          {fixtureAgg.size === 0 && kipLinks.length === 0 && (
            <div className="px-3 py-6 text-center text-slate-500">
              Оснастка и КИП пока не назначены.
            </div>
          )}
        </div>
      </div>

      {/* Cutting Tooling Provision Table */}
      <div className="lg:col-span-2 bg-slate-900 border border-slate-800 rounded-xl overflow-hidden">
        <div className="px-4 py-2.5 border-b border-slate-800 flex flex-wrap items-center justify-between gap-2 bg-slate-950/60">
          <span className="font-semibold text-white inline-flex items-center gap-1.5">
            <Wrench className="w-3.5 h-3.5 text-amber-400" />
            Сводная ведомость инструмента по ТП (ВО — ГОСТ 3.1122): {cuttingLinks.length} поз.
          </span>
          <div className="flex items-center gap-2">
            {deficitCount > 0 && (
              <button
                type="button"
                onClick={onOrderDeficit}
                className="inline-flex items-center gap-1.5 px-3 py-1 bg-amber-600 hover:bg-amber-500 text-white rounded-lg font-semibold"
              >
                <ShoppingCart className="w-3.5 h-3.5" />
                Заказать дефицит ({deficitCount}) в Закупки
              </button>
            )}
            <Link href="/tooling" className="text-blue-400 hover:text-blue-300 text-[11px]">
              Открыть /tooling →
            </Link>
          </div>
        </div>
        <div className="overflow-x-auto">
          <table className="w-full text-left">
            <thead className="bg-slate-950 text-slate-400 border-b border-slate-800 text-[11px]">
              <tr>
                <th className="px-3 py-2">Операция</th>
                <th className="px-3 py-2">Код ISO / ГОСТ</th>
                <th className="px-3 py-2">Наименование</th>
                <th className="px-3 py-2">Потребность</th>
                <th className="px-3 py-2">Обеспечение</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-800">
              {cuttingLinks.map((tl) => {
                const op = opMap.get(tl.operation_id);
                return (
                  <tr key={tl.id}>
                    <td className="px-3 py-2 font-mono text-slate-300 whitespace-nowrap">
                      {op?.operation_code || op?.sequence_no || "—"} {op?.name}
                    </td>
                    <td className="px-3 py-2 font-mono text-blue-300">{tl.iso_or_gost_code || "—"}</td>
                    <td className="px-3 py-2 text-white font-medium">{tl.display_name}</td>
                    <td className="px-3 py-2 font-mono text-slate-300">{tl.required_qty_per_batch} шт.</td>
                    <td className="px-3 py-2">
                      <span
                        className={clsx(
                          "px-2 py-0.5 rounded text-[11px] font-medium",
                          tl.provision_status === "in_stock"
                            ? "bg-emerald-500/15 text-emerald-300"
                            : "bg-amber-500/15 text-amber-300",
                        )}
                      >
                        {tl.provision_status === "in_stock" ? "На складе ЦИЗ" : "Под заказ"}
                      </span>
                    </td>
                  </tr>
                );
              })}
              {cuttingLinks.length === 0 && (
                <tr>
                  <td colSpan={5} className="px-3 py-6 text-center text-slate-500">
                    Инструмент не привязан. Нажмите «⚡ Автоподбор парка» или выберите инструмент в операции.
                  </td>
                </tr>
              )}
            </tbody>
          </table>
        </div>
      </div>
    </div>
  );
}
