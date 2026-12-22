/**
 * Обращения к API раздела «Модели».
 *
 * Экран собирал их вручную в шести местах (каждый компонент со своей функцией
 * `load()` на голом fetch + csrfHeaders), и ошибки обрабатывались по-разному:
 * где alert(JSON.stringify(detail)), где эфемерная строка, где молча. Здесь
 * один способ: не-2xx превращается в ApiError с кодом и текстом от сервера,
 * а вызывающий решает, показать его тостом или встроить в разметку.
 */

import { getApiBaseUrl } from "@/lib/api-base";
import { csrfHeaders, redirectToLogin, refreshSession } from "@/lib/auth";
import type {
  AssignmentDraft,
  CatalogModel,
  KnownKind,
  ProviderInstance,
  RoutingChain,
  ModelCandidate,
  OAuthStart,
  SeppiaServerInfo,
  Slot,
  SlotSmokeResult,
  StrataAccess,
  StrataLoadPlan,
  StrataServerInfo,
  StrataSlotPlanItem,
  StrataStatus,
  ThinkingLevel,
} from "./types";

const API = getApiBaseUrl();

export const MODELS_UPDATED_EVENT = "aiw:models-updated";

export function emitModelsUpdated(): void {
  if (typeof window !== "undefined") {
    window.dispatchEvent(new CustomEvent(MODELS_UPDATED_EVENT));
  }
}

export class ApiError extends Error {
  constructor(
    readonly status: number,
    readonly detail: string,
  ) {
    super(detail || `HTTP ${status}`);
    this.name = "ApiError";
  }
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const method = (init?.method ?? "GET").toUpperCase();
  const isMutation = ["POST", "PUT", "PATCH", "DELETE"].includes(method);

  const send = () =>
    fetch(`${API}${path}`, {
      credentials: "include",
      cache: "no-store",
      ...init,
      headers: {
        "Content-Type": "application/json",
        ...(isMutation ? csrfHeaders() : {}),
        ...init?.headers,
      },
    });

  let res = await send();
  if (res.status === 401) {
    // Токен Authentik живёт час: сначала продлеваем сессию и повторяем
    // запрос, и только если продлить нечем — на вход. Раньше истёкшая
    // сессия выглядела как «Не удалось сохранить настройки».
    if (await refreshSession()) res = await send();
    if (res.status === 401) redirectToLogin();
  }

  if (!res.ok) {
    // detail сервера бывает и строкой, и объектом — до сих пор его показывали
    // через JSON.stringify целиком, вместе с фигурными скобками.
    let detail = `${res.status} ${res.statusText}`;
    try {
      const body = await res.json();
      const d = body?.detail ?? body;
      if (typeof d === "string") detail = d;
      else if (Array.isArray(d) && d.every((e) => typeof e?.msg === "string")) {
        // 422 от pydantic: [{loc, msg, type}] — показываем только тексты.
        detail = d
          .map((e) => String(e.msg).replace(/^Value error, /, ""))
          .join("; ");
      } else detail = d?.message ?? JSON.stringify(d);
    } catch {
      /* тело не JSON — оставляем статус */
    }
    throw new ApiError(res.status, detail);
  }

  if (res.status === 204) return undefined as T;
  return (await res.json()) as T;
}

// ── Провайдеры (узлы) ────────────────────────────────────────────────────────

export const listProviders = () =>
  request<{ instances: ProviderInstance[]; known_kinds: KnownKind[] }>(
    "/api/providers",
  );

export const createProvider = async (body: {
  kind: string;
  name: string;
  base_url?: string | null;
  enabled?: boolean;
  is_local?: boolean;
  api_key?: string;
  extra?: Record<string, unknown>;
}) => {
  const res = await request<ProviderInstance>("/api/providers", {
    method: "POST",
    body: JSON.stringify(body),
  });
  emitModelsUpdated();
  return res;
};

export const updateProvider = async (
  id: string,
  body: Partial<{
    name: string;
    base_url: string | null;
    enabled: boolean;
    is_local: boolean;
    api_key: string;
    extra: Record<string, unknown>;
  }>,
) => {
  const res = await request<ProviderInstance>(`/api/providers/${id}`, {
    method: "PUT",
    body: JSON.stringify(body),
  });
  emitModelsUpdated();
  return res;
};

export const deleteProvider = async (id: string) => {
  const res = await request<{ ok: boolean }>(`/api/providers/${id}`, {
    method: "DELETE",
  });
  emitModelsUpdated();
  return res;
};

export const testProvider = (id: string) =>
  request<{ ok: boolean; error?: string | null; model_count?: number }>(
    `/api/providers/${id}/test`,
    { method: "POST" },
  );

export const refreshProviderModels = async (id: string) => {
  const res = await request<{ added: string[]; count: number }>(
    `/api/providers/${id}/refresh-models`,
    { method: "POST" },
  );
  emitModelsUpdated();
  return res;
};

// ── Каталог и маршруты ───────────────────────────────────────────────────────

export const listCatalogModels = (opts?: { includeDisabled?: boolean }) =>
  request<CatalogModel[]>(
    `/api/providers/models?include_disabled=${opts?.includeDisabled ? "true" : "false"}`,
  );

export const routingHealth = () =>
  request<RoutingChain[]>("/api/providers/routing-health");

export const pruneRouting = () =>
  request<{ pruned: string[]; skipped_head: string[]; failed: string[] }>(
    "/api/providers/routing-health/prune",
    { method: "POST" },
  );

// ── Слоты и назначения ───────────────────────────────────────────────────────

export const listSlots = () =>
  request<{ slots: Slot[] }>("/api/providers/slots");

export const getAssignmentDraft = () =>
  request<AssignmentDraft>("/api/providers/assignment-draft");

export const validateAssignmentDraft = (slots: Record<string, string | null>) =>
  request<AssignmentDraft>("/api/providers/assignment-draft/validate", {
    method: "POST",
    body: JSON.stringify({ slots }),
  });

export const applyAssignmentDraft = (
  slots: Record<string, string | null>,
  confirmWarnings = false,
) =>
  request<AssignmentDraft>("/api/providers/assignment-draft/apply", {
    method: "POST",
    body: JSON.stringify({ slots, confirm_warnings: confirmWarnings }),
  });

export const rollbackAssignment = (revisionId: string) =>
  request<AssignmentDraft>(
    `/api/providers/assignments/${revisionId}/rollback`,
    {
      method: "POST",
    },
  );

export const setSlotThinking = (
  slot: string,
  body: { enabled: boolean | null; level?: ThinkingLevel | null },
) =>
  request<Slot>(`/api/providers/slots/${slot}/thinking`, {
    method: "PATCH",
    body: JSON.stringify(body),
  });

export const setSlotLoop = async (slot: string, enabled: boolean | null) => {
  const res = await request<{
    ok: boolean;
    slot: string;
    loop_enabled: boolean | null;
    restart_required?: boolean;
  }>(`/api/providers/slots/${encodeURIComponent(slot)}/loop`, {
    method: "PATCH",
    body: JSON.stringify({ enabled }),
  });
  emitModelsUpdated();
  return res;
};

export const setSlotAllowCloud = (slot: string, allowed: boolean) =>
  request<{ ok: boolean; slot: string; cloud_allowed: boolean }>(
    `/api/providers/slots/${slot}/allow-cloud`,
    { method: "PATCH", body: JSON.stringify({ allowed }) },
  );

/**
 * Пробный вызов. `dry_run` проверяет пару слот/модель без обращения к
 * провайдеру, поэтому годится как предпросмотр черновика; без него делается
 * один настоящий запрос — у облака это стоит денег.
 */
export const smokeSlot = (
  slot: string,
  body: {
    model?: string | null;
    thinking?: boolean | null;
    thinking_level?: ThinkingLevel | null;
    dry_run?: boolean;
  } = {},
) =>
  request<SlotSmokeResult>(`/api/providers/slots/${slot}/smoke`, {
    method: "POST",
    body: JSON.stringify({ dry_run: true, ...body }),
  });

export const setModelPreferredInstance = (
  modelKey: string,
  instance: string | null,
) =>
  request<CatalogModel>(
    `/api/providers/models/${modelKey}/preferred-instance`,
    {
      method: "PATCH",
      body: JSON.stringify({ preferred_instance: instance }),
    },
  );

export const setModelThinking = (
  modelKey: string,
  body: { enabled: boolean; level?: ThinkingLevel | null },
) =>
  request<CatalogModel>(`/api/providers/models/${modelKey}/thinking`, {
    method: "PATCH",
    body: JSON.stringify(body),
  });

export const setModelLoop = async (modelKey: string, enabled: boolean) => {
  const res = await request<{
    ok: boolean;
    model: string;
    loop_enabled: boolean;
    restart_required?: boolean;
  }>(`/api/providers/models/${encodeURIComponent(modelKey)}/loop`, {
    method: "PATCH",
    body: JSON.stringify({ enabled }),
  });
  emitModelsUpdated();
  return res;
};

/** Кандидаты для слота с вердиктом пригодности, посчитанным сервером. */
export const listSlotCandidates = (slot: string) =>
  request<ModelCandidate[]>(`/api/providers/slots/${slot}/candidates`);

/**
 * Живая проба возможностей модели.
 *
 * Каталог заполняется автоматически и ошибается в обе стороны: на стенде одна
 * модель числилась без зрения и читала чертёж, другая объявлена пригодной и не
 * держала строгую схему. `null` в ответе — «не установили» (сетевой сбой), а не
 * «не умеет».
 */
export const verifyModel = (modelKey: string) =>
  request<{
    model_key: string;
    vision: boolean | null;
    structured_output: boolean | null;
    multi_image: boolean | null;
    checked_at: string;
    details: Record<string, string>;
  }>(`/api/providers/models/${modelKey}/verify`, { method: "POST" });

// ── Strata ───────────────────────────────────────────────────────────────────

export const strataStatus = () =>
  request<StrataStatus>("/api/local-models/strata/status");

export const strataRefreshCatalog = async () => {
  const res = await request<{
    changed: boolean;
    added: number;
    updated: number;
    retired: number;
    added_families?: string[];
    total_families?: number;
    total_variants?: number;
    status: StrataStatus["catalog"];
  }>("/api/local-models/strata/catalog/refresh", { method: "POST" });
  emitModelsUpdated();
  return res;
};

export const strataSlotPlan = () =>
  request<StrataSlotPlanItem[]>("/api/local-models/strata/slot-plan");

export const strataSwitch = (body: {
  target: "strata" | "ollama";
  move_slots?: string[] | null;
  restore_slots?: boolean;
}) =>
  request<{
    ok: boolean;
    moved: string[];
    restored: string[];
    ollama_unloaded: string[];
    status: StrataStatus;
  }>("/api/local-models/strata/switch", {
    method: "POST",
    body: JSON.stringify(body),
  });

export const strataConfig = async (body: {
  model: string;
  context: number;
  vision: boolean;
  loop?: boolean;
  reset_recommended?: boolean;
  temperature?: number;
  top_p?: number;
  top_k?: number;
  min_p?: number;
  thinking_enabled?: boolean;
  thinking_level?: string;
  thinking_budget?: number;
  vision_device?: "gpu" | "cpu" | "auto" | "dynamic" | "resident";
  vram_reserve_gb?: number;
  kv_type?: "f16" | "q8" | "q4" | string;
  drafting?: string;
  parallel?: number;
}) => {
  const res = await request<{
    ok: boolean;
    restarted: boolean;
    moved: string[];
    status: StrataStatus;
  }>("/api/local-models/strata/config", {
    method: "PUT",
    body: JSON.stringify(body),
  });
  emitModelsUpdated();
  return res;
};

/** Скачать модель рядом с работающей Strata (видеокарта остаётся у того, у кого была). */
export const strataInstall = (body: {
  id: string;
  context?: number;
  vision?: boolean;
  loop?: boolean;
  storage?: "primary" | "extra";
}) =>
  request<{
    ok: boolean;
    id: string;
    recommended_applied?: import("./types").StrataRecommendedSettings;
    status: StrataStatus;
  }>("/api/local-models/strata/install", {
    method: "POST",
    body: JSON.stringify(body),
  });

export const strataStopInstall = () =>
  request<{ ok: boolean; status: StrataStatus }>(
    "/api/local-models/strata/install",
    { method: "DELETE" },
  );

export const strataUpdateModel = (id: string) =>
  request<{ ok: boolean; id: string; status: StrataStatus }>(
    "/api/local-models/strata/update-model",
    { method: "POST", body: JSON.stringify({ id }) },
  );

export const strataUpdateAllModels = (onlyOutdated = false) =>
  request<{
    ok: boolean;
    bulk_update: StrataStatus["bulk_update"];
    status: StrataStatus;
  }>("/api/local-models/strata/update-all-models", {
    method: "POST",
    body: JSON.stringify({ only_outdated: onlyOutdated }),
  });

export const strataCancelUpdateAllModels = () =>
  request<{
    ok: boolean;
    bulk_update: StrataStatus["bulk_update"];
    status: StrataStatus;
  }>("/api/local-models/strata/update-all-models", { method: "DELETE" });

export const strataLoadPlan = (id: string) =>
  request<StrataLoadPlan>(
    `/api/local-models/strata/load-plan?id=${encodeURIComponent(id)}`,
  );

/** Загрузить в Strata другую скачанную модель (старая выгружается). */
export const strataLoad = (id: string) =>
  request<{
    ok: boolean;
    moved: string[];
    restarted: boolean;
    setup_pass: boolean;
    recommended_applied?: import("./types").StrataRecommendedSettings;
    status: StrataStatus;
  }>("/api/local-models/strata/load", {
    method: "POST",
    body: JSON.stringify({ id }),
  });

export const strataRuntime = (body: {
  idle_unload_s?: number;
  free_comfyui?: boolean;
  parallel?: number;
  conversation_cache_mib?: number;
  ram_reserve_gb?: number;
  prompt_cache_spread?: boolean;
  agent_cache_optimize?: boolean;
  qwen4_effort?: "off" | "low" | "high" | "xhigh";
  qwen4_mtp_mode?: "auto" | "on" | "off";
  qwen4_loop?: boolean;
  ling32_mtp_mode?: "auto" | "on" | "off";
  ling32_turbo_ssd?: boolean;
  ling32_vision_device?: "auto" | "gpu" | "cpu";
  ling32_vision_max_pixels?: number;
  ling32_thinking?: "on" | "off";
  auto_refresh_catalog?: boolean;
  auto_update_engines?: boolean;
  auto_update_model_files?: boolean;
}) =>
  request<{
    ok: boolean;
    restarted: boolean;
    setup_pass?: boolean;
    status: StrataStatus;
  }>("/api/local-models/strata/runtime", {
    method: "PUT",
    body: JSON.stringify(body),
  });

export const strataCheckUpdate = () =>
  request<StrataServerInfo>("/api/local-models/strata/update?refresh=true");

export const strataUpdate = (body?: {
  from_source?: boolean;
  prefer_prebuilt?: boolean;
  archs?: string;
}) =>
  request<{ ok: boolean; status: StrataStatus }>(
    "/api/local-models/strata/update",
    {
      method: "POST",
      ...(body ? { body: JSON.stringify(body) } : {}),
    },
  );

export const strataRetryApply = () =>
  request<{ ok: boolean; status: StrataStatus }>(
    "/api/local-models/strata/update/retry",
    { method: "POST" },
  );

export const strataDismissJob = () =>
  request<{ ok: boolean; status: StrataStatus }>(
    "/api/local-models/strata/update/job",
    { method: "DELETE" },
  );

export const strataInstallServer = (body?: {
  from_source?: boolean;
  archs?: string;
}) =>
  request<{ ok: boolean; status: StrataStatus }>(
    "/api/local-models/strata/server",
    {
      method: "POST",
      ...(body ? { body: JSON.stringify(body) } : {}),
    },
  );

export const strataUninstall = (wipeModels: boolean) =>
  request<{
    ok: boolean;
    restored: string[];
    removed_images: string[];
    freed_gb: number;
    status: StrataStatus;
  }>(`/api/local-models/strata/server?wipe_models=${wipeModels}`, {
    method: "DELETE",
  });

export const strataAccess = () =>
  request<StrataAccess>("/api/local-models/strata/access");

export const strataDeleteQuant = (model: string) =>
  request<{ ok: boolean; freed_gb: number; status: StrataStatus }>(
    `/api/local-models/strata/quants/${encodeURIComponent(model)}`,
    { method: "DELETE" },
  );

export const strataCleanupPartial = (model: string) =>
  request<{ ok: boolean; freed_gb: number; status: StrataStatus }>(
    `/api/local-models/strata/quants/${encodeURIComponent(model)}/partial`,
    { method: "DELETE" },
  );

export const strataMoveQuantDisk = (
  model: string,
  target_disk: "primary" | "extra",
) =>
  request<{
    ok: boolean;
    moved_gb: number;
    storage_disk: "primary" | "extra";
    status: StrataStatus;
  }>(`/api/local-models/strata/quants/${encodeURIComponent(model)}/move-disk`, {
    method: "POST",
    body: JSON.stringify({ target_disk }),
  });

export const mayaCheckUpdate = () =>
  request<import("./types").MayaServerInfo>(
    "/api/local-models/strata/maya/update?refresh=true",
  );

export const mayaInstallServer = (archs?: string) =>
  request<{ ok: boolean; status: StrataStatus }>(
    "/api/local-models/strata/maya/server",
    { method: "POST", body: JSON.stringify(archs ? { archs } : {}) },
  );

export const mayaUpdate = (
  opts?: string | { archs?: string; force?: boolean },
) => {
  const payload =
    typeof opts === "string"
      ? opts
        ? { archs: opts }
        : {}
      : opts
        ? {
            ...(opts.archs ? { archs: opts.archs } : {}),
            ...(opts.force ? { force: true } : {}),
          }
        : {};
  return request<{ ok: boolean; status: StrataStatus }>(
    "/api/local-models/strata/maya/update",
    { method: "POST", body: JSON.stringify(payload) },
  );
};

export const mayaRetryApply = () =>
  request<{ ok: boolean; status: StrataStatus }>(
    "/api/local-models/strata/maya/update/retry",
    { method: "POST" },
  );

export const mayaDismissJob = () =>
  request<{ ok: boolean; status: StrataStatus }>(
    "/api/local-models/strata/maya/update/job",
    { method: "DELETE" },
  );

export const mayaUninstall = (wipeModels: boolean) =>
  request<{
    ok: boolean;
    restored: string[];
    removed_images: string[];
    freed_gb: number;
    status: StrataStatus;
  }>(`/api/local-models/strata/maya/server?wipe_models=${wipeModels}`, {
    method: "DELETE",
  });

// ── Seppia (sfumato-ai/seppia) ───────────────────────────────────────────────

export const seppiaCheckUpdate = () =>
  request<SeppiaServerInfo>(
    "/api/local-models/strata/seppia/update?refresh=true",
  );

export const seppiaInstallServer = (opts?: {
  fromSource?: boolean;
  archs?: string;
}) =>
  request<{ ok: boolean; status: StrataStatus }>(
    "/api/local-models/strata/seppia/server",
    {
      method: "POST",
      body: JSON.stringify({
        from_source: Boolean(opts?.fromSource),
        ...(opts?.archs ? { archs: opts.archs } : {}),
      }),
    },
  );

export const seppiaUpdate = (opts?: {
  fromSource?: boolean;
  archs?: string;
  force?: boolean;
}) =>
  request<{ ok: boolean; status: StrataStatus }>(
    "/api/local-models/strata/seppia/update",
    {
      method: "POST",
      body: JSON.stringify({
        from_source: Boolean(opts?.fromSource),
        ...(opts?.archs ? { archs: opts.archs } : {}),
        ...(opts?.force ? { force: true } : {}),
      }),
    },
  );

export const seppiaRetryApply = () =>
  request<{ ok: boolean; status: StrataStatus }>(
    "/api/local-models/strata/seppia/update/retry",
    { method: "POST" },
  );

export const seppiaDismissJob = () =>
  request<{ ok: boolean; status: StrataStatus }>(
    "/api/local-models/strata/seppia/update/job",
    { method: "DELETE" },
  );

export const seppiaUninstall = (wipeModels: boolean) =>
  request<{
    ok: boolean;
    restored: string[];
    removed_images: string[];
    freed_gb: number;
    status: StrataStatus;
  }>(`/api/local-models/strata/seppia/server?wipe_models=${wipeModels}`, {
    method: "DELETE",
  });

// ── Вход через сайт провайдера (OAuth) ──────────────────────────────────────

export const oauthStart = (
  instanceId: string,
  body: { origin: string; region?: string },
) =>
  request<OAuthStart>(`/api/providers/${instanceId}/oauth/start`, {
    method: "POST",
    body: JSON.stringify(body),
  });

export const oauthPoll = (flowId: string) =>
  request<{
    status: "pending" | "success" | "error";
    message?: string | null;
    instance?: ProviderInstance;
  }>(`/api/providers/oauth/flows/${flowId}/poll`, { method: "POST" });

export const oauthLogout = (instanceId: string) =>
  request<ProviderInstance>(`/api/providers/${instanceId}/oauth/logout`, {
    method: "POST",
  });
