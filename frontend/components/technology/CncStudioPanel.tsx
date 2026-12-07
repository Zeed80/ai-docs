"use client";

import { useState, useEffect, useCallback, useMemo } from "react";
import clsx from "clsx";
import {
  AlertTriangle,
  CheckCircle2,
  Code2,
  Download,
  Play,
  Plus,
  Save,
  Trash2,
  Upload,
  Zap,
} from "lucide-react";
import { mutFetch } from "@/lib/auth";

export interface CncOperationRef {
  id: string;
  operation_code: string | null;
  sequence_no: number;
  name: string;
  operation_type: string;
  machine_name?: string | null;
  machine_code?: string | null;
  is_subcontracted: boolean;
}

export interface ToolOffsetRow {
  t_number: string;
  h_offset: string;
  d_offset: string;
  tool_name: string;
  iso_code?: string;
  diameter_mm?: number;
  overhang_mm?: number;
  vc_m_min?: number;
  rpm?: number;
  feed?: number;
  provision_status?: string;
}

export interface CncProgramRecord {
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

interface BackplotSegment {
  idx: number;
  line_no: number;
  mode: "rapid" | "cut" | "arc";
  x1: number;
  y1: number;
  x2: number;
  y2: number;
  z: number;
  tool: string;
  code: string;
}

interface GcodeAnalysis {
  plane: "XZ" | "XY";
  segments: BackplotSegment[];
  bounds: { min_x: number; max_x: number; min_y: number; max_y: number };
  rapid_length_mm: number;
  cut_length_mm: number;
  tool_changes: number;
  estimated_cycle_minutes: number;
  line_count: number;
  safety_checks: Array<{ code: string; ok: boolean; label: string }>;
}

const DIALECTS = [
  { key: "auto", label: "Авто (по паспорту станка)" },
  { key: "fanuc", label: "Fanuc 0i-TF / 31i (.nc)" },
  { key: "siemens", label: "Siemens Sinumerik 840D/828D (.mpf)" },
  { key: "haas", label: "Haas NGC (.nc)" },
  { key: "heidenhain", label: "Heidenhain TNC 640 (.h)" },
  { key: "baltsystem", label: "Балт-Систем NC-210 (.nc)" },
];

const STATUS_BADGE: Record<string, { label: string; cls: string }> = {
  draft: { label: "Черновик", cls: "bg-amber-500/15 text-amber-300 border-amber-500/30" },
  verified: { label: "Проверена", cls: "bg-blue-500/15 text-blue-300 border-blue-500/30" },
  approved: { label: "Допущена в цех", cls: "bg-emerald-500/15 text-emerald-300 border-emerald-500/30" },
};

export function CncStudioPanel({
  planId,
  operations,
  programs,
  onReload,
}: {
  planId: string;
  operations: CncOperationRef[];
  programs: CncProgramRecord[];
  onReload: () => Promise<void>;
}) {
  const [dialect, setDialect] = useState("auto");
  const [selectedProgId, setSelectedProgId] = useState<string | null>(programs[0]?.id ?? null);
  const [targetOpId, setTargetOpId] = useState<string>(operations[0]?.id ?? "");
  const [busy, setBusy] = useState(false);
  const [msg, setMsg] = useState<string | null>(null);
  const [err, setErr] = useState<string | null>(null);

  // Editor state
  const [editNo, setEditNo] = useState("");
  const [editCtrl, setEditCtrl] = useState("");
  const [editStatus, setEditStatus] = useState("draft");
  const [editGcode, setEditGcode] = useState("");
  const [editOffsets, setEditOffsets] = useState<ToolOffsetRow[]>([]);

  // Backplot analysis state
  const [analysis, setAnalysis] = useState<GcodeAnalysis | null>(null);
  const [stepLimit, setStepLimit] = useState<number>(999);

  const opMap = useMemo(() => new Map(operations.map((o) => [o.id, o])), [operations]);

  useEffect(() => {
    if (!selectedProgId && programs.length > 0) {
      setSelectedProgId(programs[0].id);
    } else if (selectedProgId && !programs.some((p) => p.id === selectedProgId)) {
      setSelectedProgId(programs[0]?.id ?? null);
    }
  }, [programs, selectedProgId]);

  const selectedProg = programs.find((p) => p.id === selectedProgId) ?? null;
  const selectedOp = selectedProg ? opMap.get(selectedProg.operation_id) ?? null : null;
  const isLathe =
    selectedOp?.operation_type === "turning" ||
    (selectedOp?.name ?? "").toLowerCase().includes("токар");

  const runAnalyze = useCallback(async (gcodeText: string, lathe: boolean) => {
    try {
      const r = await mutFetch("/api/technology/cnc-programs/analyze", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ gcode: gcodeText, is_lathe: lathe }),
      });
      if (r.ok) {
        const d: GcodeAnalysis = await r.json();
        setAnalysis(d);
        setStepLimit(Math.max(1, d.segments.length));
      }
    } catch {
      // ignore
    }
  }, []);

  useEffect(() => {
    if (!selectedProg) {
      setAnalysis(null);
      return;
    }
    setEditNo(selectedProg.program_number);
    setEditCtrl(selectedProg.cnc_controller ?? "Fanuc 0i-TF / 31i");
    setEditStatus(selectedProg.status ?? "draft");
    const gc = selectedProg.gcode_preview ?? "";
    setEditGcode(gc);
    setEditOffsets(selectedProg.tool_offset_table ?? []);
    runAnalyze(gc, isLathe);
  }, [selectedProg, isLathe, runAnalyze]);

  const handleGenerateAll = async () => {
    setBusy(true);
    setErr(null);
    setMsg(null);
    try {
      const r = await mutFetch(`/api/technology/process-plans/${planId}/cnc-programs/generate-all`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ dialect: dialect === "auto" ? null : dialect, overwrite: false }),
      });
      if (!r.ok) throw new Error(`HTTP ${r.status}`);
      const d = await r.json();
      setMsg(`Сгенерировано программ ЧПУ: ${d.generated_count}.`);
      await onReload();
      if (d.programs?.[0]?.id) setSelectedProgId(d.programs[0].id);
    } catch (e) {
      setErr(`Ошибка автогенерации УП: ${String(e)}`);
    } finally {
      setBusy(false);
    }
  };

  const handleGenerateOne = async () => {
    if (!targetOpId) return;
    setBusy(true);
    setErr(null);
    try {
      const r = await mutFetch(`/api/technology/operations/${targetOpId}/cnc-programs/generate`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ dialect: dialect === "auto" ? null : dialect, overwrite: true }),
      });
      if (!r.ok) throw new Error(`HTTP ${r.status}`);
      const d = await r.json();
      setMsg(`Сформирована УП ${d.program_number} (${d.cnc_controller}).`);
      await onReload();
      setSelectedProgId(d.id);
    } catch (e) {
      setErr(`Ошибка генерации УП: ${String(e)}`);
    } finally {
      setBusy(false);
    }
  };

  const handleSave = async () => {
    if (!selectedProg) return;
    setBusy(true);
    setErr(null);
    try {
      const r = await mutFetch(`/api/technology/cnc-programs/${selectedProg.id}`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          program_number: editNo.trim() || selectedProg.program_number,
          cnc_controller: editCtrl.trim() || "Fanuc 0i-TF / 31i",
          status: editStatus,
          gcode_preview: editGcode,
          tool_offset_table: editOffsets,
        }),
      });
      if (!r.ok) throw new Error(`HTTP ${r.status}`);
      setMsg("УП ЧПУ и таблица корректоров сохранены.");
      await runAnalyze(editGcode, isLathe);
      await onReload();
    } catch (e) {
      setErr(`Ошибка сохранения УП: ${String(e)}`);
    } finally {
      setBusy(false);
    }
  };

  const handleDeleteProg = async (progId: string, progNo: string) => {
    if (!window.confirm(`Удалить программу ЧПУ «${progNo}»?`)) return;
    setErr(null);
    const r = await mutFetch(`/api/technology/cnc-programs/${progId}`, { method: "DELETE" });
    if (r.ok) {
      setMsg(`УП «${progNo}» удалена.`);
      await onReload();
    } else {
      setErr(`Не удалось удалить УП: HTTP ${r.status}`);
    }
  };

  const handleUploadNcFile = async (e: React.ChangeEvent<HTMLInputElement>) => {
    const file = e.target.files?.[0];
    if (!file || !targetOpId) return;
    const text = await file.text();
    const baseName = file.name.replace(/\.[^.]+$/, "").slice(0, 40) || "O1001";
    const r = await mutFetch(`/api/technology/operations/${targetOpId}/cnc-programs`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        program_number: baseName,
        cnc_controller: file.name.endsWith(".mpf")
          ? "Siemens Sinumerik 840D"
          : file.name.endsWith(".h")
            ? "Heidenhain TNC 640"
            : "Fanuc 0i-TF / 31i",
        gcode_preview: text,
        status: "draft",
      }),
    });
    if (r.ok) {
      const created = await r.json();
      setMsg(`Загружен файл УП «${file.name}».`);
      await onReload();
      setSelectedProgId(created.id);
    }
    e.target.value = "";
  };

  // Backplot SVG projection
  const svgWidth = 380;
  const svgHeight = 220;
  const pad = 22;
  const visibleSegments = analysis ? analysis.segments.slice(0, stepLimit) : [];
  const lastSeg = visibleSegments[visibleSegments.length - 1] ?? null;

  const project = (px: number, py: number) => {
    if (!analysis) return { sx: pad, sy: svgHeight - pad };
    const { min_x, max_x, min_y, max_y } = analysis.bounds;
    const spanX = Math.max(10, max_x - min_x);
    const spanY = Math.max(10, max_y - min_y);
    const scale = Math.min((svgWidth - pad * 2) / spanX, (svgHeight - pad * 2) / spanY);
    const sx = pad + (px - min_x) * scale;
    const sy = svgHeight - pad - (py - min_y) * scale;
    return { sx, sy };
  };

  return (
    <div className="space-y-3 text-xs">
      {/* Top Action Bar */}
      <div className="bg-slate-900 border border-slate-800 rounded-xl p-3 flex flex-wrap items-center justify-between gap-2.5">
        <div className="flex flex-wrap items-center gap-2">
          <div className="inline-flex items-center gap-1.5 text-white font-semibold">
            <Code2 className="w-4 h-4 text-blue-400" />
            Постпроцессор и УП ЧПУ
          </div>
          <select
            aria-label="Стойка ЧПУ / постпроцессор"
            value={dialect}
            onChange={(e) => setDialect(e.target.value)}
            className="bg-slate-950 border border-slate-700 text-slate-200 rounded-lg px-2.5 py-1.5"
          >
            {DIALECTS.map((d) => (
              <option key={d.key} value={d.key}>
                {d.label}
              </option>
            ))}
          </select>
          <button
            type="button"
            disabled={busy || operations.length === 0}
            onClick={handleGenerateAll}
            className="inline-flex items-center gap-1.5 px-3 py-1.5 bg-emerald-600 hover:bg-emerald-500 disabled:opacity-40 text-white rounded-lg font-semibold"
          >
            <Zap className="w-3.5 h-3.5" />
            Сгенерировать УП для всех операций ЧПУ
          </button>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <select
            aria-label="Операция для создания УП ЧПУ"
            value={targetOpId}
            onChange={(e) => setTargetOpId(e.target.value)}
            className="bg-slate-950 border border-slate-700 text-slate-200 rounded-lg px-2.5 py-1.5 max-w-[200px]"
          >
            {operations.map((o) => (
              <option key={o.id} value={o.id}>
                {o.operation_code || String(o.sequence_no).padStart(3, "0")} {o.name}
              </option>
            ))}
          </select>
          <button
            type="button"
            disabled={busy || !targetOpId}
            onClick={handleGenerateOne}
            className="inline-flex items-center gap-1 px-2.5 py-1.5 bg-blue-600 hover:bg-blue-500 disabled:opacity-40 text-white rounded-lg font-medium"
          >
            <Plus className="w-3.5 h-3.5" />
            Для оп.
          </button>
          <label className="inline-flex items-center gap-1 px-2.5 py-1.5 bg-slate-800 hover:bg-slate-700 text-slate-200 rounded-lg cursor-pointer">
            <Upload className="w-3.5 h-3.5" />
            Загрузить .nc/.mpf
            <input
              type="file"
              accept=".nc,.mpf,.tap,.gcode,.txt,.h"
              onChange={handleUploadNcFile}
              className="hidden"
            />
          </label>
        </div>
      </div>

      {err && (
        <div className="bg-red-950/60 border border-red-500/40 text-red-200 px-3.5 py-2 rounded-lg">
          {err}
        </div>
      )}
      {msg && (
        <div className="bg-emerald-950/60 border border-emerald-500/40 text-emerald-200 px-3.5 py-2 rounded-lg">
          {msg}
        </div>
      )}

      {/* Main 3-Pane CNC Studio */}
      {programs.length === 0 ? (
        <div className="bg-slate-900 border border-dashed border-slate-700 rounded-xl p-10 text-center space-y-3">
          <p className="text-slate-300 text-sm">Управляющие программы ЧПУ для этого техпроцесса ещё не созданы</p>
          <p className="text-slate-400 text-xs">
            Нажмите «Сгенерировать УП для всех операций ЧПУ», чтобы автоматически синтезировать G-код и карты корректоров под выбранную стойку (Fanuc, Siemens, Haas, Heidenhain, «Балт-Систем»).
          </p>
          <button
            type="button"
            disabled={busy}
            onClick={handleGenerateAll}
            className="inline-flex items-center gap-1.5 px-4 py-2 bg-emerald-600 hover:bg-emerald-500 text-white rounded-lg font-semibold"
          >
            <Zap className="w-4 h-4" />
            Сгенерировать УП ЧПУ автоматически
          </button>
        </div>
      ) : (
        <div className="grid grid-cols-1 xl:grid-cols-12 gap-4">
          {/* Left: Program List */}
          <div className="xl:col-span-3 bg-slate-900 border border-slate-800 rounded-xl p-3 space-y-2">
            <div className="text-[11px] uppercase tracking-wider text-slate-400 font-semibold">
              Программы ТП ({programs.length})
            </div>
            <div className="space-y-1.5">
              {programs.map((p) => {
                const op = opMap.get(p.operation_id);
                const st = STATUS_BADGE[p.status ?? "draft"] ?? STATUS_BADGE.draft;
                const active = p.id === selectedProg?.id;
                return (
                  <div
                    key={p.id}
                    onClick={() => setSelectedProgId(p.id)}
                    className={clsx(
                      "rounded-lg border p-2.5 cursor-pointer transition-colors space-y-1",
                      active
                        ? "bg-blue-600/15 border-blue-500 text-white"
                        : "bg-slate-950/70 border-slate-800 text-slate-300 hover:border-slate-700",
                    )}
                  >
                    <div className="flex items-center justify-between gap-1">
                      <span className="font-mono font-bold text-blue-300 truncate">{p.program_number}</span>
                      <div className="flex items-center gap-1" onClick={(e) => e.stopPropagation()}>
                        <a
                          href={`/api/technology/cnc-programs/${p.id}/download`}
                          title="Скачать файл УП"
                          className="p-1 rounded hover:bg-slate-800 text-slate-400 hover:text-emerald-300"
                        >
                          <Download className="w-3.5 h-3.5" />
                        </a>
                        <button
                          type="button"
                          onClick={() => handleDeleteProg(p.id, p.program_number)}
                          title="Удалить УП"
                          aria-label={`Удалить УП ${p.program_number}`}
                          className="p-1 rounded hover:bg-slate-800 text-slate-500 hover:text-red-400"
                        >
                          <Trash2 className="w-3.5 h-3.5" />
                        </button>
                      </div>
                    </div>
                    <div className="text-[11px] text-slate-400 truncate">
                      Оп. {op?.operation_code || op?.sequence_no || "—"} {op?.name || ""}
                    </div>
                    <div className="flex items-center justify-between gap-1 pt-0.5">
                      <span className={clsx("text-[10px] px-1.5 py-0.5 rounded border", st.cls)}>
                        {st.label}
                      </span>
                      <span className="font-mono text-[10px] text-slate-400">
                        {p.cycle_time_minutes != null ? `${p.cycle_time_minutes.toFixed(1)} мин` : "—"}
                      </span>
                    </div>
                  </div>
                );
              })}
            </div>
          </div>

          {/* Center: G-Code Editor */}
          {selectedProg && (
            <div className="xl:col-span-5 bg-slate-900 border border-slate-800 rounded-xl p-3.5 space-y-3 flex flex-col">
              <div className="grid grid-cols-1 sm:grid-cols-3 gap-2">
                <label className="block">
                  <span className="text-[11px] text-slate-400">№ Программы</span>
                  <input
                    value={editNo}
                    onChange={(e) => setEditNo(e.target.value)}
                    className="mt-0.5 w-full bg-slate-950 border border-slate-700 text-white rounded px-2 py-1 font-mono"
                  />
                </label>
                <label className="block">
                  <span className="text-[11px] text-slate-400">Стойка ЧПУ</span>
                  <input
                    value={editCtrl}
                    onChange={(e) => setEditCtrl(e.target.value)}
                    className="mt-0.5 w-full bg-slate-950 border border-slate-700 text-white rounded px-2 py-1"
                  />
                </label>
                <label className="block">
                  <span className="text-[11px] text-slate-400">Статус</span>
                  <select
                    value={editStatus}
                    onChange={(e) => setEditStatus(e.target.value)}
                    className="mt-0.5 w-full bg-slate-950 border border-slate-700 text-white rounded px-2 py-1"
                  >
                    <option value="draft">Черновик</option>
                    <option value="verified">Проверена</option>
                    <option value="approved">Допущена в цех</option>
                  </select>
                </label>
              </div>

              <textarea
                aria-label="Редактор G-кода УП ЧПУ"
                rows={18}
                value={editGcode}
                onChange={(e) => setEditGcode(e.target.value)}
                spellCheck={false}
                className="w-full flex-1 bg-slate-950 border border-slate-700 text-emerald-300 font-mono text-[11px] leading-relaxed rounded-lg p-3 focus:outline-none focus:border-blue-500"
              />

              <div className="flex flex-wrap items-center justify-between gap-2 pt-1">
                <div className="flex items-center gap-2">
                  <button
                    type="button"
                    disabled={busy}
                    onClick={handleSave}
                    className="inline-flex items-center gap-1.5 px-3.5 py-1.5 bg-blue-600 hover:bg-blue-500 text-white rounded-lg font-semibold"
                  >
                    <Save className="w-3.5 h-3.5" />
                    Сохранить
                  </button>
                  <button
                    type="button"
                    onClick={() => runAnalyze(editGcode, isLathe)}
                    className="inline-flex items-center gap-1 px-3 py-1.5 bg-slate-800 hover:bg-slate-700 text-slate-200 rounded-lg"
                  >
                    <Play className="w-3.5 h-3.5 text-emerald-400" />
                    Симуляция
                  </button>
                </div>
                <a
                  href={`/api/technology/cnc-programs/${selectedProg.id}/download`}
                  className="inline-flex items-center gap-1.5 px-3 py-1.5 bg-emerald-600/20 hover:bg-emerald-600/35 text-emerald-300 rounded-lg font-medium"
                >
                  <Download className="w-3.5 h-3.5" />
                  Скачать файл УП
                </a>
              </div>
            </div>
          )}

          {/* Right: 2D Toolpath Backplot + Offset Sheet + Safety Checks */}
          {selectedProg && (
            <div className="xl:col-span-4 space-y-3">
              {/* 2D Backplot SVG */}
              <div className="bg-slate-900 border border-slate-800 rounded-xl p-3 space-y-2">
                <div className="flex items-center justify-between">
                  <span className="font-semibold text-white">
                    2D-Траектория инструмента ({analysis?.plane ?? "XY"})
                  </span>
                  <span className="font-mono text-[11px] text-emerald-300">
                    Тцикл ≈ {analysis?.estimated_cycle_minutes ?? selectedProg.cycle_time_minutes ?? "—"} мин
                  </span>
                </div>

                <svg
                  viewBox={`0 0 ${svgWidth} ${svgHeight}`}
                  className="w-full h-52 bg-slate-950 rounded-lg border border-slate-800"
                  role="img"
                  aria-label="Визуализация траектории ЧПУ"
                >
                  {/* Grid */}
                  {[0.25, 0.5, 0.75].map((f) => (
                    <g key={f} stroke="#1e293b" strokeWidth="1">
                      <line x1={svgWidth * f} y1={0} x2={svgWidth * f} y2={svgHeight} />
                      <line x1={0} y1={svgHeight * f} x2={svgWidth} y2={svgHeight * f} />
                    </g>
                  ))}
                  {/* Origin G54 */}
                  {(() => {
                    const o = project(0, 0);
                    return (
                      <g>
                        <circle cx={o.sx} cy={o.sy} r={5} fill="none" stroke="#38bdf8" strokeWidth="1.2" />
                        <text x={o.sx + 7} y={o.sy - 4} fill="#38bdf8" fontSize="9" fontFamily="monospace">
                          G54
                        </text>
                      </g>
                    );
                  })()}
                  {/* Toolpath segments */}
                  {visibleSegments.map((seg) => {
                    const p1 = project(seg.x1, seg.y1);
                    const p2 = project(seg.x2, seg.y2);
                    const isRapid = seg.mode === "rapid";
                    return (
                      <line
                        key={seg.idx}
                        x1={p1.sx}
                        y1={p1.sy}
                        x2={p2.sx}
                        y2={p2.sy}
                        stroke={isRapid ? "#f59e0b" : seg.mode === "arc" ? "#a855f7" : "#10b981"}
                        strokeWidth={isRapid ? 1.1 : 2}
                        strokeDasharray={isRapid ? "4 3" : undefined}
                      />
                    );
                  })}
                  {/* Current Tool Tip */}
                  {lastSeg && (() => {
                    const tip = project(lastSeg.x2, lastSeg.y2);
                    return <circle cx={tip.sx} cy={tip.sy} r={4} fill="#ef4444" stroke="#ffffff" strokeWidth="1.5" />;
                  })()}
                </svg>

                {analysis && analysis.segments.length > 0 && (
                  <div className="space-y-1">
                    <div className="flex items-center justify-between text-[10px] text-slate-400 font-mono">
                      <span>Кадр: {Math.min(stepLimit, analysis.segments.length)} / {analysis.segments.length}</span>
                      <span>G00: {analysis.rapid_length_mm} мм • G01: {analysis.cut_length_mm} мм</span>
                    </div>
                    <input
                      type="range"
                      min={1}
                      max={analysis.segments.length}
                      value={Math.min(stepLimit, analysis.segments.length)}
                      onChange={(e) => setStepLimit(Number(e.target.value))}
                      className="w-full accent-blue-500"
                    />
                    {lastSeg && (
                      <div className="font-mono text-[10px] text-blue-300 truncate bg-slate-950 px-2 py-1 rounded">
                        N{lastSeg.line_no}: {lastSeg.code}
                      </div>
                    )}
                  </div>
                )}
              </div>

              {/* Tool Offset Table (Карта наладки) */}
              <div className="bg-slate-900 border border-slate-800 rounded-xl overflow-hidden">
                <div className="px-3 py-2 border-b border-slate-800 bg-slate-950/60 font-semibold text-white">
                  Карта наладки / Корректоры ({editOffsets.length})
                </div>
                <div className="overflow-x-auto">
                  <table className="w-full text-left text-[11px]">
                    <thead className="bg-slate-950 text-slate-400 border-b border-slate-800">
                      <tr>
                        <th className="px-2 py-1.5">T / H</th>
                        <th className="px-2 py-1.5">Инструмент</th>
                        <th className="px-2 py-1.5">S / F</th>
                      </tr>
                    </thead>
                    <tbody className="divide-y divide-slate-800">
                      {editOffsets.map((row, idx) => (
                        <tr key={idx}>
                          <td className="px-2 py-1.5 font-mono text-blue-300 whitespace-nowrap">
                            {row.t_number}/{row.h_offset}
                          </td>
                          <td className="px-2 py-1.5 text-slate-200 truncate max-w-[160px]" title={row.tool_name}>
                            {row.tool_name}
                          </td>
                          <td className="px-2 py-1.5 font-mono text-slate-400 whitespace-nowrap">
                            {row.rpm ?? "—"} / {row.feed ?? "—"}
                          </td>
                        </tr>
                      ))}
                      {editOffsets.length === 0 && (
                        <tr>
                          <td colSpan={3} className="px-3 py-3 text-center text-slate-500">
                            Корректоры не заданы
                          </td>
                        </tr>
                      )}
                    </tbody>
                  </table>
                </div>
              </div>

              {/* Safety Checks */}
              {analysis && (
                <div className="bg-slate-900 border border-slate-800 rounded-xl p-3 space-y-1.5">
                  <div className="text-[11px] font-semibold text-slate-300">Контроль безопасности УП</div>
                  {analysis.safety_checks.map((sc) => (
                    <div key={sc.code} className="flex items-center gap-1.5 text-[11px]">
                      {sc.ok ? (
                        <CheckCircle2 className="w-3.5 h-3.5 text-emerald-400 shrink-0" />
                      ) : (
                        <AlertTriangle className="w-3.5 h-3.5 text-amber-400 shrink-0" />
                      )}
                      <span className={sc.ok ? "text-slate-300" : "text-amber-200"}>{sc.label}</span>
                    </div>
                  ))}
                </div>
              )}
            </div>
          )}
        </div>
      )}
    </div>
  );
}
