"use client";

import { getApiBaseUrl } from "@/lib/api-base";
import { apiFetch, mutFetch } from "@/lib/auth";
import {
  saveBlobToDevice,
  shareBlobNative,
  type SaveBlobOutcome,
} from "@/lib/native-bridge";
import { unwrapList } from "@/lib/typed-api";

const API = getApiBaseUrl();
const BASE = `${API}/api/image-gen`;

// "eskd" = text→image ЕСКД-styled diffusion (alternative to the deterministic
// techDraw() vector render, which is not a ComfyUI operation).
// "vectorize" = deterministic scan→CAD-IR→DXF digitization (no diffusion).
export type Operation =
  "generate" | "edit" | "inpaint" | "cleanup" | "eskd" | "vectorize";
export type TechDrawView = "front" | "isometric" | "section" | "half_section";
export type GenStatus = "queued" | "running" | "cancelled" | "done" | "failed";
export type StudioJobStatus =
  | "queued"
  | "waiting_resource"
  | "running"
  | "cancel_requested"
  | "cancelled"
  | "done"
  | "failed";
export type StudioJobKind = "image_generation" | "lora_training";

export interface GenProgress {
  value: number | null;
  max: number | null;
  pct: number;
  node: string | null;
  ts: number;
}

export interface Generation {
  id: string;
  job_id?: string;
  operation: Operation;
  status: GenStatus;
  progress: GenProgress | null;
  prompt: string | null;
  negative_prompt: string | null;
  params: Record<string, unknown>;
  source_image_paths: string[];
  mask_path: string | null;
  has_result: boolean;
  error: string | null;
  parent_id: string | null;
  accepted: boolean;
  accepted_by?: string | null;
  accepted_at?: string | null;
  accepted_revision?: number | null;
  quality_rating?: number | null;
  issue_tags?: string[];
  review_notes?: string | null;
  workflow_id: string | null;
  created_at: string | null;
  source_document_id: string | null;
  case_id: string | null;
}

export interface CadModelOutput {
  id: string;
  sequence: number;
  at: string;
  stage: string;
  kind?: string;
  model?: string;
  prompt?: string;
  answer?: string;
  thinking?: string;
  parsed?: boolean;
}

export interface CadModelOutputsResponse {
  generation_id: string;
  count: number;
  outputs: CadModelOutput[];
}

export interface VectorizerDevelopmentStatus {
  pipeline_revision: string;
  evaluated_at: string;
  runtime_pipeline: CadPipelineManifest;
  latest_real_stack_regression: {
    evaluated_at: string;
    dwg_files: number;
    photo_files: number;
    entity_precision: number;
    entity_recall: number;
    entity_f1: number;
    exact_sheet_rate: number;
    false_exact_rate: number;
    dxf_reopen_rate: number;
    promotion_passed: boolean;
    entity_f1_by_type: Record<string, number>;
    reconstruction_recall_dwg: number;
    reconstruction_precision_dwg: number;
    reconstruction_recall_photo: number;
    reconstruction_precision_photo: number;
    coverage_ok_rate: number;
  };
  description_drafting: {
    contract: string;
    reference_cases: string;
    evaluated_cases: number;
    passed_cases: number;
    exact_case_rate: number;
    dxf_reopen_rate: number;
    direct_text_without_image: boolean;
    unresolved_is_blocking: boolean;
    supported_geometry: string[];
    scope_warning: string;
  };
  drawing_graph_drafting: {
    contract: string;
    schema_version: number;
    reference_cases: string;
    evaluated_cases: number;
    passed_cases: number;
    exact_graph_rate: number;
    dxf_reopen_rate: number;
    entity_ids_preserved: boolean;
    relations_preserved: boolean;
    graph_first_enabled: boolean;
    staged_reader_enabled: boolean;
    fragment_tile_size_px: number;
    fragment_overlap_px: number;
    fragment_max_tiles: number;
    vlm_crop_evidence_required: boolean;
    classic_ocr_used: boolean;
    reader_promotion_passed: boolean;
    scope_warning: string;
  };
  corpus: {
    licensed_web_assets: number;
    step_assets: number;
    projected_models: number;
    exact_sheets: number;
    exact_entities: number;
    training_tiles: number;
    train_tiles: number;
    validation_tiles: number;
    layout_sheets: number;
    layout_view_targets: number;
  };
  candidate: {
    checkpoint_step: number;
    standalone: {
      raster_precision: number;
      raster_recall: number;
      entity_precision: number;
      entity_recall: number;
      entity_f1: number;
      exact_sheet_rate: number;
    };
    hybrid: {
      entity_precision: number;
      entity_recall: number;
      entity_f1: number;
      exact_sheet_rate: number;
      dxf_reopen_rate: number;
    };
    sheet_layout: {
      reserved_web_holdout_sheets: number;
      view_precision_iou50: number;
      view_recall_iou50: number;
      view_f1_iou50: number;
      mean_matched_iou: number;
      exact_layout_rate: number;
    };
    hierarchical_standalone: {
      raster_precision: number;
      raster_recall: number;
      entity_precision: number;
      entity_recall: number;
      entity_f1: number;
      exact_sheet_rate: number;
    };
    hierarchical_hybrid: {
      entity_precision: number;
      entity_recall: number;
      entity_f1: number;
      exact_sheet_rate: number;
      dxf_reopen_rate: number;
    };
    evidence_heatmap: {
      checkpoint_step: number;
      validation_macro_f1: number;
      real_holdout_line_precision: number;
      real_holdout_line_recall: number;
      real_holdout_line_f1: number;
      real_holdout_circle_f1: number;
      real_holdout_arc_f1: number;
      real_holdout_macro_f1: number;
    };
    evidence_vectorization: {
      entity_precision: number;
      entity_recall: number;
      entity_f1: number;
      exact_sheet_rate: number;
      dxf_reopen_rate: number;
      false_exact_rate: number;
      source_coordinates_preserved: boolean;
    };
    directional_fields: {
      checkpoint_step: number;
      validation_selection_score: number;
      real_holdout_line_f1: number;
      real_holdout_endpoint_f1: number;
      real_holdout_junction_f1: number;
      real_holdout_direction_cosine: number;
      real_holdout_circle_f1: number;
      real_holdout_arc_f1: number;
    };
    directional_vectorization: {
      entity_precision: number;
      entity_recall: number;
      entity_f1: number;
      exact_sheet_rate: number;
      dxf_reopen_rate: number;
      false_exact_rate: number;
      decoder_selection_split: string;
      production_regression: boolean;
    };
    graph_iterations: {
      unordered_query_graph_best_validation_f1: number;
      dense_edge_verifier_validation_f1: number;
      dense_edge_verifier_full_sheet_holdout_f1: number;
      tiled_edge_graph_entity_precision: number;
      tiled_edge_graph_entity_recall: number;
      tiled_edge_graph_entity_f1: number;
      source_snapped_entity_precision: number;
      source_snapped_entity_recall: number;
      source_snapped_entity_f1: number;
      source_snapped_exact_sheet_rate: number;
      source_snapped_dxf_reopen_rate: number;
      line_only_architecture: boolean;
    };
    native_dxf_benchmark: {
      truth_kind: string;
      semantic_ground_truth: boolean;
      cv_entity_precision: number;
      cv_entity_recall: number;
      cv_entity_f1: number;
      cv_exact_sheet_rate: number;
      cv_false_exact_rate: number;
      circle_f1: number;
      arc_f1: number;
      segment_f1: number;
      text_f1: number;
      pdf_path_holdout_is_semantic_ground_truth: boolean;
    };
    multi_type_proposal: {
      architecture: string;
      checkpoint_step: number;
      checkpoint_sha256: string;
      training_source: string;
      independent_holdout_sheets: number;
      proposal_tolerance: number;
      entity_precision: number;
      entity_recall: number;
      entity_f1: number;
      segment_f1: number;
      circle_f1: number;
      arc_f1: number;
      text_anchor_f1: number;
      dimension_f1: number;
      annotation_f1: number;
      hatch_f1: number;
      ocr_payload_included: boolean;
      runtime_mode: string;
      promotion_passed: boolean;
    };
    promotion_status: "refused" | "promoted";
    promotion_thresholds: {
      entity_precision: number;
      entity_recall: number;
      exact_sheet_rate: number;
      dxf_reopen_rate: number;
      false_exact_rate: number;
    };
    production_default_changed: boolean;
  };
}

export interface CadPipelineModelAssignment {
  key: string;
  provider: string | null;
  provider_model: string | null;
}

export interface CadPipelineManifest {
  manifest_version: string;
  pipeline_revision: string;
  profile: string;
  method: string;
  input_kind: string;
  config_sha256: string;
  source_sha256?: string | null;
  captured_at: string;
  promotion_gate: Record<string, number>;
  components: {
    geometry: {
      assignment: string;
      version: string;
      authoritative: boolean;
      available_candidates: Array<{
        key: string;
        service: string;
        endpoint: string;
        checkpoint_step: number;
        checkpoint_sha256: string;
        runtime_mode: string;
        promotion_passed: boolean;
      }>;
    };
    spec_reader: {
      task: string;
      models: CadPipelineModelAssignment[];
      parameter_profile: string;
    };
    drawing_graph_reader?: {
      task: string;
      models: CadPipelineModelAssignment[];
      parameter_profile: string;
      contract: string;
      authority: string;
      promotion_status: string;
    };
    drawing_graph_layout_reader?: {
      task: string;
      models: CadPipelineModelAssignment[];
      parameter_profile: string;
      contract: string;
      geometry_authority: boolean;
    };
    drawing_graph_fragment_reader?: {
      task: string;
      models: CadPipelineModelAssignment[];
      parameter_profile: string;
      contract: string;
      coordinates: string;
      ownership: string;
      classic_ocr_used: boolean;
    };
    drawing_graph_evidence_verifier?: {
      task: string;
      models: CadPipelineModelAssignment[];
      parameter_profile: string;
      contract: string;
      scope: string;
      classic_ocr_used: boolean;
      geometry_authority: boolean;
      must_differ_from_reader_model: boolean;
    };
    drawing_graph_drafter?: {
      kind: string;
      version: string;
      interpretation_allowed: boolean;
      preserves_entity_ids: boolean;
      preserves_relations: boolean;
    };
    spec_drafter: {
      task: string;
      models: CadPipelineModelAssignment[];
      parameter_profile: string;
      deterministic_contract: string;
      supported_geometry: string[];
      reference_cases: string;
    };
    [key: string]: unknown;
  };
  user_extensible_via: {
    model_assignments: string;
    profiles: string[];
    description_cases: string;
    drawing_graph_cases: string;
  };
}

export interface StudioJob {
  id: string;
  kind: StudioJobKind;
  status: StudioJobStatus;
  resource: string;
  title: string | null;
  priority: number;
  position: number | null;
  eta_seconds: number | null;
  owner_sub: string | null;
  created_at: string | null;
  queued_at: string | null;
  started_at: string | null;
  finished_at: string | null;
  cancel_requested_at: string | null;
  generation_id: string | null;
  lora_run_id: string | null;
  linked_status: string | null;
  progress: GenProgress | Record<string, unknown> | null;
  error: string | null;
  can_cancel: boolean;
  can_retry?: boolean;
  meta: Record<string, unknown>;
}

export interface StudioQueueStats {
  control: {
    paused: boolean;
    drain: boolean;
    reason: string | null;
    updated_at: string | null;
    updated_by: string | null;
  };
  limits: {
    global_active: number;
    per_user_active: number;
    operator_active: number;
  };
  totals: Record<string, number>;
  active: number;
  by_resource: Record<string, Record<string, number>>;
  by_kind: Record<string, Record<string, number>>;
  avg_wait_seconds_24h: number | null;
  avg_runtime_seconds_24h: number | null;
}

export interface Workflow {
  id: string;
  key: string;
  title: string;
  description: string | null;
  category: string;
  operation: string;
  graph: Record<string, unknown>;
  inject_map: Record<string, unknown>;
  params_schema: Record<string, unknown>;
  enabled: boolean;
  is_builtin: boolean;
}

export interface GenerateInput {
  operation: Operation;
  prompt?: string;
  negative_prompt?: string;
  workflow_id?: string;
  params?: Record<string, unknown>;
  source_image_paths?: string[];
  source_document_ids?: string[];
  mask_path?: string;
  /** Attach the result to a document/case for traceability (not an image source). */
  source_document_id?: string;
  case_id?: string;
}

/** Backend errors carry either a plain string `detail` (legacy) or a typed
 * `{code, message}` object (e.g. IrPatchErrorCode — see cad_validate.py /
 * image_generation.py PATCH /ir). Extract a displayable string either way —
 * `body?.detail as string` alone is a compile-time-only cast that silently
 * stringifies an object to "[object Object]" at runtime. */
function _errorMessage(detail: unknown, fallback: string): string {
  if (typeof detail === "string" && detail) return detail;
  if (detail && typeof detail === "object") {
    const obj = detail as Record<string, unknown>;
    if (typeof obj.message === "string" && obj.message) return obj.message;
  }
  return fallback;
}

async function jsonOrThrow<T>(res: Response): Promise<T> {
  if (!res.ok) {
    let detail = `HTTP ${res.status}`;
    try {
      const body = await res.json();
      detail = _errorMessage(body?.detail, detail);
    } catch {
      /* ignore */
    }
    throw new Error(detail);
  }
  return (await res.json()) as T;
}

export async function uploadSource(
  file: File,
  kind: "source" | "mask" = "source",
): Promise<string> {
  const form = new FormData();
  form.append("file", file);
  form.append("kind", kind);
  const res = await mutFetch(`${BASE}/upload-source`, {
    method: "POST",
    body: form,
  });
  const body = await jsonOrThrow<{ path: string }>(res);
  return body.path;
}

export type ImportDxfOptions = {
  title?: string;
  caseId?: string;
  build3d?: boolean;
  method?: "cad_api" | "cad_native" | "cad_agent";
  digitizationType?: string;
};

export async function importDxf(
  file: File,
  titleOrOptions?: string | ImportDxfOptions,
): Promise<Generation & { rebuild_task_id?: string }> {
  const opts: ImportDxfOptions =
    typeof titleOrOptions === "string"
      ? { title: titleOrOptions }
      : titleOrOptions ?? {};
  const form = new FormData();
  form.append("file", file);
  if (opts.title) form.append("title", opts.title);
  if (opts.caseId) form.append("case_id", opts.caseId);
  if (opts.build3d) form.append("build_3d", "true");
  if (opts.method) form.append("method", opts.method);
  if (opts.digitizationType) form.append("digitization_type", opts.digitizationType);
  const res = await mutFetch(`${BASE}/import-dxf`, {
    method: "POST",
    body: form,
  });
  return jsonOrThrow<Generation & { rebuild_task_id?: string }>(res);
}

export async function build3dFromIr(
  generationId: string,
  opts?: { method?: "cad_api" | "cad_native" | "cad_agent"; digitization_type?: string | null },
): Promise<{ generation_id: string; rebuild_task_id: string; method: string }> {
  const res = await mutFetch(`${BASE}/${generationId}/build-3d-from-ir`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      method: opts?.method ?? "cad_api",
      digitization_type: opts?.digitization_type ?? null,
    }),
  });
  return jsonOrThrow<{
    generation_id: string;
    rebuild_task_id: string;
    method: string;
  }>(res);
}

export async function getCadTaskStatus(taskId: string): Promise<{
  task_id: string;
  status: string;
  result?: Record<string, unknown> | null;
}> {
  const res = await apiFetch(`${API}/api/tasks/${encodeURIComponent(taskId)}`);
  return jsonOrThrow<{
    task_id: string;
    status: string;
    result?: Record<string, unknown> | null;
  }>(res);
}

export async function generate(input: GenerateInput): Promise<Generation> {
  const res = await mutFetch(`${BASE}/generate`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(input),
  });
  return jsonOrThrow<Generation>(res);
}

export async function listGenerations(): Promise<Generation[]> {
  const res = await apiFetch(`${BASE}`);
  const body = await jsonOrThrow<unknown>(res);
  return unwrapList<Generation>(body);
}

export async function getVectorizerDevelopmentStatus(): Promise<VectorizerDevelopmentStatus> {
  const res = await apiFetch(`${BASE}/vectorizer-development-status`);
  return jsonOrThrow<VectorizerDevelopmentStatus>(res);
}

export async function getGeneration(id: string): Promise<Generation> {
  const res = await apiFetch(`${BASE}/${id}`);
  return jsonOrThrow<Generation>(res);
}

export async function getCadModelOutputs(
  id: string,
): Promise<CadModelOutputsResponse> {
  const res = await apiFetch(`${BASE}/${id}/cad-model-outputs`);
  return jsonOrThrow<CadModelOutputsResponse>(res);
}

export async function acceptGeneration(id: string): Promise<Generation> {
  const res = await mutFetch(`${BASE}/${id}/accept`, { method: "POST" });
  return jsonOrThrow<Generation>(res);
}

export async function updateGenerationMeta(
  id: string,
  meta: { title?: string; project?: string; object?: string },
): Promise<Generation> {
  const res = await mutFetch(`${BASE}/${id}/meta`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(meta),
  });
  return jsonOrThrow<Generation>(res);
}

export async function iterateGeneration(
  id: string,
  input: GenerateInput,
): Promise<Generation> {
  const res = await mutFetch(`${BASE}/${id}/iterate`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(input),
  });
  return jsonOrThrow<Generation>(res);
}

export async function deleteGeneration(id: string): Promise<void> {
  const res = await mutFetch(`${BASE}/${id}`, { method: "DELETE" });
  await jsonOrThrow(res);
}

export async function bulkDeleteGenerations(ids: string[]): Promise<void> {
  const res = await mutFetch(`${BASE}/bulk-delete`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ ids }),
  });
  await jsonOrThrow(res);
}

export async function clearFailedGenerations(): Promise<{ deleted: number }> {
  const res = await mutFetch(`${BASE}/clear-failed`, { method: "POST" });
  return jsonOrThrow<{ deleted: number }>(res);
}

export async function listStudioQueue(params?: {
  status?: string;
  kind?: StudioJobKind | "";
  mine?: boolean;
  limit?: number;
}): Promise<StudioJob[]> {
  const qs = new URLSearchParams();
  if (params?.status) qs.set("status", params.status);
  if (params?.kind) qs.set("kind", params.kind);
  if (params?.mine) qs.set("mine", "true");
  if (params?.limit) qs.set("limit", String(params.limit));
  const suffix = qs.toString() ? `?${qs.toString()}` : "";
  const res = await apiFetch(`${API}/api/studio/queue${suffix}`);
  const body = await jsonOrThrow<unknown>(res);
  return unwrapList<StudioJob>(body);
}

export async function getStudioQueueStats(): Promise<StudioQueueStats> {
  const res = await apiFetch(`${API}/api/studio/queue/stats`);
  return jsonOrThrow<StudioQueueStats>(res);
}

export async function setStudioQueueControl(input: {
  paused?: boolean;
  drain?: boolean;
  reason?: string | null;
}): Promise<StudioQueueStats["control"]> {
  const res = await mutFetch(`${API}/api/studio/queue/control`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(input),
  });
  return jsonOrThrow<StudioQueueStats["control"]>(res);
}

export async function getStudioJob(id: string): Promise<StudioJob> {
  const res = await apiFetch(`${API}/api/studio/jobs/${id}`);
  return jsonOrThrow<StudioJob>(res);
}

export async function cancelStudioJob(id: string): Promise<StudioJob> {
  const res = await mutFetch(`${API}/api/studio/queue/${id}/cancel`, {
    method: "POST",
  });
  return jsonOrThrow<StudioJob>(res);
}

export async function retryStudioJob(id: string): Promise<StudioJob> {
  const res = await mutFetch(`${API}/api/studio/queue/${id}/retry`, {
    method: "POST",
  });
  return jsonOrThrow<StudioJob>(res);
}

export async function setStudioJobPriority(
  id: string,
  priority: number,
): Promise<StudioJob> {
  const res = await mutFetch(`${API}/api/studio/queue/${id}/priority`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ priority }),
  });
  return jsonOrThrow<StudioJob>(res);
}

export async function bulkCancelStudioQueue(
  input: {
    resource?: string;
    owner_sub?: string;
  } = {},
): Promise<{ cancelled: number }> {
  const res = await mutFetch(`${API}/api/studio/queue/bulk-cancel`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(input),
  });
  return jsonOrThrow<{ cancelled: number }>(res);
}

export async function techDraw(
  description: string,
  view: TechDrawView = "front",
  link?: { source_document_id?: string; case_id?: string },
): Promise<Generation> {
  const res = await mutFetch(`${BASE}/techdraw`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ description, view, ...link }),
  });
  return jsonOrThrow<Generation>(res);
}

export async function promptHelp(
  description: string,
  operation: Operation,
  workflowId?: string | null,
): Promise<{ prompt: string; negative_prompt: string }> {
  const res = await mutFetch(`${BASE}/prompt-help`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      description,
      operation,
      workflow_id: workflowId || undefined,
    }),
  });
  return jsonOrThrow(res);
}

export async function listWorkflows(): Promise<Workflow[]> {
  const res = await apiFetch(`${BASE}/workflows/list`);
  const body = await jsonOrThrow<{ items: Workflow[] }>(res);
  return body.items;
}

export async function createWorkflow(wf: Partial<Workflow>): Promise<Workflow> {
  const res = await mutFetch(`${BASE}/workflows`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(wf),
  });
  return jsonOrThrow<Workflow>(res);
}

export async function duplicateWorkflow(id: string): Promise<Workflow> {
  const res = await mutFetch(`${BASE}/workflows/${id}/duplicate`, {
    method: "POST",
  });
  return jsonOrThrow<Workflow>(res);
}

export async function patchWorkflow(
  id: string,
  patch: Partial<Workflow>,
): Promise<Workflow> {
  const res = await mutFetch(`${BASE}/workflows/${id}`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(patch),
  });
  return jsonOrThrow<Workflow>(res);
}

export async function deleteWorkflow(id: string): Promise<void> {
  const res = await mutFetch(`${BASE}/workflows/${id}`, { method: "DELETE" });
  await jsonOrThrow(res);
}

import type { DiscoveredParamCandidate } from "@/lib/comfy-workflow";

export async function normalizeWorkflow(
  raw: Record<string, unknown>,
  operation?: string,
): Promise<{
  graph: Record<string, unknown>;
  inject_map: Record<string, unknown>;
  params_schema: Record<string, Record<string, unknown>>;
  candidates: DiscoveredParamCandidate[];
  used_object_info: boolean;
}> {
  const res = await mutFetch(`${BASE}/workflows/normalize`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ raw, ...(operation ? { operation } : {}) }),
  });
  return jsonOrThrow(res);
}

/** Saves this workflow's graph into ComfyUI's own userdata/workflows folder
 * so it appears in the embedded ComfyUI UI's own Workflow browser. */
export async function pushWorkflowToComfyUI(
  id: string,
): Promise<{ ok: boolean; filename: string }> {
  const res = await mutFetch(`${BASE}/workflows/${id}/push-to-comfyui`, {
    method: "POST",
  });
  return jsonOrThrow(res);
}

/** URL for the embedded live ComfyUI UI (authenticated reverse proxy — same-
 * origin as the API, so the existing session cookie carries through
 * automatically; must keep the trailing slash — ComfyUI's own frontend
 * derives its API base path from `location.pathname`). */
export const COMFYUI_PROXY_URL = `${API}/api/comfyui-proxy/`;

/** URL for the result/thumbnail/source image (served by the backend, auth via cookie). */
export function resultUrl(
  id: string,
  thumb = false,
  download = false,
): string {
  const qs = new URLSearchParams();
  if (thumb) qs.set("thumb", "true");
  if (download) qs.set("download", "true");
  const query = qs.toString();
  return `${BASE}/${id}/result${query ? `?${query}` : ""}`;
}

export function sourceUrl(
  id: string,
  index = 0,
  variant: "original" | "normalized" = "original",
  download = false,
): string {
  const qs = new URLSearchParams({ index: String(index), variant });
  if (download) qs.set("download", "true");
  return `${BASE}/${id}/source?${qs.toString()}`;
}

function filenameFromContentDisposition(header: string | null): string | null {
  if (!header) return null;
  const utf8 = header.match(/filename\*=UTF-8''([^;]+)/i);
  if (utf8?.[1]) {
    try {
      return decodeURIComponent(utf8[1]);
    } catch {
      // fall through
    }
  }
  const quoted = header.match(/filename="([^"]+)"/i);
  if (quoted?.[1]) return quoted[1];
  const bare = header.match(/filename=([^;\s]+)/i);
  return bare?.[1] ?? null;
}

/** Clean human-readable label for a generation card/button/picker.
 * Never dumps raw 2,600-character single-line Ideogram 4.6 JSON captions into
 * compact mobile cards or buttons. */
export function formatGenerationTitle(
  g: Pick<Generation, "prompt" | "operation">,
  opLabel?: string,
): string {
  const fallback = opLabel || g.operation;
  const raw = (g.prompt || "").trim();
  if (!raw) return fallback;
  if (raw.startsWith("{")) {
    try {
      const parsed = JSON.parse(raw) as Record<string, unknown>;
      const ic = parsed.instruction_caption as Record<string, unknown> | undefined;
      const hli =
        typeof ic?.high_level_instruction === "string"
          ? ic.high_level_instruction.trim()
          : "";
      if (hli) {
        const addIdx = hli.indexOf("Additional user requirement:");
        if (addIdx >= 0) {
          const extra = hli.slice(addIdx + "Additional user requirement:".length).trim();
          if (extra) return extra.length > 80 ? `${extra.slice(0, 79)}…` : extra;
        }
        const editPrefix =
          "Edit the Russian technical drawing in image 1 strictly as requested:";
        if (hli.startsWith(editPrefix)) {
          const req = hli.slice(editPrefix.length).trim();
          if (req) return req.length > 80 ? `${req.slice(0, 79)}…` : req;
        }
        return fallback;
      }
      const hld =
        typeof parsed.high_level_description === "string"
          ? parsed.high_level_description.trim()
          : "";
      if (hld) return hld.length > 80 ? `${hld.slice(0, 79)}…` : hld;
      return fallback;
    } catch {
      return fallback;
    }
  }
  const single = raw.replace(/\s+/g, " ");
  return single.length > 90 ? `${single.slice(0, 89)}…` : single;
}

async function fetchStudioBlob(
  url: string,
  fallbackFilename: string,
): Promise<{ blob: Blob; filename: string }> {
  const res = await apiFetch(url);
  if (!res.ok) {
    let detail = `${res.status}`;
    try {
      const text = await res.text();
      if (text) detail = text.slice(0, 200);
    } catch {
      // ignore body read error
    }
    throw new Error(detail);
  }
  const blob = await res.blob();
  const filename =
    filenameFromContentDisposition(res.headers.get("Content-Disposition")) ||
    fallbackFilename;
  return { blob, filename };
}

/** Authenticated download via fetch→Blob→native Gallery/Downloads or browser
 * objectURL so saving works reliably across desktop browsers, PWAs, and Android
 * Capacitor WebViews without silent link failures. */
export async function downloadStudioBlob(
  url: string,
  fallbackFilename: string,
): Promise<SaveBlobOutcome> {
  const { blob, filename } = await fetchStudioBlob(url, fallbackFilename);
  return saveBlobToDevice(blob, filename);
}

export async function downloadGenerationResult(
  id: string,
): Promise<SaveBlobOutcome> {
  return downloadStudioBlob(resultUrl(id, false, true), `studio-${id}.png`);
}

export async function downloadGenerationSource(
  id: string,
  index = 0,
): Promise<SaveBlobOutcome> {
  return downloadStudioBlob(
    sourceUrl(id, index, "original", true),
    `studio-source-${id}-${index}.png`,
  );
}

export async function downloadGenerationArtifact(
  id: string,
  kind: ArtifactKind,
  fallbackFilename?: string,
): Promise<SaveBlobOutcome> {
  return downloadStudioBlob(
    artifactUrl(id, kind),
    fallbackFilename || `studio-${id}.${kind}`,
  );
}

export async function shareGenerationResult(
  id: string,
  title?: string,
): Promise<boolean> {
  const { blob, filename } = await fetchStudioBlob(
    resultUrl(id, false, true),
    `studio-${id}.png`,
  );
  return shareBlobNative(blob, filename, title);
}

export type ArtifactKind =
  | "dxf"
  | "dwg"
  | "svg"
  | "ir"
  | "step"
  | "iges"
  | "fcstd"
  | "stl"
  | "pdf"
  | "topology";

export function artifactUrl(id: string, kind: ArtifactKind): string {
  return `${BASE}/${id}/artifact?kind=${encodeURIComponent(kind)}`;
}

/** Owner-scoped evidence bundle; available for blocked/review drafts too. */
export function diagnosticsPackageUrl(id: string): string {
  return `${BASE}/${id}/diagnostics-package`;
}

/** Incomplete, non-releasable solid produced only for visual review. */
export function solidPreviewUrl(
  id: string,
  kind: "stl" | "step" | "iges" | "topology" | "overlay" | "dxf" | "pdf" = "stl",
): string {
  return `${BASE}/${id}/solid-preview?kind=${encodeURIComponent(kind)}`;
}

export function agentStepThumbnailUrl(id: string, step: number): string {
  return `${BASE}/${id}/agent-step-thumbnail?step=${encodeURIComponent(String(step))}`;
}

export async function cancelCadAgentRun(
  id: string,
): Promise<{ ok: boolean; status?: string }> {
  const res = await mutFetch(`${BASE}/${id}/cancel`, { method: "POST" });
  return jsonOrThrow<{ ok: boolean; status?: string }>(res);
}

export function workingExportUrl(
  id: string,
  kind: "stl" | "step" | "iges" | "dxf" | "pdf",
  accepted: boolean,
): string {
  return accepted ? artifactUrl(id, kind) : solidPreviewUrl(id, kind);
}

export async function resolveDisputedLabel(
  id: string,
  payload: {
    original: string;
    action: "ignore" | "replace";
    replacement?: string | null;
  },
): Promise<{
  ok: boolean;
  rebuilt_from_spec?: boolean;
}> {
  const res = await fetch(`${BASE}/${id}/resolve-disputed-label`, {
    method: "POST",
    credentials: "include",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  if (!res.ok) {
    const err = await res.json().catch(() => ({}));
    throw new Error(err?.detail || `HTTP ${res.status}`);
  }
  return res.json();
}

// Ф3.1/3.2: per-face tessellation (content-stable face keys) for the
// interactive viewer's raycasting — see infra/cad-kernel/server.py's
// _topology_mesh for the exact shape.
export interface CadTopologyFace {
  key: string;
  body_index?: number;
  vertices: [number, number, number][];
  triangles: [number, number, number][];
}

export interface CadTopologyEdge {
  key: string;
  body_index?: number;
  polyline: [number, number, number][];
}

export interface CadTopologyBody {
  body_index: number;
  centroid: [number, number, number];
  volume_mm3: number;
  bounds_mm?: {
    x_min: number;
    x_max: number;
    y_min: number;
    y_max: number;
    z_min: number;
    z_max: number;
  } | null;
}

export interface CadTopologyMesh {
  schema: string;
  faces: CadTopologyFace[];
  edges?: CadTopologyEdge[];
  bodies?: CadTopologyBody[];
}

/** Compact measured topology descriptors shipped in kernel_report. Unlike
 * the tessellated sidecar these are cheap to list, sort and search. */
export interface KernelEdgeDescriptor {
  key: string;
  index: number;
  curve: string;
  length_mm: number;
  body_index?: number;
  diameter_mm?: number;
  center_mm?: { x: number; y: number; z: number };
  vertices: Array<{ x: number; y: number; z: number }>;
}

export interface KernelFaceDescriptor {
  key: string;
  index: number;
  surface: string;
  area_mm2: number;
  body_index?: number;
  center_of_mass_mm: { x: number; y: number; z: number };
  normal?: { x: number; y: number; z: number };
  u_axis?: { x: number; y: number; z: number };
  cylinder_diameter_mm?: number;
  cylinder_axis?: [number, number, number];
  cylinder_center_mm?: { x: number; y: number; z: number };
}

// ── CAD IR (vectorize / manual drafting) ─────────────────────────────────────

export type IrLineClass =
  "contour" | "axis" | "dim" | "hatch" | "hidden" | "thin";
export type IrWidthClass = "main" | "thin";

export interface IrPoint {
  x: number;
  y: number;
}

export type IrAssurance =
  | "observed"
  | "inferred"
  | "constraint_validated"
  | "calculation_validated"
  | "human_approved";

export interface IrSourceRegion {
  x0: number;
  y0: number;
  x1: number;
  y1: number;
}

export interface IrAlternative {
  value?: string | null;
  entity?: Record<string, unknown> | null;
  p: number;
}

export interface IrEntity {
  id: string;
  type:
    | "segment"
    | "arc"
    | "circle"
    | "polyline"
    | "text"
    | "dimension"
    | "hatch"
    | "annotation";
  line_class: IrLineClass;
  width_class: IrWidthClass;
  confidence: number;
  origin: "neural" | "vlm" | "cv" | "human" | "spec";
  assurance: IrAssurance;
  source_region?: IrSourceRegion | null;
  construction?: boolean;
  alternatives?: IrAlternative[];
  evidence?: string[];
  p1?: IrPoint;
  p2?: IrPoint;
  center?: IrPoint;
  radius?: number;
  start_angle?: number;
  end_angle?: number;
  points?: IrPoint[];
  boundary?: IrPoint[];
  holes?: IrPoint[][];
  closed?: boolean;
  position?: IrPoint;
  text?: string;
  height?: number;
  rotation?: number;
  // text: what `position` is — baseline start or baseline centre
  anchor?: "start" | "middle";
  kind?: string;
  value_mm?: number | null;
  tolerance?: string | null;
  pattern?: string;
  // annotation (C4)
  value?: string | null;
  symbol?: string | null;
  datum_refs?: string[];
  leader?: IrPoint | null;
}

export interface IrValidationIssue {
  code: string;
  severity: "error" | "warn" | "info";
  entity_ids: string[];
  message_ru: string;
  level: number;
  norm_ref?: string | null;
  rule_id?: string | null;
  fix_hint?: string | null;
}

export interface IrReviewItem {
  entity_id: string;
  reason: string;
  resolved: boolean;
}

export interface IrUnresolvedRegion {
  id: string;
  region: IrSourceRegion;
  reason:
    | "unvectorized_ink"
    | "ocr_unresolved"
    | "recognizer_disagreement"
    | "unsupported_content";
  ink_pixels: number;
  resolved: boolean;
}

export interface CadIr {
  schema_version: number;
  units: string;
  scale: number | null;
  scale_source: "manual" | "calibration" | "dpi" | "sheet_format" | null;
  source: {
    generation_id: string | null;
    image_width: number;
    image_height: number;
    kind: string;
  };
  sheet: {
    format: string | null;
    width_mm: number | null;
    height_mm: number | null;
    frame: boolean;
    title_block: Record<string, unknown>;
    frame_px?: number[] | null;
  };
  entities: IrEntity[];
  validation: {
    issues: IrValidationIssue[];
    coverage_recall: number | null;
    coverage_precision: number | null;
    vector_recall?: number | null;
    vector_precision?: number | null;
    raster_passthrough_fraction?: number;
    dxf_reopens?: boolean | null;
  };
  review: IrReviewItem[];
  unresolved_regions: IrUnresolvedRegion[];
  digitization_status: "exact_candidate" | "review_required" | "refused";
  parameters: {
    name: string;
    value: number;
    unit: "mm" | "deg" | "unitless";
    expression?: string | null;
  }[];
  constraints: {
    id: string;
    kind: string;
    refs: { entity_id: string; point: "p1" | "p2" | "center" }[];
    entity_ids: string[];
    value: number | null;
    parameter: string | null;
    tolerance: number;
    enabled: boolean;
    driven?: boolean;
  }[];
  configurations?: { name: string; values: Record<string, number> }[];
  blocks?: { name: string; base: IrPoint; entities: IrEntity[] }[];
  recognizer_used: string | null;
}

export interface IrEnvelope {
  revision: number;
  origin: string;
  summary: Record<string, unknown>;
  ir: CadIr;
}

// Ф4 нового CAD-редактора: element aliases, so a scoped sketch session
// (no whole CadIr document) can still reuse these exact shapes.
export type IrConstraint = CadIr["constraints"][number];
export type IrCadParameter = CadIr["parameters"][number];

export interface ParamProvenance {
  origin: "measured" | "stated" | "standard" | "guessed" | "propagated";
  detail: string;
  source_entity_id?: string | null;
  source_parameter?: string | null;
}

/** What the digitization checked, and what it could not. Every field here is
 * written by the backend and was, until now, computed and then shown to nobody:
 * silence about a check that did not run reads exactly like a check that
 * passed. */
export interface SpecCrossCheck {
  findings: Array<{
    code: string;
    message: string;
    severity: "error" | "warn";
    details?: Record<string, unknown>;
  }>;
  errors: number;
  measured_circles: number;
  dominant_circle_px?: number | null;
  /** "checked" | "insufficient_measurements" | "not_attempted" — the last two
   * mean the image comparison did NOT happen. */
  raster_check: string;
}

/** The reading checked against the sheet itself (verify stage): one verdict
 * per checkable element — a refuted value is NOT replaced, the measurement is
 * shown next to it for the person to decide. */
/** Ступень профиля вала, собранного по листу. */
export interface ShaftProfileStep {
  diameter_mm: number;
  length_mm: number;
  thread?: { designation?: string } | null;
}

export interface SpecVerification {
  items: Array<{
    kind: "plate_hole" | "bolt_circle" | "concentric_hole" | string;
    path: string;
    feature_id?: string | null;
    read: Record<string, number | null>;
    status: "confirmed" | "refuted" | "unmeasurable";
    measured: Record<string, number | null>;
    reason: string;
    /** Опровергнутое чтение уже исправлено по листу (согласованием). */
    adopted?: boolean;
    /** Где на нормализованном листе проверка нашла элемент, px. */
    evidence_bbox_px?: [number, number, number, number] | null;
    /** Допуски сравнения стадии: position/diameter у отверстия пластины,
     * count/pcd/diameter/phase у окружности болтов. */
    tolerance_mm?: Record<string, number>;
    /** Поля, где согласование приняло число с листа вместо прочитанного. */
    reconciled?: Record<string, { read: number; adopted: number }>;
  }>;
  /** Согласование (Ф8): принятое по листу и то, что решает человек. */
  reconciliation?: Array<{
    kind: string;
    path: string;
    feature_id?: string | null;
    field: string;
    read?: number;
    measured?: number;
    /** ``drop`` — элемент снят: на листе его нет (элемент по сечению без следа
     * секущей плоскости). */
    action: "adopt" | "ask_human" | "drop";
    value?: number;
    reason: string;
  }>;
  /** Профиль вала, собранный по листу (уступы вида + надписи), когда он
   * не совпал с прочитанным; ``steps: null`` — собрать не удалось. */
  profile_proposal?: {
    steps: ShaftProfileStep[] | null;
    reason?: string;
    total_mm?: number;
    station_error_mm?: number;
  };
  /** Пазы, которые проверка нашла на листе, а ридер не выписал, — приняты
   * по надписям листа. */
  keyway_additions?: Array<{
    step_index: number;
    axial_start_mm: number;
    length_mm: number;
    width_mm: number;
    depth_mm: number;
    reason: string;
  }>;
  /** Контур пластины собран по листу (стороны, сопряжения, отверстия) и
   * принят вместо прочитанного. */
  contour_adoption?: {
    reason: string;
    value: {
      width_mm: number;
      height_mm: number;
      holes?: Array<{ diameter_mm: number; center_x_mm: number; center_y_mm: number }>;
    };
  };
  /** Втулка по листу (разрез + вид с торца) принята вместо прочитанного. */
  sleeve_adoption?: {
    reason: string;
    value: {
      outer: ShaftProfileStep[];
      bore: ShaftProfileStep[];
      total_mm: number;
      flange: Record<string, unknown> | null;
    };
  };
  /** Профиль по листу принят вместо прочитанного целиком. */
  profile_adoption?: {
    reason: string;
    read: Array<Array<number | null>>;
    value: ShaftProfileStep[];
  };
  summary: {
    checked: number;
    confirmed: number;
    refuted: number;
    unmeasurable: number;
    reason?: string | null;
    cost_ms?: number;
  };
  notes?: string[];
}

/** Which read callouts the drawing shows, and which it does not. */
export interface SpecDimensionCheck {
  status: "ok" | "partial" | string;
  read?: number;
  placed?: number;
  unplaced?: string[];
}

/** A value that was completed rather than read, with the rule behind it. */
export interface SpecAssumption {
  path: string;
  field: string;
  value_mm: number;
  rule: string;
  /** "derived" — the sheet's own arithmetic forces it; "assumed" — a standard
   * or a placeholder supplied it. */
  origin: string;
}

/** One narrow question asked about a value the first read missed. */
export interface SpecFollowup {
  path: string;
  field: string;
  question: string;
  answer_mm?: number | null;
  accepted: boolean;
  reason: string;
}

/** Agreement between repeated reads of the same sheet. */
export interface SpecConsensus {
  passes?: number;
  usable?: number;
  agreement?: string;
  disagreements?: string[];
}

/** The solid the sheet was built from, and what it measures. */
export interface Solid3dSummary {
  built: boolean;
  build_status?: "blocked" | "built_unverified" | "verified" | string;
  complete?: boolean;
  preview?: boolean;
  excluded_geometry?: string[];
  blockers?: string[];
  warnings?: string[];
  build_gate?: { allowed?: boolean; blockers?: string[]; warnings?: string[] };
  kernel_input?: { sha256?: string; payload?: Record<string, unknown> };
  source_projection_verification?: {
    ok?: boolean;
    status?: string;
    checks?: Record<string, boolean>;
    missing_evidence?: string[];
    score?: number;
    score_components?: Record<string, number>;
    promotion_eligible?: boolean;
    revision?: number;
    approval_status?: string;
    paired_comparison?: {
      required?: boolean;
      ran?: boolean;
      ok?: boolean;
      revision?: number;
      source_path?: string | null;
      result_path?: string | null;
      issues?: string[];
      method?: string;
    };
  };
  error?: string;
  label?: string;
  paths?: Record<string, string>;
  assumptions?: string[];
  verification?: Record<string, unknown>;
  volume_mm3?: number;
  mass_kg?: number | null;
  bounds_mm?: Record<string, number>;
  feature_tree?: FeatureTreeCandidate;
  kernel_report?: {
    bounds_mm?: Record<string, unknown>;
    volume_mm3?: number;
    surface_area_mm2?: number;
    feature_operations?: Record<string, unknown>[];
    feature_results?: Record<string, unknown>[];
    warnings?: string[];
    bodies?: CadTopologyBody[];
    edges?: KernelEdgeDescriptor[];
    faces?: KernelFaceDescriptor[];
    incremental_build?: {
      schema?: string;
      strategy?:
        | "independent_body_and_operation_checkpoints"
        | "operation_checkpoints"
        | "unavailable_full_rebuild"
        | string;
      cache_enabled?: boolean;
      body_cache_enabled?: boolean;
      body_count?: number;
      cache_hit_body_indices?: number[];
      cache_miss_body_indices?: number[];
      reused_feature_indices?: number[];
      rebuilt_feature_indices?: number[];
      full_rebuild?: boolean;
      operation_checkpoints?: Array<{
        body_index: number;
        schema?: string;
        strategy?: string;
        execution_stage_order?: string[];
        checkpoint_hit_stage?: string | null;
        checkpoint_hit_id?: string | null;
        reused_feature_indices?: number[];
        rebuilt_feature_indices?: number[];
        checkpoints?: Array<{
          sequence: number;
          checkpoint_id: string;
          stage: string;
          feature_indices: number[];
          prefix_sha256: string;
          topology_signature: string;
          face_keys?: string[];
          edge_keys?: string[];
          added_face_keys?: string[];
          removed_face_keys?: string[];
          added_edge_keys?: string[];
          removed_edge_keys?: string[];
          solid_count: number;
          shell_count: number;
          face_count: number;
          edge_count: number;
          volume_mm3: number;
          brep_valid: boolean;
          manifold: boolean;
          source: "rebuilt" | "cache_hit";
        }>;
      }>;
    };
    [key: string]: unknown;
  };
  sheet?: {
    part_class?: string;
    views?: string[];
    scale?: string;
    sheet_format?: string;
    dimensions?: number;
    verification?: Record<string, unknown>;
    warnings?: string[];
    view_reasons?: Array<{
      view_index?: number;
      kind?: string;
      visible?: boolean;
      reason?: string;
    }>;
  };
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
  };
}

export interface Feature3D {
  kind: "extrude" | "hole" | "boss" | "pocket" | "fillet" | "chamfer";
  source_entity_ids: string[];
  params: Record<string, unknown>;
  param_provenance?: Record<string, ParamProvenance>;
  confidence: number;
}

export interface FeatureTreeCandidate {
  features: Feature3D[];
  score: number;
  label: string;
  missing_data: string[];
}

export interface FeatureParameterOverride {
  feature_index: number;
  depth_mm?: number;
  through?: boolean | null;
}

export interface AddedCadFeature {
  kind: "boss" | "pocket";
  profile: "circle" | "rectangle";
  center_x_mm: number;
  center_y_mm: number;
  depth_mm: number;
  diameter_mm?: number;
  width_mm?: number;
  height_mm?: number;
}

export interface AddedCadEdgeFeature {
  kind: "fillet" | "chamfer";
  edge_key: string;
  size_mm: number;
}

export type IrPatchOp =
  | { op: "resolve_region"; region_id: string }
  | { op: "confirm"; entity_id: string }
  | { op: "delete"; entity_id: string }
  | { op: "update"; entity_id: string; entity: Partial<IrEntity> }
  | { op: "add"; entity: Partial<IrEntity> }
  | { op: "set_scale"; scale: number }
  | { op: "set_sheet_format"; sheet_format: string }
  | { op: "set_title_block"; title_block: Record<string, string | number> }
  | { op: "move"; entity_id: string; dx: number; dy: number }
  | { op: "copy"; entity_id: string; dx?: number; dy?: number }
  | {
      op: "mirror";
      entity_id: string;
      mirror_p1: { x: number; y: number };
      mirror_p2: { x: number; y: number };
    }
  | {
      op: "fillet" | "chamfer";
      entity_id: string;
      entity_id_2: string;
      value: number;
    }
  | {
      op: "trim" | "extend";
      entity_id: string;
      entity_id_2: string;
      click_x: number;
      click_y: number;
    }
  | {
      op: "offset";
      entity_id: string;
      value: number;
      click_x: number;
      click_y: number;
    }
  | {
      op: "pattern_linear";
      entity_id: string;
      count: number;
      dx: number;
      dy: number;
    }
  | {
      op: "pattern_polar";
      entity_id: string;
      count: number;
      click_x: number;
      click_y: number;
      value: number;
    }
  | { op: "split"; entity_id: string; click_x: number; click_y: number }
  | { op: "join"; entity_id: string; entity_id_2: string }
  | { op: "set_construction"; entity_id: string }
  | { op: "set_configurations"; configurations: CadIr["configurations"] }
  | { op: "apply_configuration"; config_name: string }
  | { op: "define_block"; block_name: string; entity_ids: string[] }
  | {
      op: "insert_block";
      block_name: string;
      click_x: number;
      click_y: number;
      value?: number;
    }
  | { op: "delete_block"; block_name: string }
  | { op: "hatch_click"; click_x: number; click_y: number }
  | { op: "set_parameters"; parameters: CadIr["parameters"] }
  | { op: "set_constraints"; constraints: CadIr["constraints"] };

export async function getIr(id: string): Promise<IrEnvelope> {
  const res = await apiFetch(`${BASE}/${id}/ir`);
  return jsonOrThrow<IrEnvelope>(res);
}

export async function patchIr(
  id: string,
  ops: IrPatchOp[],
): Promise<IrEnvelope> {
  const res = await mutFetch(`${BASE}/${id}/ir`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ ops }),
  });
  return jsonOrThrow<IrEnvelope>(res);
}

export async function revertIr(
  id: string,
  revision: number,
): Promise<IrEnvelope> {
  const res = await mutFetch(`${BASE}/${id}/ir/revert`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ revision }),
  });
  return jsonOrThrow<IrEnvelope>(res);
}

export async function solveIr(id: string): Promise<IrEnvelope> {
  const res = await mutFetch(`${BASE}/${id}/ir/solve`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({}),
  });
  return jsonOrThrow<IrEnvelope>(res);
}

export interface ConstraintCheck {
  constraint_id: string;
  ok: boolean;
  message: string;
  entity_ids: string[];
}

export interface DofReport {
  dof: number;
  unknowns: number;
  equations: number;
  rank: number;
  state:
    | "unconstrained"
    | "under_constrained"
    | "well_constrained"
    | "over_constrained";
  redundant: boolean;
  conflict: boolean;
}

export async function evaluateConstraints(
  id: string,
): Promise<{ checks: ConstraintCheck[]; violated: number; dof?: DofReport }> {
  const res = await apiFetch(`${BASE}/${id}/ir/constraints/evaluate`);
  return jsonOrThrow<{
    checks: ConstraintCheck[];
    violated: number;
    dof?: DofReport;
  }>(res);
}

export interface ReleaseManifest {
  manifest_version: string;
  generation_id: string;
  revision: number;
  dxf_version: string;
  fully_reproducible: boolean;
  manifest_sha256: string;
  cad_ir: { sha256: string | null; reproducible: boolean };
  artifacts: Record<string, { reproducible: boolean }>;
  validation: { eskd_profile_version: string | null; issue_count: number };
  approval: { accepted_by: string | null; accepted_at: string | null };
}

export async function getReleaseManifest(id: string): Promise<ReleaseManifest> {
  const res = await apiFetch(`${BASE}/${id}/release-manifest`);
  return jsonOrThrow<ReleaseManifest>(res);
}

export function releasePackageUrl(id: string): string {
  return `${BASE}/${id}/release-package`;
}

export async function runFullCheck(id: string): Promise<IrEnvelope> {
  const res = await mutFetch(`${BASE}/${id}/ir/full-check`, { method: "POST" });
  return jsonOrThrow<IrEnvelope>(res);
}

/** Corrections to what the reader extracted, optionally rebuilding the part.
 *
 * The correction is stored beside the original read either way — the pair is
 * the training signal. With `rebuild`, the part and its sheet are built again
 * from the corrected reading; the drawing is never re-read, because reading is
 * the fallible half and a person has just done better than it. */
export async function correctSpec(
  id: string,
  correction: Record<string, unknown>,
  options: { rebuild?: boolean } = {},
): Promise<{ ok: boolean; diff: unknown; rebuild_task_id?: string | null }> {
  const res = await mutFetch(`${BASE}/${id}/spec-correction`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ ...correction, rebuild: Boolean(options.rebuild) }),
  });
  return jsonOrThrow(res);
}

export async function acceptVectorize(id: string): Promise<Generation> {
  const res = await mutFetch(`${BASE}/${id}/accept-vectorize`, {
    method: "POST",
  });
  return jsonOrThrow<Generation>(res);
}

/** Recompile the stored/corrected reading without another VLM call — a
 * plain "rebuild now" for when nothing needs correcting first (e.g. after
 * the reader itself was re-run) rather than routing through a correction
 * endpoint. */
export async function rebuildSolidInput(
  id: string,
): Promise<{ rebuild_task_id?: string | null }> {
  const res = await mutFetch(`${BASE}/${id}/solid-input/rebuild`, {
    method: "POST",
  });
  return jsonOrThrow(res);
}

export interface CadCertification {
  id?: string;
  revision: number;
  profile:
    "auto" | "mechanical" | "construction" | "electrical" | "hydraulic" | "pid";
  status: "draft" | "drafter_approved" | "certified";
  verification?: { exact_ready?: boolean; checks?: Record<string, boolean> };
  drafter_approved_by?: string | null;
  drafter_approved_at?: string | null;
  normcontrol_approved_by?: string | null;
  normcontrol_approved_at?: string | null;
  manifest_hash?: string | null;
}

export async function getCadCertification(
  id: string,
): Promise<CadCertification> {
  const res = await apiFetch(`${BASE}/${id}/certification`);
  return jsonOrThrow<CadCertification>(res);
}

export async function approveCadAsDrafter(
  id: string,
  profile: CadCertification["profile"] = "auto",
): Promise<CadCertification> {
  const res = await mutFetch(`${BASE}/${id}/certification/drafter-approve`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ profile }),
  });
  return jsonOrThrow<CadCertification>(res);
}

export async function approveCadAsNormcontroller(
  id: string,
): Promise<CadCertification> {
  const res = await mutFetch(
    `${BASE}/${id}/certification/normcontrol-approve`,
    {
      method: "POST",
    },
  );
  return jsonOrThrow<CadCertification>(res);
}

export async function getFeatureTreeCandidates(
  id: string,
): Promise<FeatureTreeCandidate[]> {
  const res = await apiFetch(`${BASE}/${id}/ir/feature-tree-candidates`);
  const body = await jsonOrThrow<{ candidates: FeatureTreeCandidate[] }>(res);
  return body.candidates;
}

export async function compileFeatureTreeCandidate(
  id: string,
  index: number,
  confirmAssumptions: boolean,
  featureOverrides: FeatureParameterOverride[],
  addedFeatures: (AddedCadFeature | AddedCadEdgeFeature)[],
): Promise<void> {
  const res = await mutFetch(
    `${BASE}/${id}/ir/feature-tree-candidates/${index}/step`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        confirm_assumptions: confirmAssumptions,
        feature_overrides: featureOverrides,
        added_features: addedFeatures,
      }),
    },
  );
  if (!res.ok) {
    let detail = `${res.status}`;
    try {
      const body = (await res.json()) as { detail?: unknown };
      detail =
        typeof body.detail === "string"
          ? body.detail
          : JSON.stringify(body.detail ?? body);
    } catch {
      // Keep the status when the proxy returned a non-JSON error.
    }
    throw new Error(detail);
  }
}

export async function createBlankSheet(input: {
  format?: "A4" | "A3" | "A2" | "A1";
  landscape?: boolean;
  title?: string;
  case_id?: string;
  with_frame?: boolean;
  designation?: string;
  company?: string;
}): Promise<Generation> {
  const res = await mutFetch(`${BASE}/blank-sheet`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(input),
  });
  return jsonOrThrow<Generation>(res);
}

export async function createBlankPart(input: {
  title?: string;
  base_kind?: "extrude" | "revolve";
  width_mm?: number;
  height_mm?: number;
  depth_mm?: number;
  diameter_mm?: number;
  length_mm?: number;
  case_id?: string;
}): Promise<Generation & { rebuild_task_id?: string }> {
  const res = await mutFetch(`${BASE}/blank-part`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(input),
  });
  return jsonOrThrow<Generation & { rebuild_task_id?: string }>(res);
}
