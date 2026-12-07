"use client";

import { useState, useEffect, useCallback, useMemo } from "react";
import Link from "next/link";
import clsx from "clsx";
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
  Cpu,
  ExternalLink,
  Layers,
  LayoutGrid,
  Link2,
  PackageCheck,
  Plus,
  Search,
  ShoppingCart,
  Sparkles,
  Table2,
  Trash2,
  Wrench,
  X,
} from "lucide-react";
import { apiFetch, mutFetch } from "@/lib/auth";
import { AssignToPlanModal, type AssignTarget } from "@/components/capp/AssignToPlanModal";

interface UsedInPlanRef {
  plan_id: string;
  product_name: string;
  product_code: string | null;
  operation_id: string;
  operation_code: string;
  operation_name: string;
  provision_status?: string;
}

interface ToolingItem {
  id: string;
  category: string;
  iso_code: string | null;
  name: string;
  brand: string | null;
  manufacturer_part_no: string | null;
  gost_standard: string | null;
  iso_material_groups: string[] | null;
  availability_source: string;
  supplier_name_hint: string | null;
  stock_qty_cached: number;
  storage_cell: string | null;
  unit_price_rub: number | null;
  lead_time_days: number | null;
  tool_life_minutes: number;
  cutting_edges_count: number;
  usage_count?: number;
  used_in_plans?: UsedInPlanRef[];
}

interface ToolAssembly {
  id: string;
  code: string | null;
  name: string;
  machine_interface: string | null;
  gage_length_mm: number | null;
  overhang_mm: number | null;
  cutting_diameter_mm: number | null;
  l_d_ratio: number | null;
  max_safe_rpm: number | null;
  coolant_through: boolean;
  components: Array<{ role: string; name: string; iso_code?: string; qty?: number }>;
}

interface DeficitRow {
  tooling_item_id: string | null;
  display_name: string;
  iso_code: string | null;
  required_qty: number;
  available_qty: number;
  shortage_qty: number;
  unit_price_rub: number | null;
  estimated_cost_rub: number;
  supplier_hint: string | null;
  lead_time_days: number | null;
}

type MainSection = "registry" | "assemblies" | "deficit";
type ViewMode = "table" | "cards";
type GroupMode = "category" | "availability_group" | "brand_group" | "none";

const ISO_GROUPS: Array<{ code: string; name: string; cls: string }> = [
  { code: "P", name: "Сталь", cls: "bg-blue-500/20 text-blue-300 border-blue-500/40" },
  { code: "M", name: "Нерж.", cls: "bg-amber-500/20 text-amber-300 border-amber-500/40" },
  { code: "K", name: "Чугун", cls: "bg-red-500/20 text-red-300 border-red-500/40" },
  { code: "N", name: "Алюм./Цвет.", cls: "bg-emerald-500/20 text-emerald-300 border-emerald-500/40" },
  { code: "S", name: "Жаропрочн.", cls: "bg-orange-500/20 text-orange-300 border-orange-500/40" },
  { code: "H", name: "Закалён.", cls: "bg-slate-500/30 text-slate-200 border-slate-500/50" },
];

const CATEGORY_LABELS: Record<string, string> = {
  insert: "Сменные пластины (СМП)",
  solid_endmill: "Концевые фрезы",
  indexable_mill: "Фрезы со СМП",
  drill: "Свёрла",
  tap: "Метчики",
  reamer: "Развёртки",
  turning_holder: "Токарные державки",
  boring_bar: "Расточные оправки",
  grooving: "Канавочный / отрезной",
  threading: "Резьбонарезной",
  grinding_wheel: "Шлифовальные круги",
  holder_arbor: "Оправки BT/HSK/VDI",
  collet: "Цанги и втулки",
  special: "Специнструмент",
};

const columnHelper = createColumnHelper<ToolingItem>();

export default function ToolingPage() {
  const [section, setSection] = useState<MainSection>("registry");
  const [viewMode, setViewMode] = useState<ViewMode>("table");
  const [items, setItems] = useState<ToolingItem[]>([]);
  const [assemblies, setAssemblies] = useState<ToolAssembly[]>([]);
  const [deficit, setDeficit] = useState<DeficitRow[]>([]);
  const [deficitTotalRub, setDeficitTotalRub] = useState(0);
  const [summary, setSummary] = useState({ in_stock_count: 0, orderable_count: 0, bound_in_tp_count: 0 });
  const [loading, setLoading] = useState(true);
  const [seeding, setSeeding] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  // Filters & Table State
  const [sourceFilter, setSourceFilter] = useState<"" | "in_stock" | "orderable">("");
  const [isoFilter, setIsoFilter] = useState("");
  const [categoryFilter, setCategoryFilter] = useState("");
  const [search, setSearch] = useState("");
  const [groupMode, setGroupMode] = useState<GroupMode>("category");
  const [sorting, setSorting] = useState<SortingState>([]);
  const [expanded, setExpanded] = useState<ExpandedState>(true);
  const [rowSelection, setRowSelection] = useState<RowSelectionState>({});
  const [batchSize, setBatchSize] = useState(20);

  // Inspector & Assign Modal
  const [inspected, setInspected] = useState<ToolingItem | null>(null);
  const [inspectorTab, setInspectorTab] = useState<"specs" | "where_used">("specs");
  const [assignTarget, setAssignTarget] = useState<AssignTarget | null>(null);

  // 3-Step Add Tool Wizard
  const [wizardOpen, setWizardOpen] = useState(false);
  const [wizardStep, setWizardStep] = useState<1 | 2 | 3>(1);
  const [saving, setSaving] = useState(false);
  const [fCategory, setFCategory] = useState("solid_endmill");
  const [fName, setFName] = useState("");
  const [fIso, setFIso] = useState("");
  const [fBrand, setFBrand] = useState("");
  const [fSource, setFSource] = useState("in_stock");
  const [fStockQty, setFStockQty] = useState("5");
  const [fCell, setFCell] = useState("ЦИЗ-А1");
  const [fPrice, setFPrice] = useState("2800");
  const [fLeadDays, setFLeadDays] = useState("7");
  const [fSupplier, setFSupplier] = useState("");
  const [fLife, setFLife] = useState("45");
  const [fEdges, setFEdges] = useState("4");
  const [fIsoGroups, setFIsoGroups] = useState<string[]>(["P", "M"]);

  // Assembly Builder
  const [asmName, setAsmName] = useState("");
  const [asmCode, setAsmCode] = useState("T02-BT40-EM12");
  const [asmInterface, setAsmInterface] = useState("BT40");
  const [asmOverhang, setAsmOverhang] = useState("55");
  const [asmDia, setAsmDia] = useState("12");
  const [asmCheck, setAsmCheck] = useState<{
    valid: boolean;
    l_d_ratio: number | null;
    warnings: string[];
    errors: string[];
  } | null>(null);

  const loadAll = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const [rItems, rAsm, rDef] = await Promise.all([
        apiFetch("/api/tooling/items"),
        apiFetch("/api/tooling/assemblies"),
        apiFetch(`/api/tooling/deficit?batch_size=${batchSize}`),
      ]);
      if (!rItems.ok) throw new Error(`HTTP ${rItems.status}`);
      const dItems = await rItems.json();
      const loaded: ToolingItem[] = dItems.items ?? [];
      setItems(loaded);
      if (dItems.summary) setSummary(dItems.summary);
      setInspected((prev) => (prev ? loaded.find((x) => x.id === prev.id) ?? null : null));

      if (rAsm.ok) {
        const dAsm = await rAsm.json();
        setAssemblies(dAsm.items ?? []);
      }
      if (rDef.ok) {
        const dDef = await rDef.json();
        setDeficit(dDef.items ?? []);
        setDeficitTotalRub(dDef.estimated_total_rub ?? 0);
      }
    } catch (e) {
      setError(`Не удалось загрузить реестр инструмента: ${String(e)}`);
    } finally {
      setLoading(false);
    }
  }, [batchSize]);

  useEffect(() => {
    loadAll();
  }, [loadAll]);

  const handleSeed = async () => {
    setSeeding(true);
    setError(null);
    try {
      const res = await mutFetch("/api/tooling/seed-presets", { method: "POST" });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const d = await res.json();
      setNotice(`Инструментальный фонд загружен: +${d.created_items} позиций и +${d.created_assemblies} сборок.`);
      await loadAll();
    } catch (e) {
      setError(`Ошибка загрузки пресетов: ${String(e)}`);
    } finally {
      setSeeding(false);
    }
  };

  const handleCreateTool = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!fName.trim()) return;
    setSaving(true);
    setError(null);
    try {
      const res = await mutFetch("/api/tooling/items", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          category: fCategory,
          name: fName.trim(),
          iso_code: fIso.trim() || null,
          brand: fBrand.trim() || null,
          availability_source: fSource,
          stock_qty_cached: fSource === "in_stock" ? Number(fStockQty) || 0 : 0,
          storage_cell: fSource === "in_stock" ? fCell.trim() || null : null,
          unit_price_rub: fPrice ? Number(fPrice) : null,
          lead_time_days: fLeadDays ? Number(fLeadDays) : null,
          supplier_name_hint: fSupplier.trim() || null,
          tool_life_minutes: Number(fLife) || 30,
          cutting_edges_count: Number(fEdges) || 1,
          iso_material_groups: fIsoGroups,
        }),
      });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      setWizardOpen(false);
      setFName("");
      setFIso("");
      setNotice("Инструмент добавлен в единый реестр и доступен для привязки к ТП.");
      await loadAll();
    } catch (err) {
      setError(`Ошибка добавления: ${String(err)}`);
    } finally {
      setSaving(false);
    }
  };

  const handleDeleteTool = useCallback(
    async (item: ToolingItem) => {
      if (!window.confirm(`Удалить инструмент «${item.name}»?`)) return;
      const r = await mutFetch(`/api/tooling/items/${item.id}`, { method: "DELETE" });
      if (r.ok) {
        setInspected((prev) => (prev?.id === item.id ? null : prev));
        setNotice(`Инструмент «${item.name}» удалён.`);
        await loadAll();
      } else {
        setError(`Не удалось удалить инструмент: HTTP ${r.status}`);
      }
    },
    [loadAll],
  );

  const handleBulkDeleteTools = async (ids: string[]) => {
    if (ids.length === 0) return;
    if (!window.confirm(`Удалить выбранные позиции инструмента (${ids.length} шт.)?`)) return;
    for (const tid of ids) {
      await mutFetch(`/api/tooling/items/${tid}`, { method: "DELETE" });
    }
    setRowSelection({});
    setNotice(`Удалено позиций инструмента: ${ids.length}.`);
    await loadAll();
  };

  const handleDeleteAssembly = async (asmId: string, name: string) => {
    if (!window.confirm(`Удалить инструментальную сборку «${name}»?`)) return;
    const r = await mutFetch(`/api/tooling/assemblies/${asmId}`, { method: "DELETE" });
    if (r.ok) {
      setNotice(`Сборка «${name}» удалена.`);
      await loadAll();
    } else {
      setError(`Не удалось удалить сборку: HTTP ${r.status}`);
    }
  };

  const handleBulkPurchaseRequest = async (ids: string[]) => {
    if (ids.length === 0) return;
    setError(null);
    try {
      const res = await mutFetch("/api/tooling/create-deficit-purchase-request", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ tooling_item_ids: ids, batch_size: batchSize }),
      });
      if (!res.ok) throw new Error(`HTTP ${res.status}: ${await res.text()}`);
      const d = await res.json();
      setRowSelection({});
      setNotice(`Создана заявка на закупку «${d.title}» (${d.items_count} поз.) в разделе Закупки.`);
    } catch (err) {
      setError(`Не удалось создать заявку: ${String(err)}`);
    }
  };

  const validateAssemblyLive = async (ov: string, dm: string, iface: string) => {
    try {
      const res = await mutFetch("/api/tooling/validate-assembly", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          machine_interface: iface,
          overhang_mm: Number(ov) || null,
          cutting_diameter_mm: Number(dm) || null,
          components: [{ role: "holder", shank_or_taper: iface }, { role: "cutter" }],
        }),
      });
      if (res.ok) setAsmCheck(await res.json());
    } catch {
      // ignore live validation error
    }
  };

  const handleCreateAssembly = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!asmName.trim()) return;
    try {
      const res = await mutFetch("/api/tooling/assemblies", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          code: asmCode.trim() || null,
          name: asmName.trim(),
          machine_interface: asmInterface,
          overhang_mm: Number(asmOverhang) || null,
          cutting_diameter_mm: Number(asmDia) || null,
          gage_length_mm: (Number(asmOverhang) || 50) + 60,
          components: [
            { role: "holder", name: `Патрон ${asmInterface}`, shank_or_taper: asmInterface, qty: 1 },
            { role: "cutter", name: asmName.trim(), diameter_mm: Number(asmDia) || 12, qty: 1 },
          ],
        }),
      });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      setAsmName("");
      setNotice("Инструментальная сборка создана и готова к выбору в Студии ТП.");
      await loadAll();
    } catch (err) {
      setError(`Ошибка создания сборки: ${String(err)}`);
    }
  };

  const filteredData = useMemo(() => {
    return items.filter((t) => {
      const isInStock = t.availability_source === "in_stock" && t.stock_qty_cached > 0;
      if (sourceFilter === "in_stock" && !isInStock) return false;
      if (sourceFilter === "orderable" && isInStock) return false;
      if (categoryFilter && t.category !== categoryFilter) return false;
      if (isoFilter && !(t.iso_material_groups ?? []).includes(isoFilter)) return false;
      if (search.trim()) {
        const q = search.toLowerCase();
        const hay = `${t.name} ${t.iso_code ?? ""} ${t.brand ?? ""} ${t.supplier_name_hint ?? ""} ${t.storage_cell ?? ""}`.toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    });
  }, [items, sourceFilter, categoryFilter, isoFilter, search]);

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
            aria-label="Выбрать все позиции"
            checked={table.getIsAllRowsSelected()}
            onChange={table.getToggleAllRowsSelectedHandler()}
            className="rounded border-slate-600 bg-slate-900 text-blue-500"
          />
        ),
        cell: ({ row }) => (
          <div onClick={(e) => e.stopPropagation()}>
            <input
              type="checkbox"
              aria-label={`Выбрать ${row.original.name}`}
              checked={row.getIsSelected()}
              onChange={row.getToggleSelectedHandler()}
              className="rounded border-slate-600 bg-slate-900 text-blue-500"
            />
          </div>
        ),
      }),
      columnHelper.accessor("iso_code", {
        header: "Код ISO / ГОСТ",
        cell: (info) => (
          <span className="font-mono text-xs text-blue-300 font-semibold whitespace-nowrap">
            {info.getValue() || info.row.original.gost_standard || "—"}
          </span>
        ),
      }),
      columnHelper.accessor("name", {
        header: "Наименование и бренд",
        cell: (info) => {
          const r = info.row.original;
          return (
            <div className="min-w-[210px]">
              <div className="text-xs font-semibold text-white">{r.name}</div>
              {(r.brand || r.supplier_name_hint) && (
                <div className="text-[11px] text-slate-400">
                  {[r.brand, r.supplier_name_hint].filter(Boolean).join(" • ")}
                </div>
              )}
            </div>
          );
        },
      }),
      columnHelper.accessor("category", {
        header: "Категория",
        cell: (info) => (
          <span className="text-[11px] px-2 py-0.5 rounded bg-slate-800 text-slate-300 whitespace-nowrap">
            {CATEGORY_LABELS[info.getValue()] ?? info.getValue()}
          </span>
        ),
      }),
      columnHelper.accessor(
        (row) => (row.availability_source === "in_stock" && row.stock_qty_cached > 0 ? "in_stock" : "orderable"),
        {
          id: "availability_group",
          header: "Обеспечение",
          cell: (info) => {
            const r = info.row.original;
            const ok = info.getValue() === "in_stock";
            return ok ? (
              <div className="inline-flex items-center gap-1.5 text-[11px] px-2 py-0.5 rounded bg-emerald-500/15 text-emerald-300 border border-emerald-500/30 whitespace-nowrap">
                <PackageCheck className="w-3 h-3" />
                <span>ЦИЗ: {r.stock_qty_cached} шт.{r.storage_cell ? ` (${r.storage_cell})` : ""}</span>
              </div>
            ) : (
              <div className="inline-flex items-center gap-1.5 text-[11px] px-2 py-0.5 rounded bg-amber-500/15 text-amber-300 border border-amber-500/30 whitespace-nowrap">
                <ShoppingCart className="w-3 h-3" />
                <span>Под заказ{r.lead_time_days ? ` • ${r.lead_time_days} дн.` : ""}</span>
              </div>
            );
          },
        },
      ),
      columnHelper.accessor((row) => row.brand || row.supplier_name_hint || "Прочие", {
        id: "brand_group",
        header: "ISO 513",
        cell: (info) => (
          <div className="flex gap-1">
            {(info.row.original.iso_material_groups ?? []).map((g) => {
              const meta = ISO_GROUPS.find((x) => x.code === g);
              return (
                <span
                  key={g}
                  className={clsx(
                    "px-1.5 py-0.5 rounded border text-[10px] font-mono font-bold",
                    meta?.cls ?? "bg-slate-800 text-slate-300 border-slate-700",
                  )}
                >
                  {g}
                </span>
              );
            })}
          </div>
        ),
      }),
      columnHelper.accessor("unit_price_rub", {
        header: "Цена, ₽",
        cell: (info) => {
          const val = info.getValue();
          return val ? (
            <span className="font-mono text-xs text-slate-200 whitespace-nowrap">
              {val.toLocaleString("ru-RU")} ₽
            </span>
          ) : (
            <span className="text-xs text-slate-500">КП</span>
          );
        },
      }),
      columnHelper.display({
        id: "life",
        header: "Стойкость / Кромки",
        cell: (info) => (
          <span className="font-mono text-xs text-slate-400 whitespace-nowrap">
            T={info.row.original.tool_life_minutes}м • {info.row.original.cutting_edges_count} кр.
          </span>
        ),
      }),
      columnHelper.accessor((row) => row.usage_count ?? 0, {
        id: "usage_count",
        header: "В ТП",
        cell: (info) => {
          const r = info.row.original;
          const cnt = r.usage_count ?? 0;
          return (
            <button
              type="button"
              onClick={(e) => {
                e.stopPropagation();
                setInspected(r);
                setInspectorTab("where_used");
              }}
              className={clsx(
                "inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-xs font-mono font-semibold",
                cnt > 0
                  ? "bg-blue-500/20 text-blue-300 border border-blue-500/30"
                  : "bg-slate-800/80 text-slate-500 hover:text-slate-300",
              )}
            >
              <Link2 className="w-3 h-3" />
              {cnt}
            </button>
          );
        },
      }),
      columnHelper.display({
        id: "actions",
        header: "",
        cell: (info) => {
          const r = info.row.original;
          return (
            <div className="flex items-center justify-end gap-1.5" onClick={(e) => e.stopPropagation()}>
              <button
                type="button"
                onClick={() =>
                  setAssignTarget({
                    kind: "tooling",
                    id: r.id,
                    name: r.name,
                    code: r.iso_code,
                  })
                }
                className="px-2 py-1 rounded bg-blue-600/20 hover:bg-blue-600/40 text-blue-300 text-[11px] font-medium whitespace-nowrap"
              >
                + В ТП
              </button>
              <button
                type="button"
                title="Удалить инструмент"
                aria-label={`Удалить ${r.name}`}
                onClick={() => handleDeleteTool(r)}
                className="p-1 rounded bg-slate-800 hover:bg-red-900/70 text-slate-400 hover:text-red-300"
              >
                <Trash2 className="w-3.5 h-3.5" />
              </button>
            </div>
          );
        },
      }),
    ],
    [handleDeleteTool],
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

  const selectedIds = Object.keys(rowSelection).filter((k) => rowSelection[k]);

  return (
    <div className="p-4 sm:p-6 max-w-[1600px] mx-auto space-y-4 min-w-0">
      {/* Header */}
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="min-w-0">
          <div className="flex items-center gap-2 text-xs text-slate-400">
            <Wrench className="w-3.5 h-3.5 text-amber-400" />
            <span>Производство</span>
            <span>/</span>
            <span className="text-slate-200">Инструмент (ЦИЗ + Под заказ)</span>
          </div>
          <h1 className="text-xl sm:text-2xl font-bold text-white mt-0.5">
            Единый реестр инструмента и сборок
          </h1>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <Link
            href="/technology"
            className="inline-flex items-center gap-1.5 px-3 py-1.5 bg-slate-900 hover:bg-slate-800 border border-slate-700 text-slate-200 rounded-lg text-xs font-medium"
          >
            <Cpu className="w-3.5 h-3.5 text-emerald-400" />
            Техпроцессы
          </Link>
          <button
            type="button"
            onClick={handleSeed}
            disabled={seeding}
            className="inline-flex items-center gap-1.5 px-3 py-1.5 bg-slate-900 hover:bg-slate-800 border border-slate-700 text-slate-200 rounded-lg text-xs font-medium disabled:opacity-50"
          >
            <Sparkles className="w-3.5 h-3.5 text-amber-400" />
            {seeding ? "Загрузка..." : "Стартовый каталог"}
          </button>
          <button
            type="button"
            onClick={() => {
              setWizardStep(1);
              setWizardOpen(true);
            }}
            className="inline-flex items-center gap-1.5 px-3.5 py-1.5 bg-blue-600 hover:bg-blue-500 text-white rounded-lg text-xs font-semibold"
          >
            <Plus className="w-3.5 h-3.5" />
            Добавить инструмент
          </button>
        </div>
      </div>

      {/* KPI Interactive Bar */}
      <div className="grid grid-cols-2 sm:grid-cols-4 gap-2.5">
        {[
          {
            label: "В наличии (Склад ЦИЗ)",
            val: summary.in_stock_count,
            cls: "text-emerald-400",
            active: section === "registry" && sourceFilter === "in_stock",
            onClick: () => {
              setSection("registry");
              setSourceFilter(sourceFilter === "in_stock" ? "" : "in_stock");
            },
          },
          {
            label: "Под заказ (Каталоги / Веб)",
            val: summary.orderable_count,
            cls: "text-amber-400",
            active: section === "registry" && sourceFilter === "orderable",
            onClick: () => {
              setSection("registry");
              setSourceFilter(sourceFilter === "orderable" ? "" : "orderable");
            },
          },
          {
            label: "Инструментальные сборки",
            val: assemblies.length,
            cls: "text-violet-400",
            active: section === "assemblies",
            onClick: () => setSection("assemblies"),
          },
          {
            label: "Привязано в ТП",
            val: summary.bound_in_tp_count,
            cls: "text-blue-400",
            active: false,
            onClick: () => setSection("registry"),
          },
        ].map((kpi) => (
          <button
            key={kpi.label}
            type="button"
            onClick={kpi.onClick}
            className={clsx(
              "text-left rounded-xl border px-3.5 py-2.5 bg-slate-900/90 hover:bg-slate-800/80 transition-all",
              kpi.active ? "border-blue-500 ring-1 ring-blue-500/40" : "border-slate-800",
            )}
          >
            <div className="text-[11px] text-slate-400 truncate">{kpi.label}</div>
            <div className={clsx("text-xl font-bold font-mono mt-0.5", kpi.cls)}>{kpi.val}</div>
          </button>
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
            <X className="w-3.5 h-3.5" />
          </button>
        </div>
      )}

      {/* Section Tabs + Toolbar */}
      <div className="bg-slate-900 border border-slate-800 rounded-xl p-3 space-y-2.5">
        <div className="flex flex-wrap items-center justify-between gap-2.5">
          <div className="flex rounded-lg overflow-hidden border border-slate-700 bg-slate-950">
            {(
              [
                ["registry", `Реестр (${items.length})`, Table2],
                ["assemblies", `Сборки BT/HSK (${assemblies.length})`, Layers],
                ["deficit", `Дефицит и Закупки (${deficit.length})`, ShoppingCart],
              ] as const
            ).map(([k, lbl, Icon]) => (
              <button
                key={k}
                type="button"
                onClick={() => setSection(k)}
                className={clsx(
                  "inline-flex items-center gap-1.5 px-3 py-1.5 text-xs font-medium transition-colors",
                  section === k ? "bg-blue-600 text-white" : "text-slate-300 hover:bg-slate-800",
                )}
              >
                <Icon className="w-3.5 h-3.5" />
                <span>{lbl}</span>
              </button>
            ))}
          </div>

          {section === "registry" && (
            <div className="flex flex-wrap items-center gap-2">
              <div className="flex rounded-lg overflow-hidden border border-slate-700 bg-slate-950">
                <button
                  type="button"
                  onClick={() => setViewMode("table")}
                  className={clsx(
                    "px-2.5 py-1.5 text-xs inline-flex items-center gap-1",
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
                    "px-2.5 py-1.5 text-xs inline-flex items-center gap-1",
                    viewMode === "cards" ? "bg-slate-800 text-white" : "text-slate-400 hover:text-slate-200",
                  )}
                >
                  <LayoutGrid className="w-3.5 h-3.5" />
                  Карточки
                </button>
              </div>

              {viewMode === "table" && (
                <select
                  aria-label="Группировка реестра инструмента"
                  value={groupMode}
                  onChange={(e) => setGroupMode(e.target.value as GroupMode)}
                  className="bg-slate-950 border border-slate-700 text-blue-300 rounded-lg px-2.5 py-1.5 text-xs font-medium"
                >
                  <option value="category">Группировка: По категориям</option>
                  <option value="availability_group">Группировка: Склад / Под заказ</option>
                  <option value="brand_group">Группировка: По бренду</option>
                  <option value="none">Без группировки</option>
                </select>
              )}
            </div>
          )}
        </div>

        {section === "registry" && (
          <div className="flex flex-wrap items-center gap-2">
            <div className="relative flex-1 min-w-[180px]">
              <Search className="w-3.5 h-3.5 text-slate-500 absolute left-3 top-1/2 -translate-y-1/2" />
              <input
                aria-label="Поиск инструмента по ISO или наименованию"
                value={search}
                onChange={(e) => setSearch(e.target.value)}
                placeholder="Поиск по ISO-коду (CNMG, EM-4F), бренду, ячейке ЦИЗ..."
                className="w-full bg-slate-950 border border-slate-700 text-slate-100 rounded-lg pl-8 pr-3 py-1.5 text-xs focus:outline-none focus:border-blue-500"
              />
            </div>

            <select
              aria-label="Фильтр по категории инструмента"
              value={categoryFilter}
              onChange={(e) => setCategoryFilter(e.target.value)}
              className="bg-slate-950 border border-slate-700 text-slate-200 rounded-lg px-2.5 py-1.5 text-xs"
            >
              <option value="">Все категории</option>
              {Object.entries(CATEGORY_LABELS).map(([k, v]) => (
                <option key={k} value={k}>
                  {v}
                </option>
              ))}
            </select>

            <div className="flex flex-wrap items-center gap-1">
              {ISO_GROUPS.map((g) => (
                <button
                  key={g.code}
                  type="button"
                  onClick={() => setIsoFilter(isoFilter === g.code ? "" : g.code)}
                  title={`ISO ${g.code}: ${g.name}`}
                  className={clsx(
                    "px-2 py-1 rounded border text-[11px] font-mono font-bold transition-all",
                    isoFilter === g.code
                      ? `${g.cls} ring-1 ring-white/40`
                      : "bg-slate-950 text-slate-400 border-slate-700 hover:text-slate-200",
                  )}
                >
                  {g.code}
                </button>
              ))}
            </div>
          </div>
        )}
      </div>

      {/* Floating Bulk Action Bar */}
      {section === "registry" && selectedIds.length > 0 && (
        <div className="bg-blue-950/80 border border-blue-500/40 rounded-xl px-4 py-2.5 flex flex-wrap items-center justify-between gap-2 text-xs">
          <div className="text-blue-100 font-medium">
            Выбрано позиций: <span className="font-mono font-bold">{selectedIds.length}</span>
          </div>
          <div className="flex flex-wrap items-center gap-2">
            <button
              type="button"
              onClick={() => handleBulkPurchaseRequest(selectedIds)}
              className="inline-flex items-center gap-1.5 px-3 py-1.5 bg-amber-600 hover:bg-amber-500 text-white rounded-lg font-semibold"
            >
              <ShoppingCart className="w-3.5 h-3.5" />
              Заказать выбранные в Закупки
            </button>
            <button
              type="button"
              onClick={() => handleBulkDeleteTools(selectedIds)}
              className="inline-flex items-center gap-1.5 px-3 py-1.5 bg-red-600 hover:bg-red-500 text-white rounded-lg font-semibold"
            >
              <Trash2 className="w-3.5 h-3.5" />
              Удалить выбранные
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

      {/* SECTION 1: REGISTRY TABLE / CARDS */}
      {section === "registry" && viewMode === "table" && (
        <div className="bg-slate-900 border border-slate-800 rounded-xl overflow-hidden">
          {loading ? (
            <div className="py-12 text-center text-xs text-slate-400">Загрузка инструмента...</div>
          ) : filteredData.length === 0 ? (
            <div className="py-12 text-center space-y-2">
              <p className="text-sm text-slate-300">Инструмент по фильтрам не найден</p>
              <button
                type="button"
                onClick={handleSeed}
                className="px-3.5 py-1.5 bg-blue-600 hover:bg-blue-500 text-white rounded-lg text-xs font-medium"
              >
                Загрузить стартовый каталог инструмента
              </button>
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
                            {header.column.getCanSort() && (
                              <ArrowUpDown className="w-3 h-3 opacity-40" />
                            )}
                          </div>
                        </th>
                      ))}
                    </tr>
                  ))}
                </thead>
                <tbody className="divide-y divide-slate-800/70">
                  {table.getRowModel().rows.map((row) => {
                    if (row.getIsGrouped()) {
                      const val = String(row.groupingValue ?? "—");
                      const label =
                        row.groupingColumnId === "category"
                          ? (CATEGORY_LABELS[val] ?? val)
                          : row.groupingColumnId === "availability_group"
                            ? val === "in_stock"
                              ? "В наличии на складе ЦИЗ"
                              : "Под заказ (Каталоги / Веб)"
                            : val;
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

                    const isSelected = inspected?.id === row.original.id;
                    return (
                      <tr
                        key={row.id}
                        onClick={() => {
                          setInspected(row.original);
                          setInspectorTab("specs");
                        }}
                        className={clsx(
                          "cursor-pointer transition-colors",
                          isSelected ? "bg-blue-600/15" : "hover:bg-slate-800/40",
                        )}
                      >
                        {row.getVisibleCells().map((cell) => (
                          <td key={cell.id} className="px-3 py-2 align-middle">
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

      {section === "registry" && viewMode === "cards" && (
        <div className="grid grid-cols-1 md:grid-cols-2 xl:grid-cols-3 gap-3">
          {filteredData.map((item) => {
            const ok = item.availability_source === "in_stock" && item.stock_qty_cached > 0;
            return (
              <div
                key={item.id}
                onClick={() => {
                  setInspected(item);
                  setInspectorTab("specs");
                }}
                className="bg-slate-900 border border-slate-800 hover:border-slate-600 rounded-xl p-4 space-y-2.5 cursor-pointer"
              >
                <div className="flex items-start justify-between gap-2">
                  <div className="min-w-0">
                    <div className="font-mono text-xs text-blue-300 font-semibold">{item.iso_code || "—"}</div>
                    <div className="text-sm font-semibold text-white mt-0.5 truncate">{item.name}</div>
                  </div>
                  <span
                    className={clsx(
                      "text-[11px] px-2 py-0.5 rounded border shrink-0",
                      ok
                        ? "bg-emerald-500/15 text-emerald-300 border-emerald-500/30"
                        : "bg-amber-500/15 text-amber-300 border-amber-500/30",
                    )}
                  >
                    {ok ? `ЦИЗ: ${item.stock_qty_cached}` : "Под заказ"}
                  </span>
                </div>
                <div className="flex items-center justify-between pt-2 border-t border-slate-800 text-xs">
                  <span className="font-mono text-slate-300">
                    {item.unit_price_rub ? `${item.unit_price_rub.toLocaleString("ru-RU")} ₽` : "КП"}
                  </span>
                  <div className="flex items-center gap-2" onClick={(e) => e.stopPropagation()}>
                    <span className="text-blue-300 font-mono">В ТП: {item.usage_count ?? 0}</span>
                    <button
                      type="button"
                      onClick={() =>
                        setAssignTarget({ kind: "tooling", id: item.id, name: item.name, code: item.iso_code })
                      }
                      className="px-2 py-0.5 bg-blue-600/20 hover:bg-blue-600/40 text-blue-300 rounded"
                    >
                      + В ТП
                    </button>
                  </div>
                </div>
              </div>
            );
          })}
        </div>
      )}

      {/* SECTION 2: ASSEMBLIES */}
      {section === "assemblies" && (
        <div className="grid grid-cols-1 lg:grid-cols-12 gap-4">
          <div className="lg:col-span-7 bg-slate-900 border border-slate-800 rounded-xl overflow-hidden">
            <div className="px-4 py-3 border-b border-slate-800 text-xs font-semibold text-slate-300">
              Инструментальные сборки (Оправка + Цанга + Фреза / Сверло)
            </div>
            <div className="overflow-x-auto">
              <table className="w-full text-xs text-left">
                <thead className="bg-slate-950 text-slate-400 border-b border-slate-800">
                  <tr>
                    <th className="px-3 py-2">Код</th>
                    <th className="px-3 py-2">Сборка</th>
                    <th className="px-3 py-2">Конус</th>
                    <th className="px-3 py-2">Вылет L / ØD</th>
                    <th className="px-3 py-2">Жёсткость L/D</th>
                    <th className="px-3 py-2" />
                  </tr>
                </thead>
                <tbody className="divide-y divide-slate-800">
                  {assemblies.map((a) => (
                    <tr key={a.id} className="hover:bg-slate-800/40">
                      <td className="px-3 py-2 font-mono text-blue-300">{a.code || "—"}</td>
                      <td className="px-3 py-2 text-white font-medium">{a.name}</td>
                      <td className="px-3 py-2 font-mono text-violet-300">{a.machine_interface || "—"}</td>
                      <td className="px-3 py-2 font-mono text-slate-300">
                        {a.overhang_mm ?? "—"} / Ø{a.cutting_diameter_mm ?? "—"} мм
                      </td>
                      <td className="px-3 py-2 font-mono">
                        {a.l_d_ratio != null ? (
                          <span className={a.l_d_ratio > 5 ? "text-amber-300" : "text-emerald-300"}>
                            {a.l_d_ratio.toFixed(1)}×D
                          </span>
                        ) : (
                          "—"
                        )}
                      </td>
                      <td className="px-3 py-2 text-right">
                        <button
                          type="button"
                          aria-label={`Удалить сборку ${a.name}`}
                          onClick={() => handleDeleteAssembly(a.id, a.name)}
                          className="p-1 text-slate-500 hover:text-red-400"
                        >
                          <Trash2 className="w-3.5 h-3.5" />
                        </button>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </div>

          <form
            onSubmit={handleCreateAssembly}
            className="lg:col-span-5 bg-slate-900 border border-slate-800 rounded-xl p-4 space-y-3 text-xs"
          >
            <div className="text-sm font-semibold text-white">Конструктор сборки (проверка L/D и конуса)</div>
            <label className="block">
              <span className="text-slate-400">Наименование сборки *</span>
              <input
                required
                value={asmName}
                onChange={(e) => setAsmName(e.target.value)}
                placeholder="BT40-ER32 + Фреза концевая Ø12 Z=4"
                className="mt-1 w-full bg-slate-950 border border-slate-700 text-white rounded-lg px-3 py-2"
              />
            </label>
            <div className="grid grid-cols-2 gap-2.5">
              <label className="block">
                <span className="text-slate-400">Код сборки</span>
                <input value={asmCode} onChange={(e) => setAsmCode(e.target.value)} className="mt-1 w-full bg-slate-950 border border-slate-700 text-white rounded-lg px-2.5 py-2 font-mono" />
              </label>
              <label className="block">
                <span className="text-slate-400">Конус станка</span>
                <select
                  value={asmInterface}
                  onChange={(e) => {
                    setAsmInterface(e.target.value);
                    validateAssemblyLive(asmOverhang, asmDia, e.target.value);
                  }}
                  className="mt-1 w-full bg-slate-950 border border-slate-700 text-white rounded-lg px-2.5 py-2 font-mono"
                >
                  <option value="BT40">BT40</option>
                  <option value="HSK-A63">HSK-A63</option>
                  <option value="SK40">SK40</option>
                  <option value="VDI40">VDI40</option>
                </select>
              </label>
              <label className="block">
                <span className="text-slate-400">Вылет L, мм</span>
                <input
                  type="number"
                  value={asmOverhang}
                  onChange={(e) => {
                    setAsmOverhang(e.target.value);
                    validateAssemblyLive(e.target.value, asmDia, asmInterface);
                  }}
                  className="mt-1 w-full bg-slate-950 border border-slate-700 text-white rounded-lg px-2.5 py-2 font-mono"
                />
              </label>
              <label className="block">
                <span className="text-slate-400">Диаметр ØD, мм</span>
                <input
                  type="number"
                  value={asmDia}
                  onChange={(e) => {
                    setAsmDia(e.target.value);
                    validateAssemblyLive(asmOverhang, e.target.value, asmInterface);
                  }}
                  className="mt-1 w-full bg-slate-950 border border-slate-700 text-white rounded-lg px-2.5 py-2 font-mono"
                />
              </label>
            </div>
            {asmCheck && (
              <div className="bg-slate-950 border border-slate-800 rounded-lg p-2.5 space-y-1">
                <div className="font-mono text-slate-300">
                  Отношение L/D: <b>{asmCheck.l_d_ratio ?? "—"}</b>
                </div>
                {asmCheck.warnings.map((w, i) => (
                  <div key={i} className="text-amber-300">⚠ {w}</div>
                ))}
                {asmCheck.errors.map((er, i) => (
                  <div key={i} className="text-red-300">✕ {er}</div>
                ))}
              </div>
            )}
            <button type="submit" className="w-full py-2 bg-blue-600 hover:bg-blue-500 text-white rounded-lg font-semibold">
              Сохранить сборку
            </button>
          </form>
        </div>
      )}

      {/* SECTION 3: DEFICIT & PROCUREMENT */}
      {section === "deficit" && (
        <div className="bg-slate-900 border border-slate-800 rounded-xl overflow-hidden">
          <div className="px-4 py-3 border-b border-slate-800 flex flex-wrap items-center justify-between gap-3">
            <div className="text-xs text-slate-300">
              Потребность в инструменте под заказ на партию{" "}
              <input
                type="number"
                min={1}
                value={batchSize}
                onChange={(e) => setBatchSize(Math.max(1, Number(e.target.value) || 1))}
                className="w-16 mx-1 bg-slate-950 border border-slate-700 rounded px-2 py-0.5 font-mono text-white"
              />
              шт. • Оценка: <span className="font-mono text-amber-300 font-bold">{deficitTotalRub.toLocaleString("ru-RU")} ₽</span>
            </div>
            <button
              type="button"
              disabled={deficit.length === 0}
              onClick={() =>
                handleBulkPurchaseRequest(
                  deficit.map((d) => d.tooling_item_id).filter((x): x is string => Boolean(x)),
                )
              }
              className="inline-flex items-center gap-1.5 px-3.5 py-1.5 bg-amber-600 hover:bg-amber-500 disabled:opacity-40 text-white rounded-lg text-xs font-semibold"
            >
              <ShoppingCart className="w-3.5 h-3.5" />
              Создать заявку в Закупки ({deficit.length})
            </button>
          </div>
          <div className="overflow-x-auto">
            <table className="w-full text-xs text-left">
              <thead className="bg-slate-950 text-slate-400 border-b border-slate-800">
                <tr>
                  <th className="px-3 py-2">Код ISO</th>
                  <th className="px-3 py-2">Наименование</th>
                  <th className="px-3 py-2">Нужно / ЦИЗ / Дефицит</th>
                  <th className="px-3 py-2">Сумма, ₽</th>
                  <th className="px-3 py-2">Поставщик / Срок</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-800">
                {deficit.map((d, i) => (
                  <tr key={d.tooling_item_id ?? i} className="hover:bg-slate-800/40">
                    <td className="px-3 py-2 font-mono text-blue-300">{d.iso_code || "—"}</td>
                    <td className="px-3 py-2 text-white font-medium">{d.display_name}</td>
                    <td className="px-3 py-2 font-mono text-amber-300">
                      {d.required_qty} / {d.available_qty} / <b>−{d.shortage_qty}</b>
                    </td>
                    <td className="px-3 py-2 font-mono text-slate-200">{d.estimated_cost_rub.toLocaleString("ru-RU")} ₽</td>
                    <td className="px-3 py-2 text-slate-400">
                      {d.supplier_hint || "Подбор КП"} {d.lead_time_days ? `(${d.lead_time_days} дн.)` : ""}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </div>
      )}

      {/* SLIDE-OVER INSPECTOR */}
      {inspected && (
        <div className="fixed inset-0 z-40 flex justify-end">
          <div className="absolute inset-0 bg-black/50" onClick={() => setInspected(null)} aria-hidden="true" />
          <div className="relative flex h-full w-full max-w-xl flex-col border-l border-slate-700 bg-slate-900 shadow-2xl">
            <div className="px-5 py-3.5 border-b border-slate-800 flex items-start justify-between gap-3 bg-slate-950/60">
              <div className="min-w-0">
                <div className="font-mono text-xs text-blue-400">{inspected.iso_code || "Инструмент"}</div>
                <h2 className="text-base font-bold text-white mt-0.5 truncate">{inspected.name}</h2>
              </div>
              <button type="button" onClick={() => setInspected(null)} aria-label="Закрыть" className="p-1.5 rounded-lg text-slate-400 hover:text-white hover:bg-slate-800">
                <X className="w-4 h-4" />
              </button>
            </div>
            <div className="px-5 pt-3 border-b border-slate-800 flex gap-2">
              <button
                type="button"
                onClick={() => setInspectorTab("specs")}
                className={clsx(
                  "px-3 py-2 text-xs font-medium border-b-2",
                  inspectorTab === "specs" ? "border-blue-500 text-white" : "border-transparent text-slate-400",
                )}
              >
                Характеристики и склад
              </button>
              <button
                type="button"
                onClick={() => setInspectorTab("where_used")}
                className={clsx(
                  "px-3 py-2 text-xs font-medium border-b-2 inline-flex items-center gap-1.5",
                  inspectorTab === "where_used" ? "border-blue-500 text-white" : "border-transparent text-slate-400",
                )}
              >
                <span>Применяемость в ТП</span>
                <span className="px-1.5 rounded-full bg-blue-500/20 text-blue-300 font-mono text-[11px]">
                  {inspected.usage_count ?? 0}
                </span>
              </button>
            </div>
            <div className="flex-1 overflow-y-auto p-5 space-y-4 text-xs">
              {inspectorTab === "specs" ? (
                <div className="grid grid-cols-2 gap-3 bg-slate-950/60 border border-slate-800 rounded-xl p-4">
                  <div>
                    <div className="text-slate-500">Категория</div>
                    <div className="text-white font-medium mt-0.5">{CATEGORY_LABELS[inspected.category] ?? inspected.category}</div>
                  </div>
                  <div>
                    <div className="text-slate-500">Обеспечение</div>
                    <div className="text-white mt-0.5">
                      {inspected.availability_source === "in_stock" && inspected.stock_qty_cached > 0
                        ? `На складе ЦИЗ (${inspected.stock_qty_cached} шт., яч. ${inspected.storage_cell || "—"})`
                        : `Под заказ (${inspected.lead_time_days ?? "?"} дн.)`}
                    </div>
                  </div>
                  <div>
                    <div className="text-slate-500">Цена за ед.</div>
                    <div className="font-mono text-emerald-300 font-semibold mt-0.5">
                      {inspected.unit_price_rub ? `${inspected.unit_price_rub.toLocaleString("ru-RU")} ₽` : "По КП"}
                    </div>
                  </div>
                  <div>
                    <div className="text-slate-500">Стойкость / Кромки</div>
                    <div className="font-mono text-slate-200 mt-0.5">
                      T = {inspected.tool_life_minutes} мин • {inspected.cutting_edges_count} кр.
                    </div>
                  </div>
                  <div className="col-span-2">
                    <div className="text-slate-500">Поставщик / Бренд</div>
                    <div className="text-slate-200 mt-0.5">
                      {[inspected.brand, inspected.supplier_name_hint].filter(Boolean).join(" • ") || "—"}
                    </div>
                  </div>
                </div>
              ) : (
                <div className="space-y-3">
                  {(inspected.used_in_plans ?? []).length === 0 ? (
                    <div className="border border-dashed border-slate-700 rounded-xl p-6 text-center text-slate-400">
                      Инструмент пока не назначен в техпроцессы.
                    </div>
                  ) : (
                    <div className="border border-slate-800 rounded-xl divide-y divide-slate-800 overflow-hidden">
                      {(inspected.used_in_plans ?? []).map((u, idx) => (
                        <Link
                          key={`${u.plan_id}-${u.operation_id}-${idx}`}
                          href={`/technology/${u.plan_id}?op=${u.operation_id}`}
                          className="flex items-center justify-between gap-3 px-3.5 py-2.5 bg-slate-950/60 hover:bg-slate-800/70"
                        >
                          <div className="min-w-0">
                            <div className="text-white font-medium truncate">
                              {u.product_code ? `${u.product_code} — ` : ""}
                              {u.product_name}
                            </div>
                            <div className="text-[11px] text-slate-400 font-mono">
                              Оп. {u.operation_code} {u.operation_name}
                            </div>
                          </div>
                          <ExternalLink className="w-3.5 h-3.5 text-blue-400 shrink-0" />
                        </Link>
                      ))}
                    </div>
                  )}
                </div>
              )}
            </div>
            <div className="px-5 py-3 border-t border-slate-800 bg-slate-950/60 flex items-center justify-between gap-2">
              <div className="flex items-center gap-2">
                <button
                  type="button"
                  onClick={() => handleBulkPurchaseRequest([inspected.id])}
                  className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg bg-amber-600/20 hover:bg-amber-600/35 text-amber-200 text-xs font-medium"
                >
                  <ShoppingCart className="w-3.5 h-3.5" />
                  В закупку
                </button>
                <button
                  type="button"
                  onClick={() => handleDeleteTool(inspected)}
                  className="inline-flex items-center gap-1 px-3 py-1.5 rounded-lg bg-red-950/60 hover:bg-red-900/70 border border-red-500/30 text-red-200 text-xs"
                >
                  <Trash2 className="w-3.5 h-3.5" />
                  Удалить
                </button>
              </div>
              <button
                type="button"
                onClick={() =>
                  setAssignTarget({
                    kind: "tooling",
                    id: inspected.id,
                    name: inspected.name,
                    code: inspected.iso_code,
                  })
                }
                className="inline-flex items-center gap-1.5 px-3.5 py-1.5 rounded-lg bg-blue-600 hover:bg-blue-500 text-white text-xs font-semibold"
              >
                <Link2 className="w-3.5 h-3.5" />
                Назначить в операцию ТП
              </button>
            </div>
          </div>
        </div>
      )}

      {/* 3-STEP ADD TOOL WIZARD */}
      {wizardOpen && (
        <div className="fixed inset-0 z-50 flex justify-end">
          <div className="absolute inset-0 bg-black/60" onClick={() => setWizardOpen(false)} aria-hidden="true" />
          <form
            onSubmit={handleCreateTool}
            className="relative flex h-full w-full max-w-xl flex-col border-l border-slate-700 bg-slate-900 shadow-2xl"
          >
            <div className="px-5 py-3.5 border-b border-slate-800 flex items-center justify-between bg-slate-950/70">
              <div>
                <h2 className="text-sm font-bold text-white">Мастер добавления инструмента</h2>
                <div className="flex items-center gap-2 mt-1.5 text-[11px]">
                  {[
                    [1, "1. Идентификация"],
                    [2, "2. ISO и стойкость"],
                    [3, "3. ЦИЗ / Под заказ"],
                  ].map(([n, lbl]) => (
                    <button
                      key={String(n)}
                      type="button"
                      onClick={() => setWizardStep(n as 1 | 2 | 3)}
                      className={clsx(
                        "px-2 py-0.5 rounded font-medium",
                        wizardStep === n ? "bg-blue-600 text-white" : "bg-slate-800 text-slate-400",
                      )}
                    >
                      {lbl}
                    </button>
                  ))}
                </div>
              </div>
              <button type="button" onClick={() => setWizardOpen(false)} aria-label="Закрыть" className="p-1.5 text-slate-400 hover:text-white">
                <X className="w-4 h-4" />
              </button>
            </div>

            <div className="flex-1 overflow-y-auto p-5 space-y-4 text-xs">
              {wizardStep === 1 && (
                <div className="space-y-3">
                  <label className="block">
                    <span className="text-slate-400">Категория *</span>
                    <select value={fCategory} onChange={(e) => setFCategory(e.target.value)} className="mt-1 w-full bg-slate-950 border border-slate-700 text-white rounded-lg px-3 py-2">
                      {Object.entries(CATEGORY_LABELS).map(([k, v]) => (
                        <option key={k} value={k}>
                          {v}
                        </option>
                      ))}
                    </select>
                  </label>
                  <label className="block">
                    <span className="text-slate-400">Наименование инструмента *</span>
                    <input required value={fName} onChange={(e) => setFName(e.target.value)} placeholder="Фреза концевая тв. сплав Ø12 Z=4 AlTiN" className="mt-1 w-full bg-slate-950 border border-slate-700 text-white rounded-lg px-3 py-2" />
                  </label>
                  <div className="grid grid-cols-2 gap-3">
                    <label className="block">
                      <span className="text-slate-400">Обозначение ISO / ГОСТ</span>
                      <input value={fIso} onChange={(e) => setFIso(e.target.value)} placeholder="CNMG 120408-PM" className="mt-1 w-full bg-slate-950 border border-slate-700 text-white rounded-lg px-3 py-2 font-mono" />
                    </label>
                    <label className="block">
                      <span className="text-slate-400">Бренд / Производитель</span>
                      <input value={fBrand} onChange={(e) => setFBrand(e.target.value)} placeholder="Sandvik / ZCC-CT / КЗТС" className="mt-1 w-full bg-slate-950 border border-slate-700 text-white rounded-lg px-3 py-2" />
                    </label>
                  </div>
                </div>
              )}

              {wizardStep === 2 && (
                <div className="space-y-4">
                  <div>
                    <span className="text-slate-400 block mb-1.5">Группы обрабатываемых материалов (ISO 513)</span>
                    <div className="flex flex-wrap gap-1.5">
                      {ISO_GROUPS.map((g) => {
                        const active = fIsoGroups.includes(g.code);
                        return (
                          <button
                            key={g.code}
                            type="button"
                            onClick={() =>
                              setFIsoGroups((prev) =>
                                prev.includes(g.code) ? prev.filter((x) => x !== g.code) : [...prev, g.code],
                              )
                            }
                            className={clsx(
                              "px-2.5 py-1.5 rounded-lg border text-xs font-medium",
                              active ? g.cls : "bg-slate-950 border-slate-700 text-slate-400",
                            )}
                          >
                            <b>{g.code}</b> — {g.name}
                          </button>
                        );
                      })}
                    </div>
                  </div>
                  <div className="grid grid-cols-2 gap-3">
                    <label className="block">
                      <span className="text-slate-400">Стойкость T (мин)</span>
                      <input type="number" value={fLife} onChange={(e) => setFLife(e.target.value)} className="mt-1 w-full bg-slate-950 border border-slate-700 text-white rounded-lg px-3 py-2 font-mono" />
                    </label>
                    <label className="block">
                      <span className="text-slate-400">Число режущих кромок</span>
                      <input type="number" value={fEdges} onChange={(e) => setFEdges(e.target.value)} className="mt-1 w-full bg-slate-950 border border-slate-700 text-white rounded-lg px-3 py-2 font-mono" />
                    </label>
                  </div>
                </div>
              )}

              {wizardStep === 3 && (
                <div className="space-y-3">
                  <label className="block">
                    <span className="text-slate-400">Источник обеспечения</span>
                    <select value={fSource} onChange={(e) => setFSource(e.target.value)} className="mt-1 w-full bg-slate-950 border border-slate-700 text-white rounded-lg px-3 py-2">
                      <option value="in_stock">В наличии на складе ЦИЗ</option>
                      <option value="catalog_orderable">Под заказ из каталога поставщика</option>
                      <option value="web_sourced">Под заказ (поиск в интернете)</option>
                      <option value="custom_manufacture">Специнструмент на заказ</option>
                    </select>
                  </label>
                  {fSource === "in_stock" ? (
                    <div className="grid grid-cols-2 gap-3">
                      <label className="block">
                        <span className="text-slate-400">Остаток на складе, шт.</span>
                        <input type="number" value={fStockQty} onChange={(e) => setFStockQty(e.target.value)} className="mt-1 w-full bg-slate-950 border border-slate-700 text-white rounded-lg px-3 py-2 font-mono" />
                      </label>
                      <label className="block">
                        <span className="text-slate-400">Ячейка хранения ЦИЗ</span>
                        <input value={fCell} onChange={(e) => setFCell(e.target.value)} className="mt-1 w-full bg-slate-950 border border-slate-700 text-white rounded-lg px-3 py-2 font-mono" />
                      </label>
                    </div>
                  ) : (
                    <div className="grid grid-cols-2 gap-3">
                      <label className="block">
                        <span className="text-slate-400">Поставщик</span>
                        <input value={fSupplier} onChange={(e) => setFSupplier(e.target.value)} placeholder="ООО Инструмент-Снаб" className="mt-1 w-full bg-slate-950 border border-slate-700 text-white rounded-lg px-3 py-2" />
                      </label>
                      <label className="block">
                        <span className="text-slate-400">Срок поставки (дней)</span>
                        <input type="number" value={fLeadDays} onChange={(e) => setFLeadDays(e.target.value)} className="mt-1 w-full bg-slate-950 border border-slate-700 text-white rounded-lg px-3 py-2 font-mono" />
                      </label>
                    </div>
                  )}
                  <label className="block">
                    <span className="text-slate-400">Ориентировочная цена (₽/шт.)</span>
                    <input type="number" value={fPrice} onChange={(e) => setFPrice(e.target.value)} className="mt-1 w-full bg-slate-950 border border-slate-700 text-white rounded-lg px-3 py-2 font-mono" />
                  </label>
                </div>
              )}
            </div>

            <div className="px-5 py-3 border-t border-slate-800 bg-slate-950/70 flex items-center justify-between">
              <button
                type="button"
                disabled={wizardStep === 1}
                onClick={() => setWizardStep((s) => (s > 1 ? ((s - 1) as 1 | 2 | 3) : s))}
                className="px-3.5 py-1.5 rounded-lg bg-slate-800 hover:bg-slate-700 disabled:opacity-30 text-slate-200 text-xs"
              >
                ← Назад
              </button>
              {wizardStep < 3 ? (
                <button
                  type="button"
                  onClick={() => setWizardStep((s) => ((s + 1) as 1 | 2 | 3))}
                  className="px-4 py-1.5 rounded-lg bg-blue-600 hover:bg-blue-500 text-white text-xs font-semibold"
                >
                  Далее →
                </button>
              ) : (
                <button
                  type="submit"
                  disabled={saving || !fName.trim()}
                  className="px-4 py-1.5 rounded-lg bg-emerald-600 hover:bg-emerald-500 disabled:opacity-40 text-white text-xs font-semibold"
                >
                  {saving ? "Сохранение..." : "Сохранить инструмент"}
                </button>
              )}
            </div>
          </form>
        </div>
      )}

      <AssignToPlanModal
        target={assignTarget}
        onClose={() => setAssignTarget(null)}
        onAssigned={() => {
          setNotice("Инструмент успешно назначен в операцию техпроцесса.");
          loadAll();
        }}
      />
    </div>
  );
}
