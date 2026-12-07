"use client";

import clsx from "clsx";
import { ExternalLink } from "lucide-react";

export interface SpreadsheetOp {
  id: string;
  sequence_no: number;
  operation_code: string | null;
  gost_operation_code: string | null;
  name: string;
  operation_type: string;
  department_code: string | null;
  worker_grade: number | null;
  machine_resource_id: string | null;
  machine_name?: string | null;
  machine_code?: string | null;
  fixture_resource_id: string | null;
  fixture_name?: string | null;
  to_minutes: number | null;
  tv_minutes: number | null;
  tpz_minutes: number | null;
  tsht_k_minutes: number | null;
  is_subcontracted: boolean;
}

export interface SpreadsheetResource {
  id: string;
  resource_type: string;
  code: string | null;
  name: string;
  shop_code: string | null;
  hourly_rate_rub: number | null;
}

export interface SpreadsheetToolingLink {
  id: string;
  operation_id: string;
  role: string;
  provision_status: string;
}

export function MasterRouteSpreadsheet({
  operations,
  machines,
  fixtures,
  toolingLinks,
  onPatchOp,
  onOpenOperation,
}: {
  operations: SpreadsheetOp[];
  machines: SpreadsheetResource[];
  fixtures: SpreadsheetResource[];
  toolingLinks: SpreadsheetToolingLink[];
  onPatchOp: (opId: string, patch: Record<string, unknown>) => Promise<void>;
  onOpenOperation: (opId: string) => void;
}) {
  return (
    <div className="bg-slate-900 border border-slate-800 rounded-xl overflow-hidden">
      <div className="px-4 py-2.5 border-b border-slate-800 flex flex-wrap items-center justify-between gap-2 bg-slate-950/60">
        <div className="text-xs font-semibold text-white">
          Сквозная маршрутно-операционная таблица (ГОСТ 3.1118) — быстрая привязка парка и норм по всему ТП
        </div>
        <div className="text-[11px] text-slate-400">
          Изменения сохраняются автоматически при выборе или потере фокуса
        </div>
      </div>

      <div className="overflow-x-auto">
        <table className="w-full text-left border-collapse text-xs">
          <thead>
            <tr className="bg-slate-950 text-[11px] uppercase tracking-wider text-slate-400 border-b border-slate-800">
              <th className="px-2.5 py-2">Оп.</th>
              <th className="px-2.5 py-2">Цех</th>
              <th className="px-2.5 py-2 min-w-[180px]">Наименование операции</th>
              <th className="px-2.5 py-2 min-w-[200px]">Станок / Пост (/equipment)</th>
              <th className="px-2.5 py-2 min-w-[180px]">Оснастка (ГОСТ 21495)</th>
              <th className="px-2.5 py-2">Инстр. / КИП</th>
              <th className="px-2.5 py-2">Разр.</th>
              <th className="px-2.5 py-2">Тпз</th>
              <th className="px-2.5 py-2">То</th>
              <th className="px-2.5 py-2">Тв</th>
              <th className="px-2.5 py-2">Тшт-к</th>
              <th className="px-2.5 py-2" />
            </tr>
          </thead>
          <tbody className="divide-y divide-slate-800/70">
            {operations.map((op) => {
              const opLinks = toolingLinks.filter((l) => l.operation_id === op.id);
              const cutCnt = opLinks.filter((l) => l.role !== "measuring").length;
              const kipCnt = opLinks.filter((l) => l.role === "measuring").length;
              return (
                <tr key={op.id} className="hover:bg-slate-800/40">
                  <td className="px-2.5 py-2 font-mono text-blue-400 font-semibold whitespace-nowrap">
                    {op.operation_code || String(op.sequence_no).padStart(3, "0")}
                  </td>
                  <td className="px-2.5 py-2">
                    <input
                      defaultValue={op.department_code ?? "Ц02"}
                      key={`${op.id}-dept-${op.department_code}`}
                      onBlur={(e) => {
                        if (e.target.value !== (op.department_code ?? "")) {
                          onPatchOp(op.id, { department_code: e.target.value });
                        }
                      }}
                      className="w-14 bg-slate-950 border border-slate-700 text-slate-200 rounded px-1.5 py-1 font-mono text-xs"
                    />
                  </td>
                  <td className="px-2.5 py-2">
                    <div className="font-medium text-white">{op.name}</div>
                    {op.is_subcontracted && (
                      <span className="text-[10px] text-orange-300">Кооперация</span>
                    )}
                  </td>
                  <td className="px-2.5 py-2">
                    <select
                      aria-label={`Станок для операции ${op.name}`}
                      value={op.machine_resource_id ?? ""}
                      disabled={op.is_subcontracted}
                      onChange={(e) =>
                        onPatchOp(op.id, { machine_resource_id: e.target.value || null })
                      }
                      className={clsx(
                        "w-full bg-slate-950 border rounded px-2 py-1 text-xs",
                        op.machine_resource_id
                          ? "border-emerald-500/40 text-white"
                          : "border-amber-500/40 text-amber-200",
                      )}
                    >
                      <option value="">— Не назначен —</option>
                      {machines.map((m) => (
                        <option key={m.id} value={m.id}>
                          {m.code ? `[${m.code}] ` : ""}
                          {m.name}
                        </option>
                      ))}
                    </select>
                  </td>
                  <td className="px-2.5 py-2">
                    <select
                      aria-label={`Оснастка для операции ${op.name}`}
                      value={op.fixture_resource_id ?? ""}
                      disabled={op.is_subcontracted}
                      onChange={(e) =>
                        onPatchOp(op.id, { fixture_resource_id: e.target.value || null })
                      }
                      className={clsx(
                        "w-full bg-slate-950 border rounded px-2 py-1 text-xs",
                        op.fixture_resource_id
                          ? "border-violet-500/40 text-white"
                          : "border-slate-700 text-slate-400",
                      )}
                    >
                      <option value="">— Не назначена —</option>
                      {fixtures.map((fx) => (
                        <option key={fx.id} value={fx.id}>
                          {fx.code ? `[${fx.code}] ` : ""}
                          {fx.name}
                        </option>
                      ))}
                    </select>
                  </td>
                  <td className="px-2.5 py-2 font-mono text-[11px] whitespace-nowrap">
                    <span className="text-slate-200">{cutCnt} ин.</span>{" "}
                    <span className="text-cyan-300">{kipCnt} КИП</span>
                  </td>
                  <td className="px-2.5 py-2">
                    <input
                      type="number"
                      min={1}
                      max={6}
                      defaultValue={op.worker_grade ?? 4}
                      key={`${op.id}-gr-${op.worker_grade}`}
                      onBlur={(e) => onPatchOp(op.id, { worker_grade: Number(e.target.value) || 4 })}
                      className="w-11 bg-slate-950 border border-slate-700 text-slate-200 rounded px-1.5 py-1 font-mono text-xs"
                    />
                  </td>
                  <td className="px-2.5 py-2">
                    <input
                      type="number"
                      step="1"
                      defaultValue={op.tpz_minutes ?? 0}
                      key={`${op.id}-tpz-${op.tpz_minutes}`}
                      onBlur={(e) => onPatchOp(op.id, { tpz_minutes: Number(e.target.value) || 0 })}
                      className="w-14 bg-slate-950 border border-slate-700 text-slate-200 rounded px-1.5 py-1 font-mono text-xs"
                    />
                  </td>
                  <td className="px-2.5 py-2">
                    <input
                      type="number"
                      step="0.5"
                      defaultValue={op.to_minutes ?? 0}
                      key={`${op.id}-to-${op.to_minutes}`}
                      onBlur={(e) => onPatchOp(op.id, { to_minutes: Number(e.target.value) || 0 })}
                      className="w-14 bg-slate-950 border border-slate-700 text-slate-200 rounded px-1.5 py-1 font-mono text-xs"
                    />
                  </td>
                  <td className="px-2.5 py-2">
                    <input
                      type="number"
                      step="0.5"
                      defaultValue={op.tv_minutes ?? 0}
                      key={`${op.id}-tv-${op.tv_minutes}`}
                      onBlur={(e) => onPatchOp(op.id, { tv_minutes: Number(e.target.value) || 0 })}
                      className="w-14 bg-slate-950 border border-slate-700 text-slate-200 rounded px-1.5 py-1 font-mono text-xs"
                    />
                  </td>
                  <td className="px-2.5 py-2 font-mono text-emerald-300 font-semibold whitespace-nowrap">
                    {(op.tsht_k_minutes ?? 0).toFixed(1)} м
                  </td>
                  <td className="px-2.5 py-2">
                    <button
                      type="button"
                      onClick={() => onOpenOperation(op.id)}
                      title="Открыть операцию в редакторе"
                      className="p-1.5 rounded bg-slate-800 hover:bg-blue-600 text-slate-300 hover:text-white"
                    >
                      <ExternalLink className="w-3.5 h-3.5" />
                    </button>
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
    </div>
  );
}
