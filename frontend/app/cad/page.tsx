"use client";

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { useTranslations } from "next-intl";
import { HelpTooltip } from "@/components/help/help-tooltip";
import { useVisibleInterval } from "@/lib/use-visible-interval";

import {
  createBlankPart,
  createBlankSheet,
  Generation,
  generate,
  getVectorizerDevelopmentStatus,
  importDxf,
  listGenerations,
  resultUrl,
  updateGenerationMeta,
  uploadSource,
  VectorizerDevelopmentStatus,
} from "@/lib/studio-api";
import {
  DIGITIZATION_TYPE_OPTIONS,
  DigitizationType,
  profileForDigitizationType,
  supports3dDigitization,
} from "@/lib/cad-digitization";
import { fetchUpscaleSettings } from "@/lib/cad-upscale";
import { ACCEPT_CAD_SCAN_FILES } from "@/lib/upload-formats";

type SheetFormat = "A4" | "A3" | "A2" | "A1";
function docTitle(g: Generation): string {
  const params = (g.params ?? {}) as Record<string, unknown>;
  return (
    g.prompt ||
    (params.source_filename as string | undefined) ||
    (params.sheet_format ? `Лист ${params.sheet_format}` : "") ||
    g.id.slice(0, 8)
  );
}

function docKind(g: Generation): "blank" | "imported" | "scan" {
  const params = (g.params ?? {}) as Record<string, unknown>;
  if (params.blank) return "blank";
  if (params.imported) return "imported";
  return "scan";
}

export default function CadListPage() {
  const t = useTranslations("cad");
  const router = useRouter();
  const [items, setItems] = useState<Generation[]>([]);
  const [vectorizerStatus, setVectorizerStatus] =
    useState<VectorizerDevelopmentStatus | null>(null);
  const [query, setQuery] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [showNewSheet, setShowNewSheet] = useState(false);
  const [showNewPart, setShowNewPart] = useState(false);
  const [showScanOptions, setShowScanOptions] = useState(true);
  const [partTitle, setPartTitle] = useState("");
  const [partKind, setPartKind] = useState<"extrude" | "revolve">("extrude");
  const [partW, setPartW] = useState("60");
  const [partH, setPartH] = useState("40");
  const [partD, setPartD] = useState("20");
  const [partDia, setPartDia] = useState("40");
  const [partLen, setPartLen] = useState("60");
  const [sheetFormat, setSheetFormat] = useState<SheetFormat>("A4");
  const [landscape, setLandscape] = useState(false);
  const [withFrame, setWithFrame] = useState(true);
  const [sheetTitle, setSheetTitle] = useState("");
  const [digitizationType, setDigitizationType] =
    useState<DigitizationType>("auto");
  // Растеризация PDF была зашита числом 300. Плотному A1 этого мало: мелкие
  // выноски сливаются, и лист, который читается глазом, не читается моделью.
  const [pdfDpi, setPdfDpi] = useState<number>(300);
  const [pdfPageInput, setPdfPageInput] = useState<number>(1);
  const [digitizeSheetFormat, setDigitizeSheetFormat] = useState<
    "" | SheetFormat
  >("");
  // 3D mode defaults to "cad_api" (Hermes-style FreeCAD API constructor),
  // with optional "views" (CV sheet-views), plus 2D drawing mode ("flat_svg").
  const [build3d, setBuild3d] = useState(true);
  const [engine3d, setEngine3d] = useState<
    "cad_api" | "cad_native" | "cad_agent" | "views"
  >("cad_api");
  const [engine2d, setEngine2d] = useState<"flat_svg" | "cad_agent_2d">(
    "flat_svg",
  );
  const canBuild3d = supports3dDigitization(digitizationType);
  const effectiveMethod:
    | "flat_svg"
    | "cad_agent_2d"
    | "views"
    | "cad_api"
    | "cad_native"
    | "cad_agent" = build3d && canBuild3d ? engine3d : engine2d;
  const is2dMode = effectiveMethod === "flat_svg" || effectiveMethod === "cad_agent_2d";
  // Улучшение грубого листа перед чтением: начальное значение — из настроек
  // (Настройки → Данные); галочка решает для этого прогона. null — настройки
  // не загрузились, решение остаётся серверу.
  const [upscaleRun, setUpscaleRun] = useState<boolean | null>(null);
  // Высота этажа на прогон (Ф7): на плане её нет, без неё модель здания
  // не собирается. Пусто — не указана, ридер честно сообщит «нет высоты».
  const [storeyHeight, setStoreyHeight] = useState("");
  const buildingPlan =
    digitizationType === "construction_structure" ||
    digitizationType === "architectural_drawing";
  useEffect(() => {
    fetchUpscaleSettings()
      .then((settings) => setUpscaleRun(settings.enabled))
      .catch(() => setUpscaleRun(null));
  }, []);
  const fileRef = useRef<HTMLInputElement | null>(null);
  const scanRef = useRef<HTMLInputElement | null>(null);

  const load = useCallback(async () => {
    try {
      const data = await listGenerations();
      setItems(data.filter((g) => g.operation === "vectorize"));
      setError(null);
    } catch (e) {
      setError(String((e as Error).message || e));
    }
  }, []);

  useEffect(() => {
    void getVectorizerDevelopmentStatus()
      .then(setVectorizerStatus)
      .catch(() => setVectorizerStatus(null));
  }, []);

  useVisibleInterval(() => {
    void load();
  }, 10_000);

  const filtered = useMemo(() => {
    const q = query.trim().toLowerCase();
    if (!q) return items;
    return items.filter((g) => docTitle(g).toLowerCase().includes(q));
  }, [items, query]);

  const onCreateSheet = useCallback(async () => {
    setBusy(true);
    setError(null);
    try {
      const gen = await createBlankSheet({
        format: sheetFormat,
        landscape,
        with_frame: withFrame,
        title: sheetTitle.trim() || undefined,
      });
      router.push(`/cad/${gen.id}`);
    } catch (e) {
      setError(String((e as Error).message || e));
      setBusy(false);
    }
  }, [landscape, router, sheetFormat, sheetTitle, withFrame]);

  const onCreatePart = useCallback(async () => {
    setBusy(true);
    setError(null);
    try {
      const gen = await createBlankPart({
        title: partTitle.trim() || undefined,
        base_kind: partKind,
        width_mm: Number(partW) || 60,
        height_mm: Number(partH) || 40,
        depth_mm: Number(partD) || 20,
        diameter_mm: Number(partDia) || 40,
        length_mm: Number(partLen) || 60,
      });
      router.push(`/cad/${gen.id}/editor`);
    } catch (e) {
      setError(String((e as Error).message || e));
      setBusy(false);
    }
  }, [partD, partDia, partH, partKind, partLen, partTitle, partW, router]);

  const onImport = useCallback(
    async (file: File) => {
      setBusy(true);
      setError(null);
      try {
        const shouldBuild3d = build3d && canBuild3d;
        const vecMethod =
          engine3d === "cad_native"
            ? "cad_native"
            : engine3d === "cad_agent"
              ? "cad_agent"
              : "cad_api";
        const gen = await importDxf(file, {
          build3d: shouldBuild3d,
          method: vecMethod,
          digitizationType: digitizationType !== "auto" ? digitizationType : undefined,
        });
        const q = gen.rebuild_task_id
          ? `?task=${encodeURIComponent(gen.rebuild_task_id)}`
          : "";
        router.push(`/cad/${gen.id}${q}`);
      } catch (e) {
        setError(String((e as Error).message || e));
        setBusy(false);
      }
    },
    [build3d, canBuild3d, digitizationType, engine3d, router],
  );

  const onDigitize = useCallback(
    async (files: FileList | File[]) => {
      const list = Array.from(files);
      if (!list.length) return;
      setBusy(true);
      setError(null);
      try {
        const pdfPage = Math.max(0, Math.floor(Number(pdfPageInput) || 1) - 1);
        let lastGenId: string | null = null;
        for (const file of list) {
          const path = await uploadSource(file);
          const gen = await generate({
            operation: "vectorize",
            prompt: file.name,
            source_image_paths: [path],
            params: {
              quality_mode: "exact_or_refuse",
              digitization_type: digitizationType,
              digitization_profile:
                profileForDigitizationType(digitizationType),
              vectorize_method: effectiveMethod,
              source_filename: file.name,
              pdf_page: pdfPage,
              pdf_dpi: pdfDpi,
              ...(effectiveMethod !== "flat_svg" && upscaleRun !== null
                ? { auto_upscale: upscaleRun }
                : {}),
              ...(digitizeSheetFormat
                ? { sheet_format: digitizeSheetFormat }
                : {}),
              ...(!is2dMode &&
              buildingPlan &&
              Number(storeyHeight) > 0
                ? { storey_height_mm: Number(storeyHeight) }
                : {}),
            },
          });
          lastGenId = gen.id;
        }
        if (list.length === 1 && lastGenId) {
          router.push(`/cad/${lastGenId}`);
        } else {
          await load();
          setBusy(false);
        }
      } catch (e) {
        setError(String((e as Error).message || e));
        setBusy(false);
      }
    },
    [
      digitizationType,
      digitizeSheetFormat,
      pdfDpi,
      pdfPageInput,
      effectiveMethod,
      upscaleRun,
      buildingPlan,
      storeyHeight,
      router,
      load,
    ],
  );

  const onRename = useCallback(
    async (g: Generation, ev: React.MouseEvent) => {
      // The card is a Link — don't navigate when renaming.
      ev.preventDefault();
      ev.stopPropagation();
      const next = window.prompt(t("rename_prompt"), docTitle(g));
      if (next === null) return;
      try {
        await updateGenerationMeta(g.id, { title: next.trim() });
        await load();
      } catch (e) {
        setError(String((e as Error).message || e));
      }
    },
    [load, t],
  );

  return (
    <main className="mx-auto w-full max-w-6xl space-y-6 px-4 py-6 md:px-8">
      <header className="flex flex-wrap items-end justify-between gap-4 border-b border-white/10 pb-4">
        <div>
          <div className="flex items-center gap-2">
            <h1 className="text-2xl font-semibold text-zinc-100">{t("title")}</h1>
            <HelpTooltip
              compact
              title={t("help_title")}
              description={t("help_description")}
              bullets={[t("help_tip_1"), t("help_tip_2")]}
              articleId="cad-emg"
            />
          </div>
          <p className="text-sm text-zinc-400">{t("subtitle")}</p>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <button
            type="button"
            disabled={busy}
            onClick={() => scanRef.current?.click()}
            className="rounded bg-emerald-600 px-3 py-2 text-sm font-medium text-white hover:bg-emerald-500 disabled:opacity-50"
          >
            {t("digitize_scan")}
          </button>
          <input
            ref={scanRef}
            type="file"
            multiple
            accept={ACCEPT_CAD_SCAN_FILES}
            className="hidden"
            onChange={(e) => {
              const selected = e.target.files;
              if (selected?.length) void onDigitize(selected);
              e.target.value = "";
            }}
          />
          <button
            type="button"
            disabled={busy}
            onClick={() => {
              setShowNewPart((v) => !v);
              setShowNewSheet(false);
            }}
            className="rounded bg-sky-600 px-3 py-2 text-sm font-medium text-white hover:bg-sky-500 disabled:opacity-50"
          >
            + Новая 3D-деталь
          </button>
          <button
            type="button"
            disabled={busy}
            onClick={() => {
              setShowNewSheet((v) => !v);
              setShowNewPart(false);
            }}
            className="rounded border border-white/15 px-3 py-2 text-sm text-zinc-200 hover:bg-white/5 disabled:opacity-50"
          >
            {t("new_sheet")}
          </button>
          <button
            type="button"
            disabled={busy}
            onClick={() => fileRef.current?.click()}
            className="rounded border border-white/15 px-3 py-2 text-sm text-zinc-200 hover:bg-white/5 disabled:opacity-50"
          >
            {t("import_dxf")}
          </button>
          <input
            ref={fileRef}
            type="file"
            accept=".dxf,.dwg"
            className="hidden"
            onChange={(e) => {
              const file = e.target.files?.[0];
              e.target.value = "";
              if (file) void onImport(file);
            }}
          />
          <button
            type="button"
            onClick={() => setShowScanOptions((v) => !v)}
            className="rounded border border-white/10 px-2.5 py-2 text-xs text-zinc-400 hover:bg-white/5 hover:text-zinc-200"
          >
            {showScanOptions ? "Скрыть опции скана" : "Опции скана"}
          </button>
          <Link
            href="/studio"
            className="rounded border border-white/15 px-3 py-2 text-sm text-zinc-300 hover:bg-white/5"
          >
            {t("open_studio")}
          </Link>
        </div>
      </header>

      {showScanOptions && (
        <section className="flex flex-wrap items-center gap-2 rounded-lg border border-white/10 bg-zinc-900/40 px-3 py-2.5">
          {canBuild3d && (
            <div
              className="inline-flex rounded border border-white/15 bg-zinc-950 p-0.5 text-xs"
              role="group"
              aria-label={t("vectorize_method")}
              title={t("build_3d_hint")}
            >
              <button
                type="button"
                onClick={() => setBuild3d(false)}
                className={`rounded px-2.5 py-1.5 transition ${
                  !build3d
                    ? "bg-sky-600 font-medium text-white"
                    : "text-zinc-300 hover:bg-white/5"
                }`}
              >
                {t("mode_2d_drawing")}
              </button>
              <button
                type="button"
                onClick={() => setBuild3d(true)}
                className={`rounded px-2.5 py-1.5 transition ${
                  build3d
                    ? "bg-emerald-600 font-medium text-white"
                    : "text-zinc-300 hover:bg-white/5"
                }`}
              >
                {t("mode_3d_model")}
              </button>
            </div>
          )}
          {canBuild3d && build3d ? (
            <select
              value={engine3d}
              onChange={(e) =>
                setEngine3d(
                  e.target.value as "cad_api" | "cad_native" | "cad_agent" | "views",
                )
              }
              aria-label={t("vectorize_method")}
              className="rounded border border-white/15 bg-zinc-950 px-2 py-1.5 text-xs text-zinc-200"
            >
              <option value="cad_api">{t("method_cad_api")}</option>
              <option value="cad_native">{t("method_cad_native")}</option>
              <option value="cad_agent">{t("method_cad_agent")}</option>
              <option value="views">{t("method_views")}</option>
            </select>
          ) : (
            <select
              data-testid="engine-2d-select"
              value={engine2d}
              onChange={(e) =>
                setEngine2d(e.target.value as "flat_svg" | "cad_agent_2d")
              }
              aria-label={t("vectorize_method")}
              className="rounded border border-white/15 bg-zinc-950 px-2 py-1.5 text-xs text-zinc-200"
            >
              <option value="flat_svg">{t("method_flat_svg_copy")}</option>
              <option value="cad_agent_2d">{t("method_cad_agent_2d")}</option>
            </select>
          )}
          {effectiveMethod !== "flat_svg" && upscaleRun !== null && (
            <label
              className="flex items-center gap-2 rounded border border-white/15 bg-zinc-950 px-2 py-1.5 text-xs text-zinc-200"
              title={t("upscale_run_hint")}
            >
              <input
                type="checkbox"
                checked={upscaleRun}
                onChange={(e) => setUpscaleRun(e.target.checked)}
              />
              {t("upscale_run")}
            </label>
          )}
          {!is2dMode && buildingPlan && (
            <label
              className="flex items-center gap-2 rounded border border-white/15 bg-zinc-950 px-2 py-1.5 text-xs text-zinc-200"
              title={t("storey_height_hint")}
            >
              {t("storey_height")}
              <input
                type="number"
                min={1000}
                max={20000}
                step={100}
                value={storeyHeight}
                onChange={(e) => setStoreyHeight(e.target.value)}
                placeholder="3000"
                className="w-20 rounded border border-white/15 bg-zinc-900 px-1 py-0.5 text-zinc-200"
                aria-label={t("storey_height")}
              />
            </label>
          )}
          <select
            value={digitizationType}
            onChange={(e) => {
              const next = e.target.value as DigitizationType;
              setDigitizationType(next);
              if (
                next === "rotation_body" ||
                next === "arbitrary_mechanical_part" ||
                next === "sheet_metal_part"
              ) {
                setBuild3d(true);
              } else if (!supports3dDigitization(next)) {
                setBuild3d(false);
              }
            }}
            className="rounded border border-white/15 bg-zinc-950 px-2 py-1.5 text-xs text-zinc-200"
            title={t("digitization_type")}
          >
            {DIGITIZATION_TYPE_OPTIONS.map((option) => (
              <option key={option.value} value={option.value}>
                {t(option.labelKey)}
              </option>
            ))}
          </select>
          <select
            value={digitizeSheetFormat}
            onChange={(e) =>
              setDigitizeSheetFormat(e.target.value as "" | SheetFormat)
            }
            className="rounded border border-white/15 bg-zinc-950 px-2 py-1.5 text-xs text-zinc-200"
            title={t("digitization_sheet_format")}
          >
            <option value="">{t("sheet_format_unknown")}</option>
            {(["A4", "A3", "A2", "A1"] as const).map((format) => (
              <option key={format} value={format}>
                {format}
              </option>
            ))}
          </select>
          <select
            value={pdfDpi}
            onChange={(e) => setPdfDpi(Number(e.target.value))}
            className="rounded border border-white/15 bg-zinc-950 px-2 py-1.5 text-xs text-zinc-200"
            title={t("pdf_dpi")}
          >
            {[150, 300, 600].map((dpi) => (
              <option key={dpi} value={dpi}>
                {t("pdf_dpi_option", { dpi })}
              </option>
            ))}
          </select>
          <label
            className="flex items-center gap-1 rounded border border-white/15 bg-zinc-950 px-2 py-1 text-xs text-zinc-300"
            title={t("pdf_page_prompt")}
          >
            <span>{t("pdf_page_label")}</span>
            <input
              type="number"
              min={1}
              max={999}
              value={pdfPageInput}
              onChange={(e) =>
                setPdfPageInput(Math.max(1, Number(e.target.value) || 1))
              }
              aria-label={t("pdf_page_label")}
              className="w-12 rounded border border-white/15 bg-zinc-900 px-1 py-0.5 text-center text-zinc-100"
            />
          </label>
        </section>
      )}

      {vectorizerStatus?.corpus &&
        vectorizerStatus?.candidate?.sheet_layout &&
        vectorizerStatus?.candidate?.directional_fields &&
        vectorizerStatus?.candidate?.graph_iterations &&
        vectorizerStatus?.candidate?.native_dxf_benchmark &&
        vectorizerStatus?.latest_real_stack_regression &&
        vectorizerStatus?.description_drafting &&
        vectorizerStatus?.runtime_pipeline?.components?.geometry && (
        <section
          className="rounded-lg border border-amber-400/30 bg-amber-500/10 px-4 py-3"
          aria-label={t("vectorizer_progress_title")}
        >
          <div className="flex flex-wrap items-center justify-between gap-2">
            <h2 className="text-sm font-semibold text-amber-200">
              {t("vectorizer_progress_title")}
            </h2>
            <span className="rounded bg-red-500/20 px-2 py-1 text-xs font-medium text-red-200">
              {t("vectorizer_gate_refused")}
            </span>
          </div>
          <p className="mt-1 text-sm text-zinc-300">
            {t("vectorizer_progress_summary", {
              models: vectorizerStatus.corpus?.projected_models ?? 0,
              sheets: vectorizerStatus.corpus?.exact_sheets ?? 0,
              tiles: (vectorizerStatus.corpus?.training_tiles ?? 0).toLocaleString(),
            })}
          </p>
          <p className="mt-1 text-xs text-zinc-400">
            {t("vectorizer_quality_summary", {
              layoutF1:
                vectorizerStatus.candidate.sheet_layout.view_f1_iou50.toFixed(
                  3,
                ),
              heatmapLineF1:
                vectorizerStatus.candidate.directional_fields.real_holdout_line_f1.toFixed(
                  3,
                ),
              endpointF1:
                vectorizerStatus.candidate.directional_fields.real_holdout_endpoint_f1.toFixed(
                  3,
                ),
              junctionF1:
                vectorizerStatus.candidate.directional_fields.real_holdout_junction_f1.toFixed(
                  3,
                ),
              entityF1:
                vectorizerStatus.candidate.graph_iterations.source_snapped_entity_f1.toFixed(
                  3,
                ),
              exactRate:
                vectorizerStatus.candidate.graph_iterations.source_snapped_exact_sheet_rate.toFixed(
                  3,
                ),
              nativeDxfF1:
                vectorizerStatus.candidate.native_dxf_benchmark.cv_entity_f1.toFixed(
                  3,
                ),
              falseExact:
                vectorizerStatus.candidate.native_dxf_benchmark.cv_false_exact_rate.toFixed(
                  3,
                ),
            })}
          </p>
          <p className="mt-2 rounded border border-red-400/20 bg-red-950/20 px-2 py-1 text-xs text-red-100">
            {t("latest_real_regression", {
              dwg: vectorizerStatus.latest_real_stack_regression.dwg_files,
              photos: vectorizerStatus.latest_real_stack_regression.photo_files,
              precision:
                vectorizerStatus.latest_real_stack_regression.entity_precision.toFixed(
                  4,
                ),
              recall:
                vectorizerStatus.latest_real_stack_regression.entity_recall.toFixed(
                  4,
                ),
              f1: vectorizerStatus.latest_real_stack_regression.entity_f1.toFixed(
                4,
              ),
              exact:
                vectorizerStatus.latest_real_stack_regression.exact_sheet_rate.toFixed(
                  2,
                ),
              falseExact:
                vectorizerStatus.latest_real_stack_regression.false_exact_rate.toFixed(
                  2,
                ),
            })}
          </p>
          {/* The entity scores above answer "does our entity list match the CAD
              file's own"; a user asking whether the sheet came across intact
              needs the reproduction score, which is the one that moved. */}
          <p className="mt-2 rounded border border-emerald-400/20 bg-emerald-950/20 px-2 py-1 text-xs text-emerald-100">
            {t("reconstruction_status", {
              dwgR: vectorizerStatus.latest_real_stack_regression.reconstruction_recall_dwg.toFixed(
                4,
              ),
              dwgP: vectorizerStatus.latest_real_stack_regression.reconstruction_precision_dwg.toFixed(
                4,
              ),
              photoR:
                vectorizerStatus.latest_real_stack_regression.reconstruction_recall_photo.toFixed(
                  4,
                ),
              photoP:
                vectorizerStatus.latest_real_stack_regression.reconstruction_precision_photo.toFixed(
                  4,
                ),
            })}
          </p>
          {/* The multi-type candidate this used to report was deleted with the
              other rejected recognizers; what a user needs here is how well the
              CURRENT reader reads, measured against the labelled sheets. */}
          <p className="mt-2 rounded border border-emerald-400/20 bg-emerald-950/20 px-2 py-1 text-xs text-emerald-100">
            {t("reader_field_recall_status")}
          </p>
          <p className="mt-2 rounded border border-emerald-400/20 bg-emerald-950/20 px-2 py-1 text-xs text-emerald-100">
            {t("description_drafting_status", {
              passed: vectorizerStatus.description_drafting.passed_cases,
              cases: vectorizerStatus.description_drafting.evaluated_cases,
              exact:
                vectorizerStatus.description_drafting.exact_case_rate.toFixed(
                  2,
                ),
              reopen:
                vectorizerStatus.description_drafting.dxf_reopen_rate.toFixed(
                  2,
                ),
            })}
          </p>
          <div className="mt-3 grid gap-2 rounded border border-white/10 bg-black/20 p-3 text-xs text-zinc-300 md:grid-cols-2">
            <div>
              <div className="font-medium text-zinc-200">
                {t("pipeline_models")}
              </div>
              <div className="mt-1">
                {t("pipeline_geometry")}:{" "}
                {
                  vectorizerStatus.runtime_pipeline.components.geometry
                    .assignment
                }
              </div>
              {/* The production reader comes FIRST and is not greyed out: it is
                  what actually runs. The whole-sheet graph reader is an
                  API-only experiment and is listed last, dimmed, so the panel
                  describes the system that exists rather than the one that was
                  planned. */}
              <div>
                {t("pipeline_spec_reader")}:{" "}
                {vectorizerStatus.runtime_pipeline.components.spec_reader.models
                  .map((m) => m.key)
                  .join(" → ") || t("pipeline_unassigned")}
              </div>
              <div className="text-zinc-400">
                {t("pipeline_graph_experiment")}:{" "}
                {vectorizerStatus.runtime_pipeline.components.drawing_graph_reader?.models
                  .map((m) => m.key)
                  .join(" → ") || t("pipeline_unassigned")}
              </div>
            </div>
            <div>
              <div>
                {t("pipeline_revision")}:{" "}
                {vectorizerStatus.runtime_pipeline.pipeline_revision}
              </div>
              <div className="font-mono text-[10px] text-zinc-400">
                config{" "}
                {vectorizerStatus.runtime_pipeline.config_sha256.slice(0, 16)}…
              </div>
              <div className="mt-1">
                {t("pipeline_profiles")}:{" "}
                {vectorizerStatus.runtime_pipeline.user_extensible_via.profiles.join(
                  ", ",
                )}
              </div>
              <Link
                href={
                  vectorizerStatus.runtime_pipeline.user_extensible_via
                    .model_assignments
                }
                className="mt-2 inline-block text-sky-300 hover:text-sky-200"
              >
                {t("pipeline_assign_models")}
              </Link>
            </div>
          </div>
        </section>
      )}

      {showNewPart && (
        <section className="flex flex-wrap items-end gap-3 rounded-lg border border-sky-500/30 bg-sky-950/15 p-4">
          <label className="flex flex-col gap-1 text-xs text-zinc-400">
            Название детали
            <input
              value={partTitle}
              onChange={(e) => setPartTitle(e.target.value)}
              className="rounded border border-white/15 bg-zinc-950 px-2 py-1.5 text-sm text-zinc-100"
              placeholder="Например, Фланец 120"
            />
          </label>
          <label className="flex flex-col gap-1 text-xs text-zinc-400">
            Заготовка
            <select
              value={partKind}
              onChange={(e) => setPartKind(e.target.value as "extrude" | "revolve")}
              className="rounded border border-white/15 bg-zinc-950 px-2 py-1.5 text-sm text-zinc-100"
            >
              <option value="extrude">Прямоугольная призма</option>
              <option value="revolve">Цилиндр / Вал (вращение)</option>
            </select>
          </label>
          {partKind === "extrude" ? (
            <>
              <label className="flex flex-col gap-1 text-xs text-zinc-400">
                Ширина X (мм)
                <input
                  type="number"
                  min={1}
                  value={partW}
                  onChange={(e) => setPartW(e.target.value)}
                  className="w-24 rounded border border-white/15 bg-zinc-950 px-2 py-1.5 text-sm text-zinc-100"
                />
              </label>
              <label className="flex flex-col gap-1 text-xs text-zinc-400">
                Высота Y (мм)
                <input
                  type="number"
                  min={1}
                  value={partH}
                  onChange={(e) => setPartH(e.target.value)}
                  className="w-24 rounded border border-white/15 bg-zinc-950 px-2 py-1.5 text-sm text-zinc-100"
                />
              </label>
              <label className="flex flex-col gap-1 text-xs text-zinc-400">
                Толщина Z (мм)
                <input
                  type="number"
                  min={1}
                  value={partD}
                  onChange={(e) => setPartD(e.target.value)}
                  className="w-24 rounded border border-white/15 bg-zinc-950 px-2 py-1.5 text-sm text-zinc-100"
                />
              </label>
            </>
          ) : (
            <>
              <label className="flex flex-col gap-1 text-xs text-zinc-400">
                Диаметр Ø (мм)
                <input
                  type="number"
                  min={1}
                  value={partDia}
                  onChange={(e) => setPartDia(e.target.value)}
                  className="w-24 rounded border border-white/15 bg-zinc-950 px-2 py-1.5 text-sm text-zinc-100"
                />
              </label>
              <label className="flex flex-col gap-1 text-xs text-zinc-400">
                Длина L (мм)
                <input
                  type="number"
                  min={1}
                  value={partLen}
                  onChange={(e) => setPartLen(e.target.value)}
                  className="w-24 rounded border border-white/15 bg-zinc-950 px-2 py-1.5 text-sm text-zinc-100"
                />
              </label>
            </>
          )}
          <button
            type="button"
            disabled={busy}
            onClick={() => void onCreatePart()}
            className="rounded bg-sky-600 px-3 py-1.5 text-sm font-medium text-white hover:bg-sky-500 disabled:opacity-50"
          >
            Открыть в 3D-редакторе
          </button>
        </section>
      )}

      {showNewSheet && (
        <section className="flex flex-wrap items-end gap-3 rounded-lg border border-white/10 bg-zinc-900/40 p-4">
          <label className="flex flex-col gap-1 text-xs text-zinc-400">
            {t("sheet_title")}
            <input
              value={sheetTitle}
              onChange={(e) => setSheetTitle(e.target.value)}
              className="rounded border border-white/15 bg-zinc-950 px-2 py-1.5 text-sm text-zinc-100"
              placeholder={t("sheet_title_placeholder")}
            />
          </label>
          <label className="flex flex-col gap-1 text-xs text-zinc-400">
            {t("sheet_format")}
            <select
              value={sheetFormat}
              onChange={(e) => setSheetFormat(e.target.value as SheetFormat)}
              className="rounded border border-white/15 bg-zinc-950 px-2 py-1.5 text-sm text-zinc-100"
            >
              {(["A4", "A3", "A2", "A1"] as const).map((f) => (
                <option key={f} value={f}>
                  {f}
                </option>
              ))}
            </select>
          </label>
          <label className="flex items-center gap-2 text-sm text-zinc-300">
            <input
              type="checkbox"
              checked={landscape}
              onChange={(e) => setLandscape(e.target.checked)}
            />
            {t("landscape")}
          </label>
          <label className="flex items-center gap-2 text-sm text-zinc-300">
            <input
              type="checkbox"
              checked={withFrame}
              onChange={(e) => setWithFrame(e.target.checked)}
            />
            {t("with_frame")}
          </label>
          <button
            type="button"
            disabled={busy}
            onClick={() => void onCreateSheet()}
            className="rounded bg-sky-600 px-3 py-1.5 text-sm text-white hover:bg-sky-500 disabled:opacity-50"
          >
            {t("create")}
          </button>
        </section>
      )}

      {error && (
        <p className="rounded border border-red-500/40 bg-red-500/10 px-3 py-2 text-sm text-red-300">
          {error}
        </p>
      )}

      <input
        value={query}
        onChange={(e) => setQuery(e.target.value)}
        placeholder={t("search")}
        className="w-full max-w-md rounded border border-white/15 bg-zinc-950 px-3 py-2 text-sm text-zinc-100"
      />

      {filtered.length === 0 ? (
        <p className="py-12 text-center text-sm text-zinc-400">{t("empty")}</p>
      ) : (
        <div className="grid grid-cols-2 gap-4 sm:grid-cols-3 lg:grid-cols-4">
          {filtered.map((g) => {
            const kind = docKind(g);
            const processing = g.status === "queued" || g.status === "running";
            return (
              <Link
                key={g.id}
                href={`/cad/${g.id}`}
                className="group overflow-hidden rounded-lg border border-white/10 bg-zinc-900/40 transition hover:border-sky-500/50"
              >
                <div className="flex aspect-[4/3] items-center justify-center bg-zinc-950">
                  {g.has_result ? (
                    // eslint-disable-next-line @next/next/no-img-element
                    <img
                      src={resultUrl(g.id, true)}
                      alt={docTitle(g)}
                      className="h-full w-full object-contain"
                      loading="lazy"
                    />
                  ) : (
                    <span className="text-xs text-zinc-400">
                      {processing ? t("status_processing") : "DXF"}
                    </span>
                  )}
                </div>
                <div className="space-y-1 p-3">
                  <div className="flex items-center gap-1">
                    <p
                      className="flex-1 truncate text-sm text-zinc-200"
                      title={docTitle(g)}
                    >
                      {docTitle(g)}
                    </p>
                    <button
                      type="button"
                      onClick={(ev) => void onRename(g, ev)}
                      title={t("rename")}
                      className="shrink-0 rounded px-1 text-zinc-400 opacity-0 transition hover:bg-white/10 hover:text-zinc-200 group-hover:opacity-100"
                    >
                      ✎
                    </button>
                  </div>
                  <div className="flex flex-wrap items-center gap-1 text-[11px]">
                    <span className="rounded bg-white/5 px-1.5 py-0.5 text-zinc-400">
                      {t(`badge_${kind}`)}
                    </span>
                    {g.status === "failed" ? (
                      <span className="rounded bg-red-500/15 px-1.5 py-0.5 text-red-300">
                        {t("status_failed")}
                      </span>
                    ) : processing ? (
                      <span className="rounded bg-amber-500/15 px-1.5 py-0.5 text-amber-300">
                        {t("status_processing")}
                      </span>
                    ) : g.accepted ? (
                      <span className="rounded bg-emerald-500/15 px-1.5 py-0.5 text-emerald-300">
                        {t("status_accepted")}
                      </span>
                    ) : (
                      <span className="rounded bg-sky-500/15 px-1.5 py-0.5 text-sky-300">
                        {t("status_draft")}
                      </span>
                    )}
                  </div>
                </div>
              </Link>
            );
          })}
        </div>
      )}
    </main>
  );
}
