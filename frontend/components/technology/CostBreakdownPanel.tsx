"use client";

interface CostSummary {
  batch_size: number;
  total_norm_minutes: number;
  material_gross_rub: number;
  scrap_credit_rub: number;
  material_net_rub: number;
  auxiliary_materials_rub: number;
  tooling_wear_rub: number;
  machine_hours_rub: number;
  labor_with_tax_rub: number;
  subcontracting_rub: number;
  child_parts_rollup_rub: number;
  planned_unit_cost_rub: number;
  planned_batch_cost_rub: number;
  batch_curve?: Array<{ batch_size: number; unit_cost_rub: number; tsht_k_minutes: number }>;
  operations?: Array<{
    operation_id: string;
    sequence_no: number;
    name: string;
    is_subcontracted: boolean;
    tsht_k_minutes: number;
    machine_cost_rub: number;
    labor_cost_rub: number;
    subcontract_cost_rub: number;
    total_rub: number;
  }>;
}

interface Props {
  cost: CostSummary | null;
  onRecalculate: () => Promise<void>;
  loading?: boolean;
}

export default function CostBreakdownPanel({ cost, onRecalculate, loading }: Props) {
  if (!cost) {
    return (
      <div className="bg-zinc-900 border border-white/10 rounded-xl p-6 text-center space-y-3">
        <p className="text-zinc-300 text-sm">Плановая себестоимость ещё не рассчитывалась.</p>
        <button
          type="button"
          onClick={onRecalculate}
          disabled={loading}
          className="px-4 py-2 bg-emerald-600 hover:bg-emerald-500 text-white rounded-lg text-sm font-medium"
        >
          {loading ? "Расчёт..." : "Рассчитать плановую себестоимость"}
        </button>
      </div>
    );
  }

  const components = [
    { label: "Заготовка / металл (за вычетом стружки)", value: cost.material_net_rub, color: "bg-blue-500" },
    { label: "Станко-часы оборудования", value: cost.machine_hours_rub, color: "bg-emerald-500" },
    { label: "Труд рабочих (с соц. отчислениями)", value: cost.labor_with_tax_rub, color: "bg-violet-500" },
    { label: "Амортизация / расход инструмента", value: cost.tooling_wear_rub, color: "bg-amber-500" },
    { label: "Вспомогательные материалы (СОЖ, проволока, ЛКП)", value: cost.auxiliary_materials_rub, color: "bg-cyan-500" },
    { label: "Операции по кооперации", value: cost.subcontracting_rub, color: "bg-orange-500" },
    { label: "Входящие детали сборки", value: cost.child_parts_rollup_rub, color: "bg-pink-500" },
  ];
  const total = Math.max(cost.planned_unit_cost_rub, 0.01);

  return (
    <div className="space-y-5">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="grid grid-cols-2 sm:grid-cols-3 gap-3 flex-1">
          <div className="bg-zinc-900 border border-emerald-500/30 rounded-xl p-3.5">
            <div className="text-xs text-zinc-400">Себестоимость 1 шт. (партия {cost.batch_size})</div>
            <div className="text-2xl font-bold font-mono text-emerald-400 mt-1">
              {cost.planned_unit_cost_rub.toLocaleString("ru")} ₽
            </div>
          </div>
          <div className="bg-zinc-900 border border-white/10 rounded-xl p-3.5">
            <div className="text-xs text-zinc-400">Стоимость партии ({cost.batch_size} шт.)</div>
            <div className="text-2xl font-bold font-mono text-white mt-1">
              {cost.planned_batch_cost_rub.toLocaleString("ru")} ₽
            </div>
          </div>
          <div className="bg-zinc-900 border border-white/10 rounded-xl p-3.5">
            <div className="text-xs text-zinc-400">Суммарная трудоёмкость Тшт-к</div>
            <div className="text-2xl font-bold font-mono text-blue-300 mt-1">
              {cost.total_norm_minutes.toFixed(1)} мин
            </div>
          </div>
        </div>
        <button
          type="button"
          onClick={onRecalculate}
          disabled={loading}
          className="px-4 py-2 bg-zinc-800 hover:bg-zinc-700 border border-white/10 text-white rounded-lg text-sm font-medium"
        >
          {loading ? "Пересчёт..." : "↻ Пересчитать"}
        </button>
      </div>

      {/* Structure bars */}
      <div className="bg-zinc-900 border border-white/10 rounded-xl p-4 space-y-2.5">
        <h3 className="text-sm font-semibold text-white">Структура плановой себестоимости 1 шт.</h3>
        {components.map((c) => {
          const pct = Math.min(100, Math.round((c.value / total) * 100));
          return (
            <div key={c.label} className="space-y-1">
              <div className="flex justify-between text-xs">
                <span className="text-zinc-300">{c.label}</span>
                <span className="font-mono text-zinc-200">
                  {c.value.toLocaleString("ru")} ₽ ({pct}%)
                </span>
              </div>
              <div className="h-1.5 bg-zinc-800 rounded overflow-hidden">
                <div className={`h-full ${c.color}`} style={{ width: `${pct}%` }} />
              </div>
            </div>
          );
        })}
      </div>

      {/* Batch size sensitivity curve */}
      {cost.batch_curve && cost.batch_curve.length > 0 && (
        <div className="bg-zinc-900 border border-white/10 rounded-xl p-4 space-y-3">
          <h3 className="text-sm font-semibold text-white">Зависимость цены 1 шт. от размера партии (эффект Тпз)</h3>
          <div className="grid grid-cols-3 sm:grid-cols-7 gap-2 text-center">
            {cost.batch_curve.map((pt) => (
              <div
                key={pt.batch_size}
                className="bg-zinc-800/70 border border-white/5 rounded-lg p-2 space-y-0.5"
              >
                <div className="text-[11px] text-zinc-400">{pt.batch_size} шт.</div>
                <div className="text-xs font-mono font-semibold text-emerald-300">
                  {pt.unit_cost_rub.toLocaleString("ru")} ₽
                </div>
                <div className="text-[10px] font-mono text-zinc-500">{pt.tsht_k_minutes} мин</div>
              </div>
            ))}
          </div>
        </div>
      )}
    </div>
  );
}
