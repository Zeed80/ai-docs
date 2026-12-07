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
} from "@tanstack/react-table";
import {
  AlertTriangle,
  ArrowUpDown,
  ChevronDown,
  ChevronRight,
  Cpu,
  ExternalLink,
  Factory,
  Gauge,
  LayoutGrid,
  Link2,
  Plus,
  Ruler,
  Search,
  SlidersHorizontal,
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
  role: string;
}

interface EquipmentResource {
  id: string;
  resource_type: string;
  name: string;
  code: string | null;
  model: string | null;
  standard: string | null;
  location: string | null;
  status: string;
  notes: string | null;
  shop_code: string | null;
  section_code: string | null;
  workplace_code: string | null;
  inventory_number: string | null;
  hourly_rate_rub: number | null;
  tariff_grade_default: number | null;
  calibration_alert: string | null;
  usage_count?: number;
  used_in_plans?: UsedInPlanRef[];
  machine_passport?: {
    operation_types?: string[];
    spindle_taper?: string;
    turret_interface?: string;
    spindle_power_kw?: number;
    max_rpm?: number;
    axes_count?: number;
    cnc_system?: string;
    accuracy_class?: string;
    work_envelope_mm?: {
      x_mm?: number;
      y_mm?: number;
      z_mm?: number;
      max_d_mm?: number;
      max_l_mm?: number;
      max_weight_kg?: number;
    };
  } | null;
  fixture_passport?: {
    fixture_kind?: string;
    mounting_interface?: string;
    clamp_min_mm?: number;
    clamp_max_mm?: number;
    basing_scheme_gost21495?: string;
  } | null;
  metrology_passport?: {
    range_text?: string;
    resolution_mm?: number;
    accuracy_grade?: string;
    registry_number?: string;
    calibration_valid_until?: string;
  } | null;
}

interface ShopTariff {
  id: string;
  shop_code: string;
  shop_name: string;
  profession_code: string | null;
  profession_name: string;
  worker_grade: number;
  hourly_wage_rub: number;
  overhead_multiplier: number;
  social_tax_multiplier: number;
  effective_hour_cost_rub: number;
}

interface MatchCandidate {
  resource_id: string;
  code: string | null;
  name: string;
  shop_code: string | null;
  hourly_rate_rub: number | null;
  fits: boolean;
  reasons: string[];
}

type ViewMode = "table" | "cards" | "tariffs" | "matcher";
type GroupMode = "shop_code" | "resource_type" | "none";

const TYPE_META: Record<string, { label: string; short: string; cls: string }> = {
  machine: { label: "Станки и ОЦ", short: "Станок", cls: "bg-blue-500/15 text-blue-300 border-blue-500/30" },
  fixture: { label: "Оснастка (ГОСТ 21495)", short: "Оснастка", cls: "bg-violet-500/15 text-violet-300 border-violet-500/30" },
  measuring_tool: { label: "КИП и калибры", short: "КИП", cls: "bg-cyan-500/15 text-cyan-300 border-cyan-500/30" },
  workplace: { label: "Рабочие посты", short: "Пост", cls: "bg-amber-500/15 text-amber-300 border-amber-500/30" },
};

const STATUS_BADGE: Record<string, { label: string; cls: string }> = {
  active: { label: "В строю", cls: "bg-emerald-500/15 text-emerald-300 border-emerald-500/30" },
  maintenance: { label: "ППР / ТО", cls: "bg-amber-500/15 text-amber-300 border-amber-500/30" },
  repair: { label: "Ремонт", cls: "bg-red-500/15 text-red-300 border-red-500/30" },
  retired: { label: "Списан", cls: "bg-slate-700/40 text-slate-400 border-slate-600/40" },
};

const OP_TYPE_LABELS: Record<string, string> = {
  turning: "Токарная",
  milling: "Фрезерная",
  drilling: "Сверлильная",
  grinding: "Шлифовальная",
  laser_cutting: "Лазерная",
  bending: "Гибка",
  welding: "Сварка",
  blank_preparation: "Заготовительная",
  assembly: "Сборка",
  quality_control: "ОТК",
};

const CALIB_BADGE: Record<string, { label: string; cls: string }> = {
  ok: { label: "Поверен", cls: "bg-emerald-500/15 text-emerald-300" },
  expiring_soon: { label: "Поверка <30д", cls: "bg-amber-500/15 text-amber-300" },
  expired: { label: "Просрочен!", cls: "bg-red-500/20 text-red-300" },
};

const columnHelper = createColumnHelper<EquipmentResource>();

function formatSpecs(item: EquipmentResource): string {
  if (item.resource_type === "machine" && item.machine_passport) {
    const mp = item.machine_passport;
    const parts: string[] = [];
    const env = mp.work_envelope_mm;
    if (env?.x_mm) parts.push(`${env.x_mm}×${env.y_mm ?? "?"}×${env.z_mm ?? "?"} мм`);
    else if (env?.max_d_mm) parts.push(`Ø${env.max_d_mm}×${env.max_l_mm ?? "?"} мм`);
    if (mp.spindle_taper || mp.turret_interface) parts.push(mp.spindle_taper || mp.turret_interface || "");
    if (mp.spindle_power_kw) parts.push(`${mp.spindle_power_kw} кВт`);
    if (mp.cnc_system) parts.push(mp.cnc_system);
    return parts.filter(Boolean).join(" • ") || "—";
  }
  if (item.resource_type === "fixture" && item.fixture_passport) {
    return (
      [item.fixture_passport.basing_scheme_gost21495, item.fixture_passport.mounting_interface]
        .filter(Boolean)
        .join(" • ") || "—"
    );
  }
  if (item.resource_type === "measuring_tool" && item.metrology_passport) {
    return (
      [
        item.metrology_passport.range_text,
        item.metrology_passport.calibration_valid_until
          ? `до ${item.metrology_passport.calibration_valid_until}`
          : null,
      ]
        .filter(Boolean)
        .join(" • ") || "—"
    );
  }
  return item.location || "—";
}

export default function EquipmentPage() {
  const [items, setItems] = useState<EquipmentResource[]>([]);
  const [tariffs, setTariffs] = useState<ShopTariff[]>([]);
  const [summary, setSummary] = useState({
    machines_active: 0,
    machines_down: 0,
    fixtures_count: 0,
    kip_alerts: 0,
    bound_in_tp_count: 0,
  });
  const [loading, setLoading] = useState(true);
  const [seeding, setSeeding] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  // Filters, Grouping & View
  const [viewMode, setViewMode] = useState<ViewMode>("table");
  const [typeFilter, setTypeFilter] = useState<string>("");
  const [shopFilter, setShopFilter] = useState<string>("");
  const [statusFilter, setStatusFilter] = useState<string>("");
  const [search, setSearch] = useState("");
  const [groupMode, setGroupMode] = useState<GroupMode>("shop_code");
  const [sorting, setSorting] = useState<SortingState>([]);
  const [expanded, setExpanded] = useState<ExpandedState>(true);

  // Inspector Drawer & Assign Modal
  const [inspected, setInspected] = useState<EquipmentResource | null>(null);
  const [inspectorTab, setInspectorTab] = useState<"passport" | "where_used">("passport");
  const [assignTarget, setAssignTarget] = useState<AssignTarget | null>(null);

  // 3-Step Creation/Edit Slide-Over Wizard
  const [wizardOpen, setWizardOpen] = useState(false);
  const [wizardStep, setWizardStep] = useState<1 | 2 | 3>(1);
  const [editingId, setEditingId] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);

  // Wizard fields
  const [fType, setFType] = useState("machine");
  const [fName, setFName] = useState("");
  const [fCode, setFCode] = useState("");
  const [fModel, setFModel] = useState("");
  const [fInv, setFInv] = useState("");
  const [fShop, setFShop] = useState("Ц02");
  const [fLocation, setFLocation] = useState("");
  const [fStatus, setFStatus] = useState("active");
  const [fRate, setFRate] = useState("2400");
  const [fGrade, setFGrade] = useState("4");
  const [fTaper, setFTaper] = useState("BT40");
  const [fPower, setFPower] = useState("15");
  const [fRpm, setFRpm] = useState("8000");
  const [fCnc, setFCnc] = useState("Fanuc / Haas");
  const [fMaxD, setFMaxD] = useState("");
  const [fMaxL, setFMaxL] = useState("");
  const [fX, setFX] = useState("760");
  const [fY, setFY] = useState("406");
  const [fZ, setFZ] = useState("508");
  const [fOps, setFOps] = useState<string[]>(["milling"]);
  const [fBasing, setFBasing] = useState("3-2-1 по ГОСТ 21495 (опорная плоскость + 2 упора)");
  const [fMount, setFMount] = useState("Т-паз 14 мм / стол станка");
  const [fRange, setFRange] = useState("0–150 мм (ц.д. 0,01 мм)");
  const [fCalibUntil, setFCalibUntil] = useState("2027-06-01");

  // Workpiece matcher state
  const [mOpType, setMOpType] = useState("milling");
  const [mMaxD, setMMaxD] = useState("180");
  const [mMaxL, setMMaxL] = useState("320");
  const [mTaper, setMTaper] = useState("");
  const [matchResults, setMatchResults] = useState<MatchCandidate[] | null>(null);

  const loadData = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const [resEq, resTar] = await Promise.all([
        apiFetch("/api/equipment/resources"),
        apiFetch("/api/equipment/tariffs"),
      ]);
      if (!resEq.ok) throw new Error(`HTTP ${resEq.status}`);
      const eqData = await resEq.json();
      const loaded: EquipmentResource[] = eqData.items ?? [];
      setItems(loaded);
      if (eqData.summary) setSummary(eqData.summary);
      setInspected((prev) => (prev ? loaded.find((x) => x.id === prev.id) ?? null : null));

      if (resTar.ok) {
        const tData = await resTar.json();
        setTariffs(tData.items ?? []);
      }
    } catch (e) {
      setError(`Не удалось загрузить парк оборудования: ${String(e)}`);
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    loadData();
  }, [loadData]);

  const handleSeed = async () => {
    setSeeding(true);
    setError(null);
    try {
      const r = await mutFetch("/api/equipment/seed-presets", { method: "POST" });
      if (!r.ok) throw new Error(`HTTP ${r.status}`);
      const d = await r.json();
      setNotice(`Загружен типовой парк: +${d.created_resources} ресурсов и +${d.created_tariffs} тарифов ЕТКС.`);
      await loadData();
    } catch (e) {
      setError(`Ошибка загрузки пресетов: ${String(e)}`);
    } finally {
      setSeeding(false);
    }
  };

  const openWizard = (item?: EquipmentResource) => {
    setWizardStep(1);
    if (item) {
      setEditingId(item.id);
      setFType(item.resource_type);
      setFName(item.name);
      setFCode(item.code ?? "");
      setFModel(item.model ?? "");
      setFInv(item.inventory_number ?? "");
      setFShop(item.shop_code ?? "Ц02");
      setFLocation(item.location ?? "");
      setFStatus(item.status);
      setFRate(item.hourly_rate_rub != null ? String(item.hourly_rate_rub) : "");
      setFGrade(item.tariff_grade_default != null ? String(item.tariff_grade_default) : "4");
      setFTaper(item.machine_passport?.spindle_taper ?? item.machine_passport?.turret_interface ?? "");
      setFPower(item.machine_passport?.spindle_power_kw != null ? String(item.machine_passport.spindle_power_kw) : "");
      setFRpm(item.machine_passport?.max_rpm != null ? String(item.machine_passport.max_rpm) : "");
      setFCnc(item.machine_passport?.cnc_system ?? "");
      setFMaxD(item.machine_passport?.work_envelope_mm?.max_d_mm != null ? String(item.machine_passport.work_envelope_mm.max_d_mm) : "");
      setFMaxL(item.machine_passport?.work_envelope_mm?.max_l_mm != null ? String(item.machine_passport.work_envelope_mm.max_l_mm) : "");
      setFX(item.machine_passport?.work_envelope_mm?.x_mm != null ? String(item.machine_passport.work_envelope_mm.x_mm) : "");
      setFY(item.machine_passport?.work_envelope_mm?.y_mm != null ? String(item.machine_passport.work_envelope_mm.y_mm) : "");
      setFZ(item.machine_passport?.work_envelope_mm?.z_mm != null ? String(item.machine_passport.work_envelope_mm.z_mm) : "");
      setFOps(item.machine_passport?.operation_types ?? ["milling"]);
      setFBasing(item.fixture_passport?.basing_scheme_gost21495 ?? "");
      setFMount(item.fixture_passport?.mounting_interface ?? "");
      setFRange(item.metrology_passport?.range_text ?? "");
      setFCalibUntil(item.metrology_passport?.calibration_valid_until ?? "");
    } else {
      setEditingId(null);
      setFType(typeFilter || "machine");
      setFName("");
      setFCode("");
      setFModel("");
      setFInv("");
      setFShop("Ц02");
      setFLocation("");
      setFStatus("active");
      setFRate("2400");
      setFGrade("4");
      setFTaper("BT40");
      setFPower("15");
      setFRpm("8000");
      setFCnc("Fanuc / Haas");
      setFMaxD("");
      setFMaxL("");
      setFX("760");
      setFY("406");
      setFZ("508");
      setFOps(["milling"]);
      setFBasing("3-2-1 по ГОСТ 21495");
      setFMount("Т-паз 14 мм");
      setFRange("0–150 мм (0,01 мм)");
      setFCalibUntil("2027-06-01");
    }
    setWizardOpen(true);
  };

  const handleSaveWizard = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!fName.trim()) return;
    setSaving(true);
    setError(null);
    try {
      const body: Record<string, unknown> = {
        resource_type: fType,
        name: fName.trim(),
        code: fCode.trim() || null,
        model: fModel.trim() || null,
        inventory_number: fInv.trim() || null,
        shop_code: fShop.trim() || null,
        location: fLocation.trim() || null,
        status: fStatus,
        hourly_rate_rub: fRate ? Number(fRate) : null,
        tariff_grade_default: fGrade ? Number(fGrade) : 4,
      };
      if (fType === "machine") {
        body.machine_passport = {
          operation_types: fOps,
          spindle_taper: fTaper || null,
          spindle_power_kw: fPower ? Number(fPower) : null,
          max_rpm: fRpm ? Number(fRpm) : null,
          cnc_system: fCnc || null,
          work_envelope_mm: {
            x_mm: fX ? Number(fX) : null,
            y_mm: fY ? Number(fY) : null,
            z_mm: fZ ? Number(fZ) : null,
            max_d_mm: fMaxD ? Number(fMaxD) : null,
            max_l_mm: fMaxL ? Number(fMaxL) : null,
          },
        };
      } else if (fType === "fixture") {
        body.fixture_passport = {
          basing_scheme_gost21495: fBasing || null,
          mounting_interface: fMount || null,
        };
      } else if (fType === "measuring_tool") {
        body.metrology_passport = {
          range_text: fRange || null,
          calibration_valid_until: fCalibUntil || null,
        };
      }

      const url = editingId ? `/api/equipment/resources/${editingId}` : "/api/equipment/resources";
      const method = editingId ? "PATCH" : "POST";
      const res = await mutFetch(url, {
        method,
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
      if (!res.ok) throw new Error(`HTTP ${res.status}: ${await res.text()}`);
      setWizardOpen(false);
      setNotice(editingId ? "Паспорт ресурса обновлён." : "Новый ресурс добавлен в парк предприятия.");
      await loadData();
    } catch (err) {
      setError(`Ошибка сохранения: ${String(err)}`);
    } finally {
      setSaving(false);
    }
  };

  const handleDeleteResource = useCallback(
    async (item: EquipmentResource) => {
      if (!window.confirm(`Удалить или списать ресурс «${item.name}»?`)) return;
      const r = await mutFetch(`/api/equipment/resources/${item.id}`, { method: "DELETE" });
      if (r.ok) {
        const d = await r.json();
        setInspected((prev) => (prev?.id === item.id ? null : prev));
        setNotice(
          d.status === "retired"
            ? `Ресурс «${item.name}» используется в ТП и переведён в статус «Списан».`
            : `Ресурс «${item.name}» удалён.`,
        );
        await loadData();
      } else {
        setError(`Не удалось удалить ресурс: HTTP ${r.status}`);
      }
    },
    [loadData],
  );

  const handleDeleteTariff = async (tariffId: string, label: string) => {
    if (!window.confirm(`Удалить тарифную ставку «${label}»?`)) return;
    const r = await mutFetch(`/api/equipment/tariffs/${tariffId}`, { method: "DELETE" });
    if (r.ok) {
      setNotice(`Тариф «${label}» удалён.`);
      await loadData();
    } else {
      setError(`Не удалось удалить тариф: HTTP ${r.status}`);
    }
  };

  const handleQuickStatus = async (item: EquipmentResource, nextStatus: string) => {
    try {
      const r = await mutFetch(`/api/equipment/resources/${item.id}`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ status: nextStatus }),
      });
      if (!r.ok) throw new Error(`HTTP ${r.status}`);
      await loadData();
    } catch (e) {
      setError(`Не удалось сменить статус: ${String(e)}`);
    }
  };

  const handleMatchWorkpiece = async (e: React.FormEvent) => {
    e.preventDefault();
    try {
      const r = await mutFetch("/api/equipment/match-workpiece", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          operation_type: mOpType,
          max_d_mm: mMaxD ? Number(mMaxD) : null,
          max_l_mm: mMaxL ? Number(mMaxL) : null,
          required_taper: mTaper.trim() || null,
        }),
      });
      if (!r.ok) throw new Error(`HTTP ${r.status}`);
      const d = await r.json();
      setMatchResults(d.candidates ?? []);
    } catch (err) {
      setError(`Ошибка подбора станков: ${String(err)}`);
    }
  };

  const shops = useMemo(
    () => Array.from(new Set(items.map((i) => i.shop_code).filter((s): s is string => Boolean(s)))).sort(),
    [items],
  );

  const filteredData = useMemo(() => {
    return items.filter((item) => {
      if (typeFilter && item.resource_type !== typeFilter) return false;
      if (shopFilter && (item.shop_code || "") !== shopFilter) return false;
      if (statusFilter === "kip_alert") {
        if (item.resource_type !== "measuring_tool" || !["expired", "expiring_soon"].includes(item.calibration_alert || "")) {
          return false;
        }
      } else if (statusFilter === "bound") {
        if ((item.usage_count ?? 0) === 0) return false;
      } else if (statusFilter === "down") {
        if (item.status === "active") return false;
      } else if (statusFilter && item.status !== statusFilter) {
        return false;
      }
      if (search.trim()) {
        const q = search.toLowerCase();
        const hay = `${item.name} ${item.code ?? ""} ${item.model ?? ""} ${item.inventory_number ?? ""} ${item.shop_code ?? ""} ${formatSpecs(item)}`.toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    });
  }, [items, typeFilter, shopFilter, statusFilter, search]);

  const grouping: GroupingState = useMemo(
    () => (groupMode === "none" ? [] : [groupMode]),
    [groupMode],
  );

  const columns = useMemo(
    () => [
      columnHelper.accessor((row) => row.shop_code || "Без цеха", {
        id: "shop_code",
        header: "Цех",
        cell: (info) => (
          <span className="font-mono text-xs px-1.5 py-0.5 rounded bg-slate-800 text-slate-300 border border-slate-700">
            {info.getValue()}
          </span>
        ),
      }),
      columnHelper.accessor("code", {
        header: "Код / Инв.№",
        cell: (info) => {
          const r = info.row.original;
          return (
            <div className="font-mono text-xs">
              <div className="text-blue-300 font-semibold">{r.code || "—"}</div>
              {r.inventory_number && (
                <div className="text-[10px] text-slate-500">{r.inventory_number}</div>
              )}
            </div>
          );
        },
      }),
      columnHelper.accessor("name", {
        header: "Наименование и модель",
        cell: (info) => {
          const r = info.row.original;
          return (
            <div className="min-w-[200px]">
              <div className="text-xs font-semibold text-white">{r.name}</div>
              {r.model && <div className="text-[11px] text-slate-400">{r.model}</div>}
            </div>
          );
        },
      }),
      columnHelper.accessor("resource_type", {
        header: "Тип",
        cell: (info) => {
          const m = TYPE_META[info.getValue()] ?? { label: info.getValue(), short: info.getValue(), cls: "bg-slate-800 text-slate-300 border-slate-700" };
          return (
            <span className={clsx("text-[11px] px-2 py-0.5 rounded border whitespace-nowrap", m.cls)}>
              {m.short}
            </span>
          );
        },
      }),
      columnHelper.display({
        id: "specs",
        header: "Паспортные параметры",
        cell: (info) => (
          <div className="text-xs text-slate-300 max-w-[260px] truncate" title={formatSpecs(info.row.original)}>
            {formatSpecs(info.row.original)}
          </div>
        ),
      }),
      columnHelper.accessor("status", {
        header: "Статус / Поверка",
        cell: (info) => {
          const r = info.row.original;
          const st = STATUS_BADGE[r.status] ?? STATUS_BADGE.active;
          const cb = r.calibration_alert ? CALIB_BADGE[r.calibration_alert] : null;
          return (
            <div className="flex flex-wrap items-center gap-1">
              <span className={clsx("text-[11px] px-2 py-0.5 rounded border whitespace-nowrap", st.cls)}>
                {st.label}
              </span>
              {cb && (
                <span className={clsx("text-[10px] px-1.5 py-0.5 rounded font-medium whitespace-nowrap", cb.cls)}>
                  {cb.label}
                </span>
              )}
            </div>
          );
        },
      }),
      columnHelper.accessor("hourly_rate_rub", {
        header: "Тариф",
        cell: (info) => {
          const val = info.getValue();
          return val ? (
            <span className="font-mono text-xs text-emerald-300 whitespace-nowrap">
              {val.toLocaleString("ru-RU")} ₽/ч
            </span>
          ) : (
            <span className="text-xs text-slate-500">—</span>
          );
        },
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
                "inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-xs font-mono font-semibold transition-colors",
                cnt > 0
                  ? "bg-blue-500/20 text-blue-300 hover:bg-blue-500/30 border border-blue-500/30"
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
                    kind: "equipment",
                    id: r.id,
                    name: r.name,
                    code: r.code,
                    resourceType: r.resource_type,
                    taper: r.machine_passport?.spindle_taper || r.machine_passport?.turret_interface || null,
                  })
                }
                className="px-2 py-1 rounded bg-blue-600/20 hover:bg-blue-600/40 text-blue-300 text-[11px] font-medium whitespace-nowrap"
              >
                + В ТП
              </button>
              <button
                type="button"
                onClick={() => openWizard(r)}
                className="px-2 py-1 rounded bg-slate-800 hover:bg-slate-700 text-slate-300 text-[11px]"
              >
                Паспорт
              </button>
              <button
                type="button"
                title="Удалить / списать ресурс"
                aria-label={`Удалить ${r.name}`}
                onClick={() => handleDeleteResource(r)}
                className="p-1 rounded bg-slate-800 hover:bg-red-900/70 text-slate-400 hover:text-red-300"
              >
                <Trash2 className="w-3.5 h-3.5" />
              </button>
            </div>
          );
        },
      }),
    ],
    [handleDeleteResource],
  );

  const table = useReactTable({
    data: filteredData,
    columns,
    state: { sorting, grouping, expanded },
    onSortingChange: setSorting,
    onExpandedChange: setExpanded,
    getCoreRowModel: getCoreRowModel(),
    getSortedRowModel: getSortedRowModel(),
    getGroupedRowModel: getGroupedRowModel(),
    getExpandedRowModel: getExpandedRowModel(),
  });

  return (
    <div className="p-4 sm:p-6 max-w-[1600px] mx-auto space-y-4 min-w-0">
      {/* Header */}
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="min-w-0">
          <div className="flex items-center gap-2 text-xs text-slate-400">
            <Factory className="w-3.5 h-3.5 text-blue-400" />
            <span>Производство</span>
            <span>/</span>
            <span className="text-slate-200">Оборудование, оснастка и КИП</span>
          </div>
          <h1 className="text-xl sm:text-2xl font-bold text-white mt-0.5">
            Парк оборудования, оснастки и КИП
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
            {seeding ? "Загрузка..." : "Типовой парк"}
          </button>
          <button
            type="button"
            onClick={() => openWizard()}
            className="inline-flex items-center gap-1.5 px-3.5 py-1.5 bg-blue-600 hover:bg-blue-500 text-white rounded-lg text-xs font-semibold"
          >
            <Plus className="w-3.5 h-3.5" />
            Добавить ресурс
          </button>
        </div>
      </div>

      {/* Interactive KPI Strip */}
      <div className="grid grid-cols-2 sm:grid-cols-5 gap-2.5">
        {[
          {
            label: "Станки в строю",
            val: summary.machines_active,
            icon: Factory,
            active: typeFilter === "machine" && statusFilter === "active",
            cls: "text-emerald-400",
            onClick: () => {
              setViewMode("table");
              setTypeFilter(typeFilter === "machine" ? "" : "machine");
              setStatusFilter("");
            },
          },
          {
            label: "ТО / Ремонт",
            val: summary.machines_down,
            icon: AlertTriangle,
            active: statusFilter === "down",
            cls: summary.machines_down > 0 ? "text-amber-400" : "text-slate-400",
            onClick: () => {
              setViewMode("table");
              setStatusFilter(statusFilter === "down" ? "" : "down");
            },
          },
          {
            label: "Оснастка ГОСТ 21495",
            val: summary.fixtures_count,
            icon: Wrench,
            active: typeFilter === "fixture",
            cls: "text-violet-400",
            onClick: () => {
              setViewMode("table");
              setTypeFilter(typeFilter === "fixture" ? "" : "fixture");
              setStatusFilter("");
            },
          },
          {
            label: "КИП: контроль поверки",
            val: summary.kip_alerts,
            icon: Ruler,
            active: statusFilter === "kip_alert",
            cls: summary.kip_alerts > 0 ? "text-red-400" : "text-cyan-400",
            onClick: () => {
              setViewMode("table");
              setTypeFilter("measuring_tool");
              setStatusFilter(statusFilter === "kip_alert" ? "" : "kip_alert");
            },
          },
          {
            label: "Привязано в ТП",
            val: summary.bound_in_tp_count,
            icon: Link2,
            active: statusFilter === "bound",
            cls: "text-blue-400",
            onClick: () => {
              setViewMode("table");
              setTypeFilter("");
              setStatusFilter(statusFilter === "bound" ? "" : "bound");
            },
          },
        ].map((kpi) => {
          const Icon = kpi.icon;
          return (
            <button
              key={kpi.label}
              type="button"
              onClick={kpi.onClick}
              className={clsx(
                "text-left rounded-xl border px-3.5 py-2.5 transition-all bg-slate-900/90 hover:bg-slate-800/80",
                kpi.active ? "border-blue-500 ring-1 ring-blue-500/40" : "border-slate-800",
              )}
            >
              <div className="flex items-center justify-between text-[11px] text-slate-400">
                <span className="truncate">{kpi.label}</span>
                <Icon className={clsx("w-3.5 h-3.5 shrink-0", kpi.cls)} />
              </div>
              <div className="text-xl font-bold text-white font-mono mt-0.5">{kpi.val}</div>
            </button>
          );
        })}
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

      {/* Toolbar: Mode Switcher + Filters + Grouping */}
      <div className="bg-slate-900 border border-slate-800 rounded-xl p-3 flex flex-wrap items-center gap-2.5">
        <div className="flex rounded-lg overflow-hidden border border-slate-700 bg-slate-950">
          {(
            [
              ["table", "Таблица", Table2],
              ["cards", "Паспорта", LayoutGrid],
              ["matcher", "Подбор под деталь", SlidersHorizontal],
              ["tariffs", `Тарифы ЕТКС (${tariffs.length})`, Gauge],
            ] as const
          ).map(([mode, lbl, Icon]) => (
            <button
              key={mode}
              type="button"
              onClick={() => setViewMode(mode)}
              className={clsx(
                "inline-flex items-center gap-1.5 px-3 py-1.5 text-xs font-medium transition-colors",
                viewMode === mode
                  ? "bg-blue-600 text-white"
                  : "text-slate-300 hover:bg-slate-800",
              )}
            >
              <Icon className="w-3.5 h-3.5" />
              <span className="hidden sm:inline">{lbl}</span>
            </button>
          ))}
        </div>

        {(viewMode === "table" || viewMode === "cards") && (
          <>
            <div className="relative flex-1 min-w-[180px]">
              <Search className="w-3.5 h-3.5 text-slate-500 absolute left-3 top-1/2 -translate-y-1/2" />
              <input
                aria-label="Поиск оборудования и оснастки"
                value={search}
                onChange={(e) => setSearch(e.target.value)}
                placeholder="Поиск по коду, модели, конусу, цеху..."
                className="w-full bg-slate-950 border border-slate-700 text-slate-100 rounded-lg pl-8 pr-3 py-1.5 text-xs focus:outline-none focus:border-blue-500"
              />
            </div>

            <select
              aria-label="Фильтр по типу ресурса"
              value={typeFilter}
              onChange={(e) => setTypeFilter(e.target.value)}
              className="bg-slate-950 border border-slate-700 text-slate-200 rounded-lg px-2.5 py-1.5 text-xs"
            >
              <option value="">Все типы ({items.length})</option>
              <option value="machine">Станки</option>
              <option value="fixture">Оснастка</option>
              <option value="measuring_tool">КИП и калибры</option>
              <option value="workplace">Рабочие посты</option>
            </select>

            <select
              aria-label="Фильтр по цеху"
              value={shopFilter}
              onChange={(e) => setShopFilter(e.target.value)}
              className="bg-slate-950 border border-slate-700 text-slate-200 rounded-lg px-2.5 py-1.5 text-xs"
            >
              <option value="">Все цеха</option>
              {shops.map((s) => (
                <option key={s} value={s}>
                  Цех {s}
                </option>
              ))}
            </select>

            {viewMode === "table" && (
              <select
                aria-label="Группировка списка оборудования"
                value={groupMode}
                onChange={(e) => setGroupMode(e.target.value as GroupMode)}
                className="bg-slate-950 border border-slate-700 text-blue-300 rounded-lg px-2.5 py-1.5 text-xs font-medium"
              >
                <option value="shop_code">Группировка: По цехам</option>
                <option value="resource_type">Группировка: По типу</option>
                <option value="none">Без группировки</option>
              </select>
            )}
          </>
        )}
      </div>

      {/* VIEW 1: ENTERPRISE GROUPED DATA TABLE */}
      {viewMode === "table" && (
        <div className="bg-slate-900 border border-slate-800 rounded-xl overflow-hidden">
          {loading ? (
            <div className="py-12 text-center text-xs text-slate-400">Загрузка парка оборудования...</div>
          ) : filteredData.length === 0 ? (
            <div className="py-12 px-6 text-center space-y-2">
              <p className="text-sm text-slate-300">По выбранным фильтрам ресурсы не найдены</p>
              <button
                type="button"
                onClick={handleSeed}
                className="px-3.5 py-1.5 bg-blue-600 hover:bg-blue-500 text-white rounded-lg text-xs font-medium"
              >
                Загрузить типовой парк предприятия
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
                      const rawKey = String(row.groupingValue ?? "—");
                      const groupLabel =
                        row.groupingColumnId === "resource_type"
                          ? (TYPE_META[rawKey]?.label ?? rawKey)
                          : `Цех / участок: ${rawKey}`;
                      const boundInGroup = row.subRows.reduce(
                        (acc, sr) => acc + (sr.original.usage_count ?? 0),
                        0,
                      );
                      return (
                        <tr
                          key={row.id}
                          onClick={row.getToggleExpandedHandler()}
                          className="bg-slate-800/60 hover:bg-slate-800 cursor-pointer"
                        >
                          <td colSpan={columns.length} className="px-3 py-2">
                            <div className="flex items-center justify-between gap-2 text-xs">
                              <div className="flex items-center gap-2 font-semibold text-white">
                                {row.getIsExpanded() ? (
                                  <ChevronDown className="w-4 h-4 text-blue-400" />
                                ) : (
                                  <ChevronRight className="w-4 h-4 text-slate-400" />
                                )}
                                <span>{groupLabel}</span>
                                <span className="px-1.5 py-0.5 rounded bg-slate-900 text-slate-300 font-mono text-[11px]">
                                  {row.subRows.length} ед.
                                </span>
                              </div>
                              {boundInGroup > 0 && (
                                <span className="text-[11px] font-mono text-blue-300">
                                  Связей с ТП: {boundInGroup}
                                </span>
                              )}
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
                          setInspectorTab("passport");
                        }}
                        className={clsx(
                          "cursor-pointer transition-colors",
                          isSelected ? "bg-blue-600/15" : "hover:bg-slate-800/40",
                        )}
                      >
                        {row.getVisibleCells().map((cell) => (
                          <td key={cell.id} className="px-3 py-2 align-middle">
                            {cell.getIsAggregated()
                              ? null
                              : cell.getIsPlaceholder()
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

      {/* VIEW 2: OPTIONAL COMPACT CARDS */}
      {viewMode === "cards" && (
        <div className="grid grid-cols-1 md:grid-cols-2 xl:grid-cols-3 gap-3">
          {filteredData.map((item) => {
            const st = STATUS_BADGE[item.status] ?? STATUS_BADGE.active;
            return (
              <div
                key={item.id}
                onClick={() => {
                  setInspected(item);
                  setInspectorTab("passport");
                }}
                className="bg-slate-900 border border-slate-800 hover:border-slate-600 rounded-xl p-4 space-y-2.5 cursor-pointer transition-colors"
              >
                <div className="flex items-start justify-between gap-2">
                  <div className="min-w-0">
                    <div className="flex items-center gap-1.5 text-[11px] font-mono">
                      <span className="text-blue-300 font-semibold">{item.code || "—"}</span>
                      {item.shop_code && (
                        <span className="px-1.5 py-0.5 rounded bg-slate-800 text-slate-300">
                          {item.shop_code}
                        </span>
                      )}
                    </div>
                    <div className="text-sm font-semibold text-white mt-0.5 truncate">{item.name}</div>
                  </div>
                  <span className={clsx("text-[11px] px-2 py-0.5 rounded border shrink-0", st.cls)}>
                    {st.label}
                  </span>
                </div>
                <div className="text-xs text-slate-400">{formatSpecs(item)}</div>
                <div className="flex items-center justify-between pt-2 border-t border-slate-800 text-xs">
                  <span className="font-mono text-emerald-300">
                    {item.hourly_rate_rub ? `${item.hourly_rate_rub} ₽/ч` : "—"}
                  </span>
                  <div className="flex items-center gap-2" onClick={(e) => e.stopPropagation()}>
                    <span className="text-blue-300 font-mono">В ТП: {item.usage_count ?? 0}</span>
                    <button
                      type="button"
                      onClick={() =>
                        setAssignTarget({
                          kind: "equipment",
                          id: item.id,
                          name: item.name,
                          code: item.code,
                          resourceType: item.resource_type,
                        })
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

      {/* VIEW 3: WORKPIECE MATCHER */}
      {viewMode === "matcher" && (
        <div className="bg-slate-900 border border-slate-800 rounded-xl p-5 space-y-4">
          <div>
            <h2 className="text-sm font-semibold text-white">Подбор станков под габариты заготовки и интерфейс шпинделя</h2>
            <p className="text-xs text-slate-400 mt-0.5">
              Автоматическая проверка попадания детали в рабочую зону (X×Y×Z или ØD×L) и совместимости конуса шпинделя.
            </p>
          </div>
          <form onSubmit={handleMatchWorkpiece} className="grid grid-cols-1 sm:grid-cols-5 gap-3 text-xs">
            <label className="block">
              <span className="text-slate-400">Вид операции</span>
              <select
                value={mOpType}
                onChange={(e) => setMOpType(e.target.value)}
                className="mt-1 w-full bg-slate-950 border border-slate-700 text-white rounded-lg px-2.5 py-2"
              >
                {Object.entries(OP_TYPE_LABELS).map(([k, v]) => (
                  <option key={k} value={k}>
                    {v}
                  </option>
                ))}
              </select>
            </label>
            <label className="block">
              <span className="text-slate-400">Ø / Ширина, мм</span>
              <input
                type="number"
                value={mMaxD}
                onChange={(e) => setMMaxD(e.target.value)}
                className="mt-1 w-full bg-slate-950 border border-slate-700 text-white rounded-lg px-2.5 py-2 font-mono"
              />
            </label>
            <label className="block">
              <span className="text-slate-400">Длина L, мм</span>
              <input
                type="number"
                value={mMaxL}
                onChange={(e) => setMMaxL(e.target.value)}
                className="mt-1 w-full bg-slate-950 border border-slate-700 text-white rounded-lg px-2.5 py-2 font-mono"
              />
            </label>
            <label className="block">
              <span className="text-slate-400">Конус шпинделя</span>
              <input
                value={mTaper}
                onChange={(e) => setMTaper(e.target.value)}
                placeholder="BT40 / HSK-A63"
                className="mt-1 w-full bg-slate-950 border border-slate-700 text-white rounded-lg px-2.5 py-2 font-mono"
              />
            </label>
            <div className="flex items-end">
              <button
                type="submit"
                className="w-full px-4 py-2 bg-blue-600 hover:bg-blue-500 text-white rounded-lg font-semibold"
              >
                Проверить парк
              </button>
            </div>
          </form>

          {matchResults && (
            <div className="overflow-x-auto border border-slate-800 rounded-lg">
              <table className="w-full text-xs text-left">
                <thead className="bg-slate-950 text-slate-400 border-b border-slate-800">
                  <tr>
                    <th className="px-3 py-2">Код</th>
                    <th className="px-3 py-2">Станок</th>
                    <th className="px-3 py-2">Цех</th>
                    <th className="px-3 py-2">Станко-час</th>
                    <th className="px-3 py-2">Совместимость</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-slate-800">
                  {matchResults.map((c) => (
                    <tr key={c.resource_id} className="hover:bg-slate-800/40">
                      <td className="px-3 py-2 font-mono text-blue-300">{c.code || "—"}</td>
                      <td className="px-3 py-2 text-white font-medium">{c.name}</td>
                      <td className="px-3 py-2 font-mono text-slate-300">{c.shop_code || "—"}</td>
                      <td className="px-3 py-2 font-mono text-emerald-300">
                        {c.hourly_rate_rub ? `${c.hourly_rate_rub} ₽/ч` : "—"}
                      </td>
                      <td className="px-3 py-2">
                        {c.fits ? (
                          <span className="px-2 py-0.5 rounded bg-emerald-500/15 text-emerald-300 font-medium">
                            ✓ Подходит
                          </span>
                        ) : (
                          <span className="text-red-300">{c.reasons.join("; ")}</span>
                        )}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </div>
      )}

      {/* VIEW 4: ETKS TARIFFS TABLE */}
      {viewMode === "tariffs" && (
        <div className="bg-slate-900 border border-slate-800 rounded-xl overflow-hidden">
          <div className="overflow-x-auto">
            <table className="w-full text-xs text-left">
              <thead className="bg-slate-950 text-slate-400 border-b border-slate-800 uppercase text-[11px]">
                <tr>
                  <th className="px-3 py-2.5">Цех</th>
                  <th className="px-3 py-2.5">Профессия</th>
                  <th className="px-3 py-2.5">Разряд</th>
                  <th className="px-3 py-2.5">Тариф, ₽/ч</th>
                  <th className="px-3 py-2.5">Накладные</th>
                  <th className="px-3 py-2.5">Соц. отчисл.</th>
                  <th className="px-3 py-2.5">Полная ставка, ₽/ч</th>
                  <th className="px-3 py-2.5" />
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-800">
                {tariffs.map((t) => (
                  <tr key={t.id} className="hover:bg-slate-800/40">
                    <td className="px-3 py-2 font-mono text-blue-300">{t.shop_code} ({t.shop_name})</td>
                    <td className="px-3 py-2 text-white font-medium">{t.profession_name}</td>
                    <td className="px-3 py-2 font-mono text-slate-300">{t.worker_grade} разр.</td>
                    <td className="px-3 py-2 font-mono text-slate-200">{t.hourly_wage_rub} ₽</td>
                    <td className="px-3 py-2 font-mono text-slate-400">×{t.overhead_multiplier}</td>
                    <td className="px-3 py-2 font-mono text-slate-400">×{t.social_tax_multiplier}</td>
                    <td className="px-3 py-2 font-mono text-emerald-300 font-semibold">
                      {t.effective_hour_cost_rub.toFixed(0)} ₽/ч
                    </td>
                    <td className="px-3 py-2 text-right">
                      <button
                        type="button"
                        aria-label={`Удалить тариф ${t.profession_name}`}
                        onClick={() => handleDeleteTariff(t.id, `${t.shop_code} ${t.profession_name}`)}
                        className="p-1 rounded text-slate-500 hover:text-red-400"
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
      )}

      {/* SLIDE-OVER INSPECTOR DRAWER (Passport + Where-Used in TPs) */}
      {inspected && (
        <div className="fixed inset-0 z-40 flex justify-end">
          <div className="absolute inset-0 bg-black/50" onClick={() => setInspected(null)} aria-hidden="true" />
          <div className="relative flex h-full w-full max-w-xl flex-col border-l border-slate-700 bg-slate-900 shadow-2xl">
            <div className="px-5 py-3.5 border-b border-slate-800 flex items-start justify-between gap-3 bg-slate-950/60">
              <div className="min-w-0">
                <div className="flex items-center gap-2 text-xs font-mono text-blue-400">
                  <span>{inspected.code || "Б/Н"}</span>
                  {inspected.shop_code && <span className="text-slate-400">• Цех {inspected.shop_code}</span>}
                </div>
                <h2 className="text-base font-bold text-white mt-0.5 truncate">{inspected.name}</h2>
              </div>
              <button
                type="button"
                onClick={() => setInspected(null)}
                aria-label="Закрыть инспектор"
                className="p-1.5 rounded-lg text-slate-400 hover:text-white hover:bg-slate-800"
              >
                <X className="w-4 h-4" />
              </button>
            </div>

            <div className="px-5 pt-3 border-b border-slate-800 flex gap-2">
              <button
                type="button"
                onClick={() => setInspectorTab("passport")}
                className={clsx(
                  "px-3 py-2 text-xs font-medium border-b-2 transition-colors",
                  inspectorTab === "passport"
                    ? "border-blue-500 text-white"
                    : "border-transparent text-slate-400 hover:text-slate-200",
                )}
              >
                Технический паспорт
              </button>
              <button
                type="button"
                onClick={() => setInspectorTab("where_used")}
                className={clsx(
                  "px-3 py-2 text-xs font-medium border-b-2 transition-colors inline-flex items-center gap-1.5",
                  inspectorTab === "where_used"
                    ? "border-blue-500 text-white"
                    : "border-transparent text-slate-400 hover:text-slate-200",
                )}
              >
                <span>Применяемость в ТП</span>
                <span className="px-1.5 py-0.2 rounded-full bg-blue-500/20 text-blue-300 font-mono text-[11px]">
                  {inspected.usage_count ?? 0}
                </span>
              </button>
            </div>

            <div className="flex-1 overflow-y-auto p-5 space-y-4 text-xs">
              {inspectorTab === "passport" ? (
                <>
                  <div className="grid grid-cols-2 gap-3 bg-slate-950/60 border border-slate-800 rounded-xl p-3.5">
                    <div>
                      <div className="text-slate-500">Тип ресурса</div>
                      <div className="text-white font-medium mt-0.5">
                        {TYPE_META[inspected.resource_type]?.label ?? inspected.resource_type}
                      </div>
                    </div>
                    <div>
                      <div className="text-slate-500">Статус</div>
                      <select
                        value={inspected.status}
                        onChange={(e) => handleQuickStatus(inspected, e.target.value)}
                        className="mt-0.5 bg-slate-900 border border-slate-700 text-white rounded px-2 py-1 text-xs"
                      >
                        <option value="active">В строю</option>
                        <option value="maintenance">ППР / ТО</option>
                        <option value="repair">В ремонте</option>
                        <option value="retired">Списан</option>
                      </select>
                    </div>
                    <div>
                      <div className="text-slate-500">Инвентарный №</div>
                      <div className="text-slate-200 font-mono mt-0.5">{inspected.inventory_number || "—"}</div>
                    </div>
                    <div>
                      <div className="text-slate-500">Стоимость станко-часа</div>
                      <div className="text-emerald-300 font-mono font-semibold mt-0.5">
                        {inspected.hourly_rate_rub ? `${inspected.hourly_rate_rub} ₽/ч` : "—"}
                      </div>
                    </div>
                  </div>

                  <div className="bg-slate-950/60 border border-slate-800 rounded-xl p-3.5 space-y-2">
                    <div className="text-[11px] uppercase tracking-wider text-slate-400 font-semibold">
                      Технические характеристики
                    </div>
                    <div className="text-slate-200">{formatSpecs(inspected)}</div>
                    {inspected.machine_passport?.operation_types && (
                      <div className="flex flex-wrap gap-1 pt-1">
                        {inspected.machine_passport.operation_types.map((op) => (
                          <span key={op} className="px-2 py-0.5 rounded bg-blue-500/15 text-blue-300">
                            {OP_TYPE_LABELS[op] ?? op}
                          </span>
                        ))}
                      </div>
                    )}
                  </div>
                </>
              ) : (
                <div className="space-y-3">
                  <div className="flex items-center justify-between">
                    <div className="text-slate-300 font-medium">
                      Операции техпроцессов, где задействован ресурс:
                    </div>
                    <button
                      type="button"
                      onClick={() =>
                        setAssignTarget({
                          kind: "equipment",
                          id: inspected.id,
                          name: inspected.name,
                          code: inspected.code,
                          resourceType: inspected.resource_type,
                          taper: inspected.machine_passport?.spindle_taper || null,
                        })
                      }
                      className="inline-flex items-center gap-1 px-2.5 py-1 bg-blue-600 hover:bg-blue-500 text-white rounded-lg font-medium"
                    >
                      <Link2 className="w-3 h-3" />
                      Привязать к ТП…
                    </button>
                  </div>

                  {(inspected.used_in_plans ?? []).length === 0 ? (
                    <div className="border border-dashed border-slate-700 rounded-xl p-6 text-center text-slate-400">
                      Пока не привязан ни к одной операции ТП. Нажмите «Привязать к ТП…» выше.
                    </div>
                  ) : (
                    <div className="border border-slate-800 rounded-xl overflow-hidden divide-y divide-slate-800">
                      {(inspected.used_in_plans ?? []).map((u, idx) => (
                        <Link
                          key={`${u.plan_id}-${u.operation_id}-${idx}`}
                          href={`/technology/${u.plan_id}?op=${u.operation_id}`}
                          className="flex items-center justify-between gap-3 px-3.5 py-2.5 bg-slate-950/60 hover:bg-slate-800/70 transition-colors"
                        >
                          <div className="min-w-0">
                            <div className="text-white font-medium truncate">
                              {u.product_code ? `${u.product_code} — ` : ""}
                              {u.product_name}
                            </div>
                            <div className="text-[11px] text-slate-400 font-mono mt-0.5">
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
                  onClick={() => openWizard(inspected)}
                  className="px-3 py-1.5 rounded-lg bg-slate-800 hover:bg-slate-700 text-slate-200 text-xs font-medium"
                >
                  Редактировать
                </button>
                <button
                  type="button"
                  onClick={() => handleDeleteResource(inspected)}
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
                    kind: "equipment",
                    id: inspected.id,
                    name: inspected.name,
                    code: inspected.code,
                    resourceType: inspected.resource_type,
                    taper: inspected.machine_passport?.spindle_taper || null,
                  })
                }
                className="inline-flex items-center gap-1.5 px-3.5 py-1.5 rounded-lg bg-blue-600 hover:bg-blue-500 text-white text-xs font-semibold"
              >
                <Link2 className="w-3.5 h-3.5" />
                Привязать к операции ТП
              </button>
            </div>
          </div>
        </div>
      )}

      {/* 3-STEP CREATION / EDIT WIZARD SLIDE-OVER */}
      {wizardOpen && (
        <div className="fixed inset-0 z-50 flex justify-end">
          <div className="absolute inset-0 bg-black/60" onClick={() => setWizardOpen(false)} aria-hidden="true" />
          <form
            onSubmit={handleSaveWizard}
            className="relative flex h-full w-full max-w-xl flex-col border-l border-slate-700 bg-slate-900 shadow-2xl"
          >
            <div className="px-5 py-3.5 border-b border-slate-800 flex items-center justify-between bg-slate-950/70">
              <div>
                <h2 className="text-sm font-bold text-white">
                  {editingId ? "Редактирование паспорта ресурса" : "Мастер добавления оборудования / оснастки / КИП"}
                </h2>
                <div className="flex items-center gap-2 mt-1.5 text-[11px]">
                  {[
                    [1, "1. Классификация"],
                    [2, "2. Техпаспорт"],
                    [3, "3. Экономика"],
                  ].map(([n, lbl]) => (
                    <button
                      key={String(n)}
                      type="button"
                      onClick={() => setWizardStep(n as 1 | 2 | 3)}
                      className={clsx(
                        "px-2 py-0.5 rounded font-medium",
                        wizardStep === n
                          ? "bg-blue-600 text-white"
                          : "bg-slate-800 text-slate-400 hover:text-slate-200",
                      )}
                    >
                      {lbl}
                    </button>
                  ))}
                </div>
              </div>
              <button
                type="button"
                onClick={() => setWizardOpen(false)}
                aria-label="Закрыть мастер"
                className="p-1.5 rounded-lg text-slate-400 hover:text-white hover:bg-slate-800"
              >
                <X className="w-4 h-4" />
              </button>
            </div>

            <div className="flex-1 overflow-y-auto p-5 space-y-4 text-xs">
              {wizardStep === 1 && (
                <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
                  <label className="block">
                    <span className="text-slate-400">Тип ресурса *</span>
                    <select
                      value={fType}
                      onChange={(e) => setFType(e.target.value)}
                      className="mt-1 w-full bg-slate-950 border border-slate-700 text-white rounded-lg px-3 py-2"
                    >
                      <option value="machine">Станок / ОЦ</option>
                      <option value="fixture">Оснастка (ГОСТ 21495)</option>
                      <option value="measuring_tool">КИП / Калибр</option>
                      <option value="workplace">Рабочий пост</option>
                    </select>
                  </label>
                  <label className="block">
                    <span className="text-slate-400">Статус</span>
                    <select
                      value={fStatus}
                      onChange={(e) => setFStatus(e.target.value)}
                      className="mt-1 w-full bg-slate-950 border border-slate-700 text-white rounded-lg px-3 py-2"
                    >
                      <option value="active">В строю</option>
                      <option value="maintenance">ППР / ТО</option>
                      <option value="repair">В ремонте</option>
                      <option value="retired">Списан</option>
                    </select>
                  </label>
                  <label className="block sm:col-span-2">
                    <span className="text-slate-400">Наименование *</span>
                    <input
                      required
                      value={fName}
                      onChange={(e) => setFName(e.target.value)}
                      placeholder="Например: Вертикально-фрезерный ОЦ Haas VF-2"
                      className="mt-1 w-full bg-slate-950 border border-slate-700 text-white rounded-lg px-3 py-2"
                    />
                  </label>
                  <label className="block">
                    <span className="text-slate-400">Код ресурса</span>
                    <input
                      value={fCode}
                      onChange={(e) => setFCode(e.target.value)}
                      placeholder="MILL-CNC-02"
                      className="mt-1 w-full bg-slate-950 border border-slate-700 text-white rounded-lg px-3 py-2 font-mono"
                    />
                  </label>
                  <label className="block">
                    <span className="text-slate-400">Инвентарный №</span>
                    <input
                      value={fInv}
                      onChange={(e) => setFInv(e.target.value)}
                      placeholder="ИНВ-0209"
                      className="mt-1 w-full bg-slate-950 border border-slate-700 text-white rounded-lg px-3 py-2 font-mono"
                    />
                  </label>
                  <label className="block">
                    <span className="text-slate-400">Цех</span>
                    <input
                      value={fShop}
                      onChange={(e) => setFShop(e.target.value)}
                      placeholder="Ц02"
                      className="mt-1 w-full bg-slate-950 border border-slate-700 text-white rounded-lg px-3 py-2 font-mono"
                    />
                  </label>
                  <label className="block">
                    <span className="text-slate-400">Модель / Участок</span>
                    <input
                      value={fModel}
                      onChange={(e) => setFModel(e.target.value)}
                      placeholder="Haas VF-2SS"
                      className="mt-1 w-full bg-slate-950 border border-slate-700 text-white rounded-lg px-3 py-2"
                    />
                  </label>
                </div>
              )}

              {wizardStep === 2 && fType === "machine" && (
                <div className="space-y-3">
                  <div>
                    <span className="text-slate-400 block mb-1.5">Поддерживаемые виды операций</span>
                    <div className="flex flex-wrap gap-1.5">
                      {Object.entries(OP_TYPE_LABELS).map(([k, v]) => {
                        const active = fOps.includes(k);
                        return (
                          <button
                            key={k}
                            type="button"
                            onClick={() =>
                              setFOps((prev) =>
                                prev.includes(k) ? prev.filter((x) => x !== k) : [...prev, k],
                              )
                            }
                            className={clsx(
                              "px-2.5 py-1 rounded-lg border text-xs",
                              active
                                ? "bg-blue-600/25 border-blue-500 text-white"
                                : "bg-slate-950 border-slate-700 text-slate-400",
                            )}
                          >
                            {v}
                          </button>
                        );
                      })}
                    </div>
                  </div>
                  <div className="grid grid-cols-2 gap-3">
                    <label className="block">
                      <span className="text-slate-400">Конус шпинделя / револьвер</span>
                      <input
                        value={fTaper}
                        onChange={(e) => setFTaper(e.target.value)}
                        placeholder="BT40 / HSK-A63 / VDI40"
                        className="mt-1 w-full bg-slate-950 border border-slate-700 text-white rounded-lg px-3 py-2 font-mono"
                      />
                    </label>
                    <label className="block">
                      <span className="text-slate-400">Система ЧПУ</span>
                      <input
                        value={fCnc}
                        onChange={(e) => setFCnc(e.target.value)}
                        placeholder="Fanuc 0i-TF / Siemens 828D"
                        className="mt-1 w-full bg-slate-950 border border-slate-700 text-white rounded-lg px-3 py-2"
                      />
                    </label>
                    <label className="block">
                      <span className="text-slate-400">Мощность, кВт</span>
                      <input
                        type="number"
                        value={fPower}
                        onChange={(e) => setFPower(e.target.value)}
                        className="mt-1 w-full bg-slate-950 border border-slate-700 text-white rounded-lg px-3 py-2 font-mono"
                      />
                    </label>
                    <label className="block">
                      <span className="text-slate-400">Макс. обороты, об/мин</span>
                      <input
                        type="number"
                        value={fRpm}
                        onChange={(e) => setFRpm(e.target.value)}
                        className="mt-1 w-full bg-slate-950 border border-slate-700 text-white rounded-lg px-3 py-2 font-mono"
                      />
                    </label>
                  </div>
                  <div className="grid grid-cols-3 gap-2">
                    <label className="block">
                      <span className="text-slate-400">Ход X, мм</span>
                      <input value={fX} onChange={(e) => setFX(e.target.value)} className="mt-1 w-full bg-slate-950 border border-slate-700 text-white rounded-lg px-2.5 py-2 font-mono" />
                    </label>
                    <label className="block">
                      <span className="text-slate-400">Ход Y, мм</span>
                      <input value={fY} onChange={(e) => setFY(e.target.value)} className="mt-1 w-full bg-slate-950 border border-slate-700 text-white rounded-lg px-2.5 py-2 font-mono" />
                    </label>
                    <label className="block">
                      <span className="text-slate-400">Ход Z, мм</span>
                      <input value={fZ} onChange={(e) => setFZ(e.target.value)} className="mt-1 w-full bg-slate-950 border border-slate-700 text-white rounded-lg px-2.5 py-2 font-mono" />
                    </label>
                  </div>
                  <div className="grid grid-cols-2 gap-2">
                    <label className="block">
                      <span className="text-slate-400">Макс. Ø обработки, мм</span>
                      <input value={fMaxD} onChange={(e) => setFMaxD(e.target.value)} className="mt-1 w-full bg-slate-950 border border-slate-700 text-white rounded-lg px-2.5 py-2 font-mono" />
                    </label>
                    <label className="block">
                      <span className="text-slate-400">Макс. длина L, мм</span>
                      <input value={fMaxL} onChange={(e) => setFMaxL(e.target.value)} className="mt-1 w-full bg-slate-950 border border-slate-700 text-white rounded-lg px-2.5 py-2 font-mono" />
                    </label>
                  </div>
                </div>
              )}

              {wizardStep === 2 && fType === "fixture" && (
                <div className="space-y-3">
                  <label className="block">
                    <span className="text-slate-400">Схема базирования по ГОСТ 21495</span>
                    <input
                      value={fBasing}
                      onChange={(e) => setFBasing(e.target.value)}
                      className="mt-1 w-full bg-slate-950 border border-slate-700 text-white rounded-lg px-3 py-2"
                    />
                  </label>
                  <label className="block">
                    <span className="text-slate-400">Интерфейс крепления на станок / стол</span>
                    <input
                      value={fMount}
                      onChange={(e) => setFMount(e.target.value)}
                      className="mt-1 w-full bg-slate-950 border border-slate-700 text-white rounded-lg px-3 py-2"
                    />
                  </label>
                </div>
              )}

              {wizardStep === 2 && fType === "measuring_tool" && (
                <div className="space-y-3">
                  <label className="block">
                    <span className="text-slate-400">Диапазон и цена деления</span>
                    <input
                      value={fRange}
                      onChange={(e) => setFRange(e.target.value)}
                      className="mt-1 w-full bg-slate-950 border border-slate-700 text-white rounded-lg px-3 py-2"
                    />
                  </label>
                  <label className="block">
                    <span className="text-slate-400">Поверка действительна до (YYYY-MM-DD)</span>
                    <input
                      type="date"
                      value={fCalibUntil}
                      onChange={(e) => setFCalibUntil(e.target.value)}
                      className="mt-1 w-full bg-slate-950 border border-slate-700 text-white rounded-lg px-3 py-2 font-mono"
                    />
                  </label>
                </div>
              )}

              {wizardStep === 2 && fType === "workplace" && (
                <label className="block">
                  <span className="text-slate-400">Расположение / участок</span>
                  <input
                    value={fLocation}
                    onChange={(e) => setFLocation(e.target.value)}
                    placeholder="Участок сборки, пост №2"
                    className="mt-1 w-full bg-slate-950 border border-slate-700 text-white rounded-lg px-3 py-2"
                  />
                </label>
              )}

              {wizardStep === 3 && (
                <div className="space-y-3">
                  <div className="grid grid-cols-2 gap-3">
                    <label className="block">
                      <span className="text-slate-400">Стоимость станко-часа (₽/ч)</span>
                      <input
                        type="number"
                        value={fRate}
                        onChange={(e) => setFRate(e.target.value)}
                        className="mt-1 w-full bg-slate-950 border border-slate-700 text-white rounded-lg px-3 py-2 font-mono"
                      />
                    </label>
                    <label className="block">
                      <span className="text-slate-400">Разряд ЕТКС по умолчанию</span>
                      <input
                        type="number"
                        min={1}
                        max={6}
                        value={fGrade}
                        onChange={(e) => setFGrade(e.target.value)}
                        className="mt-1 w-full bg-slate-950 border border-slate-700 text-white rounded-lg px-3 py-2 font-mono"
                      />
                    </label>
                  </div>
                  <div className="bg-slate-950/60 border border-slate-800 rounded-xl p-3.5 space-y-1">
                    <div className="text-[11px] uppercase tracking-wider text-slate-400">Предпросмотр</div>
                    <div className="text-sm font-semibold text-white">
                      {fCode ? `[${fCode}] ` : ""}
                      {fName || "Без названия"}
                    </div>
                    <div className="text-slate-400">
                      Цех {fShop || "—"} • {TYPE_META[fType]?.label ?? fType} • {fRate ? `${fRate} ₽/ч` : "без тарифа"}
                    </div>
                  </div>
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
                  {saving ? "Сохранение..." : editingId ? "Сохранить паспорт" : "Добавить в парк"}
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
          setNotice("Ресурс успешно привязан к операции техпроцесса.");
          loadData();
        }}
      />
    </div>
  );
}
