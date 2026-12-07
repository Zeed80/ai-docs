"use client";

import { Suspense, useState, useEffect, useMemo } from "react";
import Link from "next/link";
import { useRouter, useSearchParams } from "next/navigation";
import clsx from "clsx";
import {
  AlertTriangle,
  ArrowLeft,
  ArrowRight,
  Calculator,
  Check,
  CheckCircle2,
  Cpu,
  FileSpreadsheet,
  Layers,
  Loader2,
  Plus,
  Sparkles,
  Trash2,
  Upload,
  Zap,
} from "lucide-react";
import { apiFetch, mutFetch } from "@/lib/auth";

interface Drawing {
  id: string;
  drawing_number: string | null;
  filename: string;
  format?: string | null;
  status?: string | null;
  title_block: {
    title?: string;
    material?: string;
    mass_kg?: number;
    scale?: string;
  } | null;
}

interface AIClarificationQuestion {
  field: string;
  question: string;
  options?: Array<{ label: string; value: string }>;
}

interface AIClarificationState {
  drawing_id: string;
  vlm_model?: string;
  missing_fields: string[];
  clarification_questions: AIClarificationQuestion[];
  inferred_blank_type?: string | null;
  drawing_analysis: {
    part_name?: string;
    designation?: string | null;
    material?: string | null;
    mass_kg?: number | null;
    part_class?: string;
    surfaces?: Array<{ name?: string; surface_type?: string; diameter_mm?: number; thread_spec?: string }>;
  };
}

interface AIPreviewMeta {
  vlm_model?: string;
  llm_model?: string;
  synthesis_source?: string;
  technologist_notes?: string;
  surfaces_count?: number;
  iso_label?: string;
}

interface BomLineItem {
  id: string;
  position?: string;
  description: string;
  quantity: number;
  unit: string;
}

interface BomItem {
  id: string;
  product_name: string;
  product_code: string | null;
  version: string;
  lines?: BomLineItem[];
}

interface EquipOption {
  id: string;
  resource_type: string;
  code: string | null;
  name: string;
  shop_code: string | null;
  hourly_rate_rub: number | null;
  machine_passport?: { operation_types?: string[]; spindle_taper?: string } | null;
}

interface WizardOpRow {
  uid: string;
  name: string;
  operation_type: string;
  gost_operation_code: string;
  department_code: string;
  worker_grade: number;
  machine_resource_id: string;
  fixture_resource_id: string;
  measuring_resource_id: string;
  to_minutes: number;
  tv_minutes: number;
  tpz_minutes: number;
  transition_text: string;
  is_subcontracted?: boolean;
  subcontract_cost_rub?: number;
}

type SourceMode = "drawing" | "bom" | "template" | "manual";

const TEMPLATE_ROUTES: Record<
  string,
  {
    title: string;
    material: string;
    blank: string;
    ops: Omit<WizardOpRow, "uid" | "machine_resource_id" | "fixture_resource_id" | "measuring_resource_id">[];
  }
> = {
  shaft: {
    title: "Вал ступенчатый (ЧПУ + ТВЧ + Шлифовка)",
    material: "Сталь 40Х ГОСТ 4543",
    blank: "Круг Ø60 ГОСТ 2590",
    ops: [
      { name: "Заготовительная (отрезка круга)", operation_type: "blank_preparation", gost_operation_code: "0210", department_code: "Ц01", worker_grade: 3, to_minutes: 2, tv_minutes: 1, tpz_minutes: 10, transition_text: "Отрезать заготовку в размер с припуском под торцовку." },
      { name: "Токарная с ЧПУ (установ А и Б)", operation_type: "turning", gost_operation_code: "4110", department_code: "Ц02", worker_grade: 4, to_minutes: 14, tv_minutes: 3.5, tpz_minutes: 25, transition_text: "Подрезать торцы, проточить ступени с припуском 0,4 мм под шлифование, нарезать резьбу." },
      { name: "Фрезерная с ЧПУ (шпоночный паз)", operation_type: "milling", gost_operation_code: "4130", department_code: "Ц02", worker_grade: 4, to_minutes: 6.5, tv_minutes: 2, tpz_minutes: 20, transition_text: "Фрезеровать шпоночный паз по ГОСТ 23360." },
      { name: "Термическая (закалка ТВЧ, кооперация)", operation_type: "heat_treatment", gost_operation_code: "0500", department_code: "КООП", worker_grade: 4, to_minutes: 15, tv_minutes: 3, tpz_minutes: 15, transition_text: "Закалить шейки до 48–52 HRC, выполнить низкий отпуск.", is_subcontracted: true, subcontract_cost_rub: 450 },
      { name: "Круглошлифовальная (чистовая)", operation_type: "grinding", gost_operation_code: "4150", department_code: "Ц02", worker_grade: 5, to_minutes: 11, tv_minutes: 3, tpz_minutes: 25, transition_text: "Шлифовать посадочные шейки в размер чертежа, Ra 0.4." },
      { name: "Контрольная (ОТК)", operation_type: "quality_control", gost_operation_code: "0900", department_code: "ОТК", worker_grade: 4, to_minutes: 5, tv_minutes: 1.5, tpz_minutes: 5, transition_text: "Проконтролировать размеры, биение, твёрдость HRC и Ra." },
    ],
  },
  housing_mill: {
    title: "Корпусная деталь (Фрезерный ОЦ + ОТК)",
    material: "Сталь 45 ГОСТ 1050",
    blank: "Плита 140×100×50 мм",
    ops: [
      { name: "Заготовительная (раскрой плиты)", operation_type: "blank_preparation", gost_operation_code: "0210", department_code: "Ц01", worker_grade: 3, to_minutes: 3.5, tv_minutes: 1.5, tpz_minutes: 10, transition_text: "Отрезать плиту с припуском 4 мм на сторону." },
      { name: "Фрезерная с ЧПУ (установ А)", operation_type: "milling", gost_operation_code: "4130", department_code: "Ц02", worker_grade: 5, to_minutes: 24, tv_minutes: 4.5, tpz_minutes: 30, transition_text: "Фрезеровать базовую плоскость, карманы, расточить отверстия H7." },
      { name: "Фрезерная с ЧПУ (установ Б)", operation_type: "milling", gost_operation_code: "4130", department_code: "Ц02", worker_grade: 4, to_minutes: 16, tv_minutes: 3.5, tpz_minutes: 25, transition_text: "Установить на базу А, фрезеровать верхнюю плоскость в размер." },
      { name: "Слесарная (заусенцы, промывка)", operation_type: "benchwork", gost_operation_code: "5010", department_code: "Ц04", worker_grade: 3, to_minutes: 5, tv_minutes: 1, tpz_minutes: 5, transition_text: "Притупить кромки, промыть резьбовые отверстия." },
      { name: "Контрольная (ОТК / КИМ)", operation_type: "quality_control", gost_operation_code: "0900", department_code: "ОТК", worker_grade: 5, to_minutes: 7, tv_minutes: 2, tpz_minutes: 10, transition_text: "Проконтролировать межосевые расстояния и перпендикулярность." },
    ],
  },
  sheet_bracket: {
    title: "Кронштейн из листа (Лазер + Гибка + Порошок)",
    material: "Сталь 09Г2С s=3 мм",
    blank: "Лист s=3 мм ГОСТ 19903",
    ops: [
      { name: "Лазерная резка контура", operation_type: "laser_cutting", gost_operation_code: "0220", department_code: "Ц03", worker_grade: 4, to_minutes: 1.8, tv_minutes: 0.6, tpz_minutes: 12, transition_text: "Вырезать развёртку детали по УП ЧПУ." },
      { name: "Гибочная на листогибе ЧПУ", operation_type: "bending", gost_operation_code: "0310", department_code: "Ц03", worker_grade: 4, to_minutes: 2.5, tv_minutes: 1, tpz_minutes: 15, transition_text: "Выполнить гибы по линиям гиба, выдержать углы 90°±30'." },
      { name: "Порошковая окраска RAL", operation_type: "painting", gost_operation_code: "0610", department_code: "Ц04", worker_grade: 3, to_minutes: 6, tv_minutes: 2, tpz_minutes: 15, transition_text: "Обезжирить, нанести порошок 70–90 мкм, полимеризовать." },
      { name: "Контрольная (ОТК)", operation_type: "quality_control", gost_operation_code: "0900", department_code: "ОТК", worker_grade: 4, to_minutes: 2, tv_minutes: 0.5, tpz_minutes: 5, transition_text: "Проверить геометрию гибов и качество покрытия." },
    ],
  },
};

const MATERIAL_PRESETS = [
  "Сталь 45 ГОСТ 1050",
  "Сталь 40Х ГОСТ 4543",
  "Сталь 09Г2С ГОСТ 19281",
  "12Х18Н10Т ГОСТ 5632",
  "Д16Т ГОСТ 4784",
  "СЧ20 ГОСТ 1412",
];

function NewTechProcessWizardInner() {
  const router = useRouter();
  const searchParams = useSearchParams();
  const preselectedDrawingId = searchParams.get("drawing_id");

  const [step, setStep] = useState<1 | 2 | 3 | 4>(1);
  const [mode, setMode] = useState<SourceMode>(preselectedDrawingId ? "drawing" : "template");

  // External data
  const [drawings, setDrawings] = useState<Drawing[]>([]);
  const [boms, setBoms] = useState<BomItem[]>([]);
  const [equipment, setEquipment] = useState<EquipOption[]>([]);

  // Step 1 fields
  const [selectedDrawingId, setSelectedDrawingId] = useState(preselectedDrawingId ?? "");
  const [selectedBomId, setSelectedBomId] = useState("");
  const [isWelded, setIsWelded] = useState(false);
  const [genChildParts, setGenChildParts] = useState(true);
  const [selectedTemplate, setSelectedTemplate] = useState("shaft");
  const [productName, setProductName] = useState("");
  const [productCode, setProductCode] = useState("");
  const [planScope, setPlanScope] = useState<"part" | "assembly" | "welded_assembly">("part");
  const [estdLitera, setEstdLitera] = useState("П");
  const [batchSize, setBatchSize] = useState(10);
  const [annualQty, setAnnualQty] = useState(100);

  // Step 2 fields (Material, Blank & Embedded Allowance Calc)
  const [material, setMaterial] = useState("Сталь 40Х ГОСТ 4543");
  const [blankType, setBlankType] = useState("Круг Ø60 ГОСТ 2590");
  const [alNominal, setAlNominal] = useState("50");
  const [alTol, setAlTol] = useState("h6");
  const [alRa, setAlRa] = useState("0.4");
  const [alHeat, setAlHeat] = useState(true);
  const [alResult, setAlResult] = useState<{
    total_allowance_mm: number;
    recommended_blank_dim_mm: number;
    stages: Array<{ stage: string; dim_text: string; allowance_mm: number }>;
  } | null>(null);

  // Step 3 fields (Route + Equipment + Fixture + KIP Builder)
  const [routeOps, setRouteOps] = useState<WizardOpRow[]>([]);
  const [autoEquipOnSave, setAutoEquipOnSave] = useState(true);

  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  // AI Drawing Synthesis state
  const [uploadingDrawing, setUploadingDrawing] = useState(false);
  const [forceReanalyzeVlm, setForceReanalyzeVlm] = useState(false);
  const [aiUserHint, setAiUserHint] = useState("");
  const [aiStageIdx, setAiStageIdx] = useState(0);
  const [aiClarification, setAiClarification] = useState<AIClarificationState | null>(null);
  const [clarifyMaterial, setClarifyMaterial] = useState("");
  const [clarifyBlank, setClarifyBlank] = useState("");
  const [aiPreviewMeta, setAiPreviewMeta] = useState<AIPreviewMeta | null>(null);

  const loadDrawings = async () => {
    try {
      const r = await apiFetch("/api/drawings?page_size=100");
      const d = r.ok ? await r.json() : { items: [] };
      setDrawings(d.items ?? d.drawings ?? []);
    } catch {
      setDrawings([]);
    }
  };

  useEffect(() => {
    loadDrawings();

    apiFetch("/api/boms?limit=50")
      .then((r) => (r.ok ? r.json() : { items: [] }))
      .then((d) => setBoms(d.items ?? []))
      .catch(() => setBoms([]));

    apiFetch("/api/equipment/resources")
      .then((r) => (r.ok ? r.json() : { items: [] }))
      .then((d) => setEquipment(d.items ?? []))
      .catch(() => setEquipment([]));
  }, []);

  // Animate AI pipeline stages while synthesis is running
  useEffect(() => {
    if (!submitting || mode !== "drawing") {
      setAiStageIdx(0);
      return;
    }
    const timer = window.setInterval(() => {
      setAiStageIdx((prev) => (prev < 2 ? prev + 1 : 2));
    }, 3500);
    return () => window.clearInterval(timer);
  }, [submitting, mode]);

  const selectedDrawing = drawings.find((d) => d.id === selectedDrawingId) ?? null;

  const handleUploadNewDrawing = async (file: File | null) => {
    if (!file) return;
    setUploadingDrawing(true);
    setError(null);
    setAiClarification(null);
    try {
      const fd = new FormData();
      fd.append("file", file);
      const res = await mutFetch("/api/drawings", { method: "POST", body: fd });
      if (!res.ok) throw new Error(await res.text());
      const data = await res.json();
      await loadDrawings();
      if (data.drawing_id) {
        setSelectedDrawingId(data.drawing_id);
        setForceReanalyzeVlm(true);
      }
    } catch (err) {
      setError(`Не удалось загрузить чертёж: ${String(err)}`);
    } finally {
      setUploadingDrawing(false);
    }
  };

  const handleRunAiDrawingSynthesis = async (
    commitPlan: boolean,
    overrides?: { material?: string; blankType?: string },
  ) => {
    if (!selectedDrawingId) {
      setError("Выберите чертёж из архива или загрузите новый файл чертежа");
      return;
    }
    setSubmitting(true);
    setError(null);
    setAiStageIdx(0);
    try {
      const res = await mutFetch("/api/technology/process-plans/ai-synthesize-from-drawing", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          drawing_id: selectedDrawingId,
          batch_size: batchSize,
          annual_program_qty: annualQty,
          estd_litera: estdLitera,
          tp_type: batchSize >= 10 ? "типовой" : "единичный",
          material_override: (overrides?.material ?? clarifyMaterial).trim() || null,
          blank_type_override: (overrides?.blankType ?? clarifyBlank).trim() || null,
          user_hint: aiUserHint.trim() || null,
          force_reanalyze: forceReanalyzeVlm && !overrides?.material,
          auto_equip: autoEquipOnSave,
          auto_normcontrol: true,
          commit_plan: commitPlan,
          created_by: "user",
        }),
      });
      if (!res.ok) {
        const txt = await res.text();
        throw new Error(txt || `HTTP ${res.status}`);
      }
      const d = await res.json();

      if (d.status === "needs_clarification") {
        setAiClarification(d as AIClarificationState);
        if (d.inferred_blank_type && !clarifyBlank) {
          setClarifyBlank(d.inferred_blank_type);
        }
        await loadDrawings();
        setSubmitting(false);
        return;
      }

      setAiClarification(null);

      if (d.status === "created" && d.plan_id) {
        router.push(`/technology/${d.plan_id}`);
        return;
      }

      if (d.status === "preview") {
        setProductName(d.product_name || d.drawing_analysis?.part_name || "");
        setProductCode(d.product_code || d.drawing_analysis?.designation || "");
        if (d.material) setMaterial(d.material);
        if (d.blank_type) setBlankType(d.blank_type);
        setAiPreviewMeta({
          vlm_model: d.vlm_model,
          llm_model: d.llm_model,
          synthesis_source: d.synthesis_source,
          technologist_notes: d.technologist_notes,
          surfaces_count: d.drawing_analysis?.surfaces?.length ?? 0,
          iso_label: d.iso_material ? `ISO ${d.iso_material.group} — ${d.iso_material.label}` : undefined,
        });
        const previewOps: WizardOpRow[] = (d.operations ?? []).map(
          (op: Record<string, unknown>, idx: number) => ({
            uid: `ai-op-${idx}-${Date.now()}`,
            name: String(op.name ?? `Операция ${(idx + 1) * 5}`),
            operation_type: String(op.operation_type ?? "milling"),
            gost_operation_code: String(op.gost_operation_code ?? "4130"),
            department_code: String(op.department_code ?? "Ц02"),
            worker_grade: Number(op.worker_grade ?? 4),
            machine_resource_id: String(op.machine_resource_id ?? ""),
            fixture_resource_id: String(op.fixture_resource_id ?? ""),
            measuring_resource_id: String(op.measuring_resource_id ?? ""),
            to_minutes: Number(op.to_minutes ?? 5),
            tv_minutes: Number(op.tv_minutes ?? 1.5),
            tpz_minutes: Number(op.tpz_minutes ?? 15),
            transition_text: String(op.transition_text ?? ""),
          }),
        );
        setRouteOps(previewOps);
        setStep(3);
        setSubmitting(false);
        return;
      }
      setSubmitting(false);
    } catch (err) {
      setError(String(err));
      setSubmitting(false);
    }
  };

  const machines = useMemo(
    () => equipment.filter((e) => e.resource_type === "machine" || e.resource_type === "workplace"),
    [equipment],
  );
  const fixtures = useMemo(() => equipment.filter((e) => e.resource_type === "fixture"), [equipment]);
  const kips = useMemo(() => equipment.filter((e) => e.resource_type === "measuring_tool"), [equipment]);

  const applyTemplateToRoute = (tplKey: string) => {
    const tpl = TEMPLATE_ROUTES[tplKey];
    if (!tpl) return;
    setSelectedTemplate(tplKey);
    setMaterial(tpl.material);
    setBlankType(tpl.blank);
    setRouteOps(
      tpl.ops.map((o, i) => ({
        ...o,
        uid: `op-${tplKey}-${i}`,
        machine_resource_id: "",
        fixture_resource_id: "",
        measuring_resource_id: "",
      })),
    );
  };

  useEffect(() => {
    if (mode === "template" && routeOps.length === 0) {
      applyTemplateToRoute(selectedTemplate);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [mode]);

  const handleAutoMatchInWizard = () => {
    setRouteOps((prev) =>
      prev.map((op) => {
        if (op.is_subcontracted) return op;
        const m =
          machines.find((x) => (x.machine_passport?.operation_types ?? []).includes(op.operation_type)) ??
          machines.find((x) => x.name.toLowerCase().includes(op.name.split(" ")[0].toLowerCase().slice(0, 4)));
        const fx =
          op.operation_type === "turning"
            ? fixtures.find((f) => f.name.toLowerCase().includes("патрон"))
            : op.operation_type === "milling"
              ? fixtures.find((f) => f.name.toLowerCase().includes("тиск"))
              : fixtures[0];
        const kp = kips[0];
        return {
          ...op,
          machine_resource_id: op.machine_resource_id || m?.id || "",
          fixture_resource_id: op.fixture_resource_id || fx?.id || "",
          measuring_resource_id: op.measuring_resource_id || kp?.id || "",
        };
      }),
    );
  };

  const handleCalcAllowances = async () => {
    try {
      const r = await mutFetch("/api/technology/calculate-allowances", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          surface_type: "external_cylinder",
          nominal_mm: Number(alNominal) || 50,
          tolerance: alTol || null,
          roughness_ra: Number(alRa) || null,
          heat_treated: alHeat,
        }),
      });
      if (r.ok) {
        const d = await r.json();
        setAlResult(d);
        if (d.recommended_blank_dim_mm) {
          setBlankType(`Круг Ø${Math.ceil(d.recommended_blank_dim_mm)} ГОСТ 2590`);
        }
      }
    } catch {
      // ignore
    }
  };

  const selectedBom = boms.find((b) => b.id === selectedBomId) ?? null;

  const estimatedTotalMin = useMemo(
    () =>
      routeOps.reduce(
        (acc, o) => acc + o.to_minutes * 1.1 + o.tv_minutes + o.tpz_minutes / Math.max(1, batchSize),
        0,
      ),
    [routeOps, batchSize],
  );

  const handleCreate = async () => {
    if (mode === "drawing" && routeOps.length === 0) {
      await handleRunAiDrawingSynthesis(true);
      return;
    }
    setSubmitting(true);
    setError(null);
    try {
      if (mode === "bom") {
        if (!selectedBomId) throw new Error("Выберите спецификацию (BOM) на Шаге 1");
        const res = await mutFetch("/api/technology/process-plans/generate-from-bom", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            bom_id: selectedBomId,
            is_welded: isWelded,
            batch_size: batchSize,
            generate_child_part_plans: genChildParts,
            created_by: "user",
          }),
        });
        if (!res.ok) throw new Error(await res.text());
        const d = await res.json();
        router.push(`/technology/${d.process_plan_id}`);
        return;
      }

      const finalName =
        productName.trim() ||
        (mode === "drawing" ? selectedDrawing?.title_block?.title || selectedDrawing?.filename : "") ||
        (mode === "template" ? TEMPLATE_ROUTES[selectedTemplate]?.title : "") ||
        "Новый техпроцесс";
      const res = await mutFetch("/api/technology/process-plans/create-manual", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          product_name: finalName,
          product_code: productCode.trim() || selectedDrawing?.drawing_number || null,
          drawing_id: mode === "drawing" && selectedDrawingId ? selectedDrawingId : null,
          plan_scope: planScope,
          estd_litera: estdLitera,
          material: material.trim() || null,
          blank_type: blankType.trim() || null,
          batch_size_default: batchSize,
          annual_program_qty: annualQty,
          auto_equip: autoEquipOnSave,
          template_preset: routeOps.length === 0 && mode === "template" ? selectedTemplate : null,
          custom_operations:
            routeOps.length > 0
              ? routeOps.map((o) => ({
                  name: o.name,
                  operation_type: o.operation_type,
                  gost_operation_code: o.gost_operation_code,
                  department_code: o.department_code,
                  worker_grade: o.worker_grade,
                  machine_resource_id: o.machine_resource_id || null,
                  fixture_resource_id: o.fixture_resource_id || null,
                  measuring_resource_id: o.measuring_resource_id || null,
                  to_minutes: o.to_minutes,
                  tv_minutes: o.tv_minutes,
                  tpz_minutes: o.tpz_minutes,
                  transition_text: o.transition_text,
                  is_subcontracted: Boolean(o.is_subcontracted),
                  subcontract_cost_rub: o.subcontract_cost_rub ?? null,
                }))
              : null,
          created_by: "user",
        }),
      });
      if (!res.ok) throw new Error(await res.text());
      const d = await res.json();
      router.push(`/technology/${d.id}`);
    } catch (err) {
      setError(String(err));
      setSubmitting(false);
    }
  };

  return (
    <div className="p-4 sm:p-6 max-w-6xl mx-auto space-y-5 min-w-0">
      {/* Header + Breadcrumb */}
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div>
          <div className="text-xs text-slate-400">
            <Link href="/technology" className="hover:text-slate-200">
              Техпроцессы
            </Link>{" "}
            / <span className="text-slate-200">Пошаговый мастер создания ТП</span>
          </div>
          <h1 className="text-xl sm:text-2xl font-bold text-white mt-0.5">
            Мастер создания технологического процесса
          </h1>
        </div>
      </div>

      {/* Adaptive Progress Bar: Direct 1-Step AI / BOM Mode vs 4-Step Manual Wizard */}
      {mode === "drawing" && step === 1 && routeOps.length === 0 ? (
        <div className="rounded-xl border border-emerald-500/40 bg-emerald-950/20 px-4 py-3 flex flex-wrap items-center justify-between gap-2 text-xs">
          <div className="flex items-center gap-2.5">
            <div className="w-7 h-7 rounded-full bg-emerald-600/30 border border-emerald-500/50 flex items-center justify-center shrink-0">
              <Sparkles className="w-4 h-4 text-emerald-300" />
            </div>
            <div>
              <div className="font-semibold text-white">
                ИИ-синтез ТП из чертежа ГОСТ в 1 шаг (VLM + ИИ-технолог)
              </div>
              <div className="text-[11px] text-slate-300">
                Пошаговое заполнение не требуется: ИИ сам прочитает штамп, поверхности и техтребования, подберёт станки парка, оснастку, инструмент и нормы времени.
              </div>
            </div>
          </div>
          <span className="px-2.5 py-1 rounded-full bg-emerald-600/20 border border-emerald-500/40 text-emerald-200 font-mono text-[11px]">
            1 шаг · Авто-ИИ
          </span>
        </div>
      ) : (
        <div className="grid grid-cols-2 lg:grid-cols-4 gap-2">
          {(
            [
              [1, "Шаг 1", "Источник и паспорт"],
              [2, "Шаг 2", "Заготовка и припуски"],
              [3, "Шаг 3", "Маршрут, станки и оснастка"],
              [4, "Шаг 4", "Проверка и выпуск ТП"],
            ] as const
          ).map(([num, k, title]) => {
            const active = step === num;
            const done = step > num;
            return (
              <button
                key={num}
                type="button"
                onClick={() => setStep(num)}
                className={clsx(
                  "text-left px-3.5 py-2.5 rounded-xl border transition-all flex items-center gap-2.5",
                  active
                    ? "bg-blue-600/20 border-blue-500 text-white ring-1 ring-blue-500/40"
                    : done
                      ? "bg-emerald-950/30 border-emerald-500/40 text-emerald-200"
                      : "bg-slate-900 border-slate-800 text-slate-400 hover:border-slate-700",
                )}
              >
                <div
                  className={clsx(
                    "w-6 h-6 rounded-full flex items-center justify-center text-xs font-mono font-bold shrink-0",
                    active
                      ? "bg-blue-600 text-white"
                      : done
                        ? "bg-emerald-600 text-white"
                        : "bg-slate-800 text-slate-400",
                  )}
                >
                  {done ? <Check className="w-3.5 h-3.5" /> : num}
                </div>
                <div className="min-w-0">
                  <div className="text-[10px] uppercase tracking-wider opacity-70">{k}</div>
                  <div className="text-xs font-semibold truncate">{title}</div>
                </div>
              </button>
            );
          })}
        </div>
      )}

      {error && (
        <div className="bg-red-950/60 border border-red-500/40 text-red-200 text-xs px-4 py-2.5 rounded-lg">
          {error}
        </div>
      )}

      <div className="grid grid-cols-1 lg:grid-cols-12 gap-5">
        {/* Main Step Body */}
        <div className="lg:col-span-8 bg-slate-900 border border-slate-800 rounded-xl p-5 space-y-5 text-xs">
          {/* STEP 1 */}
          {step === 1 && (
            <div className="space-y-4">
              <div className="grid grid-cols-1 sm:grid-cols-2 gap-2.5">
                {(
                  [
                    ["template", "Типовой маршрут (Вал / Корпус / Лист)", "Готовая цепочка операций + подбор станков парка", Layers],
                    ["bom", "Сборка / Сварка из BOM (Авто)", "Автосинтез ТП со 100% разноской позиций КД", FileSpreadsheet],
                    ["drawing", "Из чертежа ГОСТ (ИИ)", "Распознавание геометрии, поверхностей и припусков", Sparkles],
                    ["manual", "Ручное пошаговое проектирование", "Сборка маршрута с нуля в конструкторе Шага 3", Cpu],
                  ] as const
                ).map(([m, title, desc, Icon]) => (
                  <button
                    key={m}
                    type="button"
                    onClick={() => {
                      setMode(m);
                      setAiClarification(null);
                      setAiPreviewMeta(null);
                      if (m === "bom") setPlanScope(isWelded ? "welded_assembly" : "assembly");
                      else if (m === "template") applyTemplateToRoute(selectedTemplate);
                      else if (m === "drawing") setRouteOps([]);
                    }}
                    className={clsx(
                      "text-left p-3.5 rounded-xl border transition-all flex items-start gap-3",
                      mode === m
                        ? "bg-blue-600/20 border-blue-500 text-white"
                        : "bg-slate-950/60 border-slate-800 text-slate-300 hover:border-slate-700",
                    )}
                  >
                    <Icon className={clsx("w-4 h-4 mt-0.5 shrink-0", mode === m ? "text-blue-400" : "text-slate-500")} />
                    <div>
                      <div className="font-semibold text-xs">{title}</div>
                      <div className="text-[11px] text-slate-400 mt-0.5">{desc}</div>
                    </div>
                  </button>
                ))}
              </div>

              {mode === "drawing" && (
                <div className="space-y-4 pt-2 border-t border-slate-800">
                  <div className="grid grid-cols-1 sm:grid-cols-12 gap-3 items-end">
                    <label className="block sm:col-span-8">
                      <span className="text-slate-400">Чертёж из архива</span>
                      <select
                        value={selectedDrawingId}
                        onChange={(e) => {
                          setSelectedDrawingId(e.target.value);
                          setAiClarification(null);
                          setClarifyMaterial("");
                          setClarifyBlank("");
                          setRouteOps([]);
                        }}
                        className="mt-1 w-full bg-slate-950 border border-slate-700 text-white rounded-lg px-3 py-2"
                      >
                        <option value="">— Выберите чертёж —</option>
                        {drawings.map((d) => (
                          <option key={d.id} value={d.id}>
                            {d.drawing_number ? `[${d.drawing_number}] ` : ""}
                            {d.title_block?.title || d.filename}
                            {d.title_block?.material ? ` · ${d.title_block.material}` : " (материал не указан)"}
                          </option>
                        ))}
                      </select>
                    </label>
                    <div className="sm:col-span-4">
                      <label className="w-full inline-flex items-center justify-center gap-1.5 px-3 py-2 rounded-lg border border-dashed border-blue-500/60 bg-blue-950/25 hover:bg-blue-950/40 text-blue-200 cursor-pointer font-medium">
                        {uploadingDrawing ? (
                          <Loader2 className="w-3.5 h-3.5 animate-spin" />
                        ) : (
                          <Upload className="w-3.5 h-3.5" />
                        )}
                        <span>{uploadingDrawing ? "Загрузка..." : "Загрузить новый файл"}</span>
                        <input
                          type="file"
                          className="hidden"
                          accept=".pdf,.png,.jpg,.jpeg,.webp,.bmp,.tiff,.dxf,.dwg,.step,.stp,.iges,.svg"
                          disabled={uploadingDrawing}
                          onChange={(e) => handleUploadNewDrawing(e.target.files?.[0] ?? null)}
                        />
                      </label>
                    </div>
                  </div>

                  {selectedDrawing && (
                    <div className="rounded-lg border border-slate-800 bg-slate-950/70 p-3 flex flex-wrap items-center justify-between gap-2 text-[11px]">
                      <div className="space-y-0.5">
                        <div className="text-white font-semibold">
                          {selectedDrawing.drawing_number ? `[${selectedDrawing.drawing_number}] ` : ""}
                          {selectedDrawing.title_block?.title || selectedDrawing.filename}
                        </div>
                        <div className="text-slate-400">
                          Материал:{" "}
                          <span className={selectedDrawing.title_block?.material ? "text-emerald-300 font-medium" : "text-amber-300"}>
                            {selectedDrawing.title_block?.material || "будет распознан VLM или запрошен у вас"}
                          </span>
                          {selectedDrawing.title_block?.mass_kg != null && (
                            <> · Масса: <span className="text-slate-200">{selectedDrawing.title_block.mass_kg} кг</span></>
                          )}
                          {selectedDrawing.format && (
                            <> · Формат: <span className="uppercase font-mono text-slate-300">{selectedDrawing.format}</span></>
                          )}
                        </div>
                      </div>
                      <label className="inline-flex items-center gap-1.5 text-slate-300 cursor-pointer">
                        <input
                          type="checkbox"
                          checked={forceReanalyzeVlm}
                          onChange={(e) => setForceReanalyzeVlm(e.target.checked)}
                        />
                        Перечитать штамп и геометрию VLM заново
                      </label>
                    </div>
                  )}

                  <div className="grid grid-cols-2 sm:grid-cols-4 gap-2.5">
                    <label className="block">
                      <span className="text-slate-400">Партия, шт</span>
                      <input
                        type="number"
                        min={1}
                        value={batchSize}
                        onChange={(e) => setBatchSize(Math.max(1, Number(e.target.value) || 1))}
                        className="mt-1 w-full bg-slate-950 border border-slate-700 text-white rounded-lg px-2.5 py-2 font-mono"
                      />
                    </label>
                    <label className="block">
                      <span className="text-slate-400">Год, шт</span>
                      <input
                        type="number"
                        min={1}
                        value={annualQty}
                        onChange={(e) => setAnnualQty(Math.max(1, Number(e.target.value) || 1))}
                        className="mt-1 w-full bg-slate-950 border border-slate-700 text-white rounded-lg px-2.5 py-2 font-mono"
                      />
                    </label>
                    <label className="block">
                      <span className="text-slate-400">Литера ЕСТД</span>
                      <select
                        value={estdLitera}
                        onChange={(e) => setEstdLitera(e.target.value)}
                        className="mt-1 w-full bg-slate-950 border border-slate-700 text-white rounded-lg px-2.5 py-2 font-mono"
                      >
                        <option value="П">П</option>
                        <option value="О1">О1</option>
                        <option value="А">А</option>
                      </select>
                    </label>
                    <label className="flex items-end pb-2 gap-2 text-slate-200">
                      <input
                        type="checkbox"
                        checked={autoEquipOnSave}
                        onChange={(e) => setAutoEquipOnSave(e.target.checked)}
                      />
                      Автоподбор парка
                    </label>
                  </div>

                  <label className="block">
                    <span className="text-slate-400">Пожелания ИИ-технологу (необязательно)</span>
                    <input
                      value={aiUserHint}
                      onChange={(e) => setAiUserHint(e.target.value)}
                      placeholder="Например: выполнить на 4-осевом ОЦ за 2 установа, использовать отливку ГОСТ 26645"
                      className="mt-1 w-full bg-slate-950 border border-slate-700 text-white rounded-lg px-3 py-2"
                    />
                  </label>

                  {/* Live AI Progress Indicator */}
                  {submitting && (
                    <div className="rounded-xl border border-blue-500/40 bg-blue-950/30 p-4 space-y-2.5">
                      <div className="flex items-center gap-2 text-blue-200 font-semibold">
                        <Loader2 className="w-4 h-4 animate-spin text-blue-400" />
                        ИИ-технолог анализирует чертёж и синтезирует техпроцесс...
                      </div>
                      <div className="grid grid-cols-1 sm:grid-cols-3 gap-2 text-[11px]">
                        {[
                          "1. Чтение штампа ГОСТ 2.104 и поверхностей (VLM)",
                          "2. Проверка материала ISO 513 и допусков",
                          "3. Синтез маршрута, переходов и подбор станков (LLM)",
                        ].map((label, i) => (
                          <div
                            key={label}
                            className={clsx(
                              "px-2.5 py-1.5 rounded-lg border",
                              aiStageIdx > i
                                ? "bg-emerald-950/40 border-emerald-500/40 text-emerald-200"
                                : aiStageIdx === i
                                  ? "bg-blue-600/20 border-blue-400 text-white"
                                  : "bg-slate-950/60 border-slate-800 text-slate-500",
                            )}
                          >
                            {label}
                          </div>
                        ))}
                      </div>
                    </div>
                  )}

                  {/* Interactive AI Clarification Card when material/surfaces unreadable */}
                  {aiClarification && !submitting && (
                    <div className="rounded-xl border border-amber-500/50 bg-amber-950/25 p-4 space-y-3">
                      <div className="flex items-start gap-2.5">
                        <AlertTriangle className="w-4 h-4 text-amber-400 shrink-0 mt-0.5" />
                        <div className="space-y-1">
                          <div className="font-semibold text-amber-200">
                            ИИ требуется уточнение данных по чертежу
                          </div>
                          <p className="text-slate-200 text-[11px] leading-relaxed">
                            {aiClarification.clarification_questions[0]?.question ||
                              "Укажите марку материала и вид заготовки, чтобы ИИ точно подобрал станки, инструмент и режимы резания."}
                          </p>
                        </div>
                      </div>

                      <div className="flex flex-wrap gap-1.5">
                        {MATERIAL_PRESETS.map((mp) => (
                          <button
                            key={mp}
                            type="button"
                            onClick={() => setClarifyMaterial(mp)}
                            className={clsx(
                              "px-2.5 py-1 rounded-lg border text-[11px]",
                              clarifyMaterial === mp
                                ? "bg-amber-600/30 border-amber-400 text-white"
                                : "bg-slate-950 border-slate-700 text-slate-300 hover:border-slate-500",
                            )}
                          >
                            {mp}
                          </button>
                        ))}
                      </div>

                      <div className="grid grid-cols-1 sm:grid-cols-2 gap-2.5">
                        <label className="block">
                          <span className="text-slate-300">Марка материала *</span>
                          <input
                            value={clarifyMaterial}
                            onChange={(e) => setClarifyMaterial(e.target.value)}
                            placeholder="Например: СЧ20 ГОСТ 1412 или Сталь 45"
                            className="mt-1 w-full bg-slate-950 border border-amber-500/40 text-white rounded-lg px-3 py-1.5"
                          />
                        </label>
                        <label className="block">
                          <span className="text-slate-300">Вид заготовки (необязательно)</span>
                          <input
                            value={clarifyBlank}
                            onChange={(e) => setClarifyBlank(e.target.value)}
                            placeholder="отливка / прокат / поковка / лист"
                            className="mt-1 w-full bg-slate-950 border border-slate-700 text-white rounded-lg px-3 py-1.5"
                          />
                        </label>
                      </div>

                      <div className="flex flex-wrap gap-2">
                        <button
                          type="button"
                          disabled={!clarifyMaterial.trim() || submitting}
                          onClick={() =>
                            handleRunAiDrawingSynthesis(true, {
                              material: clarifyMaterial,
                              blankType: clarifyBlank,
                            })
                          }
                          className="inline-flex items-center gap-1.5 px-4 py-1.5 rounded-lg bg-emerald-600 hover:bg-emerald-500 disabled:opacity-40 text-white font-semibold"
                        >
                          <Sparkles className="w-3.5 h-3.5" />
                          Подтвердить и создать ТП с ИИ
                        </button>
                        <button
                          type="button"
                          disabled={!clarifyMaterial.trim() || submitting}
                          onClick={() =>
                            handleRunAiDrawingSynthesis(false, {
                              material: clarifyMaterial,
                              blankType: clarifyBlank,
                            })
                          }
                          className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg bg-slate-800 hover:bg-slate-700 disabled:opacity-40 text-slate-200 font-medium"
                        >
                          Подтвердить и проверить маршрут вручную
                        </button>
                      </div>
                    </div>
                  )}
                </div>
              )}

              {mode === "bom" && (
                <div className="space-y-3">
                  <label className="block">
                    <span className="text-slate-400">Выберите спецификацию (BOM)</span>
                    <select
                      value={selectedBomId}
                      onChange={(e) => setSelectedBomId(e.target.value)}
                      className="mt-1 w-full bg-slate-950 border border-slate-700 text-white rounded-lg px-3 py-2"
                    >
                      <option value="">— Выберите спецификацию —</option>
                      {boms.map((b) => (
                        <option key={b.id} value={b.id}>
                          {b.product_code ? `[${b.product_code}] ` : ""}
                          {b.product_name} ({b.lines?.length ?? 0} поз.)
                        </option>
                      ))}
                    </select>
                  </label>
                  <div className="flex flex-wrap gap-4">
                    <label className="inline-flex items-center gap-2 text-slate-200">
                      <input
                        type="checkbox"
                        checked={isWelded}
                        onChange={(e) => {
                          setIsWelded(e.target.checked);
                          setPlanScope(e.target.checked ? "welded_assembly" : "assembly");
                        }}
                      />
                      Сварная конструкция (ГОСТ 3.1705)
                    </label>
                    <label className="inline-flex items-center gap-2 text-slate-200">
                      <input
                        type="checkbox"
                        checked={genChildParts}
                        onChange={(e) => setGenChildParts(e.target.checked)}
                      />
                      Создать дочерние ТП на собственные детали
                    </label>
                  </div>
                  {selectedBom && (selectedBom.lines?.length ?? 0) > 0 && (
                    <div className="border border-slate-800 rounded-lg overflow-hidden">
                      <div className="px-3 py-1.5 bg-slate-950 text-[11px] font-semibold text-slate-400">
                        Состав выбранной спецификации ({selectedBom.lines?.length} поз.)
                      </div>
                      <div className="max-h-36 overflow-y-auto divide-y divide-slate-800">
                        {selectedBom.lines?.map((ln, idx) => (
                          <div key={ln.id} className="px-3 py-1.5 flex justify-between text-[11px]">
                            <span className="text-slate-200 truncate">
                              {ln.position || idx + 1}. {ln.description}
                            </span>
                            <span className="font-mono text-slate-400 shrink-0">
                              {ln.quantity} {ln.unit}
                            </span>
                          </div>
                        ))}
                      </div>
                    </div>
                  )}
                </div>
              )}

              {mode === "template" && (
                <div className="grid grid-cols-1 sm:grid-cols-3 gap-2">
                  {Object.entries(TEMPLATE_ROUTES).map(([k, tpl]) => (
                    <button
                      key={k}
                      type="button"
                      onClick={() => applyTemplateToRoute(k)}
                      className={clsx(
                        "text-left p-3 rounded-lg border transition-colors",
                        selectedTemplate === k
                          ? "bg-emerald-600/20 border-emerald-500 text-white"
                          : "bg-slate-950/60 border-slate-800 text-slate-300",
                      )}
                    >
                      <div className="font-semibold">{tpl.title}</div>
                      <div className="text-[11px] text-slate-400 mt-1">{tpl.ops.length} операций</div>
                    </button>
                  ))}
                </div>
              )}

              {(mode === "template" || mode === "manual") && (
                <div className="grid grid-cols-1 sm:grid-cols-2 gap-3 pt-2 border-t border-slate-800">
                  <label className="block">
                    <span className="text-slate-400">Наименование изделия *</span>
                    <input
                      value={productName}
                      onChange={(e) => setProductName(e.target.value)}
                      placeholder="Вал приводной Ø50"
                      className="mt-1 w-full bg-slate-950 border border-slate-700 text-white rounded-lg px-3 py-2"
                    />
                  </label>
                  <label className="block">
                    <span className="text-slate-400">Обозначение (КД)</span>
                    <input
                      value={productCode}
                      onChange={(e) => setProductCode(e.target.value)}
                      placeholder="АБВГ.715111.001"
                      className="mt-1 w-full bg-slate-950 border border-slate-700 text-white rounded-lg px-3 py-2 font-mono"
                    />
                  </label>
                  <label className="block">
                    <span className="text-slate-400">Тип объекта</span>
                    <select
                      value={planScope}
                      onChange={(e) => setPlanScope(e.target.value as "part" | "assembly" | "welded_assembly")}
                      className="mt-1 w-full bg-slate-950 border border-slate-700 text-white rounded-lg px-3 py-2"
                    >
                      <option value="part">Деталь</option>
                      <option value="assembly">Сборочная единица</option>
                      <option value="welded_assembly">Сварной узел</option>
                    </select>
                  </label>
                  <div className="grid grid-cols-3 gap-2">
                    <label className="block">
                      <span className="text-slate-400">Литера</span>
                      <select value={estdLitera} onChange={(e) => setEstdLitera(e.target.value)} className="mt-1 w-full bg-slate-950 border border-slate-700 text-white rounded-lg px-2 py-2 font-mono">
                        <option value="П">П</option>
                        <option value="О1">О1</option>
                        <option value="А">А</option>
                      </select>
                    </label>
                    <label className="block">
                      <span className="text-slate-400">Партия</span>
                      <input type="number" min={1} value={batchSize} onChange={(e) => setBatchSize(Math.max(1, Number(e.target.value) || 1))} className="mt-1 w-full bg-slate-950 border border-slate-700 text-white rounded-lg px-2 py-2 font-mono" />
                    </label>
                    <label className="block">
                      <span className="text-slate-400">Год, шт</span>
                      <input type="number" min={1} value={annualQty} onChange={(e) => setAnnualQty(Math.max(1, Number(e.target.value) || 1))} className="mt-1 w-full bg-slate-950 border border-slate-700 text-white rounded-lg px-2 py-2 font-mono" />
                    </label>
                  </div>
                </div>
              )}
            </div>
          )}

          {/* STEP 2: MATERIAL, BLANK & EMBEDDED ALLOWANCES */}
          {step === 2 && (
            <div className="space-y-4">
              <div className="space-y-2">
                <span className="text-slate-400">Марка материала (быстрый выбор или ввод)</span>
                <div className="flex flex-wrap gap-1.5">
                  {MATERIAL_PRESETS.map((mp) => (
                    <button
                      key={mp}
                      type="button"
                      onClick={() => setMaterial(mp)}
                      className={clsx(
                        "px-2.5 py-1 rounded-lg border text-[11px]",
                        material === mp
                          ? "bg-blue-600/25 border-blue-500 text-white"
                          : "bg-slate-950 border-slate-700 text-slate-300",
                      )}
                    >
                      {mp}
                    </button>
                  ))}
                </div>
                <input
                  value={material}
                  onChange={(e) => setMaterial(e.target.value)}
                  className="w-full bg-slate-950 border border-slate-700 text-white rounded-lg px-3 py-2"
                />
              </div>

              <label className="block">
                <span className="text-slate-400">Исходная заготовка (сортамент / ГОСТ)</span>
                <input
                  value={blankType}
                  onChange={(e) => setBlankType(e.target.value)}
                  placeholder="Круг Ø60 ГОСТ 2590 / Плита 140×100×50 / Лист s=3"
                  className="mt-1 w-full bg-slate-950 border border-slate-700 text-white rounded-lg px-3 py-2"
                />
              </label>

              {/* Embedded Allowance Calculator */}
              <div className="bg-slate-950/70 border border-slate-800 rounded-xl p-4 space-y-3">
                <div className="flex items-center justify-between">
                  <div className="inline-flex items-center gap-1.5 font-semibold text-white">
                    <Calculator className="w-4 h-4 text-blue-400" />
                    Расчёт межоперационных припусков и диаметра заготовки
                  </div>
                  <button
                    type="button"
                    onClick={handleCalcAllowances}
                    className="px-3 py-1 bg-blue-600 hover:bg-blue-500 text-white rounded-lg font-medium"
                  >
                    Рассчитать и подставить
                  </button>
                </div>
                <div className="grid grid-cols-2 sm:grid-cols-4 gap-2.5">
                  <label className="block">
                    <span className="text-slate-400">Номинал, мм</span>
                    <input value={alNominal} onChange={(e) => setAlNominal(e.target.value)} className="mt-1 w-full bg-slate-900 border border-slate-700 text-white rounded px-2.5 py-1.5 font-mono" />
                  </label>
                  <label className="block">
                    <span className="text-slate-400">Допуск</span>
                    <input value={alTol} onChange={(e) => setAlTol(e.target.value)} className="mt-1 w-full bg-slate-900 border border-slate-700 text-white rounded px-2.5 py-1.5 font-mono" />
                  </label>
                  <label className="block">
                    <span className="text-slate-400">Ra, мкм</span>
                    <input value={alRa} onChange={(e) => setAlRa(e.target.value)} className="mt-1 w-full bg-slate-900 border border-slate-700 text-white rounded px-2.5 py-1.5 font-mono" />
                  </label>
                  <label className="flex items-end pb-1.5 gap-2 text-slate-200">
                    <input type="checkbox" checked={alHeat} onChange={(e) => setAlHeat(e.target.checked)} />
                    С закалкой
                  </label>
                </div>
                {alResult && (
                  <div className="border-t border-slate-800 pt-2.5 space-y-1.5">
                    <div className="text-emerald-300 font-mono">
                      Общий припуск: {alResult.total_allowance_mm} мм → Рекомендованная заготовка: Ø{alResult.recommended_blank_dim_mm} мм
                    </div>
                    <div className="flex flex-wrap gap-1.5">
                      {alResult.stages.map((s, i) => (
                        <span key={i} className="px-2 py-0.5 rounded bg-slate-900 border border-slate-700 text-slate-300 font-mono text-[11px]">
                          {s.stage}: {s.dim_text}
                        </span>
                      ))}
                    </div>
                  </div>
                )}
              </div>
            </div>
          )}

          {/* STEP 3: ROUTE + EQUIPMENT + FIXTURE + KIP BUILDER */}
          {step === 3 && (
            <div className="space-y-3">
              {(mode === "bom" || (mode === "drawing" && routeOps.length === 0)) ? (
                <div className="bg-slate-950/70 border border-slate-800 rounded-xl p-5 space-y-3">
                  <div className="text-sm font-semibold text-white">
                    Автоматический синтез маршрута ({mode === "bom" ? "из спецификации BOM" : "из чертежа ГОСТ"})
                  </div>
                  <p className="text-slate-400">
                    Система автоматически сформирует маршрутную и операционные карты, рассчитает нормы времени и подберёт совместимые станки, оснастку, инструмент и КИП из парка предприятия.
                  </p>
                  <label className="inline-flex items-center gap-2 text-emerald-300 font-medium">
                    <input
                      type="checkbox"
                      checked={autoEquipOnSave}
                      onChange={(e) => setAutoEquipOnSave(e.target.checked)}
                    />
                    Автоматически привязать станки, оснастку, режущий инструмент и КИП из /equipment и /tooling
                  </label>
                </div>
              ) : (
                <>
                  {aiPreviewMeta && (
                    <div className="rounded-xl border border-emerald-500/40 bg-emerald-950/20 p-3.5 space-y-1">
                      <div className="flex flex-wrap items-center gap-2 text-emerald-200 font-semibold">
                        <Sparkles className="w-3.5 h-3.5 text-emerald-400" />
                        Маршрут синтезирован ИИ-технологом
                        {aiPreviewMeta.iso_label && (
                          <span className="px-2 py-0.5 rounded bg-slate-900 text-[10px] font-mono text-slate-200">
                            {aiPreviewMeta.iso_label}
                          </span>
                        )}
                        {aiPreviewMeta.llm_model && (
                          <span className="px-2 py-0.5 rounded bg-slate-900 text-[10px] font-mono text-blue-300">
                            {aiPreviewMeta.llm_model}
                          </span>
                        )}
                      </div>
                      {aiPreviewMeta.technologist_notes && (
                        <p className="text-[11px] text-slate-300 leading-relaxed">
                          {aiPreviewMeta.technologist_notes}
                        </p>
                      )}
                    </div>
                  )}
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div className="font-semibold text-white">
                      Конструктор маршрута с привязкой станков, оснастки и КИП ({routeOps.length} опер.)
                    </div>
                    <div className="flex items-center gap-2">
                      <button
                        type="button"
                        onClick={handleAutoMatchInWizard}
                        className="inline-flex items-center gap-1 px-2.5 py-1.5 bg-amber-600/25 hover:bg-amber-600/40 text-amber-200 rounded-lg font-medium"
                      >
                        <Zap className="w-3.5 h-3.5" />
                        Автоподбор из парка
                      </button>
                      <button
                        type="button"
                        onClick={() =>
                          setRouteOps((prev) => [
                            ...prev,
                            {
                              uid: `op-${Date.now()}`,
                              name: "Механическая операция ЧПУ",
                              operation_type: "milling",
                              gost_operation_code: "4130",
                              department_code: "Ц02",
                              worker_grade: 4,
                              machine_resource_id: "",
                              fixture_resource_id: "",
                              measuring_resource_id: "",
                              to_minutes: 8,
                              tv_minutes: 2,
                              tpz_minutes: 15,
                              transition_text: "Обработать поверхность согласно чертежу.",
                            },
                          ])
                        }
                        className="inline-flex items-center gap-1 px-2.5 py-1.5 bg-emerald-600 hover:bg-emerald-500 text-white rounded-lg font-medium"
                      >
                        <Plus className="w-3.5 h-3.5" />
                        Операция
                      </button>
                    </div>
                  </div>

                  <div className="overflow-x-auto border border-slate-800 rounded-lg">
                    <table className="w-full text-left border-collapse text-[11px]">
                      <thead className="bg-slate-950 text-slate-400 border-b border-slate-800">
                        <tr>
                          <th className="px-2 py-2">№</th>
                          <th className="px-2 py-2">Операция / Цех</th>
                          <th className="px-2 py-2">Станок (/equipment)</th>
                          <th className="px-2 py-2">Оснастка</th>
                          <th className="px-2 py-2">То / Тпз</th>
                          <th className="px-2 py-2" />
                        </tr>
                      </thead>
                      <tbody className="divide-y divide-slate-800">
                        {routeOps.map((op, idx) => (
                          <tr key={op.uid} className="hover:bg-slate-800/30">
                            <td className="px-2 py-2 font-mono text-blue-400 font-semibold">
                              {String((idx + 1) * 5).padStart(3, "0")}
                            </td>
                            <td className="px-2 py-2 min-w-[170px] space-y-1">
                              <input
                                value={op.name}
                                onChange={(e) =>
                                  setRouteOps((prev) =>
                                    prev.map((x) => (x.uid === op.uid ? { ...x, name: e.target.value } : x)),
                                  )
                                }
                                className="w-full bg-slate-950 border border-slate-700 text-white rounded px-2 py-1"
                              />
                              <input
                                value={op.department_code}
                                onChange={(e) =>
                                  setRouteOps((prev) =>
                                    prev.map((x) => (x.uid === op.uid ? { ...x, department_code: e.target.value } : x)),
                                  )
                                }
                                className="w-20 bg-slate-950 border border-slate-700 text-slate-300 rounded px-1.5 py-0.5 font-mono"
                              />
                            </td>
                            <td className="px-2 py-2 min-w-[160px]">
                              <select
                                value={op.machine_resource_id}
                                onChange={(e) =>
                                  setRouteOps((prev) =>
                                    prev.map((x) => (x.uid === op.uid ? { ...x, machine_resource_id: e.target.value } : x)),
                                  )
                                }
                                className="w-full bg-slate-950 border border-slate-700 text-slate-200 rounded px-2 py-1"
                              >
                                <option value="">— Автоподбор —</option>
                                {machines.map((m) => (
                                  <option key={m.id} value={m.id}>
                                    {m.code ? `[${m.code}] ` : ""}
                                    {m.name}
                                  </option>
                                ))}
                              </select>
                            </td>
                            <td className="px-2 py-2 min-w-[140px]">
                              <select
                                value={op.fixture_resource_id}
                                onChange={(e) =>
                                  setRouteOps((prev) =>
                                    prev.map((x) => (x.uid === op.uid ? { ...x, fixture_resource_id: e.target.value } : x)),
                                  )
                                }
                                className="w-full bg-slate-950 border border-slate-700 text-slate-200 rounded px-2 py-1"
                              >
                                <option value="">— Автоподбор —</option>
                                {fixtures.map((fx) => (
                                  <option key={fx.id} value={fx.id}>
                                    {fx.name}
                                  </option>
                                ))}
                              </select>
                            </td>
                            <td className="px-2 py-2 whitespace-nowrap">
                              <div className="flex gap-1">
                                <input
                                  type="number"
                                  value={op.to_minutes}
                                  onChange={(e) =>
                                    setRouteOps((prev) =>
                                      prev.map((x) => (x.uid === op.uid ? { ...x, to_minutes: Number(e.target.value) || 0 } : x)),
                                    )
                                  }
                                  className="w-12 bg-slate-950 border border-slate-700 text-white rounded px-1 py-1 font-mono"
                                  title="То, мин"
                                />
                                <input
                                  type="number"
                                  value={op.tpz_minutes}
                                  onChange={(e) =>
                                    setRouteOps((prev) =>
                                      prev.map((x) => (x.uid === op.uid ? { ...x, tpz_minutes: Number(e.target.value) || 0 } : x)),
                                    )
                                  }
                                  className="w-12 bg-slate-950 border border-slate-700 text-white rounded px-1 py-1 font-mono"
                                  title="Тпз, мин"
                                />
                              </div>
                            </td>
                            <td className="px-2 py-2">
                              <button
                                type="button"
                                onClick={() => setRouteOps((prev) => prev.filter((x) => x.uid !== op.uid))}
                                className="text-slate-500 hover:text-red-400 p-1"
                                aria-label="Удалить операцию"
                              >
                                <Trash2 className="w-3.5 h-3.5" />
                              </button>
                            </td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                </>
              )}
            </div>
          )}

          {/* STEP 4: SUMMARY & LAUNCH */}
          {step === 4 && (
            <div className="space-y-4">
              <div className="bg-emerald-950/30 border border-emerald-500/30 rounded-xl p-4 flex items-start gap-3">
                <CheckCircle2 className="w-5 h-5 text-emerald-400 shrink-0 mt-0.5" />
                <div>
                  <div className="text-sm font-semibold text-white">Всё готово к созданию техпроцесса</div>
                  <p className="text-slate-300 mt-0.5">
                    После создания откроется Студия ТП с деревом операций, таблицей переходов, привязкой станков/оснастки/инструмента, расчётом себестоимости и печатью комплекта ГОСТ ЕСТД.
                  </p>
                </div>
              </div>

              <div className="grid grid-cols-2 gap-3 bg-slate-950/60 border border-slate-800 rounded-xl p-4">
                <div>
                  <div className="text-slate-500">Режим создания</div>
                  <div className="text-white font-semibold mt-0.5">
                    {mode === "bom"
                      ? "Сборка из BOM"
                      : mode === "drawing"
                        ? "Синтез по чертежу"
                        : mode === "template"
                          ? "Типовой маршрут"
                          : "Ручной конструктор"}
                  </div>
                </div>
                <div>
                  <div className="text-slate-500">Изделие</div>
                  <div className="text-white font-semibold mt-0.5">
                    {mode === "bom"
                      ? selectedBom?.product_name || "Не выбрано"
                      : mode === "drawing"
                        ? productName.trim() || selectedDrawing?.title_block?.title || selectedDrawing?.filename || "Не выбрано"
                        : productName.trim() || TEMPLATE_ROUTES[selectedTemplate]?.title || "Новый ТП"}
                  </div>
                </div>
                <div>
                  <div className="text-slate-500">Материал и заготовка</div>
                  <div className="text-slate-200 mt-0.5">
                    {mode === "drawing" && routeOps.length === 0
                      ? selectedDrawing?.title_block?.material || "Определит ИИ по чертежу"
                      : `${material} • ${blankType || "—"}`}
                  </div>
                </div>
                <div>
                  <div className="text-slate-500">Партия / Литера ЕСТД</div>
                  <div className="font-mono text-slate-200 mt-0.5">
                    {batchSize} шт. • Лит. {estdLitera}
                  </div>
                </div>
              </div>
            </div>
          )}

          {/* Wizard Navigation Footer */}
          <div className="pt-4 border-t border-slate-800 flex flex-wrap items-center justify-between gap-2">
            <button
              type="button"
              disabled={step === 1 || submitting}
              onClick={() => setStep((s) => (s > 1 ? ((s - 1) as 1 | 2 | 3 | 4) : s))}
              className="inline-flex items-center gap-1.5 px-3.5 py-2 rounded-lg bg-slate-800 hover:bg-slate-700 disabled:opacity-30 text-slate-200 font-medium"
            >
              <ArrowLeft className="w-3.5 h-3.5" />
              Назад
            </button>

            {step === 1 && mode === "drawing" ? (
              <div className="flex flex-wrap items-center gap-2">
                <button
                  type="button"
                  disabled={!selectedDrawingId || submitting}
                  onClick={() => handleRunAiDrawingSynthesis(false)}
                  className="inline-flex items-center gap-1.5 px-3.5 py-2 rounded-lg bg-slate-800 hover:bg-slate-700 disabled:opacity-40 text-slate-200 font-medium"
                >
                  Распознать ИИ и проверить маршрут вручную
                </button>
                <button
                  type="button"
                  disabled={!selectedDrawingId || submitting}
                  onClick={() => handleRunAiDrawingSynthesis(true)}
                  className="inline-flex items-center gap-1.5 px-5 py-2 rounded-lg bg-emerald-600 hover:bg-emerald-500 disabled:opacity-40 text-white font-semibold"
                >
                  {submitting ? (
                    <Loader2 className="w-4 h-4 animate-spin" />
                  ) : (
                    <Sparkles className="w-4 h-4" />
                  )}
                  {submitting ? "ИИ синтезирует ТП..." : "Сгенерировать ТП с ИИ и открыть в Студии"}
                </button>
              </div>
            ) : step === 1 && mode === "bom" ? (
              <button
                type="button"
                disabled={!selectedBomId || submitting}
                onClick={handleCreate}
                className="inline-flex items-center gap-1.5 px-5 py-2 rounded-lg bg-emerald-600 hover:bg-emerald-500 disabled:opacity-40 text-white font-semibold"
              >
                <Sparkles className="w-4 h-4" />
                {submitting ? "Создание сборочного ТП..." : "Создать сборочный ТП из BOM"}
              </button>
            ) : step < 4 ? (
              <button
                type="button"
                onClick={() => setStep((s) => ((s + 1) as 1 | 2 | 3 | 4))}
                className="inline-flex items-center gap-1.5 px-4 py-2 rounded-lg bg-blue-600 hover:bg-blue-500 text-white font-semibold"
              >
                Далее (Шаг {step + 1})
                <ArrowRight className="w-3.5 h-3.5" />
              </button>
            ) : (
              <button
                type="button"
                disabled={submitting}
                onClick={handleCreate}
                className="inline-flex items-center gap-1.5 px-5 py-2 rounded-lg bg-emerald-600 hover:bg-emerald-500 disabled:opacity-50 text-white font-semibold"
              >
                <Sparkles className="w-4 h-4" />
                {submitting ? "Создание ТП..." : "Создать и открыть в Студии ТП"}
              </button>
            )}
          </div>
        </div>

        {/* Sticky Live Summary Sidebar */}
        <div className="lg:col-span-4 space-y-3">
          <div className="bg-slate-900 border border-slate-800 rounded-xl p-4 space-y-3 text-xs sticky top-4">
            <div className="text-[11px] uppercase tracking-wider font-semibold text-slate-400">
              Сводка будущего ТП
            </div>
            <div className="space-y-1.5">
              <div className="flex justify-between">
                <span className="text-slate-400">Источник:</span>
                <span className="text-white font-medium">
                  {mode === "drawing"
                    ? "Чертёж ГОСТ (ИИ)"
                    : mode === "bom"
                      ? "Спецификация BOM"
                      : mode === "template"
                        ? "Типовой маршрут"
                        : "Ручной конструктор"}
                </span>
              </div>
              {mode === "drawing" && selectedDrawing && (
                <div className="flex justify-between gap-2">
                  <span className="text-slate-400 shrink-0">Чертёж:</span>
                  <span className="text-blue-300 font-medium truncate">
                    {selectedDrawing.drawing_number || selectedDrawing.title_block?.title || selectedDrawing.filename}
                  </span>
                </div>
              )}
              <div className="flex justify-between">
                <span className="text-slate-400">Партия / Литера:</span>
                <span className="font-mono text-white">{batchSize} шт. / {estdLitera}</span>
              </div>
              <div className="flex justify-between">
                <span className="text-slate-400">Операций в маршруте:</span>
                <span className="font-mono text-blue-300">{routeOps.length || "Синтез ИИ"}</span>
              </div>
              {routeOps.length > 0 && (
                <>
                  <div className="flex justify-between">
                    <span className="text-slate-400">Привязано станков:</span>
                    <span className="font-mono text-emerald-300">
                      {routeOps.filter((o) => o.machine_resource_id).length}/{routeOps.length}
                    </span>
                  </div>
                  <div className="flex justify-between">
                    <span className="text-slate-400">Оценка Тшт-к:</span>
                    <span className="font-mono text-white font-semibold">
                      {estimatedTotalMin.toFixed(1)} мин
                    </span>
                  </div>
                </>
              )}
            </div>
            <div className="pt-2 border-t border-slate-800 text-[11px] text-slate-400">
              Доступно в парке: <b className="text-slate-200">{machines.length}</b> станков,{" "}
              <b className="text-slate-200">{fixtures.length}</b> оснастки,{" "}
              <b className="text-slate-200">{kips.length}</b> КИП.
            </div>
          </div>
        </div>
      </div>
    </div>
  );
}

export default function NewTechProcessPage() {
  return (
    <Suspense fallback={<div className="p-6 text-xs text-slate-400">Загрузка мастера создания ТП...</div>}>
      <NewTechProcessWizardInner />
    </Suspense>
  );
}
