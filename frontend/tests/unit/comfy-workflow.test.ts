import { describe, expect, it } from "vitest";

import {
  type ComfyNode,
  autodetectMap,
  buildParamsSchemaFromSelection,
  compactInjectMap,
  discoverWorkflowParametersLocal,
  injectMapFromWorkflow,
  repairInjectMap,
} from "@/lib/comfy-workflow";

const IDEOGRAM_46_GRAPH: Record<string, ComfyNode> = {
  "5": {
    class_type: "PrimitiveStringMultiline",
    inputs: { value: "Restore this scanned technical drawing." },
    _meta: { title: "Prompt" },
  },
  "6": {
    class_type: "PrimitiveBoolean",
    inputs: { value: true },
  },
  "7": {
    class_type: "Ideogram46MagicPrompt",
    inputs: {
      prompt: ["5", 0],
      seed: 42,
      width: ["60", 0],
      height: ["60", 1],
      "images.image1": ["55", 0],
    },
  },
  "8": {
    class_type: "ComfySwitchNode",
    inputs: { switch: ["6", 0], on_false: ["5", 0], on_true: ["7", 0] },
  },
  "52": {
    class_type: "PreviewAny",
    inputs: { source: ["8", 0] },
  },
  "9": {
    class_type: "CLIPTextEncode",
    inputs: { text: ["52", 0], clip: ["2", 0] },
  },
  "11": {
    class_type: "RandomNoise",
    inputs: { noise_seed: 1008830094361338 },
  },
  "15": {
    class_type: "Ideogram4Scheduler",
    inputs: { steps: 12, width: ["60", 0], height: ["60", 1] },
  },
  "55": {
    class_type: "LoadImage",
    inputs: { image: "IMG_8339.JPG" },
  },
  "59": {
    class_type: "ReferenceMultiLatent",
    inputs: { positive: ["9", 0], "images.image0": ["55", 0] },
  },
  "60": {
    class_type: "GetImageSize",
    inputs: { image: ["55", 0] },
  },
};

describe("comfy-workflow wire-safe inject_map", () => {
  it("detects PrimitiveStringMultiline prompt and preserves wired links on Ideogram 4.6", () => {
    const map = autodetectMap(IDEOGRAM_46_GRAPH);
    expect(map.prompt).toEqual({ node: "5", input: "value" });
    expect(map.negative).toEqual({ node: "", input: "" });
    expect(map.image).toEqual({ node: "55", input: "image" });
    expect(map.seed).toEqual({ node: "11", input: "noise_seed" });
    expect(map.steps).toEqual({ node: "15", input: "steps" });
    expect(map.width).toEqual({ node: "", input: "" });
    expect(map.height).toEqual({ node: "", input: "" });
  });

  it("repairs legacy broken Ideogram 4.6 inject_map pointing at wired links", () => {
    const broken = injectMapFromWorkflow({
      prompt: { node: "9", input: "text" },
      negative: { node: "7", input: "prompt" },
      image: { node: "55", input: "image" },
      seed: { node: "11", input: "noise_seed" },
      width: { node: "7", input: "width" },
      height: { node: "7", input: "height" },
      steps: { node: "15", input: "steps" },
    });
    const repaired = repairInjectMap(broken, IDEOGRAM_46_GRAPH);
    expect(repaired.prompt).toEqual({ node: "5", input: "value" });
    expect(repaired.negative).toEqual({ node: "", input: "" });
    expect(repaired.width).toEqual({ node: "", input: "" });
    expect(repaired.height).toEqual({ node: "", input: "" });
  });

  it("traces wired Flux2Scheduler steps upstream to PrimitiveInt without severing GetImageSize", () => {
    const graph: Record<string, ComfyNode> = {
      "46": { class_type: "LoadImage", inputs: { image: "src.png" } },
      "133": { class_type: "PrimitiveInt", inputs: { value: 20 } },
      "135": { class_type: "GetImageSize", inputs: { image: ["46", 0] } },
      "118": {
        class_type: "Flux2Scheduler",
        inputs: {
          width: ["135", 0],
          height: ["135", 1],
          steps: ["133", 0],
        },
      },
    };
    const map = autodetectMap(graph);
    expect(map.steps).toEqual({ node: "133", input: "value" });
    expect(map.width).toEqual({ node: "", input: "" });
    expect(map.height).toEqual({ node: "", input: "" });
  });

  it("follows static ComfySwitchNode active branch and discovers standard + primitive + node params", () => {
    const graph: Record<string, ComfyNode> = {
      "45": {
        class_type: "ImageScaleToTotalPixels",
        inputs: { upscale_method: "lanczos", megapixels: 1, image: ["46", 0] },
      },
      "46": { class_type: "LoadImage", inputs: { image: "src.png" } },
      "120": { class_type: "KSamplerSelect", inputs: { sampler_name: "euler" } },
      "125": { class_type: "RandomNoise", inputs: { noise_seed: 42 } },
      "127": { class_type: "FluxGuidance", inputs: { guidance: 4 } },
      "128": {
        class_type: "LoraLoaderModelOnly",
        inputs: { lora_name: "turbo.safetensors", strength_model: 1 },
      },
      "131": { class_type: "PrimitiveInt", inputs: { value: 8 } },
      "132": { class_type: "PrimitiveInt", inputs: { value: 20 } },
      "133": {
        class_type: "ComfySwitchNode",
        inputs: {
          switch: ["138", 0],
          on_false: ["132", 0],
          on_true: ["131", 0],
        },
      },
      "138": {
        class_type: "PrimitiveBoolean",
        inputs: { value: false },
        _meta: { title: "Turbo mode" },
      },
      "118": {
        class_type: "Flux2Scheduler",
        inputs: { steps: ["133", 0] },
      },
    };
    const map = autodetectMap(graph);
    expect(map.steps).toEqual({ node: "132", input: "value" });
    expect(map.lora_strength).toEqual({ node: "128", input: "strength_model" });
    expect(map.sampler_name).toEqual({ node: "120", input: "sampler_name" });
    expect(map.megapixels).toEqual({ node: "45", input: "megapixels" });

    const cands = discoverWorkflowParametersLocal(graph, map, "cleanup");
    const recKeys = new Set(cands.filter((c) => c.recommended).map((c) => c.key));
    expect(recKeys.has("steps")).toBe(true);
    expect(recKeys.has("lora_strength")).toBe(true);
    expect(recKeys.has("p_138_value")).toBe(true);

    const { paramsSchema, extraTargets } = buildParamsSchemaFromSelection(
      cands,
      recKeys,
    );
    expect(paramsSchema.p_138_value).toMatchObject({
      type: "bool",
      default: false,
      label: "Turbo mode",
    });
    const compacted = compactInjectMap(map, graph, extraTargets);
    expect(compacted.p_138_value).toEqual({ node: "138", input: "value" });
    expect(compacted.lora_strength).toEqual({
      node: "128",
      input: "strength_model",
    });
  });
});
