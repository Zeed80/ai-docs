/** Wire-safe ComfyUI workflow parsing, inject_map auto-detection, and parameter discovery.
 *
 * Mirrors the backend invariants in `backend/app/ai/comfyui_client.py`:
 * - Never map any logical inject key onto a wired link `[node_id, slot]`.
 * - Recognize modern ComfyUI primitive literal nodes (`PrimitiveString`,
 *   `PrimitiveStringMultiline`, `PrimitiveBoolean`, `PrimitiveInt`, `PrimitiveFloat`)
 *   and trace upstream through pass-through/switch/magic-prompt nodes (including
 *   resolving the active branch of static `ComfySwitchNode`s).
 * - Never treat dynamic compute nodes (`GetImageSize`) or prompt-processor
 *   nodes (`Ideogram46MagicPrompt`) as overwritable widgets.
 * - Discover all editable literal node parameters so the Studio Import/Edit
 *   dialogs can expose them into `params_schema` + `inject_map`.
 */

export const INJECT_KEYS = [
  "prompt",
  "negative",
  "image",
  "mask",
  "seed",
  "steps",
  "cfg",
  "guidance",
  "denoise",
  "lora_strength",
  "sampler_name",
  "scheduler",
  "megapixels",
  "width",
  "height",
  "controlnet_image",
  "controlnet_strength",
] as const;

export type InjectKey = (typeof INJECT_KEYS)[number];
export type ComfyNode = {
  class_type?: string;
  inputs?: Record<string, unknown>;
  _meta?: { title?: string };
};
export type InjectTarget = { node: string; input: string };
export type InjectMap = Record<InjectKey, InjectTarget>;

export interface DiscoveredParamCandidate {
  key: string;
  node: string;
  node_class: string;
  node_title: string;
  input: string;
  type: "int" | "float" | "bool" | "str";
  default: unknown;
  graph_value?: unknown;
  min?: number;
  max?: number;
  step?: number;
  options?: string[];
  label: string;
  group: "standard" | "primitive" | "node" | "model";
  recommended: boolean;
}

export const EMPTY_TARGET: InjectTarget = { node: "", input: "" };

const GENERIC_TEXT_INPUTS = [
  "prompt",
  "text",
  "string",
  "text_l",
  "text_g",
  "clip_l",
  "clip_g",
  "t5xxl",
  "text_positive",
  "text_negative",
  "positive_text",
  "negative_text",
];

const PASSTHROUGH_TEXT_KEYS = [
  "source",
  "value",
  "prompt",
  "text",
  "string",
  "input",
  "on_false",
  "on_true",
  "a",
  "b",
];

const PASSTHROUGH_SCALAR_KEYS = [
  "source",
  "value",
  "input",
  "on_false",
  "on_true",
];

const COMPUTE_DIMENSION_CLASSES = [
  "getimagesize",
  "imagesize",
  "getlatentsize",
  "latentsize",
];

const STANDARD_PARAM_LABELS: Record<string, string> = {
  seed: "Seed (0 = случайный)",
  steps: "Шаги",
  cfg: "CFG",
  guidance: "Guidance",
  denoise: "Сила изменения (denoise)",
  lora_strength: "Сила LoRA",
  sampler_name: "Сэмплер",
  scheduler: "Планировщик",
  megapixels: "Мегапиксели",
  width: "Ширина",
  height: "Высота",
  controlnet_strength: "Сила ControlNet",
};

const STANDARD_PARAM_BOUNDS: Record<
  string,
  { min?: number; max?: number; step?: number }
> = {
  steps: { min: 1, max: 100, step: 1 },
  cfg: { min: 0, max: 20, step: 0.1 },
  guidance: { min: 0, max: 20, step: 0.1 },
  denoise: { min: 0, max: 1, step: 0.05 },
  lora_strength: { min: 0, max: 2, step: 0.05 },
  megapixels: { min: 0.25, max: 16, step: 0.25 },
  width: { min: 256, max: 4096, step: 16 },
  height: { min: 256, max: 4096, step: 16 },
  controlnet_strength: { min: 0, max: 2, step: 0.05 },
};

const COMPOSER_MANAGED_KEYS = new Set([
  "prompt",
  "negative",
  "image",
  "mask",
  "controlnet_image",
]);

const MODEL_INPUT_NAMES = new Set([
  "ckpt_name",
  "unet_name",
  "clip_name",
  "clip_name1",
  "clip_name2",
  "clip_name3",
  "clip_name4",
  "vae_name",
  "lora_name",
  "model_name",
  "control_net_name",
  "style_model_name",
]);

export function emptyInjectMap(): InjectMap {
  return Object.fromEntries(
    INJECT_KEYS.map((k) => [k, { ...EMPTY_TARGET }]),
  ) as InjectMap;
}

export function className(n: ComfyNode | undefined): string {
  return String(n?.class_type || "");
}

export function lowerClass(n: ComfyNode | undefined): string {
  return className(n).toLowerCase();
}

export function nodeTitle(n: ComfyNode | undefined): string {
  return String(n?._meta?.title || "");
}

export function formatNodeLabel(id: string, node: ComfyNode | undefined): string {
  const cls = className(node) || "?";
  const title = nodeTitle(node).trim();
  if (title && title.toLowerCase() !== cls.toLowerCase()) {
    return `#${id} · ${title} (${cls})`;
  }
  return `#${id} · ${cls}`;
}

export function formatInputPreview(name: string, value: unknown): string {
  if (typeof value === "boolean") return `${name} (= ${value ? "true" : "false"})`;
  if (typeof value === "number") return `${name} (= ${value})`;
  if (typeof value === "string") {
    const clean = value.replace(/\s+/g, " ").trim();
    const short = clean.length > 26 ? `${clean.slice(0, 23)}…` : clean;
    return `${name} (= "${short}")`;
  }
  return name;
}

export function inputKeys(node: ComfyNode | undefined): string[] {
  return Object.keys(node?.inputs || {});
}

export function isLinkValue(value: unknown): value is [string, number] {
  return (
    Array.isArray(value) && value.length >= 1 && typeof value[0] !== "object"
  );
}

function isStringPrimitiveNode(node: ComfyNode): boolean {
  const cls = lowerClass(node);
  if (/(boolean|int|float|number|seed)/.test(cls)) return false;
  if (
    !(
      cls.includes("primitivestring") ||
      cls === "string" ||
      cls === "stringliteral" ||
      cls === "string (multiline)" ||
      cls === "text multiline" ||
      (cls.includes("string") && cls.includes("primitive"))
    )
  ) {
    return false;
  }
  const inputs = node.inputs || {};
  return ["value", "string", "text", "prompt"].some(
    (k) => typeof inputs[k] === "string",
  );
}

function isPromptProcessorClass(classType: string): boolean {
  const cls = classType.toLowerCase();
  return (
    cls.includes("magicprompt") ||
    cls.includes("promptschedule") ||
    cls.includes("promptupsampler")
  );
}

export function looksLikeTextClass(classType: string): boolean {
  const c = classType.toLowerCase();
  if (isPromptProcessorClass(c)) return false;
  return (
    c.includes("textencode") ||
    c.includes("text_encode") ||
    c.includes("cliptext") ||
    c.includes("prompt") ||
    c.startsWith("text") ||
    c.endsWith("text")
  );
}

export function textInputCandidates(node: ComfyNode): string[] {
  const inputs = node.inputs || {};
  if (isStringPrimitiveNode(node)) {
    const existing = ["value", "string", "text", "prompt"].filter(
      (k) => typeof inputs[k] === "string",
    );
    return existing.length ? existing : ["value", "string", "text"];
  }
  const cls = lowerClass(node);
  if (cls.includes("qwen") && cls.includes("text")) {
    return ["prompt", "text", "string"];
  }
  if (cls.includes("cliptextencode")) {
    return ["text", "prompt", "string"];
  }
  const existing = GENERIC_TEXT_INPUTS.filter((name) => {
    const value = inputs[name];
    return (
      value !== undefined &&
      !isLinkValue(value) &&
      (typeof value !== "object" || value === null)
    );
  });
  return [
    ...existing,
    ...GENERIC_TEXT_INPUTS.filter((name) => !existing.includes(name)),
  ];
}

function firstLiteralInput(node: ComfyNode, candidates: string[]): string {
  const inputs = node.inputs || {};
  return candidates.find((k) => k in inputs && !isLinkValue(inputs[k])) || "";
}

function downstreamReachesTextEncode(
  graph: Record<string, ComfyNode>,
  sourceId: string,
): boolean {
  const queue: Array<{ id: string; depth: number }> = [
    { id: sourceId, depth: 0 },
  ];
  const visited = new Set<string>();
  while (queue.length) {
    const cur = queue.shift();
    if (!cur || visited.has(cur.id) || cur.depth > 6) continue;
    visited.add(cur.id);
    for (const [targetId, node] of Object.entries(graph)) {
      for (const value of Object.values(node.inputs || {})) {
        if (!isLinkValue(value) || String(value[0]) !== cur.id) continue;
        const cls = lowerClass(node);
        if (
          cls.includes("textencode") ||
          cls.includes("cliptext") ||
          cls.includes("magicprompt")
        ) {
          return true;
        }
        if (!visited.has(targetId)) {
          queue.push({ id: targetId, depth: cur.depth + 1 });
        }
      }
    }
  }
  return false;
}

export function downstreamRoleScore(
  graph: Record<string, ComfyNode>,
  sourceId: string,
  role: "positive" | "negative" | "mask",
): number {
  const queue: Array<{ id: string; depth: number }> = [
    { id: sourceId, depth: 0 },
  ];
  const visited = new Set<string>();
  let score = 0;
  while (queue.length) {
    const current = queue.shift();
    if (!current || visited.has(current.id) || current.depth > 7) continue;
    visited.add(current.id);
    for (const [targetId, node] of Object.entries(graph)) {
      for (const [input, value] of Object.entries(node.inputs || {})) {
        if (!isLinkValue(value) || String(value[0]) !== current.id) continue;
        const inputName = input.toLowerCase();
        if (inputName === role || inputName.includes(role)) {
          score += Math.max(20, 140 - current.depth * 20);
        }
        if (!visited.has(targetId)) {
          queue.push({ id: targetId, depth: current.depth + 1 });
        }
      }
    }
  }
  return score;
}

export function hasLiteralTextInput(
  node: ComfyNode,
  graph?: Record<string, ComfyNode>,
  nodeId?: string,
): boolean {
  if (isStringPrimitiveNode(node)) {
    const title = nodeTitle(node).toLowerCase();
    if (/(prompt|positive|negative|text|промпт|текст)/.test(title)) return true;
    if (graph && nodeId) {
      return (
        downstreamRoleScore(graph, nodeId, "positive") > 0 ||
        downstreamRoleScore(graph, nodeId, "negative") > 0 ||
        downstreamReachesTextEncode(graph, nodeId)
      );
    }
    return true;
  }
  const cls = lowerClass(node);
  const inputs = node.inputs || {};
  if (isPromptProcessorClass(cls)) {
    return ["prompt", "text", "string"].some(
      (k) => typeof inputs[k] === "string",
    );
  }
  const candidates = textInputCandidates(node);
  if (
    candidates.some(
      (k) =>
        k in inputs &&
        !isLinkValue(inputs[k]) &&
        typeof inputs[k] !== "boolean" &&
        typeof inputs[k] !== "number" &&
        typeof inputs[k] !== "object",
    )
  ) {
    return true;
  }
  if (candidates.some((k) => k in inputs && isLinkValue(inputs[k]))) {
    return false;
  }
  return looksLikeTextClass(cls);
}

function looksNegativeText(node: ComfyNode): boolean {
  const inputs = node.inputs || {};
  const text = [...GENERIC_TEXT_INPUTS, "value"]
    .map((name) => (typeof inputs[name] === "string" ? inputs[name] : ""))
    .join(" ")
    .toLowerCase()
    .trim();
  const cls = lowerClass(node);
  const title = nodeTitle(node).toLowerCase();
  if (
    /negative|negative_prompt|neg prompt|негатив/.test(
      `${cls} ${title} ${text}`,
    )
  ) {
    return true;
  }
  if (/negative|negprompt/.test(cls)) return true;
  if (!text || text.length > 260) return false;
  return /worst|bad|blur|blurry|artifact|artifacts|low quality|deformed|noise|noisy|shadow|shadows|лишн|размыт|артефакт|шум|тень/.test(
    text,
  );
}

function textValue(node: ComfyNode): string {
  const inputs = node.inputs || {};
  const input = firstLiteralInput(node, textInputCandidates(node));
  const value = input ? inputs[input] : undefined;
  return typeof value === "string" ? value : "";
}

function expectedKindForKey(key: InjectKey): "text" | "int" | "float" | null {
  if (
    key === "prompt" ||
    key === "negative" ||
    key === "sampler_name" ||
    key === "scheduler"
  ) {
    return "text";
  }
  if (
    key === "seed" ||
    key === "width" ||
    key === "height" ||
    key === "steps"
  ) {
    return "int";
  }
  if (
    key === "cfg" ||
    key === "denoise" ||
    key === "guidance" ||
    key === "lora_strength" ||
    key === "megapixels" ||
    key === "controlnet_strength"
  ) {
    return "float";
  }
  return null;
}

function resolveStaticSwitchBool(
  graph: Record<string, ComfyNode>,
  node: ComfyNode,
): boolean | null {
  const inputs = node.inputs || {};
  for (const key of ["switch", "select", "boolean"]) {
    if (!(key in inputs)) continue;
    const val = inputs[key];
    if (typeof val === "boolean") return val;
    if (isLinkValue(val)) {
      const src = graph[String(val[0])];
      if (!src) continue;
      const sCls = lowerClass(src);
      const sVal = src.inputs?.value;
      if (
        typeof sVal === "boolean" &&
        (sCls.includes("bool") || sCls.includes("primitive"))
      ) {
        return sVal;
      }
    }
  }
  return null;
}

export function traceUpstreamLiteralTarget(
  graph: Record<string, ComfyNode>,
  nodeId: string,
  inputName: string,
  expectedKind: "text" | "int" | "float",
): InjectTarget | null {
  const startVal = graph[nodeId]?.inputs?.[inputName];
  if (!isLinkValue(startVal)) return null;

  const queue: Array<{ id: string; depth: number }> = [
    { id: String(startVal[0]), depth: 0 },
  ];
  const visited = new Set<string>();
  const leaves = new Map<string, InjectTarget>();
  const keysToFollow =
    expectedKind === "text" ? PASSTHROUGH_TEXT_KEYS : PASSTHROUGH_SCALAR_KEYS;

  while (queue.length) {
    const cur = queue.shift();
    if (!cur || visited.has(cur.id) || cur.depth > 8) continue;
    visited.add(cur.id);
    const node = graph[cur.id];
    if (!node) continue;
    const cls = lowerClass(node);
    if (COMPUTE_DIMENSION_CLASSES.some((c) => cls.includes(c))) return null;

    const inputs = node.inputs || {};
    if (expectedKind === "text" && isStringPrimitiveNode(node)) {
      const k = ["value", "string", "text", "prompt"].find(
        (name) => typeof inputs[name] === "string",
      );
      if (k) leaves.set(`${cur.id}:${k}`, { node: cur.id, input: k });
      continue;
    }
    if (expectedKind === "int" || expectedKind === "float") {
      const isNumPrim =
        cls.includes("primitiveint") ||
        cls.includes("primitivefloat") ||
        cls.includes("intconstant") ||
        cls.includes("floatconstant") ||
        cls === "int" ||
        cls === "float";
      if (isNumPrim && typeof inputs.value === "number") {
        leaves.set(`${cur.id}:value`, { node: cur.id, input: "value" });
        continue;
      }
    }

    if (
      cls.includes("switch") &&
      ("on_true" in inputs || "on_false" in inputs)
    ) {
      const staticCond = resolveStaticSwitchBool(graph, node);
      if (staticCond !== null) {
        const branchKey = staticCond ? "on_true" : "on_false";
        const bval = inputs[branchKey];
        if (isLinkValue(bval)) {
          const nextId = String(bval[0]);
          if (!visited.has(nextId)) {
            queue.push({ id: nextId, depth: cur.depth + 1 });
          }
        } else if (
          ((expectedKind === "int" || expectedKind === "float") &&
            typeof bval === "number") ||
          (expectedKind === "text" && typeof bval === "string")
        ) {
          leaves.set(`${cur.id}:${branchKey}`, {
            node: cur.id,
            input: branchKey,
          });
        }
        continue;
      }
    }

    let followed = false;
    for (const k of keysToFollow) {
      if (!(k in inputs)) continue;
      const val = inputs[k];
      if (isLinkValue(val)) {
        followed = true;
        const nextId = String(val[0]);
        if (!visited.has(nextId)) {
          queue.push({ id: nextId, depth: cur.depth + 1 });
        }
      }
    }
    if (!followed && expectedKind === "text") {
      const k = ["prompt", "text", "string"].find(
        (name) => typeof inputs[name] === "string",
      );
      if (k) leaves.set(`${cur.id}:${k}`, { node: cur.id, input: k });
    }
  }

  if (leaves.size === 1) {
    return Array.from(leaves.values())[0];
  }
  return null;
}

function setLiteralOrTrace(
  map: InjectMap,
  graph: Record<string, ComfyNode>,
  key: InjectKey,
  nodeId: string,
  node: ComfyNode,
  candidates: string[],
) {
  if (map[key].node) return;
  const lit = firstLiteralInput(node, candidates);
  if (lit) {
    map[key] = { node: nodeId, input: lit };
    return;
  }
  const kind = expectedKindForKey(key);
  if (!kind) return;
  const inputs = node.inputs || {};
  for (const name of candidates) {
    if (name in inputs && isLinkValue(inputs[name])) {
      const traced = traceUpstreamLiteralTarget(graph, nodeId, name, kind);
      if (traced) {
        map[key] = traced;
        return;
      }
    }
  }
}

export function hasUsableLiteralInput(
  graph: Record<string, ComfyNode>,
  target: InjectTarget,
  candidates?: string[],
): boolean {
  const node = graph[target.node];
  if (!node || !target.input) return false;
  if (candidates && !candidates.includes(target.input)) return false;
  const inputs = node.inputs || {};
  return target.input in inputs && !isLinkValue(inputs[target.input]);
}

function pickTextRoles(graph: Record<string, ComfyNode>): {
  positive?: [string, ComfyNode];
  negative?: [string, ComfyNode];
} {
  const textNodes = Object.entries(graph).filter(([id, n]) =>
    hasLiteralTextInput(n, graph, id),
  );
  if (!textNodes.length) return {};
  if (textNodes.length === 1) return { positive: textNodes[0] };

  const ranked = textNodes.map(([id, node], index) => {
    const directPositive = downstreamRoleScore(graph, id, "positive");
    const directNegative = downstreamRoleScore(graph, id, "negative");
    const title = nodeTitle(node).toLowerCase();
    const text = textValue(node).trim();
    return {
      id,
      node,
      index,
      directPositive,
      directNegative,
      positiveScore:
        directPositive -
        directNegative +
        (text ? 8 : 0) +
        (title.includes("prompt") && !title.includes("neg") ? 15 : 0),
      negativeScore:
        directNegative -
        directPositive +
        (looksNegativeText(node) ? 30 : 0) +
        (text ? 0 : 2),
    };
  });

  const positive = [...ranked].sort(
    (a, b) => b.positiveScore - a.positiveScore || a.index - b.index,
  )[0];
  const negative = [...ranked]
    .filter(
      (item) =>
        item.id !== positive.id && item.directPositive <= item.directNegative,
    )
    .sort((a, b) => b.negativeScore - a.negativeScore || a.index - b.index)[0];
  return {
    positive: positive ? [positive.id, positive.node] : undefined,
    negative: negative ? [negative.id, negative.node] : undefined,
  };
}

export function isVisualWorkflowJson(obj: unknown): boolean {
  const root = obj as Record<string, unknown> | null;
  if (!root || typeof root !== "object") return false;
  const wrapped = (root.prompt ?? root.workflow ?? root) as Record<
    string,
    unknown
  >;
  if (
    wrapped &&
    typeof wrapped === "object" &&
    !Array.isArray(wrapped) &&
    Object.values(wrapped).some(
      (n) => n && typeof n === "object" && "class_type" in (n as object),
    )
  ) {
    return false;
  }
  return (
    Array.isArray(root.nodes) ||
    Array.isArray((root.workflow as Record<string, unknown> | undefined)?.nodes)
  );
}

function widgetInputsForNode(node: {
  type?: string;
  class_type?: string;
  widgets_values?: unknown;
}): Record<string, unknown> {
  const values = node.widgets_values;
  if (!Array.isArray(values)) {
    return values && typeof values === "object"
      ? (values as Record<string, unknown>)
      : {};
  }
  const type = String(node.type || node.class_type || "");
  const low = type.toLowerCase();
  const out: Record<string, unknown> = {};
  if (low.includes("primitivestring")) {
    if (values[0] !== undefined) out.value = values[0];
  } else if (looksLikeTextClass(low)) {
    if (values[0] !== undefined) {
      out[low.includes("qwen") && low.includes("text") ? "prompt" : "text"] =
        values[0];
    }
  } else if (low.includes("ksampler")) {
    const names = [
      "seed",
      "control_after_generate",
      "steps",
      "cfg",
      "sampler_name",
      "scheduler",
      "denoise",
    ];
    names.forEach((name, idx) => {
      if (values[idx] !== undefined) out[name] = values[idx];
    });
  } else if (low.includes("randomnoise")) {
    if (values[0] !== undefined) out.noise_seed = values[0];
  } else if (
    low.includes("emptylatent") ||
    low.includes("emptyflux") ||
    low.includes("emptysd3")
  ) {
    const names = ["width", "height", "batch_size"];
    names.forEach((name, idx) => {
      if (values[idx] !== undefined) out[name] = values[idx];
    });
  } else if (low.includes("loadimage")) {
    if (values[0] !== undefined) out.image = values[0];
  } else if (low.includes("saveimage")) {
    if (values[0] !== undefined) out.filename_prefix = values[0];
  }
  return out;
}

export function normalizeWorkflowJson(
  obj: unknown,
): Record<string, ComfyNode> | null {
  const root = obj as Record<string, unknown> | null;
  if (!root || typeof root !== "object") return null;
  const wrapped = (root.prompt ?? root.workflow ?? root) as Record<
    string,
    unknown
  >;
  if (
    wrapped &&
    typeof wrapped === "object" &&
    !Array.isArray(wrapped) &&
    Object.values(wrapped).some(
      (n) => n && typeof n === "object" && "class_type" in (n as object),
    )
  ) {
    return wrapped as Record<string, ComfyNode>;
  }

  const visualRoot = Array.isArray(root.nodes)
    ? root
    : Array.isArray(
          (root.workflow as Record<string, unknown> | undefined)?.nodes,
        )
      ? (root.workflow as Record<string, unknown>)
      : null;
  if (!visualRoot) return null;
  const nodes = visualRoot.nodes as Array<Record<string, unknown>>;

  const apiGraph: Record<string, ComfyNode> = {};
  for (const node of nodes) {
    if (node.mode === 2 || node.mode === 4) continue;
    const id = String(node.id ?? "");
    const type = String(node.type ?? node.class_type ?? "");
    if (!id || !type || type === "Reroute" || type === "Note") continue;
    const inputs: Record<string, unknown> = widgetInputsForNode(node);
    const uiInputs = Array.isArray(node.inputs)
      ? (node.inputs as Array<Record<string, unknown>>)
      : [];
    for (const inp of uiInputs) {
      const name = String(inp.name ?? "");
      if (!name) continue;
      const link = inp.link;
      if (link !== null && link !== undefined) {
        const linkArr = Array.isArray(visualRoot.links)
          ? (visualRoot.links as unknown[]).find(
              (l) =>
                Array.isArray(l) &&
                String((l as unknown[])[0]) === String(link),
            )
          : null;
        if (Array.isArray(linkArr)) {
          inputs[name] = [String(linkArr[1]), Number(linkArr[2]) || 0];
        }
      }
    }
    if (
      Array.isArray(node.widgets_values) &&
      node.widgets_values[0] !== undefined &&
      !GENERIC_TEXT_INPUTS.some((name) => inputs[name] !== undefined)
    ) {
      const textInput = uiInputs
        .map((inp) => String(inp.name ?? ""))
        .find(
          (name) =>
            GENERIC_TEXT_INPUTS.includes(name) && !isLinkValue(inputs[name]),
        );
      if (textInput) inputs[textInput] = node.widgets_values[0];
    }
    apiGraph[id] = {
      class_type: type,
      inputs,
      ...(node.title ? { _meta: { title: String(node.title) } } : {}),
    };
  }
  return Object.keys(apiGraph).length ? apiGraph : null;
}

export function autodetectMap(graph: Record<string, ComfyNode>): InjectMap {
  const map = emptyInjectMap();
  const entries = Object.entries(graph);
  const { positive, negative } = pickTextRoles(graph);
  if (positive) {
    setLiteralOrTrace(
      map,
      graph,
      "prompt",
      positive[0],
      positive[1],
      textInputCandidates(positive[1]),
    );
  }
  if (negative) {
    setLiteralOrTrace(
      map,
      graph,
      "negative",
      negative[0],
      negative[1],
      textInputCandidates(negative[1]),
    );
  }

  // Image & Mask (keep mask strictly distinct from primary image)
  const loadImageNodes: Array<[string, ComfyNode]> = [];
  for (const [id, node] of entries) {
    const c = lowerClass(node);
    if (c.includes("loadimagemask") || c.includes("maskinput")) {
      setLiteralOrTrace(map, graph, "mask", id, node, [
        "image",
        "mask",
        "path",
        "filename",
      ]);
    } else if (
      c.includes("loadimage") ||
      c.includes("imageinput") ||
      c.includes("image load")
    ) {
      loadImageNodes.push([id, node]);
    }
  }
  for (const [id, node] of loadImageNodes) {
    const title = nodeTitle(node).toLowerCase();
    if (title.includes("mask") || title.includes("маск")) {
      setLiteralOrTrace(map, graph, "mask", id, node, ["image", "mask"]);
    } else {
      setLiteralOrTrace(map, graph, "image", id, node, [
        "image",
        "path",
        "filename",
      ]);
    }
  }
  if (!map.mask.node) {
    for (const [id, node] of loadImageNodes) {
      if (id === map.image.node) continue;
      if (downstreamRoleScore(graph, id, "mask") > 0) {
        setLiteralOrTrace(map, graph, "mask", id, node, ["image", "mask"]);
        break;
      }
    }
  }

  // Seed (prioritize RandomNoise / KSampler over helper nodes)
  const seedRanked = entries
    .map(([id, node], idx) => {
      const c = lowerClass(node);
      const prio = c.includes("randomnoise")
        ? 0
        : c.includes("ksampler") || c.includes("samplercustom")
          ? 1
          : c.includes("sampler")
            ? 2
            : 99;
      return { prio, idx, id, node };
    })
    .filter((x) => x.prio < 99)
    .sort((a, b) => a.prio - b.prio || a.idx - b.idx);
  for (const item of seedRanked) {
    setLiteralOrTrace(map, graph, "seed", item.id, item.node, [
      "noise_seed",
      "seed",
    ]);
    if (map.seed.node) break;
  }

  // LoRA strength (prefer active model LoRA with strength_model != 0)
  const loraRanked = entries
    .map(([id, node], idx) => {
      const c = lowerClass(node);
      if (!c.includes("loraloader")) return null;
      const val = node.inputs?.strength_model;
      if (val === undefined || isLinkValue(val)) return null;
      const nonzero = typeof val === "number" && val !== 0;
      const modelOnly = c.includes("modelonly");
      const prio = (nonzero ? 0 : 2) + (modelOnly ? 0 : 1);
      return { prio, idx, id, node };
    })
    .filter((x): x is NonNullable<typeof x> => x !== null)
    .sort((a, b) => a.prio - b.prio || a.idx - b.idx);
  if (loraRanked.length) {
    setLiteralOrTrace(
      map,
      graph,
      "lora_strength",
      loraRanked[0].id,
      loraRanked[0].node,
      ["strength_model"],
    );
  }

  // Sampler, Scheduler, Steps, CFG, Guidance, Denoise, Megapixels, Width/Height, ControlNet
  for (const [id, node] of entries) {
    const c = lowerClass(node);
    if (c.includes("scheduler") || c.includes("ksampler") || c.includes("sampler")) {
      setLiteralOrTrace(map, graph, "steps", id, node, ["steps"]);
      setLiteralOrTrace(map, graph, "sampler_name", id, node, ["sampler_name"]);
      setLiteralOrTrace(map, graph, "scheduler", id, node, ["scheduler"]);
      setLiteralOrTrace(map, graph, "denoise", id, node, ["denoise"]);
    }
    if (c.includes("ksampler") || c.includes("guider") || c.includes("cfgnorm")) {
      setLiteralOrTrace(map, graph, "cfg", id, node, ["cfg"]);
    }
    if (c.includes("guidance") || c.includes("guider")) {
      setLiteralOrTrace(map, graph, "guidance", id, node, ["guidance"]);
    }
    setLiteralOrTrace(map, graph, "megapixels", id, node, [
      "megapixels",
      "resolution.megapixels",
      "resize_type.megapixels",
    ]);
    if (c.includes("controlnet")) {
      setLiteralOrTrace(map, graph, "controlnet_image", id, node, [
        "image",
        "control_net_image",
      ]);
      setLiteralOrTrace(map, graph, "controlnet_strength", id, node, [
        "strength",
      ]);
    }
    if (
      c.includes("emptylatent") ||
      c.includes("emptyflux") ||
      c.includes("emptysd3") ||
      c.includes("scheduler")
    ) {
      setLiteralOrTrace(map, graph, "width", id, node, ["width"]);
      setLiteralOrTrace(map, graph, "height", id, node, ["height"]);
    }
  }

  // Generic fallback for custom nodes
  for (const [id, node] of entries) {
    setLiteralOrTrace(map, graph, "steps", id, node, ["steps"]);
    setLiteralOrTrace(map, graph, "cfg", id, node, ["cfg"]);
    setLiteralOrTrace(map, graph, "denoise", id, node, ["denoise"]);
    setLiteralOrTrace(map, graph, "guidance", id, node, ["guidance"]);
    setLiteralOrTrace(map, graph, "width", id, node, ["width"]);
    setLiteralOrTrace(map, graph, "height", id, node, ["height"]);
  }

  return map;
}

export function repairInjectMap(
  map: InjectMap,
  graph: Record<string, ComfyNode>,
): InjectMap {
  const detected = autodetectMap(graph);
  const next: InjectMap = { ...map };
  for (const key of INJECT_KEYS) {
    next[key] = { ...map[key] };
    const cur = next[key];
    if (cur.node && cur.input) {
      const val = graph[cur.node]?.inputs?.[cur.input];
      if (isLinkValue(val)) {
        const kind = expectedKindForKey(key);
        const traced = kind
          ? traceUpstreamLiteralTarget(graph, cur.node, cur.input, kind)
          : null;
        next[key] = traced ?? { ...EMPTY_TARGET };
      }
    }
  }

  for (const key of ["prompt", "negative"] as const) {
    const node = graph[next[key].node];
    const positiveScore = node
      ? downstreamRoleScore(graph, next[key].node, "positive")
      : 0;
    const negativeScore = node
      ? downstreamRoleScore(graph, next[key].node, "negative")
      : 0;
    const wrongRole =
      (key === "prompt" && negativeScore > positiveScore) ||
      (key === "negative" && positiveScore > negativeScore);
    if (
      !node ||
      !hasLiteralTextInput(node, graph, next[key].node) ||
      !hasUsableLiteralInput(graph, next[key], textInputCandidates(node)) ||
      wrongRole ||
      (key === "negative" &&
        next.prompt.node &&
        next.negative.node === next.prompt.node)
    ) {
      next[key] = detected[key];
    }
  }

  for (const key of INJECT_KEYS) {
    if (key === "prompt" || key === "negative") continue;
    if (!hasUsableLiteralInput(graph, next[key])) {
      next[key] = detected[key].node ? detected[key] : { ...EMPTY_TARGET };
    }
  }
  return next;
}

export function injectMapFromWorkflow(raw: Record<string, unknown>): InjectMap {
  const map = emptyInjectMap();
  for (const key of INJECT_KEYS) {
    const val = raw[key];
    const target = Array.isArray(val) ? val[0] : val;
    if (target && typeof target === "object") {
      const rec = target as Record<string, unknown>;
      map[key] = {
        node: rec.node !== undefined ? String(rec.node) : "",
        input: rec.input !== undefined ? String(rec.input) : "",
      };
    }
  }
  return map;
}

export function extraInjectTargetsFromWorkflow(
  raw: Record<string, unknown>,
): Record<string, InjectTarget | InjectTarget[]> {
  const standardSet = new Set<string>(INJECT_KEYS);
  const extras: Record<string, InjectTarget | InjectTarget[]> = {};
  for (const [key, val] of Object.entries(raw || {})) {
    if (standardSet.has(key)) continue;
    if (Array.isArray(val)) {
      const list = val
        .filter((x): x is Record<string, unknown> => !!x && typeof x === "object")
        .map((x) => ({
          node: String(x.node ?? ""),
          input: String(x.input ?? ""),
        }))
        .filter((x) => x.node && x.input);
      if (list.length) extras[key] = list.length > 1 ? list : list[0];
    } else if (val && typeof val === "object") {
      const rec = val as Record<string, unknown>;
      if (rec.node && rec.input) {
        extras[key] = { node: String(rec.node), input: String(rec.input) };
      }
    }
  }
  return extras;
}

export function compactInjectMap(
  map: InjectMap,
  graph: Record<string, ComfyNode>,
  extraTargets?: Record<string, InjectTarget | InjectTarget[]>,
  preservedMulti?: Record<string, InjectTarget[]>,
): Record<string, InjectTarget | InjectTarget[]> {
  const injectMap: Record<string, InjectTarget | InjectTarget[]> = {};
  for (const k of INJECT_KEYS) {
    const m = map[k];
    if (!m.node && !m.input) continue;
    if (!m.node || !m.input || !graph[m.node]) {
      throw new Error(`bad-map:${k}`);
    }
    const multi = preservedMulti?.[k];
    if (
      multi &&
      multi.length > 1 &&
      multi[0]?.node === m.node &&
      multi[0]?.input === m.input &&
      multi.every((t) => graph[t.node])
    ) {
      injectMap[k] = multi;
    } else {
      injectMap[k] = { node: m.node, input: m.input };
    }
  }
  if (extraTargets) {
    for (const [k, tgt] of Object.entries(extraTargets)) {
      if (k in injectMap) continue;
      if (Array.isArray(tgt)) {
        const valid = tgt.filter(
          (t) =>
            t.node &&
            t.input &&
            graph[t.node] &&
            !isLinkValue(graph[t.node]?.inputs?.[t.input]),
        );
        if (valid.length) injectMap[k] = valid.length > 1 ? valid : valid[0];
      } else if (
        tgt.node &&
        tgt.input &&
        graph[tgt.node] &&
        !isLinkValue(graph[tgt.node]?.inputs?.[tgt.input])
      ) {
        injectMap[k] = tgt;
      }
    }
  }
  return injectMap;
}

function sanitizeParamKey(nodeId: string, inputName: string): string {
  const cn = nodeId.replace(/[^a-zA-Z0-9]+/g, "_").replace(/^_+|_+$/g, "") || "n";
  const ci =
    inputName
      .replace(/[^a-zA-Z0-9]+/g, "_")
      .replace(/^_+|_+$/g, "")
      .toLowerCase() || "val";
  return `p_${cn}_${ci}`;
}

export function discoverWorkflowParametersLocal(
  graph: Record<string, ComfyNode>,
  map: InjectMap,
  operation?: string,
): DiscoveredParamCandidate[] {
  const pairToKey = new Map<string, string>();
  for (const k of INJECT_KEYS) {
    const t = map[k];
    if (t.node && t.input) {
      const pair = `${t.node}:${t.input}`;
      if (!pairToKey.has(pair)) pairToKey.set(pair, k);
    }
  }
  const hasLoadImage = Object.values(graph).some((n) =>
    lowerClass(n).includes("loadimage"),
  );
  const isT2i =
    operation === "generate" || operation === "eskd" || !hasLoadImage;

  const candidates: DiscoveredParamCandidate[] = [];
  const seenKeys = new Set<string>();

  for (const [nid, node] of Object.entries(graph)) {
    const cls = className(node);
    const low = cls.toLowerCase();
    const title = nodeTitle(node).trim();
    const displayNode = title || cls;
    const inputs = node.inputs || {};

    for (const [inputName, literal] of Object.entries(inputs)) {
      if (isLinkValue(literal)) continue;
      if (
        typeof literal !== "boolean" &&
        typeof literal !== "number" &&
        typeof literal !== "string"
      ) {
        continue;
      }

      const mappedKey = pairToKey.get(`${nid}:${inputName}`);
      if (mappedKey && COMPOSER_MANAGED_KEYS.has(mappedKey)) continue;
      if (
        (low === "saveimage" ||
          low === "previewimage" ||
          low === "saveimageadvanced") &&
        inputName === "filename_prefix"
      ) {
        continue;
      }
      if (low.includes("loadimage") && (inputName === "image" || inputName === "upload")) {
        continue;
      }
      if (
        isStringPrimitiveNode(node) &&
        ["value", "string", "text", "prompt"].includes(inputName) &&
        hasLiteralTextInput(node, graph, nid)
      ) {
        continue;
      }

      const isModel = MODEL_INPUT_NAMES.has(inputName);
      const isPrimitive =
        low.includes("primitiveboolean") ||
        low.includes("primitiveint") ||
        low.includes("primitivefloat") ||
        low.includes("intconstant") ||
        low.includes("floatconstant");
      const isLoraStrength =
        low.includes("loraloader") &&
        (inputName === "strength_model" || inputName === "strength_clip");

      let key: string;
      let group: DiscoveredParamCandidate["group"];
      if (mappedKey && !seenKeys.has(mappedKey)) {
        key = mappedKey;
        group = "standard";
      } else {
        key = sanitizeParamKey(nid, inputName);
        if (seenKeys.has(key)) continue;
        group = isModel ? "model" : isPrimitive ? "primitive" : "node";
      }
      seenKeys.add(key);

      const type: DiscoveredParamCandidate["type"] =
        typeof literal === "boolean"
          ? "bool"
          : typeof literal === "number"
            ? Number.isInteger(literal) &&
              ![
                "cfg",
                "guidance",
                "denoise",
                "lora_strength",
                "megapixels",
                "controlnet_strength",
              ].includes(key)
              ? "int"
              : "float"
            : "str";

      const bounds = STANDARD_PARAM_BOUNDS[key] || {};
      const label =
        STANDARD_PARAM_LABELS[key] ||
        (isPrimitive &&
        title &&
        !["primitiveboolean", "primitiveint", "primitivefloat"].includes(
          title.toLowerCase(),
        )
          ? title
          : isLoraStrength
            ? `${displayNode} (${inputName === "strength_model" ? "модель" : "CLIP"})`
            : `${displayNode}: ${inputName}`);

      const recommended =
        group === "standard"
          ? key === "width" || key === "height"
            ? isT2i
            : true
          : group === "primitive"
            ? typeof literal === "boolean" || Boolean(title)
            : isLoraStrength && typeof literal === "number" && literal !== 0;

      candidates.push({
        key,
        node: nid,
        node_class: cls,
        node_title: displayNode,
        input: inputName,
        type,
        default: key === "seed" ? 0 : literal,
        graph_value: literal,
        ...bounds,
        label,
        group,
        recommended,
      });
    }
  }

  const order: Record<DiscoveredParamCandidate["group"], number> = {
    standard: 0,
    primitive: 1,
    node: 2,
    model: 3,
  };
  candidates.sort(
    (a, b) =>
      order[a.group] - order[b.group] ||
      Number(b.recommended) - Number(a.recommended) ||
      a.key.localeCompare(b.key),
  );
  return candidates;
}

export function buildParamsSchemaFromSelection(
  candidates: DiscoveredParamCandidate[],
  selectedKeys: Set<string>,
  labelOverrides?: Record<string, string>,
): {
  paramsSchema: Record<string, Record<string, unknown>>;
  extraTargets: Record<string, InjectTarget>;
} {
  const paramsSchema: Record<string, Record<string, unknown>> = {};
  const extraTargets: Record<string, InjectTarget> = {};
  const standardSet = new Set<string>(INJECT_KEYS);
  for (const c of candidates) {
    if (!selectedKeys.has(c.key)) continue;
    const entry: Record<string, unknown> = {
      type: c.type,
      default: c.default,
      label: (labelOverrides?.[c.key] ?? c.label).trim() || c.label,
    };
    if (c.min !== undefined) entry.min = c.min;
    if (c.max !== undefined) entry.max = c.max;
    if (c.step !== undefined) entry.step = c.step;
    if (c.options && c.options.length > 0) entry.options = c.options;
    paramsSchema[c.key] = entry;
    if (!standardSet.has(c.key)) {
      extraTargets[c.key] = { node: c.node, input: c.input };
    }
  }
  return { paramsSchema, extraTargets };
}
