/** Wire-safe ComfyUI workflow parsing and inject_map auto-detection.
 *
 * Mirrors the backend invariants in `backend/app/ai/comfyui_client.py`:
 * - Never map any logical inject key onto a wired link `[node_id, slot]`.
 * - Recognize modern ComfyUI primitive literal nodes (`PrimitiveString`,
 *   `PrimitiveStringMultiline`, `PrimitiveInt`, `PrimitiveFloat`) and trace
 *   upstream through pass-through/switch/magic-prompt nodes to find editable
 *   literal widgets.
 * - Never treat dynamic compute nodes (`GetImageSize`) or prompt-processor
 *   nodes (`Ideogram46MagicPrompt`) as overwritable widgets.
 */

export const INJECT_KEYS = [
  "prompt",
  "negative",
  "image",
  "mask",
  "seed",
  "width",
  "height",
  "steps",
  "cfg",
  "denoise",
  "guidance",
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
  return (
    candidates.find((k) => k in inputs && !isLinkValue(inputs[k])) || ""
  );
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
  role: "positive" | "negative",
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
  if (/negative|negative_prompt|neg prompt|негатив/.test(`${cls} ${title} ${text}`)) {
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
  if (key === "prompt" || key === "negative") return "text";
  if (key === "seed" || key === "width" || key === "height" || key === "steps") {
    return "int";
  }
  if (
    key === "cfg" ||
    key === "denoise" ||
    key === "guidance" ||
    key === "controlnet_strength"
  ) {
    return "float";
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

  for (const [id, node] of entries) {
    const c = lowerClass(node);
    if (
      c.includes("loadimage") ||
      c.includes("imageinput") ||
      c.includes("image load")
    ) {
      setLiteralOrTrace(map, graph, "image", id, node, [
        "image",
        "path",
        "filename",
      ]);
    }
    if (
      c.includes("mask") ||
      (c.includes("loadimage") &&
        inputKeys(node).some((k) => k.toLowerCase().includes("mask")))
    ) {
      setLiteralOrTrace(map, graph, "mask", id, node, ["mask", "image"]);
    }
    if (
      c.includes("randomnoise") ||
      c.includes("ksampler") ||
      c.includes("sampler")
    ) {
      setLiteralOrTrace(map, graph, "seed", id, node, ["seed", "noise_seed"]);
    }
    setLiteralOrTrace(map, graph, "width", id, node, ["width"]);
    setLiteralOrTrace(map, graph, "height", id, node, ["height"]);
    setLiteralOrTrace(map, graph, "steps", id, node, ["steps"]);
    setLiteralOrTrace(map, graph, "cfg", id, node, ["cfg"]);
    setLiteralOrTrace(map, graph, "denoise", id, node, ["denoise"]);
    setLiteralOrTrace(map, graph, "guidance", id, node, ["guidance"]);
    if (c.includes("controlnet")) {
      setLiteralOrTrace(map, graph, "controlnet_image", id, node, [
        "image",
        "control_net_image",
      ]);
      setLiteralOrTrace(map, graph, "controlnet_strength", id, node, [
        "strength",
      ]);
    }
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
    // Never keep a target pointing at a wired link [node_id, slot]: trace
    // upstream to a literal widget if possible, else clear/replace.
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

  for (const key of [
    "image",
    "mask",
    "seed",
    "width",
    "height",
    "steps",
    "cfg",
    "denoise",
    "guidance",
    "controlnet_image",
    "controlnet_strength",
  ] as const) {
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

export function compactInjectMap(
  map: InjectMap,
  graph: Record<string, ComfyNode>,
): Record<string, InjectTarget> {
  const injectMap: Record<string, InjectTarget> = {};
  for (const k of INJECT_KEYS) {
    const m = map[k];
    if (!m.node && !m.input) continue;
    if (!m.node || !m.input || !graph[m.node]) {
      throw new Error(`bad-map:${k}`);
    }
    injectMap[k] = { node: m.node, input: m.input };
  }
  return injectMap;
}
