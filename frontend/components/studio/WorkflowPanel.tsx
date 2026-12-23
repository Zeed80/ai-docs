"use client";

import { useTranslations } from "next-intl";
import {
  useEffect,
  useMemo,
  useRef,
  useState,
  type Dispatch,
  type RefObject,
  type SetStateAction,
} from "react";

import {
  COMFYUI_PROXY_URL,
  Workflow,
  createWorkflow,
  deleteWorkflow,
  duplicateWorkflow,
  listWorkflows,
  normalizeWorkflow,
  patchWorkflow,
  pushWorkflowToComfyUI,
} from "@/lib/studio-api";
import {
  type ComfyNode,
  type DiscoveredParamCandidate,
  INJECT_KEYS,
  type InjectMap,
  type InjectTarget,
  autodetectMap,
  buildParamsSchemaFromSelection,
  compactInjectMap,
  discoverWorkflowParametersLocal,
  emptyInjectMap,
  extraInjectTargetsFromWorkflow,
  formatInputPreview,
  formatNodeLabel,
  injectMapFromWorkflow,
  isLinkValue,
  isVisualWorkflowJson,
  normalizeWorkflowJson,
  repairInjectMap,
} from "@/lib/comfy-workflow";

const WORKFLOW_OPERATIONS = ["edit", "generate", "inpaint", "cleanup", "eskd"];
const CATEGORY_TO_OPERATION: Record<string, string> = {
  edit: "edit",
  правка: "edit",
  редактирование: "edit",
  generate: "generate",
  inpaint: "inpaint",
  cleanup: "cleanup",
  process: "cleanup",
  очистка: "cleanup",
  eskd: "eskd",
  ескд: "eskd",
};

function workflowGroupKey(w: Workflow): string {
  const operation = String(w.operation || "")
    .trim()
    .toLowerCase();
  if (WORKFLOW_OPERATIONS.includes(operation)) return operation;
  const category = String(w.category || "")
    .trim()
    .toLowerCase();
  return CATEGORY_TO_OPERATION[category] || category || operation || "edit";
}

function categoryForOperation(operation: string): string {
  return WORKFLOW_OPERATIONS.includes(operation) ? operation : "edit";
}

function MappingFields({
  graph,
  map,
  setMap,
}: {
  graph: Record<string, ComfyNode> | null;
  map: InjectMap;
  setMap: Dispatch<SetStateAction<InjectMap>>;
}) {
  const t = useTranslations("studio.workflow");
  const nodeIds = graph ? Object.keys(graph) : [];
  return (
    <div className="space-y-1.5">
      {INJECT_KEYS.map((k) => {
        const nodeInputs =
          graph && map[k].node && graph[map[k].node]?.inputs
            ? (graph[map[k].node].inputs as Record<string, unknown>)
            : {};
        const inputs = Object.keys(nodeInputs).filter(
          (inp) => !isLinkValue(nodeInputs[inp]),
        );
        return (
          <div
            key={k}
            className="grid grid-cols-[100px_1fr_1fr] gap-1.5 items-center"
          >
            <span className="text-xs text-zinc-400 truncate">
              {t.has(`inject_${k}`) ? t(`inject_${k}`) : k}
            </span>
            <select
              value={map[k].node}
              disabled={!graph}
              onChange={(e) =>
                setMap((m) => ({
                  ...m,
                  [k]: { node: e.target.value, input: "" },
                }))
              }
              className="bg-zinc-800 rounded px-1.5 py-1 text-xs text-white disabled:opacity-40 min-w-0"
            >
              <option value="">{t("import_node_none")}</option>
              {nodeIds.map((id) => (
                <option key={id} value={id}>
                  {formatNodeLabel(id, graph?.[id])}
                </option>
              ))}
            </select>
            <select
              value={map[k].input}
              disabled={!map[k].node}
              onChange={(e) =>
                setMap((m) => ({
                  ...m,
                  [k]: { ...m[k], input: e.target.value },
                }))
              }
              className="bg-zinc-800 rounded px-1.5 py-1 text-xs text-white disabled:opacity-40 min-w-0"
            >
              <option value="">{t("import_input_none")}</option>
              {inputs.map((inp) => (
                <option key={inp} value={inp}>
                  {formatInputPreview(inp, nodeInputs[inp])}
                </option>
              ))}
            </select>
          </div>
        );
      })}
    </div>
  );
}

const PARAM_GROUPS: Array<DiscoveredParamCandidate["group"]> = [
  "standard",
  "primitive",
  "node",
  "model",
];

function DiscoveredParamsPicker({
  candidates,
  selectedKeys,
  setSelectedKeys,
}: {
  candidates: DiscoveredParamCandidate[];
  selectedKeys: Set<string>;
  setSelectedKeys: Dispatch<SetStateAction<Set<string>>>;
}) {
  const t = useTranslations("studio.workflow");
  if (!candidates.length) return null;

  function toggle(key: string) {
    setSelectedKeys((prev) => {
      const next = new Set(prev);
      if (next.has(key)) next.delete(key);
      else next.add(key);
      return next;
    });
  }

  return (
    <div className="space-y-2">
      <div className="flex items-center justify-between gap-2">
        <label className="text-xs text-zinc-400">
          {t("params_discovered_label")} ({selectedKeys.size}/{candidates.length})
        </label>
        <div className="flex items-center gap-2">
          <button
            type="button"
            onClick={() =>
              setSelectedKeys(
                new Set(candidates.filter((c) => c.recommended).map((c) => c.key)),
              )
            }
            className="text-[11px] text-sky-400 hover:text-sky-300"
          >
            {t("params_select_recommended")}
          </button>
          <button
            type="button"
            onClick={() =>
              setSelectedKeys(
                new Set(
                  candidates.filter((c) => c.group !== "model").map((c) => c.key),
                ),
              )
            }
            className="text-[11px] text-zinc-400 hover:text-zinc-200"
          >
            {t("params_select_all")}
          </button>
        </div>
      </div>
      <p className="text-[11px] text-zinc-400">{t("params_discovered_hint")}</p>
      <div className="max-h-60 overflow-y-auto space-y-2 rounded border border-white/10 bg-zinc-950/70 p-2">
        {PARAM_GROUPS.map((grp) => {
          const items = candidates.filter((c) => c.group === grp);
          if (!items.length) return null;
          return (
            <div key={grp} className="space-y-1">
              <div className="text-[10px] uppercase tracking-wide text-zinc-500">
                {t(`params_group_${grp}`)}
              </div>
              {items.map((c) => {
                const checked = selectedKeys.has(c.key);
                const meta =
                  c.options && c.options.length > 0
                    ? `COMBO [${c.options.length}]`
                    : c.min !== undefined && c.max !== undefined
                      ? `${c.type} (${c.min}..${c.max})`
                      : c.type;
                const valStr =
                  typeof c.default === "boolean"
                    ? c.default
                      ? "true"
                      : "false"
                    : String(c.default ?? "");
                return (
                  <label
                    key={c.key}
                    className={`flex items-start gap-2 rounded px-1.5 py-1 text-xs cursor-pointer ${
                      checked ? "bg-sky-500/10 text-zinc-100" : "text-zinc-400 hover:bg-white/5"
                    }`}
                  >
                    <input
                      type="checkbox"
                      checked={checked}
                      onChange={() => toggle(c.key)}
                      className="mt-0.5"
                    />
                    <div className="min-w-0 flex-1">
                      <div className="truncate font-medium">{c.label}</div>
                      <div className="truncate text-[10px] text-zinc-500">
                        #{c.node} · {c.node_class}.{c.input} = {valStr} · {meta}
                      </div>
                    </div>
                  </label>
                );
              })}
            </div>
          );
        })}
      </div>
    </div>
  );
}

export default function WorkflowPanel() {
  const t = useTranslations("studio.workflow");
  const [items, setItems] = useState<Workflow[]>([]);
  const [loading, setLoading] = useState(true);
  const [err, setErr] = useState<string | null>(null);
  const [selected, setSelected] = useState<Workflow | null>(null);
  const [saveMsg, setSaveMsg] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);
  const [showImport, setShowImport] = useState(false);
  const [editing, setEditing] = useState<Workflow | null>(null);
  const iframeRef = useRef<HTMLIFrameElement>(null);

  async function load() {
    setLoading(true);
    setErr(null);
    try {
      setItems(await listWorkflows());
    } catch (e) {
      setErr(String((e as Error).message || e));
    } finally {
      setLoading(false);
    }
  }

  useEffect(() => {
    void load();
  }, []);

  const byCategory = items.reduce<Record<string, Workflow[]>>((acc, w) => {
    (acc[workflowGroupKey(w)] ??= []).push(w);
    return acc;
  }, {});

  /** Our stored templates carry a placeholder filename ("input.png") in
   * LoadImage nodes — it's never actually read at generation time (the real
   * upload always overwrites it in build_workflow(), see comfyui_client.py),
   * it only exists so the graph has a valid node shape. Forcing that
   * placeholder onto the widget when we load the template for viewing/
   * editing makes ComfyUI show a broken "file not found" thumbnail on any
   * server that doesn't happen to have a file with that exact name. Leaving
   * the input unset instead lets ComfyUI fall back to its own combo-widget
   * default (the first file it actually has) — a real, loadable preview. */
  function stripPlaceholderImageInputs(graph: Record<string, unknown>) {
    const cloned = JSON.parse(JSON.stringify(graph)) as Record<
      string,
      { class_type?: string; inputs?: Record<string, unknown> }
    >;
    for (const node of Object.values(cloned)) {
      if (node?.class_type === "LoadImage" && node.inputs) {
        delete node.inputs.image;
      }
    }
    return cloned;
  }

  /** Loads the graph straight onto the embedded ComfyUI canvas — no manual
   * navigation in ComfyUI's own UI needed. Bridged via a script our proxy
   * injects into ComfyUI's HTML (see backend/app/api/comfyui_proxy.py),
   * which calls the same `app.loadApiJson(...)` ComfyUI itself uses when a
   * user drags an API-format JSON file onto its canvas. */
  function openOnCanvas(w: Workflow) {
    const win = iframeRef.current?.contentWindow;
    if (!win) return;
    win.postMessage(
      {
        type: "ai-docs-load-workflow",
        graph: stripPlaceholderImageInputs(w.graph),
        name: w.title,
      },
      window.location.origin,
    );
  }

  function selectWorkflow(w: Workflow) {
    setSaveMsg(null);
    setSelected((cur) => (cur?.id === w.id ? null : w));
    openOnCanvas(w);
  }

  async function handleSaveToComfyUI() {
    if (!selected) return;
    setSaving(true);
    setSaveMsg(null);
    try {
      const r = await pushWorkflowToComfyUI(selected.id);
      setSaveMsg(
        t("saved_hint", {
          filename: r.filename.split("/").pop() ?? r.filename,
        }),
      );
    } catch (e) {
      setSaveMsg(String((e as Error).message || e));
    } finally {
      setSaving(false);
    }
  }

  return (
    <div className="flex flex-col lg:flex-row h-full min-h-0">
      {/* Main area: the live ComfyUI node-graph editor fills all remaining
          space — this is where nodes are actually visible/editable. The node
          graph is a desktop tool, so on phones we hide the iframe and keep the
          list/actions usable instead. */}
      <div className="relative flex-1 min-h-[30vh] min-w-0 bg-black/20">
        <iframe
          ref={iframeRef}
          src={COMFYUI_PROXY_URL}
          className="absolute inset-0 hidden h-full w-full border-0 lg:block"
          title="ComfyUI"
        />
        <div className="absolute inset-0 flex flex-col items-center justify-center gap-2 p-6 text-center lg:hidden">
          <svg
            className="h-8 w-8 text-zinc-400"
            fill="none"
            stroke="currentColor"
            viewBox="0 0 24 24"
          >
            <path
              strokeLinecap="round"
              strokeLinejoin="round"
              strokeWidth={1.6}
              d="M4 6h16M4 12h16M4 18h10"
            />
          </svg>
          <p className="text-xs text-zinc-400">
            Визуальный редактор узлов доступен на компьютере. На телефоне можно
            просматривать, включать и удалять воркфлоу из списка ниже.
          </p>
        </div>

        {/* Bottom drawer: selecting a workflow on the right opens its
            compact details/actions here, sliding up from the bottom edge —
            it never covers the whole canvas, so the node graph stays visible. */}
        <div
          className={`absolute inset-x-0 bottom-0 border-t border-white/10 bg-zinc-950/95 backdrop-blur shadow-[0_-8px_24px_rgba(0,0,0,0.4)] transition-transform duration-200 ease-out ${
            selected ? "translate-y-0" : "translate-y-full pointer-events-none"
          }`}
        >
          {selected && (
            <div className="p-3 space-y-2 max-h-[38vh] overflow-y-auto">
              <div className="flex items-start justify-between gap-2">
                <div className="min-w-0">
                  <h3 className="text-sm font-medium text-zinc-100 truncate">
                    {selected.title}
                  </h3>
                  <span className="text-[11px] text-zinc-400">
                    {selected.operation}
                  </span>
                </div>
                <button
                  onClick={() => setSelected(null)}
                  className="shrink-0 text-zinc-400 hover:text-zinc-200 text-xs px-1"
                  aria-label={t("close")}
                >
                  ✕
                </button>
              </div>
              {selected.description && (
                <p className="text-xs text-zinc-400">{selected.description}</p>
              )}
              <div className="flex flex-wrap gap-2">
                <button
                  onClick={() => openOnCanvas(selected)}
                  className="px-2.5 py-1 rounded bg-sky-500/20 hover:bg-sky-500/30 text-sky-200 text-xs"
                >
                  {t("open_in_comfyui")}
                </button>
                <button
                  onClick={handleSaveToComfyUI}
                  disabled={saving}
                  className="px-2.5 py-1 rounded bg-white/10 hover:bg-white/20 text-xs disabled:opacity-50"
                >
                  {saving ? t("saving") : t("save_to_comfyui")}
                </button>
                <button
                  onClick={async () => {
                    await duplicateWorkflow(selected.id);
                    await load();
                  }}
                  className="px-2.5 py-1 rounded bg-white/10 hover:bg-white/20 text-xs"
                >
                  {t("duplicate")}
                </button>
                {!selected.is_builtin && (
                  <button
                    onClick={() => setEditing(selected)}
                    className="px-2.5 py-1 rounded bg-white/10 hover:bg-white/20 text-xs"
                  >
                    {t("edit")}
                  </button>
                )}
                <button
                  onClick={async () => {
                    const upd = await patchWorkflow(selected.id, {
                      enabled: !selected.enabled,
                    });
                    setSelected(upd);
                    await load();
                  }}
                  className="px-2.5 py-1 rounded bg-white/10 hover:bg-white/20 text-xs"
                >
                  {selected.enabled ? t("disable") : t("enable")}
                </button>
                {!selected.is_builtin && (
                  <button
                    onClick={async () => {
                      await deleteWorkflow(selected.id);
                      setSelected(null);
                      await load();
                    }}
                    className="px-2.5 py-1 rounded bg-red-500/15 hover:bg-red-500/25 text-red-300 text-xs"
                  >
                    {t("delete")}
                  </button>
                )}
              </div>
              {saveMsg && (
                <p className="text-[11px] text-emerald-400">{saveMsg}</p>
              )}
              {selected.is_builtin && (
                <p className="text-[11px] text-amber-400/80">
                  {t("builtin_readonly")}
                </p>
              )}
            </div>
          )}
        </div>
      </div>

      {/* Right sidebar: compact workflow list, grouped by category. On phones
          it drops below the (collapsed) editor as a short scrollable list. */}
      <div className="w-full lg:w-60 shrink-0 border-t lg:border-t-0 lg:border-l border-white/10 max-h-56 lg:max-h-none overflow-y-auto p-2 space-y-3">
        <button
          onClick={() => setShowImport(true)}
          className="w-full px-2 py-1.5 rounded bg-sky-500/15 hover:bg-sky-500/25 text-sky-200 text-xs font-medium"
        >
          {t("import_open")}
        </button>
        {loading && (
          <div className="text-xs text-zinc-400 px-1">{t("loading")}</div>
        )}
        {err && <div className="text-xs text-red-400 px-1">{err}</div>}
        {Object.entries(byCategory).map(([cat, ws]) => (
          <div key={cat}>
            <h4 className="text-[10px] uppercase tracking-wide text-zinc-400 mb-1 px-1">
              {t.has(`category.${cat}`) ? t(`category.${cat}`) : cat}
            </h4>
            <div className="space-y-0.5">
              {ws.map((w) => (
                <button
                  key={w.id}
                  onClick={() => selectWorkflow(w)}
                  title={w.title}
                  className={`w-full text-left px-2 py-1 rounded text-xs truncate ${
                    selected?.id === w.id
                      ? "bg-sky-500/15 text-sky-200"
                      : "text-zinc-300 hover:bg-white/5"
                  } ${w.enabled ? "" : "opacity-50"}`}
                >
                  {w.title}
                </button>
              ))}
            </div>
          </div>
        ))}
      </div>

      {showImport && (
        <ImportDialog
          iframeRef={iframeRef}
          onClose={() => setShowImport(false)}
          onCreated={async () => {
            setShowImport(false);
            await load();
          }}
        />
      )}
      {editing && (
        <EditWorkflowDialog
          workflow={editing}
          onClose={() => setEditing(null)}
          onSaved={async (wf) => {
            setEditing(null);
            setSelected(wf);
            await load();
          }}
        />
      )}
    </div>
  );
}

function EditWorkflowDialog({
  workflow,
  onClose,
  onSaved,
}: {
  workflow: Workflow;
  onClose: () => void;
  onSaved: (wf: Workflow) => void;
}) {
  const t = useTranslations("studio.workflow");
  const [title, setTitle] = useState(workflow.title);
  const [description, setDescription] = useState(workflow.description ?? "");
  const [operation, setOperation] = useState(workflow.operation || "edit");
  const [category, setCategory] = useState(
    workflow.category || workflow.operation || "edit",
  );
  const [graphRaw, setGraphRaw] = useState(
    JSON.stringify(workflow.graph || {}, null, 2),
  );
  const [paramsRaw, setParamsRaw] = useState(
    JSON.stringify(workflow.params_schema || {}, null, 2),
  );
  const [map, setMap] = useState<InjectMap>(() =>
    injectMapFromWorkflow(workflow.inject_map || {}),
  );
  const [extraTargets, setExtraTargets] = useState<
    Record<string, InjectTarget | InjectTarget[]>
  >(() => extraInjectTargetsFromWorkflow(workflow.inject_map || {}));
  const [discovering, setDiscovering] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);

  const { graph, error: graphErr } = useMemo<{
    graph: Record<string, ComfyNode> | null;
    error: string | null;
  }>(() => {
    try {
      const parsed = JSON.parse(graphRaw || "{}");
      const normalized = normalizeWorkflowJson(parsed);
      return normalized
        ? { graph: normalized, error: null }
        : { graph: null, error: t("import_err_nodes") };
    } catch {
      return { graph: null, error: t("import_err_json") };
    }
  }, [graphRaw, t]);

  useEffect(() => {
    if (graph) setMap((current) => repairInjectMap(current, graph));
  }, [graph]);

  function runAutodetect() {
    if (graph) setMap(autodetectMap(graph));
  }

  async function discoverParamsIntoEditor() {
    if (!graph) return;
    setDiscovering(true);
    setErr(null);
    try {
      const res = await normalizeWorkflow(
        graph as Record<string, unknown>,
        operation,
      );
      const nextMap = repairInjectMap(
        injectMapFromWorkflow(res.inject_map || {}),
        graph,
      );
      setMap(nextMap);
      setExtraTargets((prev) => ({
        ...prev,
        ...extraInjectTargetsFromWorkflow(res.inject_map || {}),
      }));
      let existing: Record<string, unknown> = {};
      try {
        const parsed = JSON.parse(paramsRaw || "{}");
        if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
          existing = parsed as Record<string, unknown>;
        }
      } catch {
        existing = {};
      }
      const merged = { ...(res.params_schema || {}), ...existing };
      setParamsRaw(JSON.stringify(merged, null, 2));
    } catch {
      const localMap = autodetectMap(graph);
      setMap(localMap);
      const cands = discoverWorkflowParametersLocal(graph, localMap, operation);
      const { paramsSchema, extraTargets: nextExtras } =
        buildParamsSchemaFromSelection(
          cands,
          new Set(cands.filter((c) => c.recommended).map((c) => c.key)),
        );
      setExtraTargets((prev) => ({ ...prev, ...nextExtras }));
      setParamsRaw(JSON.stringify(paramsSchema, null, 2));
    } finally {
      setDiscovering(false);
    }
  }

  async function save() {
    if (!graph) {
      setErr(graphErr || t("import_err_json"));
      return;
    }
    if (!title.trim()) {
      setErr(t("import_err_title"));
      return;
    }
    let paramsSchema: Record<string, unknown>;
    try {
      const parsed = JSON.parse(paramsRaw || "{}");
      paramsSchema =
        parsed && typeof parsed === "object" && !Array.isArray(parsed)
          ? (parsed as Record<string, unknown>)
          : {};
    } catch {
      setErr(t("edit_err_params_json"));
      return;
    }
    let injectMap: Record<string, InjectTarget | InjectTarget[]>;
    try {
      injectMap = compactInjectMap(
        repairInjectMap(map, graph),
        graph,
        extraTargets,
      );
    } catch (e) {
      const key =
        String((e as Error).message || "").replace("bad-map:", "") || "?";
      setErr(t("import_err_map", { key }));
      return;
    }
    setSaving(true);
    setErr(null);
    try {
      const updated = await patchWorkflow(workflow.id, {
        title: title.trim(),
        description: description.trim() || null,
        operation,
        category: category.trim() || categoryForOperation(operation),
        graph,
        inject_map: injectMap,
        params_schema: paramsSchema,
      });
      onSaved(updated);
    } catch (e) {
      setErr(String((e as Error).message || e));
    } finally {
      setSaving(false);
    }
  }

  return (
    <div className="fixed inset-0 z-50 flex items-start justify-center overflow-y-auto bg-black/60 p-4">
      <div className="w-full max-w-3xl rounded-lg border border-white/10 bg-zinc-900 p-4 space-y-3 my-4">
        <div className="flex items-center justify-between">
          <h3 className="text-sm font-semibold text-zinc-100">
            {t("edit_title")}
          </h3>
          <button
            onClick={onClose}
            className="text-zinc-400 hover:text-zinc-200 text-sm px-1"
            aria-label={t("close")}
          >
            x
          </button>
        </div>

        <div className="grid gap-2 sm:grid-cols-2">
          <div>
            <label className="text-xs text-zinc-400">
              {t("import_name_label")}
            </label>
            <input
              value={title}
              onChange={(e) => setTitle(e.target.value)}
              className="w-full rounded bg-zinc-950 border border-white/10 p-2 text-sm text-zinc-200"
            />
          </div>
          <div>
            <label className="text-xs text-zinc-400">
              {t("edit_category_label")}
            </label>
            <input
              value={category}
              onChange={(e) => setCategory(e.target.value)}
              className="w-full rounded bg-zinc-950 border border-white/10 p-2 text-sm text-zinc-200"
            />
          </div>
          <div>
            <label className="text-xs text-zinc-400">
              {t("import_operation_label")}
            </label>
            <select
              value={operation}
              onChange={(e) => {
                setOperation(e.target.value);
                setCategory(categoryForOperation(e.target.value));
              }}
              className="w-full bg-zinc-800 rounded px-2 py-2 text-sm text-white"
            >
              {WORKFLOW_OPERATIONS.map((o) => (
                <option key={o} value={o}>
                  {t.has(`op_${o}`) ? t(`op_${o}`) : o}
                </option>
              ))}
            </select>
          </div>
          <div>
            <label className="text-xs text-zinc-400">
              {t("edit_description_label")}
            </label>
            <input
              value={description}
              onChange={(e) => setDescription(e.target.value)}
              className="w-full rounded bg-zinc-950 border border-white/10 p-2 text-sm text-zinc-200"
            />
          </div>
        </div>

        <div className="grid gap-3 lg:grid-cols-2">
          <div>
            <label className="text-xs text-zinc-400">
              {t("edit_graph_label")}
            </label>
            <textarea
              value={graphRaw}
              onChange={(e) => setGraphRaw(e.target.value)}
              rows={14}
              className="w-full rounded bg-zinc-950 border border-white/10 p-2 text-xs font-mono text-zinc-200"
            />
            {graphErr && <p className="text-[11px] text-red-400">{graphErr}</p>}
            {graph && (
              <p className="text-[11px] text-emerald-500">
                {t("import_nodes_ok", { count: Object.keys(graph).length })}
              </p>
            )}
          </div>
          <div className="space-y-3">
            <div>
              <div className="flex items-center justify-between mb-1">
                <label className="text-xs text-zinc-400">
                  {t("edit_params_label")}
                </label>
                <button
                  type="button"
                  onClick={discoverParamsIntoEditor}
                  disabled={!graph || discovering}
                  className="text-xs text-sky-400 hover:text-sky-300 disabled:opacity-40"
                >
                  {t("edit_discover_params")}
                </button>
              </div>
              <textarea
                value={paramsRaw}
                onChange={(e) => setParamsRaw(e.target.value)}
                rows={5}
                className="w-full rounded bg-zinc-950 border border-white/10 p-2 text-xs font-mono text-zinc-200"
              />
            </div>
            <div>
              <div className="flex items-center justify-between mb-1">
                <label className="text-xs text-zinc-400">
                  {t("import_map_label")}
                </label>
                <button
                  type="button"
                  onClick={runAutodetect}
                  disabled={!graph}
                  className="text-xs text-sky-400 hover:text-sky-300 disabled:opacity-40"
                >
                  {t("import_autodetect")}
                </button>
              </div>
              <p className="text-[11px] text-zinc-400 mb-1.5">
                {t("import_map_hint")}
              </p>
              <MappingFields graph={graph} map={map} setMap={setMap} />
            </div>
          </div>
        </div>

        {err && <div className="text-xs text-red-400">{err}</div>}

        <div className="flex justify-end gap-2 pt-1">
          <button
            onClick={onClose}
            className="px-3 py-1.5 rounded bg-white/10 hover:bg-white/20 text-sm"
          >
            {t("import_cancel")}
          </button>
          <button
            onClick={save}
            disabled={saving || !graph || !title.trim()}
            className="px-3 py-1.5 rounded bg-sky-600 hover:bg-sky-500 text-white text-sm disabled:opacity-50"
          >
            {saving ? t("edit_saving") : t("edit_save")}
          </button>
        </div>
      </div>
    </div>
  );
}

/** Import a ComfyUI API-format graph as a new (custom) workflow: paste JSON,
 * name it, pick the mode (operation), and map the logical inject keys
 * (prompt/image/mask/seed/negative) to graph nodes so the engine can inject
 * user values at generation time. */
function ImportDialog({
  iframeRef,
  onClose,
  onCreated,
}: {
  iframeRef: RefObject<HTMLIFrameElement | null>;
  onClose: () => void;
  onCreated: () => void;
}) {
  const t = useTranslations("studio.workflow");
  const [raw, setRaw] = useState("");
  const [title, setTitle] = useState("");
  const [operation, setOperation] = useState("edit");
  const [map, setMap] = useState<InjectMap>(() => emptyInjectMap());
  const [candidates, setCandidates] = useState<DiscoveredParamCandidate[]>([]);
  const [selectedParamKeys, setSelectedParamKeys] = useState<Set<string>>(
    () => new Set(),
  );
  const [err, setErr] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);
  const [grabbing, setGrabbing] = useState(false);
  const [normalizing, setNormalizing] = useState(false);
  const lastAnalyzedRef = useRef<string>("");

  const { nodes: graph, error: parseErr } = useMemo<{
    nodes: Record<string, ComfyNode> | null;
    error: string | null;
  }>(() => {
    if (!raw.trim()) return { nodes: null, error: null };
    try {
      const obj = JSON.parse(raw);
      const nodes = normalizeWorkflowJson(obj);
      const ok =
        nodes &&
        typeof nodes === "object" &&
        Object.values(nodes).some((n) => n && (n as ComfyNode).class_type);
      return ok
        ? { nodes, error: null }
        : { nodes: null, error: t("import_err_nodes") };
    } catch {
      return { nodes: null, error: t("import_err_json") };
    }
  }, [raw, t]);

  // Whenever valid JSON is pasted or grabbed from ComfyUI (API or visual),
  // immediately populate client-side inject_map + discovered parameters, then
  // enrich asynchronously with live ComfyUI /object_info via /workflows/normalize.
  useEffect(() => {
    if (!raw.trim()) {
      setCandidates([]);
      setSelectedParamKeys(new Set());
      lastAnalyzedRef.current = "";
      return;
    }
    let parsed: unknown;
    try {
      parsed = JSON.parse(raw);
    } catch {
      return;
    }
    const isVisual = isVisualWorkflowJson(parsed);
    if (graph && !isVisual) {
      const localMap = autodetectMap(graph);
      setMap(localMap);
      const localCands = discoverWorkflowParametersLocal(
        graph,
        localMap,
        operation,
      );
      setCandidates(localCands);
      setSelectedParamKeys(
        new Set(localCands.filter((c) => c.recommended).map((c) => c.key)),
      );
    }

    const sig = `${operation}::${raw}`;
    if (lastAnalyzedRef.current === sig) return;
    lastAnalyzedRef.current = sig;

    let cancelled = false;
    setNormalizing(true);
    normalizeWorkflow(parsed as Record<string, unknown>, operation)
      .then((res) => {
        if (cancelled) return;
        const normalizedGraph = res.graph as Record<string, ComfyNode>;
        if (isVisual) {
          const pretty = JSON.stringify(normalizedGraph, null, 2);
          lastAnalyzedRef.current = `${operation}::${pretty}`;
          setRaw(pretty);
        }
        setMap(
          repairInjectMap(
            injectMapFromWorkflow(res.inject_map || {}),
            normalizedGraph,
          ),
        );
        const serverCands = Array.isArray(res.candidates) ? res.candidates : [];
        if (serverCands.length) {
          setCandidates(serverCands);
          setSelectedParamKeys(
            new Set(serverCands.filter((c) => c.recommended).map((c) => c.key)),
          );
        }
      })
      .catch(() => {
        // Fallback: keep local detection already computed above.
      })
      .finally(() => {
        if (!cancelled) setNormalizing(false);
      });
    return () => {
      cancelled = true;
    };
  }, [raw, graph, operation]);

  function grabFromCanvas() {
    const win = iframeRef.current?.contentWindow;
    if (!win) {
      setErr(t("import_from_canvas_err"));
      return;
    }
    setErr(null);
    setGrabbing(true);
    const requestId = `exp_${Date.now()}_${Math.random().toString(36).slice(2, 8)}`;
    let settled = false;
    const cleanup = () => {
      window.removeEventListener("message", onMsg);
      window.clearTimeout(timer);
    };
    const onMsg = (ev: MessageEvent) => {
      if (ev.origin !== window.location.origin) return;
      const data = ev.data as Record<string, unknown> | null;
      if (
        !data ||
        data.type !== "ai-docs-exported-workflow" ||
        data.requestId !== requestId
      ) {
        return;
      }
      settled = true;
      cleanup();
      setGrabbing(false);
      const exported = data.graph as Record<string, ComfyNode> | null;
      if (
        !exported ||
        typeof exported !== "object" ||
        !Object.keys(exported).length
      ) {
        setErr(t("import_from_canvas_err"));
        return;
      }
      setRaw(JSON.stringify(exported, null, 2));
    };
    const timer = window.setTimeout(() => {
      if (settled) return;
      cleanup();
      setGrabbing(false);
      setErr(t("import_from_canvas_err"));
    }, 5000);
    window.addEventListener("message", onMsg);
    win.postMessage(
      { type: "ai-docs-export-workflow", requestId },
      window.location.origin,
    );
  }

  function runAutodetect() {
    if (!graph) return;
    const nextMap = autodetectMap(graph);
    setMap(nextMap);
    const localCands = discoverWorkflowParametersLocal(
      graph,
      nextMap,
      operation,
    );
    setCandidates(localCands);
    setSelectedParamKeys(
      new Set(localCands.filter((c) => c.recommended).map((c) => c.key)),
    );
  }

  const nodeIds = graph ? Object.keys(graph) : [];

  async function save() {
    if (!graph) {
      setErr(t("import_err_json"));
      return;
    }
    if (!title.trim()) {
      setErr(t("import_err_title"));
      return;
    }
    const { paramsSchema, extraTargets } = buildParamsSchemaFromSelection(
      candidates,
      selectedParamKeys,
    );
    let injectMap: Record<string, InjectTarget | InjectTarget[]>;
    try {
      injectMap = compactInjectMap(
        repairInjectMap(map, graph),
        graph,
        extraTargets,
      );
    } catch (e) {
      const key =
        String((e as Error).message || "").replace("bad-map:", "") || "?";
      setErr(t("import_err_map", { key }));
      return;
    }
    const slug =
      title
        .trim()
        .toLowerCase()
        .replace(/[^a-z0-9]+/g, "_")
        .replace(/^_+|_+$/g, "")
        .slice(0, 40) || "workflow";
    setSaving(true);
    setErr(null);
    try {
      await createWorkflow({
        key: `${slug}_${Math.random().toString(36).slice(2, 8)}`,
        title: title.trim(),
        operation,
        category: categoryForOperation(operation),
        graph: graph as Record<string, unknown>,
        inject_map: injectMap,
        params_schema: paramsSchema,
      });
      onCreated();
    } catch (e) {
      setErr(String((e as Error).message || e));
    } finally {
      setSaving(false);
    }
  }

  return (
    <div className="fixed inset-0 z-50 flex items-start justify-center overflow-y-auto bg-black/60 p-4">
      <div className="w-full max-w-4xl rounded-lg border border-white/10 bg-zinc-900 p-4 space-y-3 my-4">
        <div className="flex items-center justify-between">
          <h3 className="text-sm font-semibold text-zinc-100">
            {t("import_title")}
          </h3>
          <button
            onClick={onClose}
            className="text-zinc-400 hover:text-zinc-200 text-sm px-1"
            aria-label={t("close")}
          >
            ✕
          </button>
        </div>

        <p className="text-[11px] text-zinc-400">{t("import_hint")}</p>

        <div className="grid grid-cols-1 sm:grid-cols-2 gap-2">
          <div>
            <label className="text-xs text-zinc-400">
              {t("import_name_label")}
            </label>
            <input
              value={title}
              onChange={(e) => setTitle(e.target.value)}
              className="w-full rounded bg-zinc-950 border border-white/10 p-2 text-sm text-zinc-200"
            />
          </div>
          <div>
            <label className="text-xs text-zinc-400">
              {t("import_operation_label")}
            </label>
            <select
              value={operation}
              onChange={(e) => setOperation(e.target.value)}
              className="w-full bg-zinc-800 rounded px-2 py-2 text-sm text-white"
            >
              {WORKFLOW_OPERATIONS.map((o) => (
                <option key={o} value={o}>
                  {t.has(`op_${o}`) ? t(`op_${o}`) : o}
                </option>
              ))}
            </select>
          </div>
        </div>

        <div className="grid gap-3 lg:grid-cols-2">
          <div className="space-y-3">
            <div>
              <div className="flex items-center justify-between mb-1 gap-2">
                <label className="text-xs text-zinc-400">
                  {t("import_json_label")}
                </label>
                <button
                  type="button"
                  onClick={grabFromCanvas}
                  disabled={grabbing}
                  className="text-xs text-sky-400 hover:text-sky-300 disabled:opacity-40"
                >
                  {grabbing
                    ? t("import_from_canvas_loading")
                    : t("import_from_canvas")}
                </button>
              </div>
              <textarea
                value={raw}
                onChange={(e) => setRaw(e.target.value)}
                rows={7}
                placeholder={t("import_json_placeholder")}
                className="w-full rounded bg-zinc-950 border border-white/10 p-2 text-xs font-mono text-zinc-200"
              />
              {normalizing && (
                <p className="text-[11px] text-sky-400">
                  {t("import_normalizing")}
                </p>
              )}
              {parseErr && (
                <p className="text-[11px] text-red-400">{parseErr}</p>
              )}
              {graph && (
                <p className="text-[11px] text-emerald-500">
                  {t("import_nodes_ok", { count: nodeIds.length })}
                </p>
              )}
            </div>

            <DiscoveredParamsPicker
              candidates={candidates}
              selectedKeys={selectedParamKeys}
              setSelectedKeys={setSelectedParamKeys}
            />
          </div>

          <div>
            <div className="flex items-center justify-between mb-1">
              <label className="text-xs text-zinc-400">
                {t("import_map_label")}
              </label>
              <button
                type="button"
                onClick={runAutodetect}
                disabled={!graph}
                className="text-xs text-sky-400 hover:text-sky-300 disabled:opacity-40"
              >
                {t("import_autodetect")}
              </button>
            </div>
            <p className="text-[11px] text-zinc-400 mb-1.5">
              {t("import_map_hint")}
            </p>
            <MappingFields graph={graph} map={map} setMap={setMap} />
          </div>
        </div>

        {err && <div className="text-xs text-red-400">{err}</div>}

        <div className="flex justify-end gap-2 pt-1">
          <button
            onClick={onClose}
            className="px-3 py-1.5 rounded bg-white/10 hover:bg-white/20 text-sm"
          >
            {t("import_cancel")}
          </button>
          <button
            onClick={save}
            disabled={saving || !graph || !title.trim()}
            className="px-3 py-1.5 rounded bg-sky-600 hover:bg-sky-500 text-white text-sm disabled:opacity-50"
          >
            {saving ? t("import_saving") : t("import_save")}
          </button>
        </div>
      </div>
    </div>
  );
}
