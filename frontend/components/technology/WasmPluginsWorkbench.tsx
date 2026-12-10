"use client";

import { useCallback, useEffect, useMemo, useState } from "react";
import Link from "next/link";
import clsx from "clsx";
import {
  ArrowLeft,
  CheckCircle2,
  Copy,
  Cpu,
  Download,
  FileCode2,
  Play,
  Plus,
  RefreshCw,
  ShieldCheck,
  Trash2,
  Upload,
  Wrench,
  X,
} from "lucide-react";
import { apiFetch, mutFetch } from "@/lib/auth";
import { useHasRole } from "@/lib/rbac";

interface JsonSchemaProp {
  type?: string;
  enum?: string[];
  default?: unknown;
  description?: string;
  minimum?: number;
  maximum?: number;
}

interface WasmPluginMeta {
  name: string;
  source: "builtin" | "custom";
  category?: string;
  title: string;
  description: string;
  standard?: string;
  sha256: string;
  pinned_sha256: string;
  size_bytes: number;
  available: boolean;
  input_schema?: {
    type?: string;
    properties?: Record<string, JsonSchemaProp>;
    required?: string[];
  };
  example_input?: Record<string, unknown>;
  created_at?: string;
  created_by?: string;
}

interface WasmRunResponse {
  plugin: string;
  source?: string;
  ok: boolean;
  result: Record<string, unknown>;
  fuel_consumed: number;
  elapsed_ms: number;
  plugin_sha256: string;
}

interface ValidateResult {
  valid: boolean;
  sha256?: string;
  size_bytes?: number;
  dry_run_output?: Record<string, unknown>;
  fuel_consumed?: number;
  duration_ms?: number;
  error?: string;
}

type FilterTab = "all" | "cnc" | "calculator" | "custom";

const CNC_PRESETS: Record<string, { label: string; controller: string; ext: string }> = {
  fanuc: { label: "Fanuc 0i-MF / 31i", controller: "fanuc", ext: "nc" },
  siemens_840d: { label: "Siemens 840D", controller: "siemens_840d", ext: "mpf" },
  heidenhain_tnc: { label: "Heidenhain TNC 640", controller: "heidenhain_tnc", ext: "h" },
  baltsystem_nc210: { label: "Балт-Систем NC-210", controller: "baltsystem_nc210", ext: "nc" },
};

function categoryLabel(cat?: string): string {
  switch (cat) {
    case "cnc_postprocessor":
      return "Постпроцессор ЧПУ";
    case "cnc_verifier":
      return "Верификатор УП ЧПУ";
    case "calculator":
      return "Инженерный расчёт";
    case "price_parser":
      return "Парсер прайсов";
    default:
      return "Пользовательский модуль";
  }
}

function formatBytes(bytes: number): string {
  if (!bytes) return "0 Б";
  if (bytes < 1024) return `${bytes} Б`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} КБ`;
  return `${(bytes / (1024 * 1024)).toFixed(2)} МБ`;
}

function arrayBufferToBase64(buf: ArrayBuffer): string {
  const bytes = new Uint8Array(buf);
  let binary = "";
  const chunkSize = 0x8000;
  for (let i = 0; i < bytes.length; i += chunkSize) {
    binary += String.fromCharCode(...bytes.subarray(i, i + chunkSize));
  }
  return btoa(binary);
}

export function WasmPluginsWorkbench({
  backHref = "/technology",
  backLabel = "К реестру техпроцессов",
}: {
  backHref?: string;
  backLabel?: string;
}) {
  const isAdmin = useHasRole("admin");

  const [plugins, setPlugins] = useState<WasmPluginMeta[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [filter, setFilter] = useState<FilterTab>("all");
  const [selectedName, setSelectedName] = useState<string>("");

  // Interactive workbench state
  const [payloadText, setPayloadText] = useState<string>("{}");
  const [running, setRunning] = useState(false);
  const [runResult, setRunResult] = useState<WasmRunResponse | null>(null);
  const [runError, setRunError] = useState<string | null>(null);

  // Admin custom upload panel
  const [showUpload, setShowUpload] = useState(false);
  const [uploadName, setUploadName] = useState("");
  const [uploadTitle, setUploadTitle] = useState("");
  const [uploadCategory, setUploadCategory] = useState("cnc_postprocessor");
  const [uploadStandard, setUploadStandard] = useState("");
  const [uploadDesc, setUploadDesc] = useState("");
  const [uploadExampleJson, setUploadExampleJson] = useState("{}");
  const [uploadFileName, setUploadFileName] = useState("");
  const [uploadBase64, setUploadBase64] = useState("");
  const [validating, setValidating] = useState(false);
  const [validationResult, setValidationResult] = useState<ValidateResult | null>(null);
  const [savingCustom, setSavingCustom] = useState(false);

  const loadPlugins = useCallback(async (preferredName?: string) => {
    setLoading(true);
    setError(null);
    try {
      const r = await apiFetch("/api/wasm-plugins");
      if (!r.ok) {
        const text = await r.text();
        throw new Error(text || `HTTP ${r.status}`);
      }
      const data = (await r.json()) as { plugins: WasmPluginMeta[] };
      const list = data.plugins ?? [];
      setPlugins(list);
      setSelectedName((prev) => {
        const target = preferredName || prev;
        if (target && list.some((p) => p.name === target)) return target;
        return list[0]?.name ?? "";
      });
    } catch (e) {
      setError((e as Error).message || "Не удалось загрузить каталог WASM-плагинов");
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void loadPlugins();
  }, [loadPlugins]);

  const filteredPlugins = useMemo(() => {
    return plugins.filter((p) => {
      if (filter === "all") return true;
      if (filter === "custom") return p.source === "custom";
      if (filter === "cnc") {
        return p.category === "cnc_postprocessor" || p.category === "cnc_verifier";
      }
      return p.category === "calculator";
    });
  }, [filter, plugins]);

  const selectedPlugin = useMemo(
    () => plugins.find((p) => p.name === selectedName) ?? filteredPlugins[0] ?? null,
    [filteredPlugins, plugins, selectedName],
  );

  useEffect(() => {
    if (!selectedPlugin) return;
    setPayloadText(JSON.stringify(selectedPlugin.example_input ?? {}, null, 2));
    setRunResult(null);
    setRunError(null);
  }, [selectedPlugin]);

  const parsedPayload = useMemo<Record<string, unknown> | null>(() => {
    try {
      const v = JSON.parse(payloadText) as unknown;
      return v && typeof v === "object" && !Array.isArray(v)
        ? (v as Record<string, unknown>)
        : null;
    } catch {
      return null;
    }
  }, [payloadText]);

  const updateScalarField = useCallback(
    (key: string, value: unknown) => {
      const base = parsedPayload ? { ...parsedPayload } : {};
      base[key] = value;
      setPayloadText(JSON.stringify(base, null, 2));
    },
    [parsedPayload],
  );

  const handleRun = useCallback(async () => {
    if (!selectedPlugin) return;
    if (!parsedPayload) {
      setRunError("Некорректный JSON во входных параметрах");
      return;
    }
    setRunning(true);
    setRunError(null);
    try {
      const r = await mutFetch("/api/wasm-plugins/run", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          plugin: selectedPlugin.name,
          input: parsedPayload,
        }),
      });
      const data = (await r.json()) as WasmRunResponse & { detail?: string };
      if (!r.ok) {
        throw new Error(data.detail || `HTTP ${r.status}`);
      }
      setRunResult(data);
    } catch (e) {
      setRunError((e as Error).message || "Ошибка запуска WASM-модуля");
    } finally {
      setRunning(false);
    }
  }, [parsedPayload, selectedPlugin]);

  const handleCopyGcode = useCallback((gcode: string) => {
    void navigator.clipboard.writeText(gcode).then(() => {
      setNotice("Управляющая программа ЧПУ скопирована в буфер обмена");
    });
  }, []);

  const handleDownloadGcode = useCallback(
    (gcode: string, controller?: string, programName?: string) => {
      const preset = controller ? CNC_PRESETS[controller] : undefined;
      const ext = preset?.ext ?? "nc";
      const fileName = `O${programName || "0001"}_${controller || "cnc"}.${ext}`;
      const blob = new Blob([gcode], { type: "text/plain;charset=utf-8" });
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = fileName;
      a.click();
      URL.revokeObjectURL(url);
    },
    [],
  );

  const handleFileChange = useCallback((file: File | null) => {
    setValidationResult(null);
    if (!file) {
      setUploadFileName("");
      setUploadBase64("");
      return;
    }
    setUploadFileName(`${file.name} (${formatBytes(file.size)})`);
    void file.arrayBuffer().then((buf) => {
      setUploadBase64(arrayBufferToBase64(buf));
    });
    if (!uploadName) {
      const stem = file.name
        .replace(/\.wasm$/i, "")
        .toLowerCase()
        .replace(/[^a-z0-9_]+/g, "_")
        .replace(/^[^a-z]+/, "p_");
      if (stem.length >= 3) setUploadName(stem.slice(0, 64));
    }
  }, [uploadName]);

  const handleValidateUpload = useCallback(async () => {
    if (!uploadBase64) {
      setValidationResult({ valid: false, error: "Сначала выберите .wasm файл" });
      return;
    }
    let exampleObj: Record<string, unknown> = {};
    try {
      const parsed = JSON.parse(uploadExampleJson) as unknown;
      if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
        throw new Error("example_input должен быть JSON-объектом");
      }
      exampleObj = parsed as Record<string, unknown>;
    } catch (e) {
      setValidationResult({ valid: false, error: (e as Error).message });
      return;
    }
    setValidating(true);
    setValidationResult(null);
    try {
      const r = await mutFetch("/api/wasm-plugins/validate", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          wasm_base64: uploadBase64,
          example_input: exampleObj,
        }),
      });
      const data = (await r.json()) as ValidateResult & { detail?: string };
      if (!r.ok) {
        setValidationResult({ valid: false, error: data.detail || `HTTP ${r.status}` });
      } else {
        setValidationResult(data);
      }
    } catch (e) {
      setValidationResult({ valid: false, error: (e as Error).message });
    } finally {
      setValidating(false);
    }
  }, [uploadBase64, uploadExampleJson]);

  const handleSaveCustom = useCallback(async () => {
    if (!uploadBase64 || !uploadName.trim() || !uploadTitle.trim()) {
      setError("Заполните код плагина, название и выберите .wasm файл");
      return;
    }
    let exampleObj: Record<string, unknown> = {};
    try {
      const parsed = JSON.parse(uploadExampleJson) as unknown;
      if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
        throw new Error("Пример входа должен быть JSON-объектом");
      }
      exampleObj = parsed as Record<string, unknown>;
    } catch (e) {
      setError((e as Error).message);
      return;
    }
    setSavingCustom(true);
    setError(null);
    try {
      const r = await mutFetch("/api/wasm-plugins/custom", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          name: uploadName.trim(),
          title: uploadTitle.trim(),
          description: uploadDesc.trim(),
          category: uploadCategory,
          standard: uploadStandard.trim(),
          wasm_base64: uploadBase64,
          example_input: exampleObj,
        }),
      });
      const data = (await r.json()) as { plugin?: WasmPluginMeta; detail?: string };
      if (!r.ok) {
        throw new Error(data.detail || `HTTP ${r.status}`);
      }
      setNotice(`Модуль «${uploadTitle.trim()}» закреплён по SHA-256 и доступен в UI и агенту «Света»`);
      setShowUpload(false);
      setUploadName("");
      setUploadTitle("");
      setUploadDesc("");
      setUploadStandard("");
      setUploadFileName("");
      setUploadBase64("");
      setValidationResult(null);
      await loadPlugins(data.plugin?.name);
    } catch (e) {
      setError((e as Error).message || "Не удалось сохранить пользовательский .wasm плагин");
    } finally {
      setSavingCustom(false);
    }
  }, [
    loadPlugins,
    uploadBase64,
    uploadCategory,
    uploadDesc,
    uploadExampleJson,
    uploadName,
    uploadStandard,
    uploadTitle,
  ]);

  const handleDeleteCustom = useCallback(
    async (pluginName: string) => {
      if (!window.confirm(`Удалить пользовательский WASM-плагин «${pluginName}»?`)) return;
      try {
        const r = await mutFetch(`/api/wasm-plugins/custom/${encodeURIComponent(pluginName)}`, {
          method: "DELETE",
        });
        if (!r.ok) {
          const d = (await r.json().catch(() => ({}))) as { detail?: string };
          throw new Error(d.detail || `HTTP ${r.status}`);
        }
        setNotice(`Пользовательский плагин «${pluginName}» удалён`);
        await loadPlugins();
      } catch (e) {
        setError((e as Error).message || "Не удалось удалить плагин");
      }
    },
    [loadPlugins],
  );

  const builtinCount = plugins.filter((p) => p.source === "builtin").length;
  const customCount = plugins.filter((p) => p.source === "custom").length;
  const scalarProps = useMemo(() => {
    const props = selectedPlugin?.input_schema?.properties ?? {};
    return Object.entries(props).filter(
      ([, schema]) =>
        schema.type === "string" ||
        schema.type === "number" ||
        schema.type === "integer" ||
        schema.type === "boolean",
    );
  }, [selectedPlugin]);

  const gcodeText =
    typeof runResult?.result?.gcode === "string" ? runResult.result.gcode : null;

  return (
    <div className="max-w-7xl mx-auto p-4 md:p-6 space-y-5">
      {/* Header */}
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <div className="flex items-center gap-2 text-xs text-slate-400 mb-1">
            <Link
              href={backHref}
              className="inline-flex items-center gap-1 hover:text-sky-300 transition-colors"
            >
              <ArrowLeft className="w-3.5 h-3.5" />
              {backLabel}
            </Link>
          </div>
          <h1 className="text-xl font-bold text-slate-100 flex items-center gap-2">
            <Cpu className="w-5 h-5 text-cyan-400" />
            Инженерные плагины (.wasm) и постпроцессоры ЧПУ
          </h1>
          <p className="text-xs text-slate-400 mt-1">
            Детерминированные Rust→WebAssembly модули в изолированной песочнице{" "}
            <span className="font-mono text-cyan-300">wasmi</span> (0 WASI, без сети и ФС, проверка SHA-256).
            Доступны напрямую в браузере и сотруднику «Света» через{" "}
            <span className="font-mono text-slate-300">tech.wasm_plugin_run</span>.
          </p>
        </div>
        <div className="flex items-center gap-2">
          <button
            type="button"
            onClick={() => void loadPlugins(selectedName)}
            className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg border border-slate-700 bg-slate-900 hover:bg-slate-800 text-xs text-slate-200"
          >
            <RefreshCw className="w-3.5 h-3.5" />
            Обновить
          </button>
          {isAdmin && (
            <button
              type="button"
              onClick={() => setShowUpload((v) => !v)}
              className="inline-flex items-center gap-1.5 px-3.5 py-1.5 rounded-lg bg-cyan-700 hover:bg-cyan-600 text-white text-xs font-semibold"
            >
              <Plus className="w-3.5 h-3.5" />
              Загрузить .wasm плагин
            </button>
          )}
        </div>
      </div>

      {/* KPI Strip */}
      <div className="grid grid-cols-2 sm:grid-cols-4 gap-2.5">
        <div className="rounded-xl border border-slate-800 bg-slate-900/90 px-3.5 py-2.5">
          <div className="text-[11px] text-slate-400">Всего модулей</div>
          <div className="text-xl font-bold font-mono text-white mt-0.5">{plugins.length}</div>
        </div>
        <div className="rounded-xl border border-slate-800 bg-slate-900/90 px-3.5 py-2.5">
          <div className="text-[11px] text-slate-400">Встроенные ГОСТ / ЧПУ</div>
          <div className="text-xl font-bold font-mono text-cyan-300 mt-0.5">{builtinCount}</div>
        </div>
        <div className="rounded-xl border border-slate-800 bg-slate-900/90 px-3.5 py-2.5">
          <div className="text-[11px] text-slate-400">Пользовательские (.wasm)</div>
          <div className="text-xl font-bold font-mono text-violet-300 mt-0.5">{customCount}</div>
        </div>
        <div className="rounded-xl border border-slate-800 bg-slate-900/90 px-3.5 py-2.5">
          <div className="text-[11px] text-slate-400">Изоляция песочницы</div>
          <div className="text-xs font-mono text-emerald-300 mt-1.5 flex items-center gap-1.5">
            <ShieldCheck className="w-4 h-4 shrink-0" />
            SHA-256 · 32 МБ · 0 WASI
          </div>
        </div>
      </div>

      {error && (
        <div className="rounded-lg border border-red-500/40 bg-red-950/60 px-4 py-2.5 text-xs text-red-200 flex items-center justify-between">
          <span>{error}</span>
          <button type="button" onClick={() => setError(null)} aria-label="Закрыть ошибку">
            <X className="w-4 h-4" />
          </button>
        </div>
      )}
      {notice && (
        <div className="rounded-lg border border-emerald-500/40 bg-emerald-950/60 px-4 py-2.5 text-xs text-emerald-200 flex items-center justify-between">
          <span>{notice}</span>
          <button type="button" onClick={() => setNotice(null)} aria-label="Закрыть уведомление">
            <X className="w-4 h-4" />
          </button>
        </div>
      )}

      {/* Admin Custom WASM Upload Panel */}
      {isAdmin && showUpload && (
        <div className="rounded-xl border border-cyan-500/40 bg-slate-900/95 p-4 space-y-4">
          <div className="flex items-center justify-between">
            <div>
              <h2 className="text-sm font-semibold text-cyan-200 flex items-center gap-2">
                <Upload className="w-4 h-4" />
                Регистрация пользовательского .wasm плагина (постпроцессор ЧПУ / парсер / расчёт)
              </h2>
              <p className="text-[11px] text-slate-400 mt-0.5">
                Модуль должен экспортировать <code className="text-cyan-300">memory</code>,{" "}
                <code className="text-cyan-300">alloc(len)</code> и{" "}
                <code className="text-cyan-300">run(ptr, len) -&gt; i64</code> без WASI-импортов (лимит 4 МБ).
              </p>
            </div>
            <button
              type="button"
              onClick={() => setShowUpload(false)}
              className="text-slate-400 hover:text-white"
              aria-label="Скрыть форму загрузки"
            >
              <X className="w-4 h-4" />
            </button>
          </div>

          <div className="grid grid-cols-1 md:grid-cols-3 gap-3 text-xs">
            <label className="space-y-1">
              <span className="text-slate-300 font-medium">Файл .wasm *</span>
              <input
                type="file"
                accept=".wasm,application/wasm"
                onChange={(e) => handleFileChange(e.target.files?.[0] ?? null)}
                className="block w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 text-slate-200 file:mr-2 file:rounded file:border-0 file:bg-cyan-800 file:px-2 file:py-0.5 file:text-xs file:text-white"
              />
              {uploadFileName && <span className="text-[11px] text-cyan-300">{uploadFileName}</span>}
            </label>
            <label className="space-y-1">
              <span className="text-slate-300 font-medium">Код модуля (a-z, 0-9, _) *</span>
              <input
                type="text"
                value={uploadName}
                onChange={(e) => setUploadName(e.target.value)}
                placeholder="haas_vf2_post"
                className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 font-mono text-slate-100"
              />
            </label>
            <label className="space-y-1">
              <span className="text-slate-300 font-medium">Категория</span>
              <select
                aria-label="Категория пользовательского плагина"
                value={uploadCategory}
                onChange={(e) => setUploadCategory(e.target.value)}
                className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 text-slate-100"
              >
                <option value="cnc_postprocessor">Постпроцессор ЧПУ</option>
                <option value="calculator">Инженерный расчёт</option>
                <option value="price_parser">Парсер прайсов поставщика</option>
                <option value="custom">Пользовательский модуль</option>
              </select>
            </label>
            <label className="space-y-1 md:col-span-2">
              <span className="text-slate-300 font-medium">Название для технологов *</span>
              <input
                type="text"
                value={uploadTitle}
                onChange={(e) => setUploadTitle(e.target.value)}
                placeholder="Постпроцессор Haas VF-2SS (цех №3)"
                className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 text-slate-100"
              />
            </label>
            <label className="space-y-1">
              <span className="text-slate-300 font-medium">Стандарт / стойка</span>
              <input
                type="text"
                value={uploadStandard}
                onChange={(e) => setUploadStandard(e.target.value)}
                placeholder="Haas NGC / СТП предприятия"
                className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 text-slate-100"
              />
            </label>
            <label className="space-y-1 md:col-span-3">
              <span className="text-slate-300 font-medium">Описание</span>
              <input
                type="text"
                value={uploadDesc}
                onChange={(e) => setUploadDesc(e.target.value)}
                placeholder="Краткое описание назначения, входов и ограничений модуля"
                className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 text-slate-100"
              />
            </label>
            <label className="space-y-1 md:col-span-3">
              <span className="text-slate-300 font-medium">Тестовый вход JSON (для dry-run проверки ABI)</span>
              <textarea
                rows={3}
                value={uploadExampleJson}
                onChange={(e) => setUploadExampleJson(e.target.value)}
                className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 font-mono text-slate-100"
              />
            </label>
          </div>

          <div className="flex flex-wrap items-center gap-2">
            <button
              type="button"
              disabled={validating || !uploadBase64}
              onClick={() => void handleValidateUpload()}
              className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg border border-cyan-500/50 bg-cyan-950/60 hover:bg-cyan-900/60 disabled:opacity-50 text-cyan-200 text-xs font-medium"
            >
              <ShieldCheck className="w-3.5 h-3.5" />
              {validating ? "Проверка ABI..." : "Проверить ABI (dry-run)"}
            </button>
            <button
              type="button"
              disabled={savingCustom || !uploadBase64 || !uploadName.trim() || !uploadTitle.trim()}
              onClick={() => void handleSaveCustom()}
              className="inline-flex items-center gap-1.5 px-3.5 py-1.5 rounded-lg bg-emerald-700 hover:bg-emerald-600 disabled:opacity-50 text-white text-xs font-semibold"
            >
              <CheckCircle2 className="w-3.5 h-3.5" />
              {savingCustom ? "Сохранение..." : "Сохранить и закрепить SHA-256"}
            </button>
          </div>

          {validationResult && (
            <div
              className={clsx(
                "rounded-lg border p-3 text-xs font-mono",
                validationResult.valid
                  ? "border-emerald-500/40 bg-emerald-950/40 text-emerald-200"
                  : "border-red-500/40 bg-red-950/40 text-red-200",
              )}
            >
              {validationResult.valid ? (
                <div className="space-y-1">
                  <div>
                    ABI OK · SHA-256: {validationResult.sha256?.slice(0, 16)}… ·{" "}
                    {validationResult.duration_ms} мс · fuel {validationResult.fuel_consumed}
                  </div>
                  <pre className="text-[11px] overflow-x-auto text-slate-200">
                    {JSON.stringify(validationResult.dry_run_output, null, 2)}
                  </pre>
                </div>
              ) : (
                <div>Ошибка проверки песочницы: {validationResult.error}</div>
              )}
            </div>
          )}
        </div>
      )}

      {/* Filter Tabs */}
      <div className="flex flex-wrap items-center gap-1.5">
        {(
          [
            { id: "all", label: `Все (${plugins.length})` },
            { id: "cnc", label: "ЧПУ и постпроцессоры" },
            { id: "calculator", label: "Расчёты ГОСТ / ISO" },
            { id: "custom", label: `Пользовательские (${customCount})` },
          ] as const
        ).map((tab) => (
          <button
            key={tab.id}
            type="button"
            onClick={() => setFilter(tab.id)}
            className={clsx(
              "px-3 py-1.5 rounded-lg text-xs font-medium border transition-colors",
              filter === tab.id
                ? "border-cyan-500/50 bg-cyan-500/15 text-cyan-200"
                : "border-slate-800 bg-slate-900 text-slate-400 hover:text-slate-200",
            )}
          >
            {tab.label}
          </button>
        ))}
      </div>

      {/* Main Split: Plugin List + Interactive Sandbox Runner */}
      <div className="grid grid-cols-1 lg:grid-cols-12 gap-4">
        {/* Left: Catalog */}
        <div className="lg:col-span-5 space-y-2.5">
          {loading ? (
            <div className="rounded-xl border border-slate-800 bg-slate-900 p-6 text-center text-xs text-slate-400">
              Загрузка модулей WASM…
            </div>
          ) : filteredPlugins.length === 0 ? (
            <div className="rounded-xl border border-slate-800 bg-slate-900 p-6 text-center text-xs text-slate-400">
              Нет модулей в выбранной категории.
            </div>
          ) : (
            filteredPlugins.map((p) => {
              const active = selectedPlugin?.name === p.name;
              return (
                <div
                  key={p.name}
                  onClick={() => setSelectedName(p.name)}
                  role="button"
                  tabIndex={0}
                  onKeyDown={(e) => {
                    if (e.key === "Enter" || e.key === " ") {
                      e.preventDefault();
                      setSelectedName(p.name);
                    }
                  }}
                  className={clsx(
                    "rounded-xl border p-3.5 cursor-pointer transition-all space-y-2",
                    active
                      ? "border-cyan-500/60 bg-slate-900 shadow-[0_0_20px_rgba(34,211,238,0.08)]"
                      : "border-slate-800 bg-slate-900/60 hover:border-slate-700 hover:bg-slate-900",
                  )}
                >
                  <div className="flex items-start justify-between gap-2">
                    <div className="min-w-0">
                      <div className="flex flex-wrap items-center gap-1.5">
                        <span className="text-xs font-semibold text-slate-100">{p.title}</span>
                        <span
                          className={clsx(
                            "px-1.5 py-0.5 rounded text-[10px] font-medium",
                            p.source === "builtin"
                              ? "bg-cyan-500/15 text-cyan-300 border border-cyan-500/30"
                              : "bg-violet-500/15 text-violet-300 border border-violet-500/30",
                          )}
                        >
                          {p.source === "builtin" ? "Встроенный" : "Пользовательский"}
                        </span>
                      </div>
                      <div className="text-[11px] text-slate-400 mt-1 line-clamp-2">
                        {p.description}
                      </div>
                    </div>
                    {isAdmin && p.source === "custom" && (
                      <button
                        type="button"
                        onClick={(e) => {
                          e.stopPropagation();
                          void handleDeleteCustom(p.name);
                        }}
                        title="Удалить пользовательский модуль"
                        aria-label={`Удалить ${p.name}`}
                        className="p-1.5 rounded-lg text-slate-400 hover:text-red-300 hover:bg-red-950/50"
                      >
                        <Trash2 className="w-3.5 h-3.5" />
                      </button>
                    )}
                  </div>
                  <div className="flex flex-wrap items-center justify-between gap-2 pt-1 border-t border-slate-800/80 text-[10px] font-mono text-slate-400">
                    <span className="text-slate-300">{categoryLabel(p.category)}</span>
                    <span>
                      {formatBytes(p.size_bytes)} · SHA {p.pinned_sha256.slice(0, 10)}…
                    </span>
                  </div>
                </div>
              );
            })
          )}
        </div>

        {/* Right: Interactive Workbench */}
        <div className="lg:col-span-7">
          {selectedPlugin ? (
            <div className="rounded-xl border border-slate-800 bg-slate-900 p-4 space-y-4">
              <div className="flex flex-wrap items-start justify-between gap-2 border-b border-slate-800 pb-3">
                <div>
                  <h2 className="text-sm font-semibold text-white flex items-center gap-2">
                    <Wrench className="w-4 h-4 text-cyan-400" />
                    {selectedPlugin.title}
                  </h2>
                  <div className="text-[11px] text-slate-400 mt-0.5">
                    {selectedPlugin.standard || "Детерминированный WASM-модуль"} ·{" "}
                    <span className="font-mono text-slate-300">{selectedPlugin.name}</span>
                  </div>
                </div>
                <button
                  type="button"
                  onClick={() =>
                    setPayloadText(JSON.stringify(selectedPlugin.example_input ?? {}, null, 2))
                  }
                  className="px-2.5 py-1 rounded-lg border border-slate-700 bg-slate-950 hover:bg-slate-800 text-[11px] text-slate-300"
                >
                  Сбросить пример
                </button>
              </div>

              {/* Controller quick-switchers for cnc_postprocessor */}
              {selectedPlugin.name === "cnc_postprocessor" && (
                <div className="flex flex-wrap items-center gap-1.5">
                  <span className="text-[11px] text-slate-400 mr-1">Стойка ЧПУ:</span>
                  {Object.values(CNC_PRESETS).map((preset) => {
                    const isCur = parsedPayload?.controller === preset.controller;
                    return (
                      <button
                        key={preset.controller}
                        type="button"
                        onClick={() => updateScalarField("controller", preset.controller)}
                        className={clsx(
                          "px-2.5 py-1 rounded-md text-[11px] font-medium border",
                          isCur
                            ? "border-emerald-500/60 bg-emerald-500/15 text-emerald-200"
                            : "border-slate-700 bg-slate-950 text-slate-300 hover:border-slate-600",
                        )}
                      >
                        {preset.label}
                      </button>
                    );
                  })}
                </div>
              )}

              {/* Auto-generated scalar parameter controls */}
              {scalarProps.length > 0 && parsedPayload && (
                <div className="grid grid-cols-1 sm:grid-cols-2 gap-2.5 text-xs">
                  {scalarProps.map(([key, schema]) => {
                    const curVal = parsedPayload[key];
                    if (schema.enum && schema.enum.length > 0) {
                      return (
                        <label key={key} className="space-y-1">
                          <span className="text-[11px] text-slate-400 font-mono">{key}</span>
                          <select
                            aria-label={`Параметр ${key}`}
                            value={String(curVal ?? schema.enum[0])}
                            onChange={(e) => updateScalarField(key, e.target.value)}
                            className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 text-slate-100"
                          >
                            {schema.enum.map((opt) => (
                              <option key={opt} value={opt}>
                                {opt}
                              </option>
                            ))}
                          </select>
                        </label>
                      );
                    }
                    if (schema.type === "boolean") {
                      return (
                        <label
                          key={key}
                          className="flex items-center gap-2 rounded-lg border border-slate-800 bg-slate-950 px-3 py-2 cursor-pointer"
                        >
                          <input
                            type="checkbox"
                            checked={Boolean(curVal)}
                            onChange={(e) => updateScalarField(key, e.target.checked)}
                            className="rounded border-slate-600"
                          />
                          <span className="text-[11px] text-slate-200 font-mono">{key}</span>
                        </label>
                      );
                    }
                    if (schema.type === "number" || schema.type === "integer") {
                      return (
                        <label key={key} className="space-y-1">
                          <span className="text-[11px] text-slate-400 font-mono">{key}</span>
                          <input
                            type="number"
                            step={schema.type === "integer" ? 1 : "any"}
                            value={typeof curVal === "number" ? curVal : ""}
                            onChange={(e) => {
                              const raw = e.target.value;
                              if (raw === "") {
                                const next = { ...parsedPayload };
                                delete next[key];
                                setPayloadText(JSON.stringify(next, null, 2));
                              } else {
                                updateScalarField(key, Number(raw));
                              }
                            }}
                            className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 font-mono text-slate-100"
                          />
                        </label>
                      );
                    }
                    if (key === "gcode") {
                      return (
                        <label key={key} className="space-y-1 sm:col-span-2">
                          <span className="text-[11px] text-slate-400 font-mono">{key}</span>
                          <textarea
                            rows={6}
                            value={typeof curVal === "string" ? curVal : ""}
                            onChange={(e) => updateScalarField(key, e.target.value)}
                            className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 font-mono text-[11px] text-slate-100"
                          />
                        </label>
                      );
                    }
                    return (
                      <label key={key} className="space-y-1">
                        <span className="text-[11px] text-slate-400 font-mono">{key}</span>
                        <input
                          type="text"
                          value={typeof curVal === "string" ? curVal : ""}
                          onChange={(e) => updateScalarField(key, e.target.value)}
                          placeholder={schema.description ?? ""}
                          className="w-full rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 font-mono text-slate-100"
                        />
                      </label>
                    );
                  })}
                </div>
              )}

              {/* Full JSON Payload Editor */}
              <div className="space-y-1">
                <div className="flex items-center justify-between text-[11px] text-slate-400">
                  <span className="flex items-center gap-1">
                    <FileCode2 className="w-3.5 h-3.5" />
                    Входной JSON-пакет
                  </span>
                  {!parsedPayload && (
                    <span className="text-red-400">Синтаксическая ошибка JSON</span>
                  )}
                </div>
                <textarea
                  rows={8}
                  value={payloadText}
                  onChange={(e) => setPayloadText(e.target.value)}
                  spellCheck={false}
                  className="w-full rounded-lg border border-slate-700 bg-slate-950 p-2.5 font-mono text-[11px] text-slate-200 focus:outline-none focus:border-cyan-500"
                />
              </div>

              <div className="flex items-center justify-between gap-2">
                <button
                  type="button"
                  disabled={running || !parsedPayload}
                  onClick={() => void handleRun()}
                  className="inline-flex items-center gap-1.5 px-4 py-2 rounded-lg bg-emerald-700 hover:bg-emerald-600 disabled:opacity-50 text-white text-xs font-semibold"
                >
                  <Play className="w-3.5 h-3.5" />
                  {running ? "Выполнение в wasmi..." : "Выполнить расчёт (.wasm)"}
                </button>
                {runResult && (
                  <div className="text-[11px] font-mono text-emerald-300">
                    {runResult.elapsed_ms.toFixed(2)} мс · fuel{" "}
                    {runResult.fuel_consumed.toLocaleString("ru-RU")} · SHA{" "}
                    {runResult.plugin_sha256.slice(0, 10)}…
                  </div>
                )}
              </div>

              {runError && (
                <div className="rounded-lg border border-red-500/40 bg-red-950/60 p-3 text-xs text-red-200">
                  {runError}
                </div>
              )}

              {/* Dedicated G-code Viewer when plugin returns gcode */}
              {gcodeText && (
                <div className="rounded-lg border border-cyan-500/30 bg-slate-950 p-3 space-y-2">
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <span className="text-xs font-semibold text-cyan-200">
                      Сгенерированная УП ЧПУ ({String(runResult?.result?.controller ?? "cnc")}) ·{" "}
                      {String(runResult?.result?.line_count ?? "")} строк
                    </span>
                    <div className="flex items-center gap-1.5">
                      <button
                        type="button"
                        onClick={() => handleCopyGcode(gcodeText)}
                        className="inline-flex items-center gap-1 px-2.5 py-1 rounded border border-slate-700 bg-slate-900 hover:bg-slate-800 text-[11px] text-slate-200"
                      >
                        <Copy className="w-3 h-3" />
                        Копировать УП
                      </button>
                      <button
                        type="button"
                        onClick={() =>
                          handleDownloadGcode(
                            gcodeText,
                            String(runResult?.result?.controller ?? "cnc"),
                            String(runResult?.result?.program_name ?? "0001"),
                          )
                        }
                        className="inline-flex items-center gap-1 px-2.5 py-1 rounded bg-cyan-700 hover:bg-cyan-600 text-[11px] text-white font-medium"
                      >
                        <Download className="w-3 h-3" />
                        Скачать УП
                      </button>
                    </div>
                  </div>
                  <pre className="max-h-72 overflow-auto rounded border border-slate-800 bg-black/50 p-2.5 font-mono text-[11px] text-emerald-300 leading-relaxed">
                    {gcodeText}
                  </pre>
                </div>
              )}

              {/* Structured JSON output */}
              {runResult && (
                <div className="space-y-1">
                  <div className="text-[11px] font-medium text-slate-400">
                    Детерминированный результат песочницы
                  </div>
                  <pre className="max-h-80 overflow-auto rounded-lg border border-slate-800 bg-slate-950 p-3 font-mono text-[11px] text-slate-200">
                    {JSON.stringify(runResult.result, null, 2)}
                  </pre>
                </div>
              )}
            </div>
          ) : (
            <div className="rounded-xl border border-slate-800 bg-slate-900 p-8 text-center text-xs text-slate-400">
              Выберите WASM-модуль слева для запуска интерактивного расчёта.
            </div>
          )}
        </div>
      </div>
    </div>
  );
}
