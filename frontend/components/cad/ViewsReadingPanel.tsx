"use client";

import { useState } from "react";
import { useRouter } from "next/navigation";
import { useTranslations } from "next-intl";

import CadModelViewer from "@/components/studio/CadModelViewer";
import {
  agentStepThumbnailUrl,
  cancelCadAgentRun,
  generate,
  resolveDisputedLabel,
  solidPreviewUrl,
  sourceUrl,
  type Generation,
} from "@/lib/studio-api";

/** Итог метода «по видам листа» (CAD_DIGITIZATION_AUDIT.md, раздел 9).
 *
 * Метод строит тело как инженер: основа (вращение или выдавливание),
 * масштаб по надписям, элементы по видам. Оператору важно не только «тело
 * есть», но и чего в нём заведомо нет: надписи листа, не найденные на теле
 * (E1), перечисляются поимённо.
 */

export type CadAgentTraceEntry = {
  step: number;
  tool: string;
  label?: string;
  ok?: boolean;
  summary?: string;
  warnings?: string[];
  thumbnail_ref?: string | null;
  elapsed_s?: number;
};

export type CadAgentVerdict = {
  build_status?: string;
  degraded?: boolean;
  selected_build_id?: string | null;
  review_reasons?: string[];
  blockers?: Array<{
    code?: string;
    subject?: string;
    view_id?: string | null;
    label_id?: string | null;
    detail?: string;
  }>;
  summary_ru?: string;
};

export type ViewsReading = {
  method?: "views" | "cad_api" | "cad_native" | "cad_agent";
  engine?: string;
  ok?: boolean;
  degraded?: boolean;
  build_status?: string;
  reason?: string;
  review_reasons?: string[];
  profile?: {
    kind?: "extrude" | "prismatic" | "cad_api" | "cad_native" | "cad_agent";
    part_name?: string;
    archetype?: string;
    main_view?: string | number;
    role?: string;
    thickness_mm?: number;
    bounds_mm?: number[];
  };
  features?: unknown[];
  scales?: Record<string, number>;
  sheet_compare?: {
    ok: boolean;
    matched_labels_count: number;
    total_source_labels: number;
    label_coverage_share: number;
    missing_labels: Array<{
      id?: string;
      text: string;
      kind?: string;
      value?: number | null;
      view_id?: string | null;
    }>;
    matched_views_count: number;
    total_source_views: number;
    missing_views: Array<{
      view_id?: string;
      role: string;
      has_hatch?: boolean;
      reason?: string;
    }>;
    built_view_roles?: string[];
  } | null;
  notes?: string[];
  cad_api_code?: string;
  turns?: number;
  agent_trace?: CadAgentTraceEntry[];
  methods_read?: string[];
  assumptions?: Array<{
    parameter?: string;
    value?: string | number;
    reason?: string;
    origin?: string;
  }>;
  operator_questions?: Array<{
    question?: string;
    bbox_px?: number[] | null;
  }>;
  verdict?: CadAgentVerdict | null;
  part_info?: {
    name?: string | null;
    designation?: string | null;
    material?: string | null;
    scale?: string | null;
    archetype?: string | null;
    default_roughness?: string | null;
    mass_kg?: string | null;
    sheet_format?: string | null;
  };
  pmi?: {
    tolerances?: Array<{ target?: string; tolerance?: string; nominal_mm?: number }>;
    roughness?: Array<{ value?: string; target?: string | null }>;
    datums?: Array<{ symbol?: string; target?: string | null }>;
    gdt?: Array<{ symbol?: string; value?: string; datum?: string | null; target?: string | null; text?: string }>;
    hardness?: Array<{ text?: string; target?: string | null }>;
    technical_requirements?: string[];
    default_roughness?: string | null;
  };
  coverage?: {
    explained?: string[];
    missing?: string[];
    share?: number | null;
  };
  reprojection?: {
    ok?: boolean;
    status?: string;
    body_supported?: number;
    sheet_explained?: number;
    overlay_available?: boolean;
  };
};

export default function ViewsReadingPanel({
  reading,
  t,
  generationId,
  onResolved,
}: {
  reading?: ViewsReading;
  t: (k: string, v?: Record<string, string | number>) => string;
  generationId?: string;
  onResolved?: () => void;
}) {
  const [busyLabel, setBusyLabel] = useState<string | null>(null);
  const [editingLabel, setEditingLabel] = useState<string | null>(null);
  const [draftValue, setDraftValue] = useState("");
  const [resolveError, setResolveError] = useState<string | null>(null);

  if (
    !reading ||
    (reading.method !== "views" &&
      reading.method !== "cad_api" &&
      reading.method !== "cad_native" &&
      reading.method !== "cad_agent")
  )
    return null;
  const isCadApi =
    reading.method === "cad_api" ||
    reading.method === "cad_native" ||
    reading.method === "cad_agent";
  const coverage = reading.coverage ?? {};
  const found = coverage.explained?.length ?? 0;
  const missing = coverage.missing ?? [];
  const reproj = reading.reprojection;

  const handleResolve = async (
    original: string,
    action: "ignore" | "replace",
    replacement?: string,
  ) => {
    if (!generationId) return;
    setBusyLabel(original);
    setResolveError(null);
    try {
      await resolveDisputedLabel(generationId, {
        original,
        action,
        replacement: replacement ?? null,
      });
      setEditingLabel(null);
      setDraftValue("");
      onResolved?.();
    } catch (err) {
      setResolveError(String((err as Error)?.message || err));
    } finally {
      setBusyLabel(null);
    }
  };
  const baseText = isCadApi
    ? `${reading.profile?.part_name || "3D-модель"} (${
        (reading.profile?.bounds_mm ?? [])
          .filter((v): v is number => typeof v === "number")
          .map((v) => Math.round(v * 10) / 10)
          .join(" × ") || "?"
      } мм)`
    : reading.profile?.kind === "extrude"
      ? t("vector.views_base_extrude", {
          thickness: reading.profile?.thickness_mm ?? "?",
        })
      : reading.profile?.kind === "prismatic"
        ? t("vector.views_base_prismatic", {
            bounds: (reading.profile?.bounds_mm ?? [])
              .map((v) => Math.round(v * 10) / 10)
              .join(" × ") || "?",
          })
        : t("vector.views_base_revolve", {
            view: String(reading.profile?.main_view ?? "?"),
          });
  return (
    <section
      className="rounded border border-white/10 bg-zinc-950/60 p-3 text-xs"
      aria-labelledby="views-reading-title"
    >
      <h3
        id="views-reading-title"
        className="mb-1 text-sm font-medium text-zinc-200"
      >
        {isCadApi ? "Построение 3D через CAD API (FreeCAD)" : t("vector.views_title")}
      </h3>
      {reading.ok ? (
        <p className="text-zinc-300">
          {baseText}
          {reading.features?.length
            ? ` · ${t("vector.views_features", { count: reading.features.length })}`
            : ""}
        </p>
      ) : (
        <p className="break-words text-red-300">
          {t("vector.views_refused", { reason: reading.reason ?? "" })}
        </p>
      )}
      {found + missing.length > 0 ? (
        <p
          className={`mt-1 ${missing.length ? "text-amber-300" : "text-emerald-300"}`}
        >
          {t("vector.views_coverage", { found, total: found + missing.length })}
        </p>
      ) : null}
      {reproj && (reproj.status === "passed" || reproj.status === "mismatch") ? (
        <p
          className={`mt-1 ${reproj.ok ? "text-emerald-300" : "text-amber-300"}`}
        >
          {t("vector.views_reprojection", {
            supported: Math.round(100 * (reproj.body_supported ?? 0)),
            explained: Math.round(100 * (reproj.sheet_explained ?? 0)),
          })}
        </p>
      ) : null}
      {missing.length ? (
        <div className="mt-1.5 space-y-1.5">
          <p className="break-words text-zinc-400">
            {t("vector.views_missing", { list: missing.join(" · ") })}
          </p>
          {generationId ? (
            <div className="flex flex-wrap gap-1.5">
              {missing.map((label) => {
                const isBusy = busyLabel === label;
                const isEditing = editingLabel === label;
                return (
                  <div
                    key={label}
                    className="flex items-center gap-1 rounded border border-amber-500/30 bg-amber-500/10 px-2 py-0.5 text-[11px] text-amber-200"
                  >
                    {isEditing ? (
                      <>
                        <input
                          type="text"
                          value={draftValue}
                          onChange={(e) => setDraftValue(e.target.value)}
                          onKeyDown={(e) => {
                            if (e.key === "Enter" && draftValue.trim()) {
                              void handleResolve(label, "replace", draftValue.trim());
                            } else if (e.key === "Escape") {
                              setEditingLabel(null);
                            }
                          }}
                          className="w-24 rounded border border-white/20 bg-zinc-900 px-1 py-0.5 text-[11px] text-zinc-100"
                          autoFocus
                        />
                        <button
                          type="button"
                          disabled={isBusy || !draftValue.trim()}
                          onClick={() =>
                            void handleResolve(label, "replace", draftValue.trim())
                          }
                          className="rounded bg-emerald-600/80 px-1.5 py-0.5 text-[10px] text-white hover:bg-emerald-500 disabled:opacity-50"
                        >
                          {t("vector.views_disputed_save")}
                        </button>
                        <button
                          type="button"
                          disabled={isBusy}
                          onClick={() => setEditingLabel(null)}
                          className="text-zinc-400 hover:text-zinc-200"
                        >
                          {t("vector.views_disputed_cancel")}
                        </button>
                      </>
                    ) : (
                      <>
                        <span className="font-mono">{label}</span>
                        <button
                          type="button"
                          disabled={Boolean(busyLabel)}
                          title={t("vector.views_disputed_edit")}
                          onClick={() => {
                            setEditingLabel(label);
                            setDraftValue(label);
                          }}
                          className="rounded bg-white/10 px-1 text-[10px] text-zinc-200 hover:bg-white/20 disabled:opacity-40"
                        >
                          ✎
                        </button>
                        <button
                          type="button"
                          disabled={Boolean(busyLabel)}
                          title={t("vector.views_disputed_ignore")}
                          onClick={() => void handleResolve(label, "ignore")}
                          className="rounded bg-white/10 px-1 text-[10px] text-zinc-300 hover:bg-red-500/30 hover:text-red-200 disabled:opacity-40"
                        >
                          ×
                        </button>
                      </>
                    )}
                  </div>
                );
              })}
            </div>
          ) : null}
          {busyLabel ? (
            <p className="text-[11px] text-sky-300">
              {t("vector.views_disputed_rebuilding")}
            </p>
          ) : null}
          {resolveError ? (
            <p className="text-[11px] text-red-300">{resolveError}</p>
          ) : null}
        </div>
      ) : null}
      {isCadApi &&
      (reading.part_info?.material ||
        reading.part_info?.designation ||
        reading.pmi?.default_roughness ||
        (reading.pmi?.tolerances?.length ?? 0) > 0 ||
        (reading.pmi?.roughness?.length ?? 0) > 0 ||
        (reading.pmi?.gdt?.length ?? 0) > 0 ||
        (reading.pmi?.hardness?.length ?? 0) > 0 ||
        (reading.pmi?.technical_requirements?.length ?? 0) > 0) ? (
        <div className="mt-2 space-y-1.5 rounded border border-white/10 bg-zinc-900/60 p-2">
          <div className="text-[11px] font-medium text-zinc-200">
            Инженерные данные, допуски, шероховатость и ТТ (ГОСТ)
          </div>
          <div className="flex flex-wrap gap-x-3 gap-y-1 text-[11px] text-zinc-300">
            {reading.part_info?.designation ? (
              <span>Обозначение: <strong>{reading.part_info.designation}</strong></span>
            ) : null}
            {reading.part_info?.material ? (
              <span>Материал: <strong>{reading.part_info.material}</strong></span>
            ) : null}
            {reading.part_info?.scale ? (
              <span>Масштаб: <strong>{reading.part_info.scale}</strong></span>
            ) : null}
            {reading.pmi?.default_roughness || reading.part_info?.default_roughness ? (
              <span>
                Общая шероховатость:{" "}
                <strong>{reading.pmi?.default_roughness || reading.part_info?.default_roughness}</strong>
              </span>
            ) : null}
          </div>
          {(reading.pmi?.tolerances?.length ?? 0) > 0 ? (
            <div className="flex flex-wrap gap-1">
              {reading.pmi!.tolerances!.slice(0, 18).map((item, idx) => (
                <span
                  key={`tol-${idx}`}
                  className="rounded border border-sky-500/30 bg-sky-500/10 px-1.5 py-0.5 text-[10px] text-sky-200"
                >
                  {item.target ? `${item.target} ` : ""}
                  {item.tolerance}
                </span>
              ))}
            </div>
          ) : null}
          {(reading.pmi?.roughness?.length ?? 0) > 0 ||
          (reading.pmi?.gdt?.length ?? 0) > 0 ||
          (reading.pmi?.datums?.length ?? 0) > 0 ||
          (reading.pmi?.hardness?.length ?? 0) > 0 ? (
            <div className="flex flex-wrap gap-1">
              {(reading.pmi?.roughness ?? []).slice(0, 12).map((item, idx) => (
                <span
                  key={`ra-${idx}`}
                  className="rounded border border-emerald-500/30 bg-emerald-500/10 px-1.5 py-0.5 text-[10px] text-emerald-200"
                >
                  {item.value}
                  {item.target ? ` (${item.target})` : ""}
                </span>
              ))}
              {(reading.pmi?.datums ?? []).map((item, idx) => (
                <span
                  key={`dat-${idx}`}
                  className="rounded border border-violet-500/30 bg-violet-500/10 px-1.5 py-0.5 text-[10px] text-violet-200"
                >
                  База {item.symbol}
                  {item.target ? ` (${item.target})` : ""}
                </span>
              ))}
              {(reading.pmi?.gdt ?? []).map((item, idx) => (
                <span
                  key={`gdt-${idx}`}
                  className="rounded border border-amber-500/30 bg-amber-500/10 px-1.5 py-0.5 text-[10px] text-amber-200"
                >
                  {item.text || `${item.symbol ?? ""} ${item.value ?? ""} ${item.datum ?? ""}`}
                </span>
              ))}
              {(reading.pmi?.hardness ?? []).map((item, idx) => (
                <span
                  key={`hrc-${idx}`}
                  className="rounded border border-rose-500/30 bg-rose-500/10 px-1.5 py-0.5 text-[10px] text-rose-200"
                >
                  {item.text}
                </span>
              ))}
            </div>
          ) : null}
          {(reading.pmi?.technical_requirements?.length ?? 0) > 0 ? (
            <details className="text-[11px] text-zinc-300" open>
              <summary className="cursor-pointer text-zinc-400">
                Технические требования ({reading.pmi!.technical_requirements!.length})
              </summary>
              <ul className="mt-1 space-y-0.5 pl-3 text-[11px] text-zinc-300">
                {reading.pmi!.technical_requirements!.map((line, idx) => (
                  <li key={`tt-${idx}`} className="break-words">
                    {line}
                  </li>
                ))}
              </ul>
            </details>
          ) : null}
        </div>
      ) : null}
      {reading.cad_api_code ? (
        <details className="mt-1.5 text-zinc-400">
          <summary className="cursor-pointer text-sky-300">
            Скрипт построения FreeCAD API (CadBuilder)
          </summary>
          <pre className="mt-1 max-h-64 overflow-auto rounded border border-white/10 bg-black/50 p-2 font-mono text-[11px] text-zinc-200">
            {reading.cad_api_code}
          </pre>
        </details>
      ) : null}
      {reading.method === "cad_agent" || (reading.agent_trace?.length ?? 0) > 0 ? (
        <CadAgentTracePanel
          generationId={generationId}
          trace={reading.agent_trace ?? []}
          verdict={reading.verdict ?? null}
          methodsRead={reading.methods_read ?? []}
          assumptions={reading.assumptions ?? []}
          operatorQuestions={reading.operator_questions ?? []}
          engine={reading.engine}
          t={t}
        />
      ) : null}
      {reading.sheet_compare ? (
        <div
          data-testid="sheet-compare-panel"
          className="mt-2 rounded border border-white/10 bg-black/30 p-2 text-[11px]"
        >
          <div className="flex flex-wrap items-center justify-between gap-2">
            <span className="font-medium text-zinc-200">
              {t("vector.sheet_compare_title")}
            </span>
            <span
              className={
                reading.sheet_compare.ok ? "text-emerald-300" : "text-amber-300"
              }
            >
              {t("vector.sheet_compare_coverage", {
                matched: reading.sheet_compare.matched_labels_count,
                total: reading.sheet_compare.total_source_labels,
                pct: Math.round(
                  (reading.sheet_compare.label_coverage_share ?? 0) * 100,
                ),
                vMatched: reading.sheet_compare.matched_views_count,
                vTotal: reading.sheet_compare.total_source_views,
              })}
            </span>
          </div>
          {reading.sheet_compare.ok ? (
            <p className="mt-1 text-emerald-300/90">
              {t("vector.sheet_compare_all_ok")}
            </p>
          ) : (
            <div className="mt-1.5 space-y-1.5">
              {reading.sheet_compare.missing_labels.length > 0 ? (
                <div>
                  <div className="text-amber-300">
                    {t("vector.sheet_compare_missing_labels", {
                      count: reading.sheet_compare.missing_labels.length,
                    })}
                  </div>
                  <div className="mt-1 flex flex-wrap gap-1">
                    {reading.sheet_compare.missing_labels
                      .slice(0, 12)
                      .map((item, i) => (
                        <span
                          key={`${item.id ?? item.text}-${i}`}
                          className="rounded border border-amber-500/30 bg-amber-500/10 px-1.5 py-0.5 font-mono text-[10px] text-amber-200"
                        >
                          {item.text}
                        </span>
                      ))}
                  </div>
                </div>
              ) : null}
              {reading.sheet_compare.missing_views.length > 0 ? (
                <div>
                  <div className="text-amber-300">
                    {t("vector.sheet_compare_missing_views", {
                      count: reading.sheet_compare.missing_views.length,
                    })}
                  </div>
                  <ul className="mt-0.5 list-disc space-y-0.5 pl-4 text-zinc-300">
                    {reading.sheet_compare.missing_views.map((mv, i) => (
                      <li key={`${mv.view_id ?? mv.role}-${i}`}>
                        {mv.reason || mv.role}
                      </li>
                    ))}
                  </ul>
                </div>
              ) : null}
            </div>
          )}
        </div>
      ) : null}
      {reading.notes?.length ? (
        <details className="mt-1 text-zinc-500">
          <summary className="cursor-pointer">
            {t("vector.views_notes")}
          </summary>
          <ul className="mt-1 list-disc space-y-0.5 pl-4">
            {reading.notes.map((note, index) => (
              <li key={index} className="break-words">
                {note}
              </li>
            ))}
          </ul>
        </details>
      ) : null}
    </section>
  );
}

export function CadAgentTracePanel({
  generationId,
  trace,
  verdict,
  methodsRead = [],
  assumptions = [],
  operatorQuestions = [],
  engine,
  running = false,
  t,
}: {
  generationId?: string;
  trace: CadAgentTraceEntry[];
  verdict?: CadAgentVerdict | null;
  methodsRead?: string[];
  assumptions?: Array<{
    parameter?: string;
    value?: string | number;
    reason?: string;
  }>;
  operatorQuestions?: Array<{
    question?: string;
    bbox_px?: number[] | null;
  }>;
  engine?: string;
  running?: boolean;
  t: (k: string, v?: Record<string, string | number>) => string;
}) {
  const [cancelling, setCancelling] = useState(false);
  const [cancelDone, setCancelDone] = useState(false);

  const handleCancel = async () => {
    if (!generationId || cancelling) return;
    setCancelling(true);
    try {
      await cancelCadAgentRun(generationId);
      setCancelDone(true);
    } finally {
      setCancelling(false);
    }
  };

  const verdictStatus = verdict?.build_status || "";
  const verdictTone =
    verdictStatus === "built_verified"
      ? "border-emerald-500/40 bg-emerald-950/30 text-emerald-200"
      : verdictStatus === "preview_review_required" || verdictStatus === "built_unverified"
        ? "border-amber-500/40 bg-amber-950/30 text-amber-200"
        : verdictStatus === "refused" || verdictStatus === "blocked"
          ? "border-red-500/40 bg-red-950/30 text-red-200"
          : "border-white/10 bg-zinc-900/50 text-zinc-200";

  const verdictTitle =
    verdictStatus === "built_verified"
      ? t("vector.agent_verdict_verified")
      : verdictStatus === "refused"
        ? t("vector.agent_verdict_refused")
        : verdictStatus === "blocked"
          ? t("vector.agent_verdict_blocked")
          : t("vector.agent_verdict_review");

  return (
    <div
      data-testid="cad-agent-trace-panel"
      className="mt-2 flex min-w-0 flex-col gap-2 rounded border border-white/10 bg-zinc-950/70 p-2.5 text-xs"
    >
      {running && generationId ? (
        <div className="flex flex-wrap items-center justify-between gap-2">
          <span className="font-medium text-amber-300">
            {t("vector.agent_trace_title", { count: trace.length })}
          </span>
          <button
            type="button"
            disabled={cancelling || cancelDone}
            onClick={() => void handleCancel()}
            className="rounded border border-amber-400/40 bg-amber-950/50 px-2.5 py-1 text-[11px] font-medium text-amber-200 hover:bg-amber-900/60 disabled:opacity-50"
          >
            {cancelling || cancelDone
              ? t("vector.agent_cancelling")
              : t("vector.agent_cancel_btn")}
          </button>
        </div>
      ) : null}

      {verdict ? (
        <div
          data-testid="cad-agent-verdict"
          className={`min-w-0 rounded border px-2.5 py-2 ${verdictTone}`}
        >
          <div className="flex flex-wrap items-center justify-between gap-2">
            <span className="font-medium">{verdictTitle}</span>
            {engine ? (
              <span className="rounded bg-black/30 px-1.5 py-0.5 font-mono text-[10px]">
                {engine}
              </span>
            ) : null}
          </div>
          {verdict.summary_ru ? (
            <p className="mt-1 break-words text-[11px] opacity-90">
              {verdict.summary_ru}
            </p>
          ) : null}
          {verdict.review_reasons?.length ? (
            <ul className="mt-1 list-disc space-y-0.5 pl-4 text-[11px]">
              {verdict.review_reasons.map((r, i) => (
                <li key={i} className="break-words">
                  {r}
                </li>
              ))}
            </ul>
          ) : null}
        </div>
      ) : null}

      {methodsRead.length > 0 ? (
        <div className="flex min-w-0 flex-wrap items-center gap-1.5">
          <span className="text-[11px] text-zinc-400">
            {t("vector.agent_methods_used")}:
          </span>
          {methodsRead.map((m) => (
            <span
              key={m}
              className="rounded border border-sky-500/30 bg-sky-950/40 px-1.5 py-0.5 font-mono text-[10px] text-sky-200"
            >
              {m}
            </span>
          ))}
        </div>
      ) : null}

      {assumptions.length > 0 ? (
        <div
          data-testid="cad-agent-assumptions"
          className="min-w-0 rounded border border-amber-500/25 bg-amber-950/20 px-2.5 py-1.5"
        >
          <div className="font-medium text-amber-200">
            {t("vector.agent_assumptions_title")}
          </div>
          <ul className="mt-1 list-disc space-y-0.5 pl-4 text-[11px] text-amber-100/90">
            {assumptions.map((a, i) => (
              <li key={i} className="break-words">
                <span className="font-mono">{a.parameter}</span> ={" "}
                <span className="font-mono">{String(a.value ?? "")}</span>
                {a.reason ? ` — ${a.reason}` : ""}
              </li>
            ))}
          </ul>
        </div>
      ) : null}

      {operatorQuestions.length > 0 ? (
        <div
          data-testid="cad-agent-questions"
          className="min-w-0 rounded border border-violet-500/25 bg-violet-950/20 px-2.5 py-1.5"
        >
          <div className="font-medium text-violet-200">
            {t("vector.agent_questions_title")}
          </div>
          <ul className="mt-1 list-disc space-y-0.5 pl-4 text-[11px] text-violet-100/90">
            {operatorQuestions.map((q, i) => (
              <li key={i} className="break-words">
                {q.question}
              </li>
            ))}
          </ul>
        </div>
      ) : null}

      {trace.length > 0 ? (
        <details open className="min-w-0">
          <summary className="cursor-pointer font-medium text-zinc-200">
            {t("vector.agent_trace_title", { count: trace.length })}
          </summary>
          <ol className="mt-1.5 max-h-80 space-y-1.5 overflow-y-auto pr-1">
            {trace.map((entry) => (
              <li
                key={`${entry.step}-${entry.tool}`}
                data-testid="cad-agent-trace-step"
                className="flex min-w-0 flex-col gap-1.5 rounded border border-white/10 bg-zinc-900/60 p-2 sm:flex-row sm:items-start sm:justify-between"
              >
                <div className="min-w-0 flex-1">
                  <div className="flex flex-wrap items-center gap-1.5">
                    <span className="rounded bg-white/10 px-1.5 py-0.5 font-mono text-[10px] text-zinc-300">
                      #{entry.step}
                    </span>
                    <span className="font-medium text-zinc-100">
                      {entry.label || entry.tool}
                    </span>
                    <span
                      className={`rounded px-1 py-0.5 text-[10px] ${
                        entry.ok !== false
                          ? "bg-emerald-500/20 text-emerald-300"
                          : "bg-red-500/20 text-red-300"
                      }`}
                    >
                      {entry.ok !== false ? "OK" : "ERR"}
                    </span>
                    {typeof entry.elapsed_s === "number" ? (
                      <span className="text-[10px] text-zinc-500">
                        {entry.elapsed_s.toFixed(1)}s
                      </span>
                    ) : null}
                  </div>
                  {entry.summary ? (
                    <p className="mt-0.5 break-words text-[11px] text-zinc-300">
                      {entry.summary}
                    </p>
                  ) : null}
                </div>
                {entry.thumbnail_ref && generationId ? (
                  <a
                    href={agentStepThumbnailUrl(generationId, entry.step)}
                    target="_blank"
                    rel="noreferrer"
                    className="shrink-0"
                  >
                    {/* eslint-disable-next-line @next/next/no-img-element */}
                    <img
                      src={agentStepThumbnailUrl(generationId, entry.step)}
                      alt={entry.label || entry.tool}
                      className="h-14 w-20 rounded border border-white/15 bg-black/40 object-contain"
                    />
                  </a>
                ) : null}
              </li>
            ))}
          </ol>
        </details>
      ) : null}
    </div>
  );
}

/** Страница прогона метода `views`: векторного листа у него нет, есть тело
 *  и отчёт. Раньше страница открывала векторный редактор и показывала
 *  «загрузка» — результат метода оператор не видел вовсе. */
export function ViewsResultView({
  generationId,
  gen,
  reading,
  solid,
  onChanged,
}: {
  generationId: string;
  gen?: Generation;
  reading: ViewsReading;
  solid?: { built?: boolean; paths?: Record<string, string> };
  onChanged?: () => void;
}) {
  const t = useTranslations("studio");
  const router = useRouter();
  const [fallbackBusy, setFallbackBusy] = useState(false);
  const [fallbackError, setFallbackError] = useState<string | null>(null);
  const hasOverlay = Boolean(
    solid?.built && (solid.paths?.overlay || reading.reprojection?.overlay_available),
  );
  const canRetryFlat2d = Boolean(!solid?.built && gen?.source_image_paths?.length);
  const canRetryAlt3d = Boolean(
    gen?.source_image_paths?.length && (!solid?.built || reading.degraded),
  );

  const handleRetryMethod = async (
    targetMethod: "flat_svg" | "cad_api" | "cad_native" | "cad_agent",
  ) => {
    if (!gen?.source_image_paths?.length || fallbackBusy) return;
    setFallbackBusy(true);
    setFallbackError(null);
    try {
      const prevParams = (gen.params ?? {}) as Record<string, unknown>;
      const fallbackPrompt =
        targetMethod === "cad_api"
          ? "3D CAD API"
          : targetMethod === "cad_native"
            ? "3D FreeCAD Python"
            : targetMethod === "cad_agent"
              ? "3D CAD Agent"
              : "2D-чертёж";
      const nextGen = await generate({
        operation: "vectorize",
        prompt:
          gen.prompt ||
          (prevParams.source_filename as string | undefined) ||
          fallbackPrompt,
        source_image_paths: gen.source_image_paths,
        params: {
          quality_mode: "exact_or_refuse",
          digitization_type:
            (prevParams.digitization_type as string | undefined) ?? "auto",
          digitization_profile:
            (prevParams.digitization_profile as string | undefined) ?? "auto",
          vectorize_method: targetMethod,
          source_filename: prevParams.source_filename,
          pdf_page: prevParams.pdf_page ?? 0,
          pdf_dpi: prevParams.pdf_dpi ?? 300,
          ...(prevParams.sheet_format
            ? { sheet_format: prevParams.sheet_format }
            : {}),
        },
      });
      router.push(`/cad/${nextGen.id}`);
    } catch (err) {
      setFallbackError(String((err as Error)?.message || err));
      setFallbackBusy(false);
    }
  };

  return (
    <div className="flex flex-col gap-3 pb-24 sm:pb-0">
      <ViewsReadingPanel
        reading={reading}
        t={t}
        generationId={generationId}
        onResolved={onChanged}
      />
      {solid?.built && canRetryAlt3d ? (
        <section className="flex flex-wrap items-center justify-between gap-2 rounded border border-amber-500/20 bg-amber-950/20 px-3 py-2 text-xs">
          <div className="flex flex-wrap gap-2">
            {reading.method !== "cad_api" ? (
              <button
                type="button"
                disabled={fallbackBusy}
                onClick={() => void handleRetryMethod("cad_api")}
                className="rounded bg-emerald-600 px-3 py-1.5 text-xs font-medium text-white hover:bg-emerald-500 disabled:opacity-50"
              >
                {fallbackBusy
                  ? t("vector.views_retry_cad_api_busy")
                  : t("vector.views_retry_cad_api")}
              </button>
            ) : null}
            {reading.method !== "cad_native" ? (
              <button
                type="button"
                disabled={fallbackBusy}
                onClick={() => void handleRetryMethod("cad_native")}
                className="rounded bg-indigo-600 px-3 py-1.5 text-xs font-medium text-white hover:bg-indigo-500 disabled:opacity-50"
              >
                {fallbackBusy
                  ? t("vector.views_retry_cad_native_busy")
                  : t("vector.views_retry_cad_native")}
              </button>
            ) : null}
          </div>
          {fallbackError ? (
            <p className="text-red-300">{fallbackError}</p>
          ) : null}
        </section>
      ) : null}
      {!solid?.built ? (
        <section className="rounded border border-white/10 bg-zinc-950/60 p-3 text-xs">
          <div className="mb-2 flex flex-wrap items-center justify-between gap-2">
            <span className="font-medium text-zinc-200">
              {t("vector.views_source_sheet")}
            </span>
            {canRetryFlat2d ? (
              <div className="flex flex-wrap gap-2">
                {reading.method !== "cad_api" ? (
                  <button
                    type="button"
                    disabled={fallbackBusy}
                    onClick={() => void handleRetryMethod("cad_api")}
                    className="rounded bg-emerald-600 px-3 py-1.5 text-xs font-medium text-white hover:bg-emerald-500 disabled:opacity-50"
                  >
                    {fallbackBusy
                      ? t("vector.views_retry_cad_api_busy")
                      : t("vector.views_retry_cad_api")}
                  </button>
                ) : null}
                {reading.method !== "cad_native" ? (
                  <button
                    type="button"
                    disabled={fallbackBusy}
                    onClick={() => void handleRetryMethod("cad_native")}
                    className="rounded bg-indigo-600 px-3 py-1.5 text-xs font-medium text-white hover:bg-indigo-500 disabled:opacity-50"
                  >
                    {fallbackBusy
                      ? t("vector.views_retry_cad_native_busy")
                      : t("vector.views_retry_cad_native")}
                  </button>
                ) : null}
                <button
                  type="button"
                  disabled={fallbackBusy}
                  onClick={() => void handleRetryMethod("flat_svg")}
                  className="rounded bg-sky-600 px-3 py-1.5 text-xs font-medium text-white hover:bg-sky-500 disabled:opacity-50"
                >
                  {fallbackBusy
                    ? t("vector.views_retry_flat_2d_busy")
                    : t("vector.views_retry_flat_2d")}
                </button>
              </div>
            ) : null}
          </div>
          {fallbackError ? (
            <p className="mb-2 text-red-300">{fallbackError}</p>
          ) : null}
          {/* eslint-disable-next-line @next/next/no-img-element */}
          <img
            src={sourceUrl(generationId)}
            alt={t("vector.views_source_sheet")}
            className="max-h-[520px] w-full rounded border border-white/10 bg-zinc-950 object-contain"
          />
        </section>
      ) : null}
      {hasOverlay ? (
        <section className="rounded border border-white/10 bg-zinc-950/60 p-3 text-xs">
          <div className="mb-2 flex flex-wrap items-center justify-between gap-2">
            <span className="font-medium text-zinc-200">
              {t("vector.views_overlay_title")}
            </span>
            <span className="text-[11px] text-zinc-400">
              {t("vector.views_overlay_legend")}
            </span>
          </div>
          <img
            src={solidPreviewUrl(generationId, "overlay")}
            alt={t("vector.views_overlay_title")}
            className="max-h-[420px] w-full rounded border border-white/10 bg-zinc-950 object-contain"
          />
        </section>
      ) : null}
      {solid?.built && solid.paths?.stl ? (
        <section className="rounded border border-white/10 bg-zinc-950/60 p-3">
          <div className="flex flex-wrap gap-2 text-xs">
            {solid.paths?.step ? (
              <a
                href={solidPreviewUrl(generationId, "step")}
                className="rounded bg-white/10 px-3 py-1.5 text-zinc-200 hover:bg-white/15"
              >
                STEP
              </a>
            ) : null}
          </div>
          <div className="mt-3 overflow-hidden rounded border border-white/10 bg-zinc-950">
            <CadModelViewer
              url={solidPreviewUrl(generationId)}
              loadingLabel={t("vector.cad_preview_loading")}
              errorLabel={t("vector.cad_preview_error")}
            />
          </div>
        </section>
      ) : null}
    </div>
  );
}
