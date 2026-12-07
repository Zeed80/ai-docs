"use client";

import { Suspense, use, useState, useEffect, useCallback, useMemo } from "react";
import Link from "next/link";
import { useRouter, useSearchParams } from "next/navigation";
import clsx from "clsx";
import {
  DndContext,
  closestCenter,
  PointerSensor,
  useSensor,
  useSensors,
  type DragEndEvent,
} from "@dnd-kit/core";
import {
  SortableContext,
  useSortable,
  verticalListSortingStrategy,
  arrayMove,
} from "@dnd-kit/sortable";
import { CSS } from "@dnd-kit/utilities";
import {
  AlertCircle,
  ArrowRight,
  Calculator,
  Check,
  CheckCircle2,
  Factory,
  FileText,
  FolderTree,
  GripVertical,
  Layers,
  Plus,
  QrCode,
  ShieldCheck,
  ShoppingCart,
  Sparkles,
  Table2,
  Trash2,
  Wrench,
  Zap,
} from "lucide-react";
import { apiFetch, mutFetch } from "@/lib/auth";
import OperationSketchCanvas, { type SketchMarker } from "@/components/technology/OperationSketchCanvas";
import CostBreakdownPanel from "@/components/technology/CostBreakdownPanel";
import GostFormsExporter from "@/components/technology/GostFormsExporter";
import { MasterRouteSpreadsheet } from "@/components/technology/MasterRouteSpreadsheet";
import { StudioProvisionMatrix } from "@/components/technology/StudioProvisionMatrix";
import { CncStudioPanel, type ToolOffsetRow } from "@/components/technology/CncStudioPanel";
import { QrCodeCanvas } from "@/components/capp/QrCodeCanvas";

interface StudioOperation {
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
  machine_taper?: string | null;
  fixture_resource_id: string | null;
  fixture_name?: string | null;
  fixture_code?: string | null;
  to_minutes: number | null;
  tv_minutes: number | null;
  tpz_minutes: number | null;
  tsht_minutes: number | null;
  tsht_k_minutes: number | null;
  is_subcontracted: boolean;
  subcontractor_name?: string | null;
  subcontract_cost_rub?: number | null;
  subcontract_lead_days?: number | null;
  control_requirements?: string | null;
  safety_requirements?: string | null;
}

interface StudioSetup {
  id: string;
  operation_id: string;
  setup_code: string;
  sequence_no: number;
  basing_description: string | null;
  deprived_dof_scheme: string | null;
  fixture_resource_id: string | null;
  clamping_force_note: string | null;
}

interface StudioTransition {
  id: string;
  operation_id: string;
  setup_id: string | null;
  transition_no: number;
  transition_kind: string;
  text: string;
  operational_dimension_text: string | null;
  allowance_mm: number | null;
  tooling_item_id: string | null;
  tool_assembly_id: string | null;
  measuring_resource_id?: string | null;
  cutting_or_process_modes: Record<string, unknown> | null;
  to_minutes: number | null;
}

interface StudioToolingLink {
  id: string;
  operation_id: string;
  transition_id?: string | null;
  role: string;
  tooling_item_id: string | null;
  tool_assembly_id: string | null;
  resource_id: string | null;
  display_name: string;
  iso_or_gost_code: string | null;
  required_qty_per_batch: number;
  available_qty: number;
  provision_status: string;
  estimated_cost_rub: number | null;
  supplier_hint: string | null;
}

interface StudioBomAlloc {
  id: string;
  operation_id: string;
  bom_line_id: string | null;
  position_label: string | null;
  component_name: string;
  quantity_allocated: number;
  unit: string;
  fastening_torque_nm: number | null;
}

interface StudioBomCoverageItem {
  bom_line_id: string;
  position: string;
  description: string;
  required_qty: number;
  allocated_qty: number;
  status: string;
}

interface StudioAuxMaterial {
  id: string;
  operation_id: string;
  name: string;
  gost_or_brand: string | null;
  category: string;
  norm_qty_per_unit: number;
  unit: string;
}

interface StudioSketch {
  id: string;
  operation_id: string;
  title: string;
  annotations_json: Record<string, unknown> | null;
}

interface StudioCncProgram {
  id: string;
  operation_id: string;
  program_number: string;
  cnc_controller: string | null;
  postprocessor_name?: string | null;
  gcode_preview: string | null;
  cycle_time_minutes?: number | null;
  tool_offset_table?: ToolOffsetRow[];
  status?: string;
}

interface StudioBatch {
  id: string;
  batch_number: string;
  qr_token: string;
  order_code: string | null;
  batch_qty: number;
  good_qty_current: number;
  scrap_qty_total: number;
  status: string;
}

interface ReadinessStage {
  key: string;
  title: string;
  done: boolean;
  detail: string;
}

interface CostSummaryData {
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

interface StudioData {
  readiness?: { pct: number; stages: ReadinessStage[] };
  plan: {
    id: string;
    product_name: string;
    product_code: string | null;
    version: string;
    status: string;
    tp_type: string | null;
    plan_scope: string;
    estd_litera: string;
    batch_size_default: number;
    material: string | null;
    blank_type: string | null;
    normcontrol_status: string | null;
    total_norm_minutes: number | null;
    planned_unit_cost_rub: number | null;
    cost_summary: CostSummaryData | null;
    bom_id: string | null;
    ai_synthesis?: {
      vlm_model?: string;
      llm_model?: string;
      synthesis_source?: string;
      surfaces_count?: number;
      iso_group?: string;
      iso_label?: string;
      technologist_notes?: string;
    } | null;
  };
  operations: StudioOperation[];
  setups?: StudioSetup[];
  transitions: StudioTransition[];
  tooling_links: StudioToolingLink[];
  bom_allocations: StudioBomAlloc[];
  bom_coverage: {
    has_bom: boolean;
    coverage_pct: number;
    is_complete: boolean;
    items: StudioBomCoverageItem[];
  };
  aux_materials: StudioAuxMaterial[];
  sketches: StudioSketch[];
  cnc_programs: StudioCncProgram[];
  child_plans?: Array<{ id: string; product_name: string; product_code: string | null; status: string }>;
  batches: StudioBatch[];
}

interface EquipmentOption {
  id: string;
  resource_type: string;
  code: string | null;
  name: string;
  shop_code: string | null;
  hourly_rate_rub: number | null;
  calibration_alert?: string | null;
  machine_passport?: { operation_types?: string[]; spindle_taper?: string; turret_interface?: string } | null;
  fixture_passport?: { basing_scheme_gost21495?: string } | null;
}

interface ToolingOption {
  id: string;
  name: string;
  iso_code: string | null;
  category: string;
  availability_source: string;
  stock_qty_cached: number;
  unit_price_rub: number | null;
}

interface ToolAssemblyOption {
  id: string;
  code: string | null;
  name: string;
  machine_interface: string | null;
  l_d_ratio: number | null;
}

type MainTab = "studio" | "cnc" | "allowances" | "cost" | "normcontrol" | "export" | "batches";
type RouteViewMode = "tree" | "spreadsheet" | "matrix";
type OpSubTab = "transitions" | "resources" | "bom_aux" | "sketch_cnc" | "coop";
type PickerTab = "in_stock" | "orderable" | "assemblies" | "kip";

const QUICK_OP_PRESETS = [
  { name: "Заготовительная", type: "blank_preparation", gost: "0210", dept: "Ц01" },
  { name: "Токарная с ЧПУ", type: "turning", gost: "4110", dept: "Ц02" },
  { name: "Фрезерная с ЧПУ", type: "milling", gost: "4130", dept: "Ц02" },
  { name: "Шлифовальная", type: "grinding", gost: "4150", dept: "Ц02" },
  { name: "Лазерная резка", type: "laser_cutting", gost: "0220", dept: "Ц03" },
  { name: "Гибочная ЧПУ", type: "bending", gost: "0310", dept: "Ц03" },
  { name: "Сварочная MIG/MAG", type: "welding", gost: "1010", dept: "Ц03" },
  { name: "Термическая (кооперация)", type: "heat_treatment", gost: "0500", dept: "КООП", coop: true },
  { name: "Слесарно-сборочная", type: "assembly", gost: "5100", dept: "Ц04" },
  { name: "Окрасочная / Покрытие", type: "painting", gost: "0610", dept: "Ц04" },
  { name: "Контрольная (ОТК)", type: "quality_control", gost: "0900", dept: "ОТК" },
];

const GOST_VERB_CHIPS = [
  "Установить и закрепить заготовку.",
  "Подрезать торец выдерживая размер",
  "Точить наружную поверхность предварительно",
  "Фрезеровать плоскость / паз выдерживая",
  "Сверлить отверстие Ø",
  "Нарезать резьбу M",
  "Собрать в стапеле и выполнить прихватки",
  "Затянуть болты крест-накрест моментом",
];

function SortableOpNode({
  op,
  selected,
  trCount,
  toolCount,
  kipCount,
  onSelect,
  onDelete,
}: {
  op: StudioOperation;
  selected: boolean;
  trCount: number;
  toolCount: number;
  kipCount: number;
  onSelect: () => void;
  onDelete: () => void;
}) {
  const { attributes, listeners, setNodeRef, transform, transition, isDragging } = useSortable({ id: op.id });
  const style = { transform: CSS.Transform.toString(transform), transition };
  const ready = op.is_subcontracted || Boolean(op.machine_resource_id);

  return (
    <div
      ref={setNodeRef}
      style={style}
      onClick={onSelect}
      className={clsx(
        "rounded-lg border p-2 cursor-pointer transition-all select-none",
        selected
          ? "bg-blue-600/15 border-blue-500 text-white"
          : "bg-slate-950/70 border-slate-800 text-slate-300 hover:border-slate-700",
        isDragging && "opacity-60 ring-2 ring-blue-400",
      )}
    >
      <div className="flex items-start gap-1.5">
        <button
          type="button"
          {...attributes}
          {...listeners}
          onClick={(e) => e.stopPropagation()}
          aria-label="Перетащить операцию"
          className="mt-0.5 text-slate-500 hover:text-slate-200 cursor-grab active:cursor-grabbing shrink-0"
        >
          <GripVertical className="w-3.5 h-3.5" />
        </button>
        <div className="min-w-0 flex-1">
          <div className="flex items-center justify-between gap-1">
            <div className="flex items-center gap-1.5 min-w-0">
              <span className={clsx("w-2 h-2 rounded-full shrink-0", ready ? "bg-emerald-400" : "bg-amber-400")} />
              <span className="font-mono text-[11px] text-blue-400 font-bold">
                {op.operation_code || String(op.sequence_no).padStart(3, "0")}
              </span>
              <span className="text-xs font-medium truncate">{op.name}</span>
            </div>
            <button
              type="button"
              onClick={(e) => {
                e.stopPropagation();
                onDelete();
              }}
              aria-label="Удалить операцию"
              className="text-slate-600 hover:text-red-400 p-0.5 shrink-0"
            >
              <Trash2 className="w-3 h-3" />
            </button>
          </div>

          {/* Hierarchical nested preview: Machine, Fixture, Counts */}
          <div className="mt-1 pl-3.5 space-y-0.5 text-[10px] text-slate-400">
            <div className="flex items-center justify-between font-mono">
              <span>{op.department_code || "Ц02"}</span>
              <span>Тшт-к: {(op.tsht_k_minutes ?? 0).toFixed(1)} м</span>
            </div>
            {op.machine_name ? (
              <div className="truncate text-slate-300">
                ↳ Ст.: <span className="font-mono text-blue-300">{op.machine_code || ""}</span> {op.machine_name}
              </div>
            ) : !op.is_subcontracted ? (
              <div className="text-amber-300/90">↳ Станок не назначен</div>
            ) : (
              <div className="text-orange-300">↳ Кооперация</div>
            )}
            {op.fixture_name && (
              <div className="truncate text-violet-300/90">↳ Осн.: {op.fixture_name}</div>
            )}
            <div className="flex gap-2 font-mono text-[10px] text-slate-500 pt-0.5">
              <span>Перех: {trCount}</span>
              <span>Инстр: {toolCount}</span>
              <span>КИП: {kipCount}</span>
            </div>
          </div>
        </div>
      </div>
    </div>
  );
}

function TechProcessStudioInner({ id }: { id: string }) {
  const router = useRouter();
  const searchParams = useSearchParams();
  const initialOpParam = searchParams.get("op");

  const [studio, setStudio] = useState<StudioData | null>(null);
  const [equipment, setEquipment] = useState<EquipmentOption[]>([]);
  const [toolingCatalog, setToolingCatalog] = useState<ToolingOption[]>([]);
  const [assemblies, setAssemblies] = useState<ToolAssemblyOption[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [autoEquipping, setAutoEquipping] = useState(false);

  const [mainTab, setMainTab] = useState<MainTab>("studio");
  const [routeView, setRouteView] = useState<RouteViewMode>("tree");
  const [selectedOpId, setSelectedOpId] = useState<string | null>(initialOpParam);
  const [opSubTab, setOpSubTab] = useState<OpSubTab>("transitions");
  const [pickerTab, setPickerTab] = useState<PickerTab>("in_stock");
  const [showAddOpMenu, setShowAddOpMenu] = useState(false);

  // Quick-add transition + cutting speed calculator
  const [newTrText, setNewTrText] = useState("");
  const [newTrDim, setNewTrDim] = useState("");
  const [newTrTo, setNewTrTo] = useState("2.5");
  const [newTrVc, setNewTrVc] = useState("160");
  const [newTrDia, setNewTrDia] = useState("40");
  const [newTrFeed, setNewTrFeed] = useState("0.15");
  const [newTrToolId, setNewTrToolId] = useState("");

  // Tool & KIP picker
  const [toolSearch, setToolSearch] = useState("");
  const [customToolName, setCustomToolName] = useState("");
  const [customToolIso, setCustomToolIso] = useState("");

  // Aux & CNC
  const [auxName, setAuxName] = useState("");
  const [auxQty, setAuxQty] = useState("0.2");
  const [auxUnit, setAuxUnit] = useState("кг");
  const [cncNumber, setCncNumber] = useState("O1001");
  const [cncCtrl, setCncCtrl] = useState("Fanuc / Haas");
  const [cncCode, setCncCode] = useState("G90 G54 G17\nT01 M06\nS2400 M03\nG00 X0 Y0 Z50.\nM30");

  // Allowance calculator
  const [alType, setAlType] = useState("external_cylinder");
  const [alNom, setAlNom] = useState("40");
  const [alTol, setAlTol] = useState("h6");
  const [alRa, setAlRa] = useState("0.4");
  const [alHeat, setAlHeat] = useState(true);
  const [alResult, setAlResult] = useState<{
    total_allowance_mm: number;
    recommended_blank_dim_mm: number;
    stages: Array<{ stage: string; dim_text: string; allowance_mm: number }>;
  } | null>(null);

  // Extended normcontrol & cost & batch
  const [ncResult, setNcResult] = useState<{
    status: string;
    findings: Array<{ check_code: string; gost_code: string; severity: string; message: string; recommendation?: string }>;
  } | null>(null);
  const [busyCost, setBusyCost] = useState(false);
  const [batchQty, setBatchQty] = useState("10");
  const [batchOrder, setBatchOrder] = useState("");

  const sensors = useSensors(useSensor(PointerSensor, { activationConstraint: { distance: 6 } }));

  const loadStudio = useCallback(async () => {
    setError(null);
    try {
      const r = await apiFetch(`/api/technology/process-plans/${id}/studio`);
      if (!r.ok) throw new Error(`HTTP ${r.status}`);
      const d: StudioData = await r.json();
      setStudio(d);
      setSelectedOpId((prev) =>
        prev && d.operations.some((o) => o.id === prev)
          ? prev
          : (d.operations[0]?.id ?? null),
      );
    } catch (e) {
      setError(`Не удалось загрузить TechProcess Studio: ${String(e)}`);
    } finally {
      setLoading(false);
    }
  }, [id]);

  useEffect(() => {
    loadStudio();
    apiFetch("/api/equipment/resources")
      .then((r) => (r.ok ? r.json() : { items: [] }))
      .then((d) => setEquipment(d.items ?? []))
      .catch(() => setEquipment([]));
    apiFetch("/api/tooling/items")
      .then((r) => (r.ok ? r.json() : { items: [] }))
      .then((d) => setToolingCatalog(d.items ?? []))
      .catch(() => setToolingCatalog([]));
    apiFetch("/api/tooling/assemblies")
      .then((r) => (r.ok ? r.json() : { items: [] }))
      .then((d) => setAssemblies(d.items ?? []))
      .catch(() => setAssemblies([]));
  }, [loadStudio]);

  const selectedOp = studio?.operations.find((o) => o.id === selectedOpId) ?? null;

  const machines = useMemo(
    () => equipment.filter((e) => e.resource_type === "machine" || e.resource_type === "workplace"),
    [equipment],
  );
  const fixtures = useMemo(() => equipment.filter((e) => e.resource_type === "fixture"), [equipment]);
  const kips = useMemo(() => equipment.filter((e) => e.resource_type === "measuring_tool"), [equipment]);

  const handleAutoEquip = async () => {
    setAutoEquipping(true);
    setError(null);
    try {
      const r = await mutFetch(`/api/technology/process-plans/${id}/auto-equip`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ overwrite: false }),
      });
      if (!r.ok) throw new Error(`HTTP ${r.status}`);
      const d = await r.json();
      setNotice(
        `Парк привязан автоматически: станков +${d.machines_bound}, оснастки +${d.fixtures_bound}, инструмента +${d.tooling_links_added}, КИП +${d.kip_bound}.`,
      );
      await loadStudio();
    } catch (e) {
      setError(`Ошибка автоподбора парка: ${String(e)}`);
    } finally {
      setAutoEquipping(false);
    }
  };

  const handlePatchOp = async (opId: string, patch: Record<string, unknown>) => {
    try {
      const r = await mutFetch(`/api/technology/operations/${opId}/extended`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(patch),
      });
      if (!r.ok) throw new Error(`HTTP ${r.status}`);
      await loadStudio();
    } catch (e) {
      setError(`Ошибка сохранения операции: ${String(e)}`);
    }
  };

  const handleDragEndOps = async (event: DragEndEvent) => {
    if (!studio) return;
    const { active, over } = event;
    if (!over || active.id === over.id) return;
    const oldIndex = studio.operations.findIndex((o) => o.id === active.id);
    const newIndex = studio.operations.findIndex((o) => o.id === over.id);
    if (oldIndex < 0 || newIndex < 0) return;
    const reordered = arrayMove(studio.operations, oldIndex, newIndex);
    setStudio({ ...studio, operations: reordered });
    await mutFetch(`/api/technology/process-plans/${studio.plan.id}/operations/reorder`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ operation_ids: reordered.map((o) => o.id) }),
    });
    await loadStudio();
  };

  const handleAddOperation = async (preset: (typeof QUICK_OP_PRESETS)[number]) => {
    if (!studio) return;
    setShowAddOpMenu(false);
    const nextSeq =
      studio.operations.length > 0
        ? Math.max(...studio.operations.map((o) => o.sequence_no)) + 5
        : 5;
    const r = await mutFetch(`/api/technology/process-plans/${studio.plan.id}/operations`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        sequence_no: nextSeq,
        name: preset.name,
        operation_type: preset.type,
        setup_description: "Базирование по ГОСТ 21495",
        transition_text: "1. Выполнить обработку согласно чертежу.",
      }),
    });
    if (r.ok) {
      const created = await r.json();
      await mutFetch(`/api/technology/operations/${created.id}/extended`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          operation_code: String(nextSeq).padStart(3, "0"),
          gost_operation_code: preset.gost,
          department_code: preset.dept,
          is_subcontracted: Boolean(preset.coop),
          to_minutes: 6.0,
          tv_minutes: 2.0,
          tpz_minutes: 15.0,
        }),
      });
      setSelectedOpId(created.id);
      await loadStudio();
    }
  };

  const handleDeleteOp = async (opId: string) => {
    await mutFetch(`/api/technology/operations/${opId}`, { method: "DELETE" });
    await loadStudio();
  };

  const handleAddSetup = async () => {
    if (!selectedOp) return;
    const opSetups = (studio?.setups ?? []).filter((s) => s.operation_id === selectedOp.id);
    const letters = ["А", "Б", "В", "Г", "Д"];
    const nextCode = letters[opSetups.length] ?? String(opSetups.length + 1);
    await mutFetch(`/api/technology/operations/${selectedOp.id}/setups`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        setup_code: nextCode,
        sequence_no: opSetups.length + 1,
        basing_description: "Базирование по ГОСТ 21495 (опорная плоскость + 2 упора)",
        deprived_dof_scheme: "3-2-1",
        fixture_resource_id: selectedOp.fixture_resource_id || null,
      }),
    });
    await loadStudio();
  };

  const handleAddTransition = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!selectedOp || !newTrText.trim()) return;
    const vc = Number(newTrVc) || 0;
    const d = Number(newTrDia) || 0;
    const rpm = vc > 0 && d > 0 ? Math.round((1000 * vc) / (Math.PI * d)) : null;
    await mutFetch(`/api/technology/operations/${selectedOp.id}/transitions`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        text: newTrText.trim(),
        operational_dimension_text: newTrDim.trim() || null,
        tooling_item_id: newTrToolId || null,
        cutting_or_process_modes: vc > 0 ? { vc, n: rpm, f: Number(newTrFeed) || 0.15 } : null,
        to_minutes: Number(newTrTo) || 2.0,
      }),
    });
    setNewTrText("");
    setNewTrDim("");
    await loadStudio();
  };

  const handlePatchTransition = async (trId: string, patch: Record<string, unknown>) => {
    await mutFetch(`/api/technology/transitions/${trId}`, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(patch),
    });
    await loadStudio();
  };

  const handleAttachTool = async (tool: ToolingOption) => {
    if (!selectedOp) return;
    await mutFetch(`/api/technology/operations/${selectedOp.id}/tooling`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ tooling_item_id: tool.id, role: "cutting", required_qty_per_batch: 1 }),
    });
    await loadStudio();
  };

  const handleAttachAssembly = async (asm: ToolAssemblyOption) => {
    if (!selectedOp) return;
    await mutFetch(`/api/technology/operations/${selectedOp.id}/tooling`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ tool_assembly_id: asm.id, role: "cutting", required_qty_per_batch: 1 }),
    });
    await loadStudio();
  };

  const handleAttachKipOrFixture = async (res: EquipmentOption) => {
    if (!selectedOp) return;
    if (res.resource_type === "fixture") {
      await handlePatchOp(selectedOp.id, { fixture_resource_id: res.id });
    } else {
      await mutFetch(`/api/technology/operations/${selectedOp.id}/tooling`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ resource_id: res.id, role: "measuring", required_qty_per_batch: 1 }),
      });
      await loadStudio();
    }
  };

  const handleAttachCustomOrderTool = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!selectedOp || !customToolName.trim()) return;
    await mutFetch(`/api/technology/operations/${selectedOp.id}/tooling`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        display_name: customToolName.trim(),
        iso_or_gost_code: customToolIso.trim() || null,
        provision_status: "to_order",
        role: "cutting",
      }),
    });
    setCustomToolName("");
    setCustomToolIso("");
    await loadStudio();
  };

  const handleSendDeficitToProcurement = async () => {
    if (!studio) return;
    const res = await mutFetch("/api/tooling/create-deficit-purchase-request", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        process_plan_ids: [studio.plan.id],
        batch_size: studio.plan.batch_size_default || 10,
      }),
    });
    if (res.ok) {
      const d = await res.json();
      setNotice(`Создана заявка на закупку инструмента «${d.title}» (${d.items_count} поз.) в /procurement.`);
    }
  };

  const handleRecalcCost = async () => {
    if (!studio) return;
    setBusyCost(true);
    try {
      await mutFetch(`/api/technology/process-plans/${studio.plan.id}/recalculate-cost`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ batch_size: studio.plan.batch_size_default }),
      });
      await loadStudio();
    } finally {
      setBusyCost(false);
    }
  };

  const handleExtendedNormcontrol = async () => {
    if (!studio) return;
    const r = await mutFetch(`/api/technology/process-plans/${studio.plan.id}/extended-normcontrol`, {
      method: "POST",
    });
    if (r.ok) {
      setNcResult(await r.json());
      await loadStudio();
    }
  };

  const handleCalcAllowances = async (e: React.FormEvent) => {
    e.preventDefault();
    const r = await mutFetch("/api/technology/calculate-allowances", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        surface_type: alType,
        nominal_mm: Number(alNom) || 40,
        tolerance: alTol || null,
        roughness_ra: Number(alRa) || null,
        heat_treated: alHeat,
      }),
    });
    if (r.ok) setAlResult(await r.json());
  };

  const handleApplyAllowancesToTransitions = async () => {
    if (!selectedOp || !alResult) return;
    for (const st of alResult.stages) {
      await mutFetch(`/api/technology/operations/${selectedOp.id}/transitions`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          text: `${st.stage} — выдержать операционный размер`,
          operational_dimension_text: st.dim_text,
          allowance_mm: st.allowance_mm,
          to_minutes: 2.5,
        }),
      });
    }
    setNotice(`Добавлено ${alResult.stages.length} переходов с операционными размерами в оп. ${selectedOp.operation_code || selectedOp.sequence_no}.`);
    setMainTab("studio");
    setOpSubTab("transitions");
    await loadStudio();
  };

  const handleDeletePlan = async () => {
    if (!studio) return;
    if (!window.confirm(`Удалить техпроцесс «${studio.plan.product_name}» и все связанные операции, переходы, УП ЧПУ и партии?`)) {
      return;
    }
    const r = await mutFetch(`/api/technology/process-plans/${studio.plan.id}`, { method: "DELETE" });
    if (r.ok) {
      router.push("/technology");
    } else {
      setError(`Не удалось удалить техпроцесс: HTTP ${r.status}`);
    }
  };

  const handleReleaseBatch = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!studio) return;
    const r = await mutFetch(`/api/technology/process-plans/${studio.plan.id}/batches`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        batch_qty: Number(batchQty) || 10,
        order_code: batchOrder.trim() || null,
      }),
    });
    if (r.ok) {
      setBatchOrder("");
      setNotice("Выпущен цеховой маршрутно-сопроводительный лист (МСЛ) с QR-кодом.");
      await loadStudio();
    }
  };

  const jumpToStage = (stageKey: string) => {
    if (stageKey === "header" || stageKey === "route") {
      setMainTab("studio");
      setRouteView("tree");
    } else if (stageKey === "equipment") {
      setMainTab("studio");
      setRouteView("spreadsheet");
    } else if (stageKey === "transitions") {
      setMainTab("studio");
      setRouteView("tree");
      setOpSubTab("transitions");
    } else if (stageKey === "tooling") {
      setMainTab("studio");
      setRouteView("tree");
      setOpSubTab("resources");
    } else if (stageKey === "normcontrol") {
      setMainTab("normcontrol");
    } else if (stageKey === "release") {
      setMainTab("batches");
    }
  };

  if (loading) {
    return <div className="p-8 text-center text-slate-400 text-xs">Загрузка TechProcess Studio...</div>;
  }
  if (!studio) {
    return (
      <div className="p-8 text-center space-y-3">
        <p className="text-red-300 text-sm">{error || "Техпроцесс не найден"}</p>
        <Link href="/technology" className="text-blue-400 text-xs hover:underline">
          ← Вернуться в реестр ТП
        </Link>
      </div>
    );
  }

  const opSetups = (studio.setups ?? []).filter((s) => s.operation_id === selectedOp?.id);
  const opTransitions = studio.transitions.filter((t) => t.operation_id === selectedOp?.id);
  const opTooling = studio.tooling_links.filter((t) => t.operation_id === selectedOp?.id);
  const opBomAllocs = studio.bom_allocations.filter((a) => a.operation_id === selectedOp?.id);
  const opAux = studio.aux_materials.filter((m) => m.operation_id === selectedOp?.id);
  const opSketches = studio.sketches.filter((s) => s.operation_id === selectedOp?.id);
  const opCnc = studio.cnc_programs.filter((c) => c.operation_id === selectedOp?.id);
  const deficitCount = studio.tooling_links.filter((t) => t.provision_status !== "in_stock").length;

  const filteredTools = toolingCatalog.filter((t) => {
    const isInStock = t.availability_source === "in_stock" && t.stock_qty_cached > 0;
    if (pickerTab === "in_stock" && !isInStock) return false;
    if (pickerTab === "orderable" && isInStock) return false;
    if (!toolSearch.trim()) return true;
    const q = toolSearch.toLowerCase();
    return t.name.toLowerCase().includes(q) || (t.iso_code ?? "").toLowerCase().includes(q);
  });

  const readinessStages = studio.readiness?.stages ?? [];
  const nextPendingStage = readinessStages.find((s) => !s.done);

  return (
    <div className="p-3 sm:p-5 max-w-[1650px] mx-auto space-y-3.5 min-w-0">
      {/* TOP ENGINEERING HEADER */}
      <div className="bg-slate-900 border border-slate-800 rounded-xl p-4 space-y-3">
        <div className="flex flex-wrap items-start justify-between gap-3">
          <div className="min-w-0">
            <div className="flex flex-wrap items-center gap-2 text-xs text-slate-400">
              <Link href="/technology" className="hover:text-slate-200">
                Техпроцессы
              </Link>
              <span>/</span>
              <span className="font-mono text-blue-400">{studio.plan.product_code || "б/н"}</span>
              <span className="px-1.5 py-0.5 rounded bg-slate-800 text-slate-200 font-mono">
                Лит. {studio.plan.estd_litera || "П"}
              </span>
              <span className="px-1.5 py-0.5 rounded bg-slate-800 text-slate-300 font-mono">
                Партия {studio.plan.batch_size_default} шт.
              </span>
            </div>
            <h1 className="text-lg sm:text-xl font-bold text-white mt-0.5 truncate">
              {studio.plan.product_name}
            </h1>
            <div className="flex flex-wrap gap-x-4 gap-y-1 text-xs text-slate-400 mt-1">
              <span>
                Материал: <b className="text-slate-200">{studio.plan.material || "—"}</b>
              </span>
              <span>
                Заготовка: <b className="text-slate-200">{studio.plan.blank_type || "—"}</b>
              </span>
              <span>
                Тшт-к:{" "}
                <b className="font-mono text-white">
                  {studio.plan.total_norm_minutes != null ? `${studio.plan.total_norm_minutes.toFixed(1)} мин` : "—"}
                </b>
              </span>
              <span>
                Себестоимость:{" "}
                <b className="font-mono text-emerald-300">
                  {studio.plan.planned_unit_cost_rub != null
                    ? `${studio.plan.planned_unit_cost_rub.toLocaleString("ru-RU", { maximumFractionDigits: 2 })} ₽/шт.`
                    : "—"}
                </b>
              </span>
            </div>
            {studio.plan.ai_synthesis && (
              <div className="mt-2 rounded-lg border border-emerald-500/30 bg-emerald-950/20 px-3 py-2 text-[11px] text-slate-300 space-y-0.5">
                <div className="flex flex-wrap items-center gap-2 text-emerald-300 font-semibold">
                  <Sparkles className="w-3.5 h-3.5" />
                  <span>Синтезировано ИИ-технологом</span>
                  {studio.plan.ai_synthesis.surfaces_count != null && (
                    <span className="px-1.5 py-0.5 rounded bg-slate-900 text-slate-200 font-mono text-[10px]">
                      {studio.plan.ai_synthesis.surfaces_count} поверхностей
                    </span>
                  )}
                  {studio.plan.ai_synthesis.vlm_model && (
                    <span className="px-1.5 py-0.5 rounded bg-slate-900 text-blue-300 font-mono text-[10px]">
                      VLM: {studio.plan.ai_synthesis.vlm_model}
                    </span>
                  )}
                  {studio.plan.ai_synthesis.llm_model && (
                    <span className="px-1.5 py-0.5 rounded bg-slate-900 text-violet-300 font-mono text-[10px]">
                      LLM: {studio.plan.ai_synthesis.llm_model}
                    </span>
                  )}
                </div>
                {studio.plan.ai_synthesis.technologist_notes && (
                  <div className="text-slate-300 leading-relaxed">
                    {studio.plan.ai_synthesis.technologist_notes}
                  </div>
                )}
              </div>
            )}
          </div>

          <div className="flex flex-wrap items-center gap-2">
            <button
              type="button"
              disabled={autoEquipping}
              onClick={handleAutoEquip}
              className="inline-flex items-center gap-1.5 px-3 py-1.5 bg-amber-600/25 hover:bg-amber-600/40 border border-amber-500/40 text-amber-200 rounded-lg text-xs font-semibold disabled:opacity-50"
            >
              <Zap className="w-3.5 h-3.5" />
              {autoEquipping ? "Подбор..." : "Автоподбор парка"}
            </button>
            <button
              type="button"
              onClick={() => setMainTab("export")}
              className="inline-flex items-center gap-1.5 px-3 py-1.5 bg-emerald-600 hover:bg-emerald-500 text-white rounded-lg text-xs font-semibold"
            >
              <FileText className="w-3.5 h-3.5" />
              ГОСТ PDF / XLSX
            </button>
            <button
              type="button"
              onClick={() => setMainTab("batches")}
              className="inline-flex items-center gap-1.5 px-3 py-1.5 bg-blue-600 hover:bg-blue-500 text-white rounded-lg text-xs font-semibold"
            >
              <QrCode className="w-3.5 h-3.5" />
              В цех (QR)
            </button>
            <button
              type="button"
              onClick={handleDeletePlan}
              title="Удалить техпроцесс"
              aria-label="Удалить техпроцесс"
              className="inline-flex items-center gap-1 px-2.5 py-1.5 bg-red-950/60 hover:bg-red-900/70 border border-red-500/40 text-red-200 rounded-lg text-xs font-medium"
            >
              <Trash2 className="w-3.5 h-3.5" />
              Удалить ТП
            </button>
          </div>
        </div>

        {/* 7-STAGE GUIDED COMPLETION STEPPER */}
        {readinessStages.length > 0 && (
          <div className="pt-2.5 border-t border-slate-800 space-y-2">
            <div className="flex flex-wrap items-center justify-between gap-2 text-xs">
              <div className="flex items-center gap-2">
                <span className="text-slate-400 font-medium">Пошаговое заполнение ТП:</span>
                <span className="font-mono font-bold text-emerald-300">{studio.readiness?.pct ?? 0}%</span>
              </div>
              {nextPendingStage && (
                <button
                  type="button"
                  onClick={() => jumpToStage(nextPendingStage.key)}
                  className="inline-flex items-center gap-1 text-[11px] text-blue-400 hover:text-blue-300 font-medium"
                >
                  Следующий шаг: {nextPendingStage.title}
                  <ArrowRight className="w-3 h-3" />
                </button>
              )}
            </div>
            <div className="grid grid-cols-2 sm:grid-cols-4 lg:grid-cols-7 gap-1.5">
              {readinessStages.map((st, idx) => (
                <button
                  key={st.key}
                  type="button"
                  onClick={() => jumpToStage(st.key)}
                  className={clsx(
                    "text-left px-2.5 py-1.5 rounded-lg border transition-colors text-[11px]",
                    st.done
                      ? "bg-emerald-950/30 border-emerald-500/30 text-emerald-200 hover:border-emerald-400"
                      : "bg-slate-950/70 border-slate-800 text-slate-300 hover:border-blue-500/60",
                  )}
                >
                  <div className="flex items-center gap-1 font-semibold truncate">
                    {st.done ? (
                      <CheckCircle2 className="w-3 h-3 text-emerald-400 shrink-0" />
                    ) : (
                      <AlertCircle className="w-3 h-3 text-amber-400 shrink-0" />
                    )}
                    <span className="truncate">
                      {idx + 1}. {st.title}
                    </span>
                  </div>
                  <div className="text-[10px] text-slate-400 truncate mt-0.5 pl-4">{st.detail}</div>
                </button>
              ))}
            </div>
          </div>
        )}

        {/* Main Studio Tabs */}
        <div className="flex flex-wrap items-center justify-between gap-2 pt-2 border-t border-slate-800">
          <div className="flex flex-wrap gap-1">
            {(
              [
                ["studio", `Маршрут и операции (${studio.operations.length})`],
                ["cnc", `УП для ЧПУ (${studio.cnc_programs.length})`],
                ["allowances", "Припуски"],
                ["cost", "Себестоимость"],
                ["normcontrol", "Нормоконтроль ГОСТ"],
                ["export", "Карты ГОСТ (PDF / XLSX)"],
                ["batches", `Партии в цехе (${studio.batches.length})`],
              ] as const
            ).map(([k, lbl]) => (
              <button
                key={k}
                type="button"
                onClick={() => setMainTab(k)}
                className={clsx(
                  "px-3 py-1.5 rounded-lg text-xs font-medium transition-colors",
                  mainTab === k
                    ? "bg-blue-600 text-white"
                    : "bg-slate-950 text-slate-300 hover:bg-slate-800",
                )}
              >
                {lbl}
              </button>
            ))}
          </div>

          {mainTab === "studio" && (
            <div className="flex rounded-lg overflow-hidden border border-slate-700 bg-slate-950">
              {(
                [
                  ["tree", "Дерево + Стол", FolderTree],
                  ["spreadsheet", "Сквозная таблица МК", Table2],
                  ["matrix", "Матрица оснащённости", Layers],
                ] as const
              ).map(([m, lbl, Icon]) => (
                <button
                  key={m}
                  type="button"
                  onClick={() => setRouteView(m)}
                  className={clsx(
                    "inline-flex items-center gap-1.5 px-2.5 py-1 text-[11px] font-medium",
                    routeView === m ? "bg-slate-800 text-white" : "text-slate-400 hover:text-slate-200",
                  )}
                >
                  <Icon className="w-3.5 h-3.5" />
                  <span>{lbl}</span>
                </button>
              ))}
            </div>
          )}
        </div>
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

      {/* TAB 1: STUDIO WORKSPACE (3 MODES) */}
      {mainTab === "studio" && routeView === "spreadsheet" && (
        <MasterRouteSpreadsheet
          operations={studio.operations}
          machines={machines}
          fixtures={fixtures}
          toolingLinks={studio.tooling_links}
          onPatchOp={handlePatchOp}
          onOpenOperation={(opId) => {
            setSelectedOpId(opId);
            setRouteView("tree");
          }}
        />
      )}

      {mainTab === "studio" && routeView === "matrix" && (
        <StudioProvisionMatrix
          operations={studio.operations}
          toolingLinks={studio.tooling_links}
          onOrderDeficit={handleSendDeficitToProcurement}
        />
      )}

      {mainTab === "studio" && routeView === "tree" && (
        <div className="grid grid-cols-1 lg:grid-cols-12 gap-4">
          {/* LEFT PANE: HIERARCHICAL DRAG-AND-DROP ROUTE TREE */}
          <div className="lg:col-span-4 space-y-3">
            <div className="bg-slate-900 border border-slate-800 rounded-xl p-3 space-y-2.5">
              <div className="flex items-center justify-between">
                <span className="text-xs font-semibold uppercase tracking-wider text-slate-400">
                  Дерево ТП (перетащите ≡)
                </span>
                <button
                  type="button"
                  onClick={() => setShowAddOpMenu((v) => !v)}
                  className="inline-flex items-center gap-1 px-2.5 py-1 bg-emerald-600 hover:bg-emerald-500 text-white rounded text-xs font-medium"
                >
                  <Plus className="w-3.5 h-3.5" />
                  Операция
                </button>
              </div>

              {showAddOpMenu && (
                <div className="bg-slate-950 border border-slate-700 rounded-lg p-2 grid grid-cols-2 gap-1.5">
                  {QUICK_OP_PRESETS.map((p) => (
                    <button
                      key={p.name}
                      type="button"
                      onClick={() => handleAddOperation(p)}
                      className="text-left px-2 py-1.5 rounded bg-slate-900 hover:bg-slate-800 text-xs text-slate-200 border border-slate-800"
                    >
                      <span className="font-mono text-[10px] text-blue-400 mr-1">{p.gost}</span>
                      {p.name}
                    </button>
                  ))}
                </div>
              )}

              <DndContext sensors={sensors} collisionDetection={closestCenter} onDragEnd={handleDragEndOps}>
                <SortableContext
                  items={studio.operations.map((o) => o.id)}
                  strategy={verticalListSortingStrategy}
                >
                  <div className="space-y-1.5">
                    {studio.operations.map((op) => {
                      const opLinks = studio.tooling_links.filter((l) => l.operation_id === op.id);
                      return (
                        <SortableOpNode
                          key={op.id}
                          op={op}
                          selected={selectedOp?.id === op.id}
                          trCount={studio.transitions.filter((t) => t.operation_id === op.id).length}
                          toolCount={opLinks.filter((l) => l.role !== "measuring").length}
                          kipCount={opLinks.filter((l) => l.role === "measuring").length}
                          onSelect={() => setSelectedOpId(op.id)}
                          onDelete={() => handleDeleteOp(op.id)}
                        />
                      );
                    })}
                  </div>
                </SortableContext>
              </DndContext>
            </div>

            {/* BOM 100% Coverage Tree */}
            {studio.bom_coverage.has_bom && (
              <div className="bg-slate-900 border border-slate-800 rounded-xl p-3 space-y-2">
                <div className="flex items-center justify-between text-xs">
                  <span className="font-semibold text-slate-200">Входимость КД (BOM)</span>
                  <span
                    className={clsx(
                      "font-mono font-bold px-2 py-0.5 rounded",
                      studio.bom_coverage.is_complete
                        ? "bg-emerald-500/20 text-emerald-300"
                        : "bg-amber-500/20 text-amber-300",
                    )}
                  >
                    {studio.bom_coverage.coverage_pct}%
                  </span>
                </div>
                <div className="space-y-1 max-h-56 overflow-y-auto">
                  {studio.bom_coverage.items.map((bi) => (
                    <div
                      key={bi.bom_line_id}
                      className="flex items-center justify-between gap-2 text-xs py-1 border-b border-slate-800"
                    >
                      <span className="truncate text-slate-300">
                        <span className="font-mono text-slate-500 mr-1">{bi.position}.</span>
                        {bi.description}
                      </span>
                      {bi.status === "ok" ? (
                        <span className="text-emerald-400 font-mono shrink-0">
                          {bi.allocated_qty}/{bi.required_qty} ✓
                        </span>
                      ) : (
                        <button
                          type="button"
                          disabled={!selectedOp}
                          onClick={async () => {
                            if (!selectedOp) return;
                            await mutFetch(`/api/technology/operations/${selectedOp.id}/bom-allocations`, {
                              method: "POST",
                              headers: { "Content-Type": "application/json" },
                              body: JSON.stringify({
                                bom_line_id: bi.bom_line_id,
                                position_label: bi.position,
                                component_name: bi.description,
                                quantity_allocated: Math.max(1, bi.required_qty - bi.allocated_qty),
                              }),
                            });
                            await loadStudio();
                          }}
                          className="px-2 py-0.5 bg-amber-600/30 hover:bg-amber-600/50 text-amber-200 rounded text-[11px] shrink-0"
                        >
                          + В оп.
                        </button>
                      )}
                    </div>
                  ))}
                </div>
              </div>
            )}
          </div>

          {/* RIGHT PANE: STRUCTURED OPERATION WORKSPACE */}
          <div className="lg:col-span-8">
            {!selectedOp ? (
              <div className="bg-slate-900 border border-slate-800 rounded-xl p-10 text-center text-slate-400 text-xs">
                Выберите операцию в дереве слева или добавьте новую.
              </div>
            ) : (
              <div className="bg-slate-900 border border-slate-800 rounded-xl p-4 space-y-4 text-xs">
                {/* Inline Operation Header + ALWAYS-VISIBLE Machine & Fixture Binding */}
                <div className="grid grid-cols-1 sm:grid-cols-4 gap-2.5">
                  <label className="sm:col-span-2 block">
                    <span className="text-slate-400">Наименование операции</span>
                    <input
                      defaultValue={selectedOp.name}
                      key={`${selectedOp.id}-name`}
                      onBlur={(e) => {
                        if (e.target.value !== selectedOp.name) {
                          handlePatchOp(selectedOp.id, { name: e.target.value });
                        }
                      }}
                      className="mt-1 w-full bg-slate-950 border border-slate-700 text-white rounded-lg px-2.5 py-1.5"
                    />
                  </label>
                  <label className="block">
                    <span className="text-slate-400">Цех / Разряд</span>
                    <div className="mt-1 flex gap-1.5">
                      <input
                        defaultValue={selectedOp.department_code ?? "Ц02"}
                        key={`${selectedOp.id}-dept`}
                        onBlur={(e) => handlePatchOp(selectedOp.id, { department_code: e.target.value })}
                        className="w-1/2 bg-slate-950 border border-slate-700 text-white rounded-lg px-2 py-1.5 font-mono"
                      />
                      <input
                        type="number"
                        min={1}
                        max={6}
                        defaultValue={selectedOp.worker_grade ?? 4}
                        key={`${selectedOp.id}-gr`}
                        onBlur={(e) => handlePatchOp(selectedOp.id, { worker_grade: Number(e.target.value) })}
                        className="w-1/2 bg-slate-950 border border-slate-700 text-white rounded-lg px-2 py-1.5 font-mono"
                      />
                    </div>
                  </label>
                  <label className="block">
                    <span className="text-slate-400">То / Тв / Тпз (мин)</span>
                    <div className="mt-1 flex gap-1">
                      <input
                        type="number"
                        step="0.5"
                        defaultValue={selectedOp.to_minutes ?? 0}
                        key={`${selectedOp.id}-to`}
                        onBlur={(e) => handlePatchOp(selectedOp.id, { to_minutes: Number(e.target.value) })}
                        className="w-1/3 bg-slate-950 border border-slate-700 text-white rounded-lg px-1.5 py-1.5 font-mono"
                      />
                      <input
                        type="number"
                        step="0.5"
                        defaultValue={selectedOp.tv_minutes ?? 0}
                        key={`${selectedOp.id}-tv`}
                        onBlur={(e) => handlePatchOp(selectedOp.id, { tv_minutes: Number(e.target.value) })}
                        className="w-1/3 bg-slate-950 border border-slate-700 text-white rounded-lg px-1.5 py-1.5 font-mono"
                      />
                      <input
                        type="number"
                        step="1"
                        defaultValue={selectedOp.tpz_minutes ?? 0}
                        key={`${selectedOp.id}-tpz`}
                        onBlur={(e) => handlePatchOp(selectedOp.id, { tpz_minutes: Number(e.target.value) })}
                        className="w-1/3 bg-slate-950 border border-slate-700 text-white rounded-lg px-1.5 py-1.5 font-mono"
                      />
                    </div>
                  </label>
                </div>

                {/* ALWAYS-VISIBLE EQUIPMENT + FIXTURE + SETUPS BAR */}
                <div className="bg-slate-950/70 border border-slate-800 rounded-xl p-3 space-y-2.5">
                  <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
                    <label className="block">
                      <span className="text-slate-400 inline-flex items-center gap-1">
                        <Factory className="w-3 h-3 text-blue-400" />
                        Назначенный станок / пост (/equipment)
                      </span>
                      <select
                        aria-label="Назначенный станок операции"
                        value={selectedOp.machine_resource_id ?? ""}
                        onChange={(e) =>
                          handlePatchOp(selectedOp.id, { machine_resource_id: e.target.value || null })
                        }
                        className="mt-1 w-full bg-slate-900 border border-slate-700 text-white rounded-lg px-2.5 py-1.5"
                      >
                        <option value="">— Не выбран —</option>
                        {machines.map((m) => (
                          <option key={m.id} value={m.id}>
                            {m.code ? `[${m.code}] ` : ""}
                            {m.name} ({m.hourly_rate_rub ?? 1800} ₽/ч)
                          </option>
                        ))}
                      </select>
                    </label>
                    <label className="block">
                      <span className="text-slate-400 inline-flex items-center gap-1">
                        <Wrench className="w-3 h-3 text-violet-400" />
                        Станочная / сборочная оснастка (ГОСТ 21495)
                      </span>
                      <select
                        aria-label="Назначенная оснастка операции"
                        value={selectedOp.fixture_resource_id ?? ""}
                        onChange={(e) =>
                          handlePatchOp(selectedOp.id, { fixture_resource_id: e.target.value || null })
                        }
                        className="mt-1 w-full bg-slate-900 border border-slate-700 text-white rounded-lg px-2.5 py-1.5"
                      >
                        <option value="">— Не выбрана —</option>
                        {fixtures.map((fx) => (
                          <option key={fx.id} value={fx.id}>
                            {fx.code ? `[${fx.code}] ` : ""}
                            {fx.name}
                          </option>
                        ))}
                      </select>
                    </label>
                  </div>

                  {/* Setups inline strip */}
                  <div className="flex flex-wrap items-center justify-between gap-2 pt-2 border-t border-slate-800/80">
                    <div className="flex flex-wrap items-center gap-1.5">
                      <span className="text-[11px] text-slate-400">Уставы (ГОСТ 21495):</span>
                      {opSetups.map((st) => (
                        <span
                          key={st.id}
                          className="inline-flex items-center gap-1 px-2 py-0.5 rounded bg-slate-900 border border-slate-700 text-[11px] text-slate-200"
                        >
                          <b className="text-blue-400">Уст. {st.setup_code}</b> ({st.deprived_dof_scheme || "3-2-1"})
                          <button
                            type="button"
                            onClick={async () => {
                              await mutFetch(`/api/technology/setups/${st.id}`, { method: "DELETE" });
                              await loadStudio();
                            }}
                            className="text-slate-500 hover:text-red-400 ml-0.5"
                          >
                            ×
                          </button>
                        </span>
                      ))}
                    </div>
                    <button
                      type="button"
                      onClick={handleAddSetup}
                      className="text-[11px] text-blue-400 hover:text-blue-300 font-medium"
                    >
                      + Добавить установ
                    </button>
                  </div>
                </div>

                {/* Operation Sub-Tabs */}
                <div className="flex flex-wrap gap-1 border-b border-slate-800 pb-2">
                  {(
                    [
                      ["transitions", `Таблица переходов (${opTransitions.length})`],
                      ["resources", `Инструмент, сборки и КИП (${opTooling.length})`],
                      ["bom_aux", `Комплектующие и ВМ (${opBomAllocs.length + opAux.length})`],
                      ["sketch_cnc", `Эскиз КЭ и ЧПУ (${opSketches.length + opCnc.length})`],
                      ["coop", "Кооперация и ОТК"],
                    ] as const
                  ).map(([k, lbl]) => (
                    <button
                      key={k}
                      type="button"
                      onClick={() => setOpSubTab(k)}
                      className={clsx(
                        "px-3 py-1.5 rounded-lg text-xs font-medium transition-colors",
                        opSubTab === k
                          ? "bg-slate-800 text-white"
                          : "text-slate-400 hover:text-slate-200",
                      )}
                    >
                      {lbl}
                    </button>
                  ))}
                </div>

                {/* SUB-TAB 1: STRUCTURED TRANSITIONS TABLE (ОК) */}
                {opSubTab === "transitions" && (
                  <div className="space-y-3">
                    <div className="overflow-x-auto border border-slate-800 rounded-lg">
                      <table className="w-full text-left border-collapse text-xs">
                        <thead className="bg-slate-950 text-slate-400 border-b border-slate-800 text-[11px]">
                          <tr>
                            <th className="px-2.5 py-2">№</th>
                            <th className="px-2.5 py-2 min-w-[220px]">Содержание перехода (ГОСТ 3.1702 / 3.1707)</th>
                            <th className="px-2.5 py-2 min-w-[140px]">Опер. размер</th>
                            <th className="px-2.5 py-2 min-w-[150px]">Инструмент / Режимы</th>
                            <th className="px-2.5 py-2">То, м</th>
                            <th className="px-2.5 py-2" />
                          </tr>
                        </thead>
                        <tbody className="divide-y divide-slate-800/70">
                          {opTransitions.map((tr) => {
                            const modes = tr.cutting_or_process_modes ?? {};
                            return (
                              <tr key={tr.id} className="hover:bg-slate-800/30">
                                <td className="px-2.5 py-2 font-mono text-blue-400 font-semibold">
                                  {tr.transition_no}
                                </td>
                                <td className="px-2.5 py-2">
                                  <input
                                    defaultValue={tr.text}
                                    key={`${tr.id}-txt-${tr.text}`}
                                    onBlur={(e) => {
                                      if (e.target.value !== tr.text) {
                                        handlePatchTransition(tr.id, { text: e.target.value });
                                      }
                                    }}
                                    className="w-full bg-transparent hover:bg-slate-950 focus:bg-slate-950 border border-transparent focus:border-blue-500 rounded px-1.5 py-1 text-slate-100"
                                  />
                                </td>
                                <td className="px-2.5 py-2">
                                  <input
                                    defaultValue={tr.operational_dimension_text ?? ""}
                                    key={`${tr.id}-dim-${tr.operational_dimension_text}`}
                                    placeholder="Ø40 h6; Ra 0.8"
                                    onBlur={(e) =>
                                      handlePatchTransition(tr.id, {
                                        operational_dimension_text: e.target.value || null,
                                      })
                                    }
                                    className="w-full bg-transparent hover:bg-slate-950 focus:bg-slate-950 border border-transparent focus:border-blue-500 rounded px-1.5 py-1 font-mono text-emerald-300"
                                  />
                                </td>
                                <td className="px-2.5 py-2 space-y-1">
                                  <select
                                    value={tr.tooling_item_id ?? ""}
                                    onChange={(e) =>
                                      handlePatchTransition(tr.id, {
                                        tooling_item_id: e.target.value || null,
                                      })
                                    }
                                    className="w-full bg-slate-950 border border-slate-700 text-slate-200 rounded px-1.5 py-1 text-[11px]"
                                  >
                                    <option value="">— Инструмент —</option>
                                    {toolingCatalog.map((t) => (
                                      <option key={t.id} value={t.id}>
                                        {t.iso_code || t.name}
                                      </option>
                                    ))}
                                  </select>
                                  {Boolean(modes.vc || modes.n) && (
                                    <div className="font-mono text-[10px] text-slate-400">
                                      Vc={String(modes.vc ?? "—")} • n={String(modes.n ?? "—")} • S={String(modes.f ?? "—")}
                                    </div>
                                  )}
                                </td>
                                <td className="px-2.5 py-2">
                                  <input
                                    type="number"
                                    step="0.1"
                                    defaultValue={tr.to_minutes ?? 0}
                                    key={`${tr.id}-to-${tr.to_minutes}`}
                                    onBlur={(e) =>
                                      handlePatchTransition(tr.id, {
                                        to_minutes: Number(e.target.value) || 0,
                                      })
                                    }
                                    className="w-14 bg-slate-950 border border-slate-700 text-slate-200 rounded px-1.5 py-1 font-mono"
                                  />
                                </td>
                                <td className="px-2.5 py-2">
                                  <button
                                    type="button"
                                    onClick={async () => {
                                      await mutFetch(`/api/technology/transitions/${tr.id}`, { method: "DELETE" });
                                      await loadStudio();
                                    }}
                                    className="text-slate-500 hover:text-red-400"
                                    aria-label="Удалить переход"
                                  >
                                    <Trash2 className="w-3.5 h-3.5" />
                                  </button>
                                </td>
                              </tr>
                            );
                          })}
                        </tbody>
                      </table>
                    </div>

                    {/* Add Transition Bar with Cutting Speed Calculator */}
                    <form onSubmit={handleAddTransition} className="bg-slate-950/70 border border-slate-800 rounded-xl p-3 space-y-2">
                      <div className="flex flex-wrap gap-1">
                        {GOST_VERB_CHIPS.map((chip) => (
                          <button
                            key={chip}
                            type="button"
                            onClick={() => setNewTrText(chip + " ")}
                            className="px-2 py-0.5 rounded bg-slate-900 hover:bg-slate-800 text-slate-300 text-[11px] border border-slate-800"
                          >
                            + {chip.slice(0, 24)}…
                          </button>
                        ))}
                      </div>
                      <input
                        value={newTrText}
                        onChange={(e) => setNewTrText(e.target.value)}
                        placeholder="Текст нового перехода (ГОСТ 3.1702 / 3.1707)..."
                        className="w-full bg-slate-900 border border-slate-700 text-white rounded-lg px-3 py-1.5"
                      />
                      <div className="grid grid-cols-2 sm:grid-cols-6 gap-2">
                        <input
                          value={newTrDim}
                          onChange={(e) => setNewTrDim(e.target.value)}
                          placeholder="Опер. размер (Ø40 h6)"
                          className="sm:col-span-2 bg-slate-900 border border-slate-700 text-white rounded-lg px-2.5 py-1.5 font-mono"
                        />
                        <select
                          value={newTrToolId}
                          onChange={(e) => setNewTrToolId(e.target.value)}
                          className="bg-slate-900 border border-slate-700 text-slate-200 rounded-lg px-2 py-1.5"
                        >
                          <option value="">Инструмент…</option>
                          {toolingCatalog.map((t) => (
                            <option key={t.id} value={t.id}>
                              {t.iso_code || t.name}
                            </option>
                          ))}
                        </select>
                        <input
                          value={newTrVc}
                          onChange={(e) => setNewTrVc(e.target.value)}
                          placeholder="Vc м/мин"
                          title="Скорость резания Vc (м/мин)"
                          className="bg-slate-900 border border-slate-700 text-white rounded-lg px-2 py-1.5 font-mono"
                        />
                        <input
                          value={newTrDia}
                          onChange={(e) => setNewTrDia(e.target.value)}
                          placeholder="ØD мм"
                          title="Диаметр для авторасчёта оборотов n = 1000·Vc / πD"
                          className="bg-slate-900 border border-slate-700 text-white rounded-lg px-2 py-1.5 font-mono"
                        />
                        <button
                          type="submit"
                          className="px-3 py-1.5 bg-blue-600 hover:bg-blue-500 text-white rounded-lg font-semibold"
                        >
                          + Переход
                        </button>
                      </div>
                    </form>
                  </div>
                )}

                {/* SUB-TAB 2: UNIFIED TOOLING, ASSEMBLIES & KIP TABLE (ВО) */}
                {opSubTab === "resources" && (
                  <div className="space-y-4">
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <span className="font-semibold text-white">
                        Оснащение операции (Режущий инструмент, сборки и КИП)
                      </span>
                      {deficitCount > 0 && (
                        <button
                          type="button"
                          onClick={handleSendDeficitToProcurement}
                          className="inline-flex items-center gap-1.5 px-3 py-1 bg-amber-600 hover:bg-amber-500 text-white rounded-lg font-semibold"
                        >
                          <ShoppingCart className="w-3.5 h-3.5" />
                          Заказать дефицит ({deficitCount})
                        </button>
                      )}
                    </div>

                    <div className="overflow-x-auto border border-slate-800 rounded-lg">
                      <table className="w-full text-left border-collapse">
                        <thead className="bg-slate-950 text-slate-400 border-b border-slate-800 text-[11px]">
                          <tr>
                            <th className="px-3 py-2">Роль</th>
                            <th className="px-3 py-2">Код ISO / ГОСТ</th>
                            <th className="px-3 py-2">Наименование</th>
                            <th className="px-3 py-2">Обеспечение</th>
                            <th className="px-3 py-2" />
                          </tr>
                        </thead>
                        <tbody className="divide-y divide-slate-800">
                          {opTooling.map((tl) => (
                            <tr key={tl.id}>
                              <td className="px-3 py-2">
                                <span
                                  className={clsx(
                                    "px-1.5 py-0.5 rounded text-[10px] font-medium",
                                    tl.role === "measuring"
                                      ? "bg-cyan-500/15 text-cyan-300"
                                      : "bg-blue-500/15 text-blue-300",
                                  )}
                                >
                                  {tl.role === "measuring" ? "КИП" : "Режущий"}
                                </span>
                              </td>
                              <td className="px-3 py-2 font-mono text-blue-300">{tl.iso_or_gost_code || "—"}</td>
                              <td className="px-3 py-2 text-white font-medium">{tl.display_name}</td>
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
                              <td className="px-3 py-2 text-right">
                                <button
                                  type="button"
                                  onClick={async () => {
                                    await mutFetch(`/api/technology/tooling-links/${tl.id}`, { method: "DELETE" });
                                    await loadStudio();
                                  }}
                                  className="text-slate-500 hover:text-red-400"
                                  aria-label="Удалить позицию оснащения"
                                >
                                  <Trash2 className="w-3.5 h-3.5" />
                                </button>
                              </td>
                            </tr>
                          ))}
                          {opTooling.length === 0 && (
                            <tr>
                              <td colSpan={5} className="px-3 py-5 text-center text-slate-500">
                                Инструмент и КИП пока не назначены. Выберите ниже или нажмите «Автоподбор парка».
                              </td>
                            </tr>
                          )}
                        </tbody>
                      </table>
                    </div>

                    {/* Tabbed Smart Picker */}
                    <div className="bg-slate-950/70 border border-slate-800 rounded-xl p-3 space-y-2.5">
                      <div className="flex flex-wrap items-center justify-between gap-2">
                        <div className="flex flex-wrap gap-1">
                          {(
                            [
                              ["in_stock", "Склад ЦИЗ"],
                              ["orderable", "Под заказ (/tooling)"],
                              ["assemblies", `Сборки (${assemblies.length})`],
                              ["kip", `КИП и оснастка (${kips.length + fixtures.length})`],
                            ] as const
                          ).map(([t, lbl]) => (
                            <button
                              key={t}
                              type="button"
                              onClick={() => setPickerTab(t)}
                              className={clsx(
                                "px-2.5 py-1 rounded-lg text-[11px] font-medium",
                                pickerTab === t ? "bg-blue-600 text-white" : "bg-slate-900 text-slate-400 hover:text-slate-200",
                              )}
                            >
                              {lbl}
                            </button>
                          ))}
                        </div>
                        <input
                          value={toolSearch}
                          onChange={(e) => setToolSearch(e.target.value)}
                          placeholder="Фильтр..."
                          className="bg-slate-900 border border-slate-700 text-white rounded-lg px-2.5 py-1 text-xs"
                        />
                      </div>

                      <div className="max-h-44 overflow-y-auto divide-y divide-slate-800/70">
                        {(pickerTab === "in_stock" || pickerTab === "orderable") &&
                          filteredTools.slice(0, 15).map((t) => (
                            <div key={t.id} className="flex items-center justify-between gap-2 py-1.5 px-1">
                              <div className="min-w-0">
                                <div className="text-slate-200 font-medium truncate">{t.name}</div>
                                <div className="font-mono text-[10px] text-slate-400">
                                  {t.iso_code || "—"} •{" "}
                                  {t.availability_source === "in_stock" && t.stock_qty_cached > 0
                                    ? `ЦИЗ: ${t.stock_qty_cached} шт.`
                                    : `Под заказ (${t.unit_price_rub ? `${t.unit_price_rub} ₽` : "КП"})`}
                                </div>
                              </div>
                              <button
                                type="button"
                                onClick={() => handleAttachTool(t)}
                                className="px-2.5 py-1 bg-blue-600/25 hover:bg-blue-600/45 text-blue-200 rounded shrink-0"
                              >
                                + Добавить
                              </button>
                            </div>
                          ))}

                        {pickerTab === "assemblies" &&
                          assemblies.map((asm) => {
                            const match =
                              selectedOp.machine_taper &&
                              asm.machine_interface &&
                              selectedOp.machine_taper.toUpperCase() === asm.machine_interface.toUpperCase();
                            return (
                              <div key={asm.id} className="flex items-center justify-between gap-2 py-1.5 px-1">
                                <div className="min-w-0">
                                  <div className="text-slate-200 font-medium truncate">{asm.name}</div>
                                  <div className="font-mono text-[10px] text-slate-400">
                                    {asm.machine_interface || "—"} • L/D={asm.l_d_ratio?.toFixed(1) ?? "—"}{" "}
                                    {match && <span className="text-emerald-400 ml-1">✓ Совместим со станком</span>}
                                  </div>
                                </div>
                                <button
                                  type="button"
                                  onClick={() => handleAttachAssembly(asm)}
                                  className="px-2.5 py-1 bg-blue-600/25 hover:bg-blue-600/45 text-blue-200 rounded shrink-0"
                                >
                                  + Сборку
                                </button>
                              </div>
                            );
                          })}

                        {pickerTab === "kip" &&
                          [...kips, ...fixtures].map((r) => (
                            <div key={r.id} className="flex items-center justify-between gap-2 py-1.5 px-1">
                              <div className="min-w-0">
                                <div className="text-slate-200 font-medium truncate">{r.name}</div>
                                <div className="font-mono text-[10px] text-slate-400">
                                  {r.resource_type === "measuring_tool" ? "КИП" : "Оснастка"} • {r.code || "—"}
                                  {r.calibration_alert === "expired" && (
                                    <span className="text-red-400 ml-1">⚠ Поверка просрочена</span>
                                  )}
                                </div>
                              </div>
                              <button
                                type="button"
                                onClick={() => handleAttachKipOrFixture(r)}
                                className="px-2.5 py-1 bg-cyan-600/25 hover:bg-cyan-600/45 text-cyan-200 rounded shrink-0"
                              >
                                + Назначить
                              </button>
                            </div>
                          ))}
                      </div>

                      <form onSubmit={handleAttachCustomOrderTool} className="flex flex-wrap gap-2 pt-2 border-t border-slate-800">
                        <input
                          value={customToolName}
                          onChange={(e) => setCustomToolName(e.target.value)}
                          placeholder="Вписать специнструмент под заказ..."
                          className="flex-1 bg-slate-900 border border-slate-700 text-white rounded-lg px-2.5 py-1.5"
                        />
                        <input
                          value={customToolIso}
                          onChange={(e) => setCustomToolIso(e.target.value)}
                          placeholder="ISO-код"
                          className="w-28 bg-slate-900 border border-slate-700 text-white rounded-lg px-2.5 py-1.5 font-mono"
                        />
                        <button type="submit" className="px-3 py-1.5 bg-amber-600 hover:bg-amber-500 text-white rounded-lg font-medium">
                          + Под заказ
                        </button>
                      </form>
                    </div>
                  </div>
                )}

                {/* SUB-TAB 3: BOM & AUX */}
                {opSubTab === "bom_aux" && (
                  <div className="space-y-4">
                    {opBomAllocs.length > 0 && (
                      <div className="border border-slate-800 rounded-lg overflow-hidden">
                        <div className="px-3 py-2 bg-slate-950 font-semibold text-slate-300">
                          Комплектующие сборки на операции (КК)
                        </div>
                        <div className="divide-y divide-slate-800">
                          {opBomAllocs.map((a) => (
                            <div key={a.id} className="px-3 py-2 flex items-center justify-between gap-2">
                              <span>
                                <span className="font-mono text-slate-500 mr-1.5">Поз.{a.position_label}</span>
                                {a.component_name} ({a.quantity_allocated} {a.unit})
                              </span>
                              <div className="flex items-center gap-2 shrink-0">
                                {a.fastening_torque_nm && (
                                  <span className="font-mono text-amber-300">Mзат = {a.fastening_torque_nm} Н·м</span>
                                )}
                                <button
                                  type="button"
                                  aria-label="Удалить комплектующее"
                                  onClick={async () => {
                                    await mutFetch(`/api/technology/bom-allocations/${a.id}`, { method: "DELETE" });
                                    await loadStudio();
                                  }}
                                  className="text-slate-500 hover:text-red-400"
                                >
                                  <Trash2 className="w-3.5 h-3.5" />
                                </button>
                              </div>
                            </div>
                          ))}
                        </div>
                      </div>
                    )}

                    <div className="space-y-2">
                      <div className="font-semibold text-white">Вспомогательные материалы (СОЖ, проволока, газ, ЛКП)</div>
                      {opAux.map((m) => (
                        <div key={m.id} className="flex items-center justify-between gap-2 bg-slate-950/70 rounded-lg p-2.5 border border-slate-800">
                          <span>
                            {m.name} {m.gost_or_brand ? `(${m.gost_or_brand})` : ""}
                          </span>
                          <div className="flex items-center gap-2 shrink-0">
                            <span className="font-mono text-slate-300">
                              {m.norm_qty_per_unit} {m.unit}/шт.
                            </span>
                            <button
                              type="button"
                              aria-label="Удалить вспомогательный материал"
                              onClick={async () => {
                                await mutFetch(`/api/technology/aux-materials/${m.id}`, { method: "DELETE" });
                                await loadStudio();
                              }}
                              className="text-slate-500 hover:text-red-400"
                            >
                              <Trash2 className="w-3.5 h-3.5" />
                            </button>
                          </div>
                        </div>
                      ))}
                      <form
                        onSubmit={async (e) => {
                          e.preventDefault();
                          if (!auxName.trim()) return;
                          await mutFetch(`/api/technology/operations/${selectedOp.id}/aux-materials`, {
                            method: "POST",
                            headers: { "Content-Type": "application/json" },
                            body: JSON.stringify({ name: auxName.trim(), norm_qty_per_unit: Number(auxQty) || 0.1, unit: auxUnit }),
                          });
                          setAuxName("");
                          await loadStudio();
                        }}
                        className="flex flex-wrap gap-2"
                      >
                        <input value={auxName} onChange={(e) => setAuxName(e.target.value)} placeholder="СОЖ / Проволока Св-08Г2С / Грунт..." className="flex-1 bg-slate-950 border border-slate-700 text-white rounded-lg px-2.5 py-1.5" />
                        <input value={auxQty} onChange={(e) => setAuxQty(e.target.value)} className="w-20 bg-slate-950 border border-slate-700 text-white rounded-lg px-2 py-1.5 font-mono" />
                        <input value={auxUnit} onChange={(e) => setAuxUnit(e.target.value)} className="w-16 bg-slate-950 border border-slate-700 text-white rounded-lg px-2 py-1.5" />
                        <button type="submit" className="px-3 py-1.5 bg-blue-600 hover:bg-blue-500 text-white rounded-lg font-medium">
                          + ВМ
                        </button>
                      </form>
                    </div>
                  </div>
                )}

                {/* SUB-TAB 4: SKETCH & CNC */}
                {opSubTab === "sketch_cnc" && (
                  <div className="space-y-4">
                    <OperationSketchCanvas
                      operationLabel={`${selectedOp.operation_code || selectedOp.sequence_no} ${selectedOp.name}`}
                      initialMarkers={
                        Array.isArray((opSketches[0]?.annotations_json as { markers?: SketchMarker[] } | null)?.markers)
                          ? ((opSketches[0]?.annotations_json as { markers?: SketchMarker[] }).markers ?? [])
                          : []
                      }
                      onSave={async (title, markers, svg) => {
                        await mutFetch(`/api/technology/operations/${selectedOp.id}/sketches`, {
                          method: "POST",
                          headers: { "Content-Type": "application/json" },
                          body: JSON.stringify({
                            title,
                            annotations_json: { markers },
                            rendered_svg: svg,
                          }),
                        });
                        await loadStudio();
                      }}
                    />
                    <div className="bg-slate-950/70 border border-slate-800 rounded-xl p-3 space-y-2.5">
                      <div className="font-semibold text-white">Управляющие программы ЧПУ ({opCnc.length})</div>
                      {opCnc.map((cp) => (
                        <div key={cp.id} className="bg-slate-900 border border-slate-800 rounded-lg p-2.5">
                          <div className="font-mono text-blue-300 font-semibold">
                            {cp.program_number} ({cp.cnc_controller})
                          </div>
                          {cp.gcode_preview && (
                            <pre className="mt-1 text-[11px] font-mono text-slate-400 overflow-x-auto">
                              {cp.gcode_preview}
                            </pre>
                          )}
                        </div>
                      ))}
                      <form
                        onSubmit={async (e) => {
                          e.preventDefault();
                          await mutFetch(`/api/technology/operations/${selectedOp.id}/cnc-programs`, {
                            method: "POST",
                            headers: { "Content-Type": "application/json" },
                            body: JSON.stringify({ program_number: cncNumber, cnc_controller: cncCtrl, gcode_preview: cncCode }),
                          });
                          await loadStudio();
                        }}
                        className="space-y-2"
                      >
                        <div className="grid grid-cols-2 gap-2">
                          <input value={cncNumber} onChange={(e) => setCncNumber(e.target.value)} className="bg-slate-900 border border-slate-700 text-white rounded-lg px-2.5 py-1.5 font-mono" />
                          <input value={cncCtrl} onChange={(e) => setCncCtrl(e.target.value)} className="bg-slate-900 border border-slate-700 text-white rounded-lg px-2.5 py-1.5" />
                        </div>
                        <textarea rows={3} value={cncCode} onChange={(e) => setCncCode(e.target.value)} className="w-full bg-slate-900 border border-slate-700 text-emerald-300 rounded-lg px-2.5 py-1.5 font-mono" />
                        <button type="submit" className="px-3 py-1.5 bg-blue-600 hover:bg-blue-500 text-white rounded-lg font-medium">
                          + Привязать УП ЧПУ
                        </button>
                      </form>
                    </div>
                  </div>
                )}

                {/* SUB-TAB 5: SUBCONTRACTING & QC */}
                {opSubTab === "coop" && (
                  <div className="space-y-3">
                    <label className="inline-flex items-center gap-2 text-slate-200">
                      <input
                        type="checkbox"
                        checked={selectedOp.is_subcontracted}
                        onChange={(e) => handlePatchOp(selectedOp.id, { is_subcontracted: e.target.checked })}
                      />
                      Операция выполняется на стороне (кооперация / субподряд)
                    </label>
                    {selectedOp.is_subcontracted && (
                      <div className="grid grid-cols-1 sm:grid-cols-3 gap-2.5">
                        <input
                          defaultValue={selectedOp.subcontractor_name ?? ""}
                          key={`${selectedOp.id}-subname`}
                          placeholder="Подрядчик"
                          onBlur={(e) => handlePatchOp(selectedOp.id, { subcontractor_name: e.target.value })}
                          className="bg-slate-950 border border-slate-700 text-white rounded-lg px-2.5 py-1.5"
                        />
                        <input
                          type="number"
                          defaultValue={selectedOp.subcontract_cost_rub ?? 0}
                          key={`${selectedOp.id}-subcost`}
                          placeholder="Цена, ₽/шт."
                          onBlur={(e) => handlePatchOp(selectedOp.id, { subcontract_cost_rub: Number(e.target.value) })}
                          className="bg-slate-950 border border-slate-700 text-white rounded-lg px-2.5 py-1.5 font-mono"
                        />
                        <input
                          type="number"
                          defaultValue={selectedOp.subcontract_lead_days ?? 5}
                          key={`${selectedOp.id}-sublead`}
                          placeholder="Срок, дн."
                          onBlur={(e) => handlePatchOp(selectedOp.id, { subcontract_lead_days: Number(e.target.value) })}
                          className="bg-slate-950 border border-slate-700 text-white rounded-lg px-2.5 py-1.5 font-mono"
                        />
                      </div>
                    )}
                    <label className="block">
                      <span className="text-slate-400">Требования контроля качества (ОТК)</span>
                      <textarea
                        rows={2}
                        defaultValue={selectedOp.control_requirements ?? ""}
                        key={`${selectedOp.id}-qc`}
                        onBlur={(e) => handlePatchOp(selectedOp.id, { control_requirements: e.target.value })}
                        className="mt-1 w-full bg-slate-950 border border-slate-700 text-white rounded-lg px-2.5 py-1.5"
                      />
                    </label>
                  </div>
                )}
              </div>
            )}
          </div>
        </div>
      )}

      {/* TAB 1.5: FULL CNC PROGRAMS STUDIO */}
      {mainTab === "cnc" && (
        <CncStudioPanel
          planId={studio.plan.id}
          operations={studio.operations}
          programs={studio.cnc_programs}
          onReload={loadStudio}
        />
      )}

      {/* TAB 2: ALLOWANCES WITH 1-CLICK TRANSFER TO TRANSITIONS */}
      {mainTab === "allowances" && (
        <div className="bg-slate-900 border border-slate-800 rounded-xl p-5 space-y-4 text-xs">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div>
              <h2 className="text-sm font-semibold text-white inline-flex items-center gap-1.5">
                <Calculator className="w-4 h-4 text-blue-400" />
                Калькулятор межоперационных припусков и операционных размеров
              </h2>
            </div>
            {alResult && selectedOp && (
              <button
                type="button"
                onClick={handleApplyAllowancesToTransitions}
                className="inline-flex items-center gap-1.5 px-3 py-1.5 bg-emerald-600 hover:bg-emerald-500 text-white rounded-lg font-semibold"
              >
                <Check className="w-3.5 h-3.5" />
                Перенести в переходы оп. {selectedOp.operation_code || selectedOp.sequence_no}
              </button>
            )}
          </div>

          <form onSubmit={handleCalcAllowances} className="grid grid-cols-2 sm:grid-cols-6 gap-2.5">
            <select value={alType} onChange={(e) => setAlType(e.target.value)} className="bg-slate-950 border border-slate-700 text-white rounded-lg px-2.5 py-2">
              <option value="external_cylinder">Вал / нар. цилиндр</option>
              <option value="internal_bore">Отверстие</option>
              <option value="plane">Плоскость</option>
            </select>
            <input value={alNom} onChange={(e) => setAlNom(e.target.value)} placeholder="Номинал, мм" className="bg-slate-950 border border-slate-700 text-white rounded-lg px-2.5 py-2 font-mono" />
            <input value={alTol} onChange={(e) => setAlTol(e.target.value)} placeholder="Допуск (h6)" className="bg-slate-950 border border-slate-700 text-white rounded-lg px-2.5 py-2 font-mono" />
            <input value={alRa} onChange={(e) => setAlRa(e.target.value)} placeholder="Ra" className="bg-slate-950 border border-slate-700 text-white rounded-lg px-2.5 py-2 font-mono" />
            <label className="flex items-center gap-1.5 text-slate-200 px-2">
              <input type="checkbox" checked={alHeat} onChange={(e) => setAlHeat(e.target.checked)} />
              Закалка
            </label>
            <button type="submit" className="bg-blue-600 hover:bg-blue-500 text-white rounded-lg font-semibold py-2">
              Рассчитать
            </button>
          </form>

          {alResult && (
            <div className="overflow-x-auto border border-slate-800 rounded-lg">
              <table className="w-full text-left">
                <thead className="bg-slate-950 text-slate-400 border-b border-slate-800">
                  <tr>
                    <th className="px-3 py-2">Этап обработки</th>
                    <th className="px-3 py-2">Операционный размер</th>
                    <th className="px-3 py-2">Припуск z, мм</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-slate-800">
                  {alResult.stages.map((s, i) => (
                    <tr key={i}>
                      <td className="px-3 py-2 text-white font-medium">{s.stage}</td>
                      <td className="px-3 py-2 font-mono text-emerald-300">{s.dim_text}</td>
                      <td className="px-3 py-2 font-mono text-slate-300">{s.allowance_mm}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </div>
      )}

      {/* TAB 3: COSTING */}
      {mainTab === "cost" && (
        <CostBreakdownPanel
          cost={studio.plan.cost_summary}
          onRecalculate={handleRecalcCost}
          loading={busyCost}
        />
      )}

      {/* TAB 4: EXTENDED NORMCONTROL */}
      {mainTab === "normcontrol" && (
        <div className="bg-slate-900 border border-slate-800 rounded-xl p-5 space-y-4 text-xs">
          <div className="flex flex-wrap items-center justify-between gap-3">
            <div className="inline-flex items-center gap-2 text-sm font-semibold text-white">
              <ShieldCheck className="w-4 h-4 text-emerald-400" />
              Расширенный нормоконтроль ГОСТ ЕСТД (BOM 100%, поверка КИП, кооперация, инструмент)
            </div>
            <button
              type="button"
              onClick={handleExtendedNormcontrol}
              className="px-4 py-2 bg-blue-600 hover:bg-blue-500 text-white rounded-lg font-semibold"
            >
              Запустить проверку НК
            </button>
          </div>
          {ncResult && (
            <div className="space-y-2">
              <div
                className={clsx(
                  "px-3.5 py-2 rounded-lg font-semibold",
                  ncResult.status === "passed"
                    ? "bg-emerald-500/15 text-emerald-300"
                    : "bg-red-500/15 text-red-300",
                )}
              >
                Результат проверки: {ncResult.status === "passed" ? "Пройден без критических замечаний" : "Требуется доработка"} ({ncResult.findings.length})
              </div>
              {ncResult.findings.map((f, i) => (
                <div key={i} className="bg-slate-950 border border-slate-800 rounded-lg p-3">
                  <div className="font-mono text-blue-300">
                    [{f.severity.toUpperCase()}] {f.gost_code} — {f.check_code}
                  </div>
                  <div className="text-white mt-0.5">{f.message}</div>
                  {f.recommendation && <div className="text-slate-400 mt-0.5">→ {f.recommendation}</div>}
                </div>
              ))}
            </div>
          )}
        </div>
      )}

      {/* TAB 5: GOST EXPORT */}
      {mainTab === "export" && (
        <GostFormsExporter
          planId={studio.plan.id}
          productCode={studio.plan.product_code}
          version={studio.plan.version}
          normcontrolStatus={studio.plan.normcontrol_status ?? undefined}
        />
      )}

      {/* TAB 6: SHOP-FLOOR BATCHES WITH REAL ISO QR */}
      {mainTab === "batches" && (
        <div className="bg-slate-900 border border-slate-800 rounded-xl p-5 space-y-4 text-xs">
          <form onSubmit={handleReleaseBatch} className="flex flex-wrap items-end gap-3 pb-4 border-b border-slate-800">
            <label className="block">
              <span className="text-slate-400">Размер партии, шт.</span>
              <input type="number" min={1} value={batchQty} onChange={(e) => setBatchQty(e.target.value)} className="mt-1 w-28 bg-slate-950 border border-slate-700 text-white rounded-lg px-2.5 py-1.5 font-mono" />
            </label>
            <label className="block flex-1 min-w-[200px]">
              <span className="text-slate-400">№ производственного заказа</span>
              <input value={batchOrder} onChange={(e) => setBatchOrder(e.target.value)} placeholder="ЗАК-2026-042" className="mt-1 w-full bg-slate-950 border border-slate-700 text-white rounded-lg px-3 py-1.5" />
            </label>
            <button type="submit" className="inline-flex items-center gap-1.5 px-4 py-2 bg-blue-600 hover:bg-blue-500 text-white rounded-lg font-semibold">
              <QrCode className="w-3.5 h-3.5" />
              Выпустить партию МСЛ
            </button>
          </form>

          <div className="grid grid-cols-1 md:grid-cols-2 gap-3">
            {studio.batches.map((b) => {
              const sfPath = `/technology/shop-floor/${b.qr_token}`;
              const qrUrl = typeof window !== "undefined" ? `${window.location.origin}${sfPath}` : sfPath;
              return (
                <div key={b.id} className="bg-slate-950/70 border border-slate-800 rounded-xl p-4 flex items-center justify-between gap-4">
                  <div className="space-y-1.5 min-w-0">
                    <div className="font-mono text-sm font-bold text-white">{b.batch_number}</div>
                    <div className="text-slate-400">
                      Заказ: <span className="text-slate-200">{b.order_code || "—"}</span> • Партия:{" "}
                      <span className="font-mono text-white">{b.batch_qty} шт.</span>
                    </div>
                    <div className="font-mono text-emerald-300">
                      Годных: {b.good_qty_current} • Брак: {b.scrap_qty_total}
                    </div>
                    <div className="flex items-center gap-3 pt-1">
                      <Link
                        href={sfPath}
                        className="inline-flex items-center gap-1 text-blue-400 hover:text-blue-300 font-medium"
                      >
                        Открыть цеховой терминал →
                      </Link>
                      <button
                        type="button"
                        onClick={async () => {
                          if (!window.confirm(`Удалить партию МСЛ «${b.batch_number}»?`)) return;
                          await mutFetch(`/api/technology/batches/${b.id}`, { method: "DELETE" });
                          await loadStudio();
                        }}
                        className="inline-flex items-center gap-1 text-slate-500 hover:text-red-400"
                      >
                        <Trash2 className="w-3.5 h-3.5" />
                        Удалить
                      </button>
                    </div>
                  </div>
                  <QrCodeCanvas value={qrUrl} size={96} label={b.qr_token} />
                </div>
              );
            })}
            {studio.batches.length === 0 && (
              <div className="col-span-2 py-6 text-center text-slate-500">
                Партии в цех ещё не выпускались.
              </div>
            )}
          </div>
        </div>
      )}
    </div>
  );
}

export default function TechProcessStudioPage({
  params,
}: {
  params: Promise<{ id: string }>;
}) {
  const { id } = use(params);
  return (
    <Suspense fallback={<div className="p-8 text-center text-slate-400 text-xs">Загрузка Студии ТП...</div>}>
      <TechProcessStudioInner id={id} />
    </Suspense>
  );
}
