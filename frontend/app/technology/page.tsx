"use client";

import { useState, useEffect, useCallback, useMemo } from "react";
import Link from "next/link";
import { useRouter } from "next/navigation";
import clsx from "clsx";
import { HelpTooltip } from "@/components/help/help-tooltip";
import {
  useReactTable,
  getCoreRowModel,
  getSortedRowModel,
  getGroupedRowModel,
  getExpandedRowModel,
  flexRender,
  createColumnHelper,
  type SortingState,
  type GroupingState,
  type ExpandedState,
  type RowSelectionState,
} from "@tanstack/react-table";
import {
  ArrowUpDown,
  ChevronDown,
  ChevronRight,
  Code2,
  Copy,
  Cpu,
  Download,
  ExternalLink,
  Factory,
  FileText,
  FolderTree,
  LayoutGrid,
  Plus,
  Search,
  Sparkles,
  Table2,
  Trash2,
  Wrench,
  Zap,
} from "lucide-react";
import { apiFetch, mutFetch } from "@/lib/auth";

interface LinkedResourcePreview {
  id: string;
  code: string | null;
  name: string;
}

interface RegistryPlan {
  id: string;
  product_name: string;
  product_code: string | null;
  version: string;
  status: string;
  tp_type: string | null;
  plan_scope: string;
  estd_litera: string;
  material: string | null;
  blank_type: string | null;
  route_summary: string | null;
  route_codes?: string[];
  normcontrol_status: string | null;
  total_norm_minutes: number | null;
  planned_unit_cost_rub: number | null;
  parent_plan_id?: string | null;
  bom_id?: string | null;
  drawing_id?: string | null;
  created_by: string;
  created_at: string;
  operations_count?: number;
  non_subcontract_ops_count?: number;
  machines_bound_count?: number;
  fixtures_bound_count?: number;
  tooling_in_stock_count?: number;
  tooling_to_order_count?: number;
  kip_bound_count?: number;
  transitions_count?: number;
  batches_count?: number;
  cnc_programs_count?: number;
  child_plans_count?: number;
  linked_machines?: LinkedResourcePreview[];
  linked_fixtures?: LinkedResourcePreview[];
  readiness_pct?: number;
}

interface GlobalCncProgramRow {
  id: string;
  process_plan_id: string;
  operation_id: string;
  program_number: string;
  cnc_controller: string | null;
  postprocessor_name: string | null;
  cycle_time_minutes: number | null;
  tools_count: number;
  status: string;
  product_name: string;
  product_code: string | null;
  operation_code: string;
  operation_name: string;
  machine_name: string | null;
  machine_code: string | null;
}

type TopSection = "plans" | "cnc";
type GroupMode = "plan_scope" | "status" | "none";
type ViewMode = "table" | "cards";

const SCOPE_META: Record<string, { label: string; groupLabel: string; cls: string }> = {
  part: { label: "Деталь", groupLabel: "Детали (мехобработка / лист)", cls: "bg-blue-500/15 text-blue-300 border-blue-500/30" },
  assembly: { label: "Сборка", groupLabel: "Сборочные единицы (механические)", cls: "bg-violet-500/15 text-violet-300 border-violet-500/30" },
  welded_assembly: { label: "Сварной узел", groupLabel: "Сварные конструкции (ГОСТ 3.1705)", cls: "bg-orange-500/15 text-orange-300 border-orange-500/30" },
  subassembly: { label: "Подсборка", groupLabel: "Подсборки", cls: "bg-cyan-500/15 text-cyan-300 border-cyan-500/30" },
};

const STATUS_META: Record<string, { label: string; cls: string }> = {
  draft: { label: "Черновик", cls: "bg-amber-500/15 text-amber-300 border-amber-500/30" },
  approved: { label: "Утверждён", cls: "bg-emerald-500/15 text-emerald-300 border-emerald-500/30" },
  obsolete: { label: "Архив", cls: "bg-slate-700/40 text-slate-400 border-slate-600/40" },
};

const columnHelper = createColumnHelper<RegistryPlan>();

export default function TechnologyPage() {
  const router = useRouter();
  const [topSection, setTopSection] = useState<TopSection>("plans");
  const [plans, setPlans] = useState<RegistryPlan[]>([]);
  const [cncList, setCncList] = useState<GlobalCncProgramRow[]>([]);
  const [summary, setSummary] = useState({
    total: 0,
    parts: 0,
    assemblies: 0,
    avg_readiness_pct: 0,
    ready_for_shop: 0,
  });
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [busyPlanId, setBusyPlanId] = useState<string | null>(null);

  // Filters, Grouping & View
  const [search, setSearch] = useState("");
  const [statusFilter, setStatusFilter] = useState("");
  const [scopeFilter, setScopeFilter] = useState("");
  const [groupMode, setGroupMode] = useState<GroupMode>("plan_scope");
  const [viewMode, setViewMode] = useState<ViewMode>("table");
  const [sorting, setSorting] = useState<SortingState>([]);
  const [expanded, setExpanded] = useState<ExpandedState>(true);
  const [rowSelection, setRowSelection] = useState<RowSelectionState>({});

  const load = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const [r, rCnc] = await Promise.all([
        apiFetch("/api/technology/process-plans/registry"),
        apiFetch("/api/technology/cnc-programs"),
      ]);
      if (rCnc.ok) {
        const dCnc = await rCnc.json();
        setCncList(dCnc.items ?? []);
      }
      if (r.ok) {
        const d = await r.json();
        setPlans(d.items ?? []);
        if (d.summary) setSummary(d.summary);
      } else {
        const r2 = await apiFetch("/api/technology/process-plans?page_size=50");
        if (!r2.ok) throw new Error(`HTTP ${r2.status}`);
        const d2 = await r2.json();
        const items: RegistryPlan[] = d2.items ?? [];
        setPlans(items);
        setSummary({
          total: items.length,
          parts: items.filter((p) => (p.plan_scope || "part") === "part").length,
          assemblies: items.filter((p) => (p.plan_scope || "part") !== "part").length,
          avg_readiness_pct: 0,
          ready_for_shop: 0,
        });
      }
    } catch (e) {
      setError(`Не удалось загрузить реестр техпроцессов: ${String(e)}`);
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    load();
  }, [load]);

  const handleAutoEquip = useCallback(
    async (planId: string) => {
      setBusyPlanId(planId);
      setError(null);
      try {
        const r = await mutFetch(`/api/technology/process-plans/${planId}/auto-equip`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ overwrite: false }),
        });
        if (!r.ok) throw new Error(`HTTP ${r.status}`);
        const d = await r.json();
        setNotice(
          `Автооснащение выполнено: станков +${d.machines_bound}, оснастки +${d.fixtures_bound}, инструмента +${d.tooling_links_added}, КИП +${d.kip_bound}.`,
        );
        await load();
      } catch (e) {
        setError(`Ошибка автооснащения: ${String(e)}`);
      } finally {
        setBusyPlanId(null);
      }
    },
    [load],
  );

  const handleDeletePlan = useCallback(
    async (planId: string, name: string) => {
      if (!window.confirm(`Удалить техпроцесс «${name}» и все его операции, УП ЧПУ и партии?`)) return;
      const r = await mutFetch(`/api/technology/process-plans/${planId}`, { method: "DELETE" });
      if (r.ok) {
        setNotice(`Техпроцесс «${name}» удалён.`);
        await load();
      } else {
        setError(`Не удалось удалить ТП: HTTP ${r.status}`);
      }
    },
    [load],
  );

  const handleBulkDeletePlans = async (ids: string[]) => {
    if (ids.length === 0) return;
    if (!window.confirm(`Удалить выбранные техпроцессы (${ids.length} шт.)? Это действие необратимо.`)) return;
    const r = await mutFetch("/api/technology/process-plans/bulk-delete", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ plan_ids: ids }),
    });
    if (r.ok) {
      const d = await r.json();
      setRowSelection({});
      setNotice(`Удалено техпроцессов: ${d.deleted_count}.`);
      await load();
    } else {
      setError(`Ошибка массового удаления: HTTP ${r.status}`);
    }
  };

  const handleDeleteCnc = async (progId: string, progNo: string) => {
    if (!window.confirm(`Удалить программу ЧПУ «${progNo}»?`)) return;
    const r = await mutFetch(`/api/technology/cnc-programs/${progId}`, { method: "DELETE" });
    if (r.ok) {
      setNotice(`УП ЧПУ «${progNo}» удалена.`);
      await load();
    } else {
      setError(`Не удалось удалить УП: HTTP ${r.status}`);
    }
  };

  const handleClone = useCallback(
    async (planId: string) => {
      try {
        const r = await mutFetch(`/api/technology/process-plans/${planId}/clone`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({}),
        });
        if (!r.ok) throw new Error(`HTTP ${r.status}`);
        const data = await r.json();
        router.push(`/technology/${data.id}`);
      } catch (e) {
        setError(`Не удалось клонировать ТП: ${String(e)}`);
      }
    },
    [router],
  );

  const filteredData = useMemo(() => {
    return plans.filter((p) => {
      if (statusFilter && p.status !== statusFilter) return false;
      if (scopeFilter && (p.plan_scope || "part") !== scopeFilter) return false;
      if (search.trim()) {
        const q = search.toLowerCase();
        const hay = `${p.product_name} ${p.product_code ?? ""} ${p.material ?? ""} ${p.route_summary ?? ""}`.toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    });
  }, [plans, statusFilter, scopeFilter, search]);

  const grouping: GroupingState = useMemo(
    () => (groupMode === "none" ? [] : [groupMode]),
    [groupMode],
  );

  const columns = useMemo(
    () => [
      columnHelper.display({
        id: "select",
        header: ({ table }) => (
          <input
            type="checkbox"
            aria-label="Выбрать все техпроцессы"
            checked={table.getIsAllRowsSelected()}
            onChange={table.getToggleAllRowsSelectedHandler()}
            className="rounded border-slate-600 bg-slate-900 text-blue-500"
          />
        ),
        cell: ({ row }) => (
          <div onClick={(e) => e.stopPropagation()}>
            <input
              type="checkbox"
              aria-label={`Выбрать ${row.original.product_name}`}
              checked={row.getIsSelected()}
              onChange={row.getToggleSelectedHandler()}
              className="rounded border-slate-600 bg-slate-900 text-blue-500"
            />
          </div>
        ),
      }),
      columnHelper.accessor("product_name", {
        header: "Изделие / Обозначение",
        cell: (info) => {
          const p = info.row.original;
          return (
            <div className="min-w-[230px]">
              <div className="flex items-center gap-1.5">
                {p.parent_plan_id && (
                  <span className="text-[10px] px-1.5 py-0.2 rounded bg-slate-800 text-slate-400 font-mono">
                    ↳ деталь
                  </span>
                )}
                <span className="text-xs font-semibold text-white">{p.product_name}</span>
              </div>
              <div className="flex flex-wrap items-center gap-2 text-[11px] text-slate-400 mt-0.5 font-mono">
                <span className="text-blue-300">{p.product_code || "б/н"}</span>
                <span>v{p.version}</span>
                <span className="px-1 rounded bg-slate-800 text-slate-300">Лит. {p.estd_litera || "П"}</span>
                {(p.child_plans_count ?? 0) > 0 && (
                  <span className="text-violet-300 font-sans inline-flex items-center gap-0.5">
                    <FolderTree className="w-3 h-3" />
                    {p.child_plans_count} дет.
                  </span>
                )}
              </div>
            </div>
          );
        },
      }),
      columnHelper.accessor((r) => r.plan_scope || "part", {
        id: "plan_scope",
        header: "Тип",
        cell: (info) => {
          const m = SCOPE_META[info.getValue()] ?? SCOPE_META.part;
          return (
            <span className={clsx("text-[11px] px-2 py-0.5 rounded border whitespace-nowrap", m.cls)}>
              {m.label}
            </span>
          );
        },
      }),
      columnHelper.display({
        id: "route",
        header: "Маршрут (МК)",
        cell: (info) => {
          const p = info.row.original;
          const codes = p.route_codes ?? [];
          return (
            <div className="text-xs space-y-0.5">
              <div className="font-mono text-slate-200 whitespace-nowrap">
                {p.operations_count ?? 0} опер. • {p.transitions_count ?? 0} перех.
              </div>
              {codes.length > 0 && (
                <div className="text-[10px] font-mono text-slate-400 truncate max-w-[170px]">
                  {codes.join(" → ")}
                </div>
              )}
            </div>
          );
        },
      }),
      columnHelper.display({
        id: "equipment_links",
        header: "Привязка парка и инструмента",
        cell: (info) => {
          const p = info.row.original;
          const totalOps = p.non_subcontract_ops_count ?? p.operations_count ?? 0;
          const mCnt = p.machines_bound_count ?? 0;
          const fCnt = p.fixtures_bound_count ?? 0;
          const tIn = p.tooling_in_stock_count ?? 0;
          const tOrd = p.tooling_to_order_count ?? 0;
          const kCnt = p.kip_bound_count ?? 0;
          return (
            <div className="flex flex-wrap gap-1 text-[10px] font-mono min-w-[210px]">
              <span
                className={clsx(
                  "px-1.5 py-0.5 rounded border",
                  totalOps > 0 && mCnt >= totalOps
                    ? "bg-emerald-500/15 text-emerald-300 border-emerald-500/30"
                    : "bg-amber-500/15 text-amber-300 border-amber-500/30",
                )}
              >
                Станки {mCnt}/{totalOps}
              </span>
              <span
                className={clsx(
                  "px-1.5 py-0.5 rounded border",
                  fCnt > 0
                    ? "bg-violet-500/15 text-violet-300 border-violet-500/30"
                    : "bg-slate-800 text-slate-400 border-slate-700",
                )}
              >
                Осн. {fCnt}
              </span>
              <span className="px-1.5 py-0.5 rounded border bg-slate-800/80 text-slate-200 border-slate-700">
                Инстр. {tIn}
                {tOrd > 0 ? <span className="text-amber-300">+{tOrd} зак.</span> : null}
              </span>
              <span className="px-1.5 py-0.5 rounded border bg-cyan-500/10 text-cyan-300 border-cyan-500/30">
                КИП {kCnt}
              </span>
              {(p.cnc_programs_count ?? 0) > 0 && (
                <span className="px-1.5 py-0.5 rounded border bg-indigo-500/15 text-indigo-300 border-indigo-500/30">
                  УП {p.cnc_programs_count}
                </span>
              )}
            </div>
          );
        },
      }),
      columnHelper.accessor((r) => r.readiness_pct ?? 0, {
        id: "readiness_pct",
        header: "Готовность / НК",
        cell: (info) => {
          const p = info.row.original;
          const pct = info.getValue();
          return (
            <div className="min-w-[115px] space-y-1">
              <div className="flex items-center justify-between text-[11px] font-mono">
                <span className={pct >= 80 ? "text-emerald-300 font-semibold" : "text-amber-300"}>
                  {pct}%
                </span>
                <span className={p.normcontrol_status === "passed" ? "text-emerald-400" : "text-slate-500"}>
                  {p.normcontrol_status === "passed" ? "НК ✓" : "НК —"}
                </span>
              </div>
              <div className="h-1.5 w-full rounded-full bg-slate-800 overflow-hidden">
                <div
                  className={clsx(
                    "h-full rounded-full transition-all",
                    pct >= 80 ? "bg-emerald-500" : pct >= 50 ? "bg-blue-500" : "bg-amber-500",
                  )}
                  style={{ width: `${pct}%` }}
                />
              </div>
            </div>
          );
        },
      }),
      columnHelper.accessor("status", {
        header: "Статус",
        cell: (info) => {
          const st = STATUS_META[info.getValue()] ?? STATUS_META.draft;
          return (
            <span className={clsx("text-[11px] px-2 py-0.5 rounded border whitespace-nowrap", st.cls)}>
              {st.label}
            </span>
          );
        },
      }),
      columnHelper.accessor("planned_unit_cost_rub", {
        header: "Тшт-к / Себест.",
        cell: (info) => {
          const p = info.row.original;
          return (
            <div className="font-mono text-xs whitespace-nowrap">
              <div className="text-emerald-300 font-semibold">
                {p.planned_unit_cost_rub != null
                  ? `${p.planned_unit_cost_rub.toLocaleString("ru-RU", { maximumFractionDigits: 0 })} ₽`
                  : "—"}
              </div>
              <div className="text-[10px] text-slate-400">
                {p.total_norm_minutes != null ? `${p.total_norm_minutes.toFixed(1)} мин` : "—"}
              </div>
            </div>
          );
        },
      }),
      columnHelper.display({
        id: "actions",
        header: "",
        cell: (info) => {
          const p = info.row.original;
          return (
            <div className="flex items-center justify-end gap-1" onClick={(e) => e.stopPropagation()}>
              <button
                type="button"
                title="Автоматически подобрать станки, оснастку, инструмент и КИП из парка"
                disabled={busyPlanId === p.id}
                onClick={() => handleAutoEquip(p.id)}
                className="p-1.5 rounded bg-amber-600/20 hover:bg-amber-600/35 text-amber-300 disabled:opacity-40"
              >
                <Zap className="w-3.5 h-3.5" />
              </button>
              <a
                href={`/api/technology/process-plans/${p.id}/export-estd?format=pdf`}
                target="_blank"
                rel="noreferrer"
                title="Скачать комплект ГОСТ ЕСТД (PDF)"
                className="p-1.5 rounded bg-slate-800 hover:bg-slate-700 text-slate-300"
              >
                <FileText className="w-3.5 h-3.5" />
              </a>
              <button
                type="button"
                title="Клонировать / Новое ИИ"
                onClick={() => handleClone(p.id)}
                className="p-1.5 rounded bg-slate-800 hover:bg-slate-700 text-slate-300"
              >
                <Copy className="w-3.5 h-3.5" />
              </button>
              <button
                type="button"
                title="Удалить техпроцесс"
                aria-label={`Удалить ТП ${p.product_name}`}
                onClick={() => handleDeletePlan(p.id, p.product_name)}
                className="p-1.5 rounded bg-slate-800 hover:bg-red-900/70 text-slate-400 hover:text-red-300"
              >
                <Trash2 className="w-3.5 h-3.5" />
              </button>
            </div>
          );
        },
      }),
    ],
    [busyPlanId, handleAutoEquip, handleClone, handleDeletePlan],
  );

  const table = useReactTable({
    data: filteredData,
    columns,
    getRowId: (row) => row.id,
    state: { sorting, grouping, expanded, rowSelection },
    onSortingChange: setSorting,
    onExpandedChange: setExpanded,
    onRowSelectionChange: setRowSelection,
    enableRowSelection: true,
    getCoreRowModel: getCoreRowModel(),
    getSortedRowModel: getSortedRowModel(),
    getGroupedRowModel: getGroupedRowModel(),
    getExpandedRowModel: getExpandedRowModel(),
  });

  const selectedPlanIds = Object.keys(rowSelection).filter((k) => rowSelection[k]);

  return (
    <div className="p-4 sm:p-6 max-w-[1600px] mx-auto space-y-4 min-w-0">
      {/* Header */}
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="min-w-0">
          <div className="flex items-center gap-2 text-xs text-slate-400">
            <Cpu className="w-3.5 h-3.5 text-emerald-400" />
            <span>Производство</span>
            <span>/</span>
            <span className="text-slate-200">САПР ТП (ГОСТ ЕСТД)</span>
          </div>
          <div className="mt-0.5 flex items-center gap-2">
            <h1 className="text-xl sm:text-2xl font-bold text-white">
              Технологические процессы (ГОСТ ЕСТД)
            </h1>
            <HelpTooltip
              compact
              title="САПР ТП (ГОСТ ЕСТД)"
              description="Проектирование маршрутных и операционных техпроцессов с подбором станков, оснастки, нормоконтролем и цеховым режимом."
              bullets={[
                "Используйте «Создать ТП (Мастер)» или попросите агента составить маршрут по чертежу.",
                "Оборудование и инструмент подбираются из справочников «Станки и оснастка» и «Инструмент».",
              ]}
              articleId="technology-ntd"
            />
          </div>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <Link
            href="/equipment"
            className="inline-flex items-center gap-1.5 px-3 py-1.5 bg-slate-900 hover:bg-slate-800 border border-slate-700 text-slate-200 rounded-lg text-xs font-medium"
          >
            <Factory className="w-3.5 h-3.5 text-blue-400" />
            Станки и оснастка
          </Link>
          <Link
            href="/tooling"
            className="inline-flex items-center gap-1.5 px-3 py-1.5 bg-slate-900 hover:bg-slate-800 border border-slate-700 text-slate-200 rounded-lg text-xs font-medium"
          >
            <Wrench className="w-3.5 h-3.5 text-amber-400" />
            Инструмент
          </Link>
          <Link
            href="/technology/plugins"
            className="inline-flex items-center gap-1.5 px-3 py-1.5 bg-slate-900 hover:bg-slate-800 border border-cyan-500/40 text-cyan-200 rounded-lg text-xs font-medium"
          >
            <Cpu className="w-3.5 h-3.5 text-cyan-400" />
            Плагины (.wasm)
          </Link>
          <Link
            href="/technology/new"
            className="inline-flex items-center gap-1.5 px-3.5 py-1.5 bg-emerald-700 hover:bg-emerald-600 text-white rounded-lg text-xs font-semibold"
          >
            <Plus className="w-3.5 h-3.5" />
            Создать ТП (Мастер)
          </Link>
        </div>
      </div>

      {/* KPI Strip */}
      <div className="grid grid-cols-2 sm:grid-cols-5 gap-2.5">
        {[
          { label: "Всего техпроцессов", val: summary.total, cls: "text-white" },
          { label: "Детали", val: summary.parts, cls: "text-blue-300" },
          { label: "Сборки и сварка", val: summary.assemblies, cls: "text-violet-300" },
          { label: "Средняя готовность", val: `${summary.avg_readiness_pct}%`, cls: "text-emerald-300" },
          { label: "Готовы к цеху (≥80%)", val: summary.ready_for_shop, cls: "text-cyan-300" },
        ].map((k) => (
          <div key={k.label} className="rounded-xl border border-slate-800 bg-slate-900/90 px-3.5 py-2.5">
            <div className="text-[11px] text-slate-400 truncate">{k.label}</div>
            <div className={clsx("text-xl font-bold font-mono mt-0.5", k.cls)}>{k.val}</div>
          </div>
        ))}
      </div>

      {error && (
        <div className="bg-red-950/60 border border-red-500/40 text-red-200 text-xs px-4 py-2.5 rounded-lg">
          {error}
        </div>
      )}
      {notice && (
        <div className="bg-emerald-950/60 border border-emerald-500/40 text-emerald-200 text-xs px-4 py-2.5 rounded-lg flex items-center justify-between">
          <span>{notice}</span>
          <button type="button" onClick={() => setNotice(null)} className="text-emerald-300 hover:text-white">
            ✕
          </button>
        </div>
      )}

      {/* Toolbar + Section Switcher (TP Registry | Global CNC Programs Registry) */}
      <div className="bg-slate-900 border border-slate-800 rounded-xl p-3 flex flex-wrap items-center gap-2.5">
        <div className="flex rounded-lg overflow-hidden border border-slate-700 bg-slate-950">
          <button
            type="button"
            onClick={() => setTopSection("plans")}
            className={clsx(
              "inline-flex items-center gap-1.5 px-3 py-1.5 text-xs font-medium",
              topSection === "plans" ? "bg-blue-600 text-white" : "text-slate-300 hover:bg-slate-800",
            )}
          >
            <Table2 className="w-3.5 h-3.5" />
            Техпроцессы ({plans.length})
          </button>
          <button
            type="button"
            onClick={() => setTopSection("cnc")}
            className={clsx(
              "inline-flex items-center gap-1.5 px-3 py-1.5 text-xs font-medium",
              topSection === "cnc" ? "bg-blue-600 text-white" : "text-slate-300 hover:bg-slate-800",
            )}
          >
            <Code2 className="w-3.5 h-3.5" />
            Программы ЧПУ ({cncList.length})
          </button>
        </div>

        {topSection === "plans" && (
          <div className="flex rounded-lg overflow-hidden border border-slate-700 bg-slate-950">
            <button
              type="button"
              onClick={() => setViewMode("table")}
              className={clsx(
                "inline-flex items-center gap-1 px-2.5 py-1.5 text-xs font-medium",
                viewMode === "table" ? "bg-slate-800 text-white" : "text-slate-400 hover:text-slate-200",
              )}
            >
              <Table2 className="w-3.5 h-3.5" />
              Таблица
            </button>
            <button
              type="button"
              onClick={() => setViewMode("cards")}
              className={clsx(
                "inline-flex items-center gap-1 px-2.5 py-1.5 text-xs font-medium",
                viewMode === "cards" ? "bg-slate-800 text-white" : "text-slate-400 hover:text-slate-200",
              )}
            >
              <LayoutGrid className="w-3.5 h-3.5" />
              Карточки
            </button>
          </div>
        )}

        <div className="relative flex-1 min-w-[180px]">
          <Search className="w-3.5 h-3.5 text-slate-500 absolute left-3 top-1/2 -translate-y-1/2" />
          <input
            aria-label="Поиск техпроцесса по изделию"
            value={search}
            onChange={(e) => setSearch(e.target.value)}
            placeholder="Поиск по наименованию, обозначению, материалу..."
            className="w-full bg-slate-950 border border-slate-700 text-slate-100 rounded-lg pl-8 pr-3 py-1.5 text-xs focus:outline-none focus:border-blue-500"
          />
        </div>

        <select
          aria-label="Фильтр по типу изделия"
          value={scopeFilter}
          onChange={(e) => setScopeFilter(e.target.value)}
          className="bg-slate-950 border border-slate-700 text-slate-200 rounded-lg px-2.5 py-1.5 text-xs"
        >
          <option value="">Все типы</option>
          <option value="part">Детали</option>
          <option value="assembly">Сборки</option>
          <option value="welded_assembly">Сварные узлы</option>
        </select>

        <select
          aria-label="Фильтр по статусу техпроцесса"
          value={statusFilter}
          onChange={(e) => setStatusFilter(e.target.value)}
          className="bg-slate-950 border border-slate-700 text-slate-200 rounded-lg px-2.5 py-1.5 text-xs"
        >
          <option value="">Все статусы</option>
          <option value="draft">Черновик</option>
          <option value="approved">Утверждён</option>
          <option value="obsolete">Архив</option>
        </select>

        {viewMode === "table" && (
          <select
            aria-label="Группировка реестра ТП"
            value={groupMode}
            onChange={(e) => setGroupMode(e.target.value as GroupMode)}
            className="bg-slate-950 border border-slate-700 text-blue-300 rounded-lg px-2.5 py-1.5 text-xs font-medium"
          >
            <option value="plan_scope">Группировка: Детали / Сборки</option>
            <option value="status">Группировка: По статусу</option>
            <option value="none">Плоский список</option>
          </select>
        )}
      </div>

      {/* Floating Bulk Action Bar */}
      {topSection === "plans" && selectedPlanIds.length > 0 && (
        <div className="bg-blue-950/80 border border-blue-500/40 rounded-xl px-4 py-2.5 flex flex-wrap items-center justify-between gap-2 text-xs">
          <div className="text-blue-100 font-medium">
            Выбрано техпроцессов: <span className="font-mono font-bold">{selectedPlanIds.length}</span>
          </div>
          <div className="flex flex-wrap items-center gap-2">
            <button
              type="button"
              onClick={() => handleBulkDeletePlans(selectedPlanIds)}
              className="inline-flex items-center gap-1.5 px-3 py-1.5 bg-red-600 hover:bg-red-500 text-white rounded-lg font-semibold"
            >
              <Trash2 className="w-3.5 h-3.5" />
              Удалить выбранные ({selectedPlanIds.length})
            </button>
            <button
              type="button"
              onClick={() => setRowSelection({})}
              className="px-2.5 py-1.5 text-slate-300 hover:text-white"
            >
              Сбросить
            </button>
          </div>
        </div>
      )}

      {/* GLOBAL CNC PROGRAMS REGISTRY */}
      {topSection === "cnc" && (
        <div className="bg-slate-900 border border-slate-800 rounded-xl overflow-hidden">
          {cncList.length === 0 ? (
            <div className="py-12 px-6 text-center space-y-2 text-xs text-slate-400">
              <p className="text-sm text-slate-200">Программы ЧПУ ещё не созданы</p>
              <p>Откройте любой техпроцесс → вкладка «УП для ЧПУ» → нажмите «Сгенерировать УП для всех операций ЧПУ».</p>
            </div>
          ) : (
            <div className="overflow-x-auto">
              <table className="w-full text-left border-collapse text-xs">
                <thead className="bg-slate-950 text-[11px] uppercase tracking-wider text-slate-400 border-b border-slate-800">
                  <tr>
                    <th className="px-3 py-2.5">№ УП</th>
                    <th className="px-3 py-2.5">Стойка ЧПУ</th>
                    <th className="px-3 py-2.5">Изделие / ТП</th>
                    <th className="px-3 py-2.5">Операция / Станок</th>
                    <th className="px-3 py-2.5">Корр. T</th>
                    <th className="px-3 py-2.5">Цикл</th>
                    <th className="px-3 py-2.5">Статус</th>
                    <th className="px-3 py-2.5" />
                  </tr>
                </thead>
                <tbody className="divide-y divide-slate-800">
                  {cncList
                    .filter((c) => {
                      if (!search.trim()) return true;
                      const q = search.toLowerCase();
                      return `${c.program_number} ${c.cnc_controller ?? ""} ${c.product_name} ${c.operation_name}`.toLowerCase().includes(q);
                    })
                    .map((c) => (
                      <tr key={c.id} className="hover:bg-slate-800/40">
                        <td className="px-3 py-2.5 font-mono text-blue-300 font-bold">{c.program_number}</td>
                        <td className="px-3 py-2.5 text-slate-200">{c.cnc_controller || "—"}</td>
                        <td className="px-3 py-2.5">
                          <Link href={`/technology/${c.process_plan_id}`} className="text-white font-medium hover:text-blue-300">
                            {c.product_name}
                          </Link>
                          <div className="font-mono text-[10px] text-slate-400">{c.product_code || "б/н"}</div>
                        </td>
                        <td className="px-3 py-2.5">
                          <div className="text-slate-200">
                            <span className="font-mono text-blue-400 mr-1">{c.operation_code}</span>
                            {c.operation_name}
                          </div>
                          {c.machine_name && (
                            <div className="text-[10px] text-slate-400">{c.machine_name}</div>
                          )}
                        </td>
                        <td className="px-3 py-2.5 font-mono text-slate-300">{c.tools_count}</td>
                        <td className="px-3 py-2.5 font-mono text-emerald-300 whitespace-nowrap">
                          {c.cycle_time_minutes != null ? `${c.cycle_time_minutes.toFixed(1)} мин` : "—"}
                        </td>
                        <td className="px-3 py-2.5">
                          <span className="px-2 py-0.5 rounded bg-slate-800 text-slate-300 text-[11px]">
                            {c.status}
                          </span>
                        </td>
                        <td className="px-3 py-2.5">
                          <div className="flex items-center justify-end gap-1.5">
                            <a
                              href={`/api/technology/cnc-programs/${c.id}/download`}
                              title="Скачать файл УП"
                              className="p-1.5 rounded bg-emerald-600/20 hover:bg-emerald-600/35 text-emerald-300"
                            >
                              <Download className="w-3.5 h-3.5" />
                            </a>
                            <Link
                              href={`/technology/${c.process_plan_id}?op=${c.operation_id}`}
                              title="Открыть в Студии ТП"
                              className="p-1.5 rounded bg-slate-800 hover:bg-slate-700 text-slate-300"
                            >
                              <ExternalLink className="w-3.5 h-3.5" />
                            </Link>
                            <button
                              type="button"
                              aria-label={`Удалить УП ${c.program_number}`}
                              onClick={() => handleDeleteCnc(c.id, c.program_number)}
                              className="p-1.5 rounded bg-slate-800 hover:bg-red-900/70 text-slate-400 hover:text-red-300"
                            >
                              <Trash2 className="w-3.5 h-3.5" />
                            </button>
                          </div>
                        </td>
                      </tr>
                    ))}
                </tbody>
              </table>
            </div>
          )}
        </div>
      )}

      {/* TABLE VIEW */}
      {topSection === "plans" && viewMode === "table" && (
        <div className="bg-slate-900 border border-slate-800 rounded-xl overflow-hidden">
          {loading ? (
            <div className="py-12 text-center text-xs text-slate-400">Загрузка реестра техпроцессов...</div>
          ) : filteredData.length === 0 ? (
            <div className="py-12 px-6 text-center space-y-3">
              <p className="text-sm text-slate-300">Техпроцессы пока не найдены</p>
              <Link
                href="/technology/new"
                className="inline-flex items-center gap-1.5 px-4 py-2 bg-emerald-600 hover:bg-emerald-500 text-white rounded-lg text-xs font-semibold"
              >
                <Sparkles className="w-3.5 h-3.5" />
                Запустить пошаговый мастер создания ТП
              </Link>
            </div>
          ) : (
            <div className="overflow-x-auto">
              <table className="w-full text-left border-collapse">
                <thead>
                  {table.getHeaderGroups().map((hg) => (
                    <tr key={hg.id} className="bg-slate-950/90 border-b border-slate-800 text-[11px] uppercase tracking-wider text-slate-400">
                      {hg.headers.map((header) => (
                        <th
                          key={header.id}
                          onClick={header.column.getToggleSortingHandler()}
                          className="px-3 py-2.5 font-semibold whitespace-nowrap cursor-pointer select-none hover:text-slate-200"
                        >
                          <div className="inline-flex items-center gap-1">
                            {flexRender(header.column.columnDef.header, header.getContext())}
                            {header.column.getCanSort() && <ArrowUpDown className="w-3 h-3 opacity-40" />}
                          </div>
                        </th>
                      ))}
                    </tr>
                  ))}
                </thead>
                <tbody className="divide-y divide-slate-800/70">
                  {table.getRowModel().rows.map((row) => {
                    if (row.getIsGrouped()) {
                      const key = String(row.groupingValue ?? "part");
                      const label =
                        row.groupingColumnId === "plan_scope"
                          ? (SCOPE_META[key]?.groupLabel ?? key)
                          : (STATUS_META[key]?.label ?? key);
                      return (
                        <tr
                          key={row.id}
                          onClick={row.getToggleExpandedHandler()}
                          className="bg-slate-800/60 hover:bg-slate-800 cursor-pointer"
                        >
                          <td colSpan={columns.length} className="px-3 py-2">
                            <div className="flex items-center gap-2 text-xs font-semibold text-white">
                              {row.getIsExpanded() ? (
                                <ChevronDown className="w-4 h-4 text-blue-400" />
                              ) : (
                                <ChevronRight className="w-4 h-4 text-slate-400" />
                              )}
                              <span>{label}</span>
                              <span className="px-1.5 py-0.5 rounded bg-slate-900 text-slate-300 font-mono text-[11px]">
                                {row.subRows.length}
                              </span>
                            </div>
                          </td>
                        </tr>
                      );
                    }

                    return (
                      <tr
                        key={row.id}
                        onClick={() => router.push(`/technology/${row.original.id}`)}
                        className="cursor-pointer hover:bg-slate-800/50 transition-colors"
                      >
                        {row.getVisibleCells().map((cell) => (
                          <td key={cell.id} className="px-3 py-2.5 align-middle">
                            {cell.getIsAggregated() || cell.getIsPlaceholder()
                              ? null
                              : flexRender(cell.column.columnDef.cell, cell.getContext())}
                          </td>
                        ))}
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
          )}
        </div>
      )}

      {/* CARDS VIEW */}
      {topSection === "plans" && viewMode === "cards" && (
        <div className="grid grid-cols-1 md:grid-cols-2 xl:grid-cols-3 gap-3">
          {filteredData.map((p) => (
            <Link
              key={p.id}
              href={`/technology/${p.id}`}
              className="bg-slate-900 border border-slate-800 hover:border-blue-500/60 rounded-xl p-4 space-y-2.5 transition-colors block"
            >
              <div className="flex items-start justify-between gap-2">
                <div className="min-w-0">
                  <div className="text-xs font-mono text-blue-300">{p.product_code || "б/н"}</div>
                  <div className="text-sm font-semibold text-white truncate mt-0.5">{p.product_name}</div>
                </div>
                <span className="text-[11px] font-mono px-2 py-0.5 rounded bg-slate-800 text-emerald-300 shrink-0">
                  {p.readiness_pct ?? 0}%
                </span>
              </div>
              <div className="text-xs text-slate-400 truncate">{p.route_summary || "Маршрут не задан"}</div>
              <div className="flex items-center justify-between pt-2 border-t border-slate-800 text-xs font-mono">
                <span className="text-slate-300">{p.operations_count ?? 0} опер.</span>
                <span className="text-emerald-300 font-semibold">
                  {p.planned_unit_cost_rub != null ? `${p.planned_unit_cost_rub.toLocaleString("ru-RU", { maximumFractionDigits: 0 })} ₽/шт.` : "—"}
                </span>
              </div>
            </Link>
          ))}
        </div>
      )}
    </div>
  );
}
