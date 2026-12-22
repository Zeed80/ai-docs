/**
 * Зеркало Pydantic-схем из backend/app/api/providers_api.py.
 *
 * Держим отдельно от компонентов: типы нужны и экрану назначений, и каталогу,
 * и инфраструктуре, а раньше они жили внутри одного файла на 3647 строк и
 * потому не переиспользовались.
 */

export type Modality =
  "text" | "vision" | "audio" | "embedding" | "rerank" | "tool_calling";

export type Availability = "available" | "missing" | "unknown";

export type ThinkingLevel = "low" | "medium" | "high" | "max" | "xhigh";

/** Тройственный выбор рассуждения в интерфейсе; null = как у модели. */
export type ThinkingChoice = "auto" | "on" | "off";

export type ApiKeyState = "unset" | "set" | "corrupt";

export interface ProviderInstance {
  id: string;
  kind: string;
  name: string;
  base_url: string | null;
  default_base_url: string;
  enabled: boolean;
  is_local: boolean;
  api_key_set: boolean;
  api_key_mask: string;
  /** Испорченный ключ раньше был неотличим от отсутствующего. */
  api_key_state?: ApiKeyState;
  extra: Record<string, unknown>;
  last_check_at: string | null;
  last_check_ok: boolean | null;
  last_error: string | null;
  /** "oauth" — узел вошёл через сайт провайдера вместо ключа. */
  auth_mode?: "api_key" | "oauth";
  /** Что можно показать о входе (никогда не токены). */
  oauth?: ProviderOAuthInfo;
}

export interface ProviderOAuthInfo {
  account?: string | null;
  /** Unix-время окончания токена (секунды); обновляется сервером сам. */
  expires_at?: number | null;
  region?: string | null;
  refreshable?: boolean;
}

/** Провайдер умеет вход через свой сайт. */
export interface ProviderOAuthKind {
  label: string;
  note: string;
  /** "redirect" — уход на сайт и возврат (OpenRouter); "device" — код на сайте. */
  flow: "redirect" | "device";
  regions: string[];
}

export interface KnownKind {
  kind: string;
  is_local: boolean;
  default_base_url: string;
  requires_api_key: boolean;
  oauth?: ProviderOAuthKind | null;
}

export interface OAuthStart {
  flow_id: string;
  type: "redirect" | "device";
  authorize_url?: string;
  verification_uri?: string;
  user_code?: string;
  expires_at?: number;
  interval?: number;
}

export interface CatalogModel {
  key: string;
  provider: string;
  provider_model: string;
  status: string;
  modalities: Modality[];
  local_only: boolean;
  thinking_supported: boolean;
  thinking_enabled: boolean;
  thinking_levels: ThinkingLevel[];
  thinking_level_default: ThinkingLevel | null;
  loop_supported?: boolean;
  loop_enabled?: boolean;
  preferred_instance: string | null;
  quality_score: number;
  speed_score: number;
  vram_gb_estimate: number | null;
  availability: Availability;
  /** Ниже — поля, которые лежали в схеме модели и не доходили до интерфейса. */
  max_context_tokens: number | null;
  supports_tool_calling: boolean;
  supports_structured_output: boolean;
  cost_per_1k_input: number | null;
  cost_per_1k_output: number | null;
  notes: string | null;
}

export interface Slot {
  slot: string;
  group: string;
  label: string;
  hint: string;
  model: string | null;
  current_model: string | null;
  /** Действующая политика: запрещено ли облако прямо сейчас. */
  local_only: boolean;
  /** Слот локален по умолчанию, но его можно открыть облаку. */
  cloud_optionable: boolean;
  cloud_allowed: boolean;
  /** Наружу уходит само содержимое документов, а не производная от него. */
  document_content?: boolean;
  required_modality: Modality | null;
  thinking_supported_by_slot: boolean;
  thinking_supported_by_model: boolean;
  thinking_model_default: boolean | null;
  thinking_override: boolean | null;
  thinking_effective: boolean | null;
  /** slot | model | unsupported — откуда взялось действующее значение. */
  thinking_source: string;
  thinking_disable_supported: boolean;
  thinking_warning: string | null;
  thinking_levels: ThinkingLevel[];
  thinking_level_override: ThinkingLevel | null;
  thinking_level_effective: ThinkingLevel | null;
  loop_supported_by_model?: boolean;
  loop_model_default?: boolean;
  loop_override?: boolean | null;
  loop_effective?: boolean;
  /** Слот, без которого конвейер работает: его можно выключить целиком. */
  optional?: boolean;
  /** Оператор выключил слот — стадия не выполняется. */
  disabled?: boolean;
}

export interface AssignmentDiffItem {
  slot: string;
  old_model: string | null;
  new_model: string | null;
  affected: string[];
}

export interface AssignmentIssue {
  slot: string;
  code: string;
  message: string;
}

export interface AssignmentDraft {
  slots: Slot[];
  diff: AssignmentDiffItem[];
  warnings: AssignmentIssue[];
  errors: AssignmentIssue[];
  revision_id?: string | null;
}

export interface RoutingChainEntry {
  key: string;
  provider: string;
  provider_model: string;
  availability: Availability;
}

export interface RoutingChain {
  task: string;
  models: RoutingChainEntry[];
  dead: number;
}

export interface SlotSmokeResult {
  ok: boolean;
  slot: string;
  model: string | null;
  dry_run: boolean;
  latency_ms?: number | null;
  error?: string | null;
  detail?: string | null;
}

/** Почему модель не стоит назначать на слот — и чем это чинится. */
export interface CandidateReason {
  code: string;
  message: string;
  fix_action:
    | "open_cloud_provider"
    | "enable_node"
    | "pull_model"
    | "verify_model"
    | "none";
  fix_target: string | null;
}

/**
 * Модель-кандидат с готовым вердиктом сервера.
 *
 * Раньше интерфейс считал пригодность сам, повторяя серверные правила на
 * TypeScript, и копии уже расходились.
 */
export interface ModelCandidate extends CatalogModel {
  node: string | null;
  capabilities_unknown: boolean;
  eligibility: "ok" | "needs_action" | "unsuitable" | "forbidden";
  reasons: CandidateReason[];
}

// ── Состояние локальных серверов и видеопамяти ───────────────────────────────
// Приходит из /api/local-models/status. Жило внутри монолита экрана моделей,
// из-за чего вкладки нельзя было разнести по файлам.

export interface ProviderStatus {
  running: boolean;
  url?: string;
  models?: string[];
  model_loaded?: string | null;
  model_count?: number;
  error?: string;
  gpu_memory_utilization?: number;
  max_model_len?: number;
  dtype?: string;
}

export interface VramAllocation {
  vram_used_gb: number;
  vram_limit_gb: number | null;
  running: boolean;
  models: { name: string; vram_gb: number }[];
}

export interface AllStatus {
  providers: {
    ollama: ProviderStatus;
    llamacpp: ProviderStatus;
    vllm: ProviderStatus;
  };
  gpu: {
    total_gb: number;
    used_gb: number;
    free_gb: number;
    driver_version?: string;
  } | null;
  vram_allocations: Record<string, VramAllocation>;
  total_vram_gb: number;
}

/** Вкладки раздела «Модели». */
export type ModelsTab =
  "assignment" | "overview" | "library" | "parameters" | "gpu";

// ── Библиотека моделей ───────────────────────────────────────────────────────

export type LocalProviderKind = "ollama" | "llamacpp" | "vllm";

/** Откуда берётся список: локальный каталог или внешний реестр. */
export type ModelSource = "local" | "huggingface" | "modelscope";

export interface RepoFile {
  filename?: string;
  rfilename?: string;
  size_human?: string;
  quant?: string;
  is_split?: boolean;
}

/** Запись библиотеки: и локальная модель, и найденная в реестре. */
export interface ModelItem {
  name?: string;
  repo_id?: string;
  model_name?: string;
  author?: string;
  path?: string;
  size_bytes?: number;
  size_human?: string;
  format?: string;
  active?: boolean;
  downloads?: number;
  likes?: number;
  stars?: number;
  tags?: string[];
  gated?: boolean;
  source?: string;
  vram_gb_estimate?: number;
  storage_disk?: StorageDiskId | null;
}

export type StorageDiskId = "primary" | "extra";

export interface StorageDiskInfo {
  id: StorageDiskId;
  label: string;
  mount: string;
  total_gb: number | null;
  free_gb: number | null;
  used_gb: number | null;
  available: boolean;
  reason: string | null;
}

// ── Strata (GPU-рантайм, переключаемый против GPU-Ollama) ───────────────────

export type GpuOwner = "ollama" | "strata";

export type StrataPhase =
  "not_created" | "stopped" | "installing" | "loading" | "ready" | "unloaded";

export type StrataEngine = "strata" | "maya" | "seppia";

export type StrataRamMode =
  | "auto"
  | "off"
  | "resident"
  | "mmap"
  | "budget"
  | "own"
  | "mem_total"
  | "shape"
  | "maya"
  | "seppia";

export interface StrataRecommendedSettings {
  context: number;
  vision: boolean;
  loop: boolean;
  parallel?: number;
  engine?: StrataEngine;
  recommended?: boolean;
  sampling?: {
    temperature?: number;
    top_p?: number;
    top_k?: number | null;
    min_p?: number | null;
  };
  thinking_enabled?: boolean;
  thinking_level?: string | null;
  thinking_levels?: string[];
  thinking_budget?: number | null;
  vision_device?: "gpu" | "cpu" | "auto" | "dynamic" | "resident" | null;
  vram_reserve_gb?: number | null;
  kv_type?: "f16" | "q8" | "q4" | string | null;
  drafting?: string | null;
  runtime?: Record<string, unknown>;
}

export interface StrataQuant {
  /** Имя варианта у setup Strata: «IQ3_S», «qwen36-UD-Q4_K_XL». */
  id: string;
  family: string;
  engine?: StrataEngine;
  model: string;
  label: string;
  model_group?: string | null;
  quant_source?: string | null;
  download_gb: number | null;
  disk_need_gb: number | null;
  experts_gb: number | null;
  ram_gb: number | null;
  installed: boolean;
  storage_disk?: StorageDiskId | null;
  size_on_disk_gb: number | null;
  partial_on_disk_gb?: number | null;
  supports_vision?: boolean;
  supports_loop?: boolean;
  context_choices?: number[];
  low_ram_mode: boolean;
  ram_mode: StrataRamMode | null;
  fits_ram: boolean | null;
  catalog_key: string | null;
  origin: "official" | "retired" | "bundled" | "orphan";
  upstream_present: boolean;
  supported: boolean;
  unsupported_reason: string | null;
  downloadable: boolean;
  loadable: boolean;
  deletable: boolean;
  download_blocker: string | null;
  load_blocker: string | null;
  delete_blocker: string | null;
  /** Strata, начиная с которой setup знает это семейство (Qwen3.6 — 0.1.45). */
  min_version: string | null;
  installed_settings: {
    context: number | null;
    vision: boolean | null;
    loop?: boolean | null;
    sampling?: {
      temperature?: number;
      top_p?: number;
      top_k?: number | null;
      min_p?: number | null;
    };
    thinking_enabled?: boolean;
    thinking_level?: string | null;
    thinking_levels?: string[];
    thinking_budget?: number | null;
    vision_device?: "gpu" | "cpu" | "auto" | "dynamic" | "resident" | null;
    vision_device_choices?: string[];
    vram_reserve_gb?: number | null;
    supports_vram_reserve?: boolean;
    kv_type?: "f16" | "q8" | "q4" | string | null;
    kv_type_choices?: string[] | null;
    supports_kv_type?: boolean;
    drafting?: string | null;
    drafting_choices?: string[];
    parallel?: number | null;
    parallel_choices?: number[] | null;
    parallel_max?: number | null;
    supports_min_p?: boolean;
  } | null;
  recommended_settings?: StrataRecommendedSettings | null;
  file_update_available?: boolean;
  file_update_reason?: string | null;
}

export interface StrataFamily {
  family: string;
  title: string;
  about: string;
  catalog_key: string;
  engine?: StrataEngine;
  supports_vision?: boolean;
  supports_loop?: boolean;
}

export interface StrataRamPlan {
  reserve_gb: number;
  limit_gb: number | null;
  low_ram: string;
  resident_budget_gib: number | null;
  mode: StrataRamMode;
  fits: boolean;
}

export interface StrataRelease {
  version?: string;
  tag?: string;
  commit?: string;
  published_at?: string | null;
  name?: string;
  notes?: string;
  url?: string | null;
  error?: string;
  checked_at?: number;
  supported?: boolean | null;
  /** Newest version with a ready image for this card (may be older than `version`). */
  image_version?: string | null;
  /** Newest version published as a ready Docker image in GHCR (may be older than `version`). */
  published_version?: string | null;
  /** How image_version is obtained: published image, or built from the release's engine package. */
  install_method?: "pull" | "build" | "prebuilt";
  prebuilt_asset?: string | null;
  flavor?: string;
}

export interface StrataBuildJob {
  stage: "building" | "built" | "failed" | "apply_failed";
  version: string | null;
  commit: string | null;
  image: string | null;
  then: "apply" | "create" | null;
  /** pull: published image; build: signed feed package; source: CUDA source compile; prebuilt: verified release archive. */
  method?: "pull" | "build" | "source" | "prebuilt";
  archs?: string | null;
  started_at: string | null;
  exit_code: number | null;
  error: string | null;
  log_tail: string[];
}

export interface StrataServerInfo {
  current: {
    version: string | null;
    commit: string | null;
    image: string;
    image_id: string;
    build_method?: "pull" | "build" | "source" | null;
    archs?: string | null;
  } | null;
  latest: StrataRelease;
  update_available: boolean;
  /** A newer release the panel cannot run yet (why), instead of offering it. */
  update_blocked?: string | null;
  source_build_available?: boolean;
  default_archs?: string;
  job: StrataBuildJob | null;
  error?: string;
}

export interface StrataInstaller {
  variant: string | null;
  engine?: StrataEngine;
  stage: "downloading" | "failed";
  substage?: "downloading" | "verifying" | "configuring" | null;
  exit_code?: number | null;
  size_on_disk_gb?: number | null;
  disk_need_gb?: number | null;
  progress_pct?: number | null;
  speed_mb_s?: number | null;
  eta_s?: number | null;
  log_tail: string[];
}

export interface MayaServerInfo extends StrataServerInfo {
  installed?: boolean;
  container_state?: string | null;
  cuda_archs?: string;
  missing_engines?: string[];
  rebuild_needed?: boolean;
}

export interface SeppiaServerInfo {
  installed?: boolean;
  container_state?: string | null;
  current: {
    version: string | null;
    commit: string | null;
    build_method?: "prebuilt" | "source" | "pull" | "build" | null;
    archs?: string | null;
    image: string;
    image_id: string;
    created?: string | null;
  } | null;
  latest: StrataRelease;
  update_available: boolean;
  update_blocked?: string | null;
  job: StrataBuildJob | null;
  cuda_archs?: string;
  default_archs?: string;
  error?: string;
}

export interface StrataStatus {
  owner: GpuOwner | null;
  active_engine?: StrataEngine;
  server: StrataServerInfo;
  maya_server?: MayaServerInfo | null;
  seppia_server?: SeppiaServerInfo | null;
  installer: StrataInstaller | null;
  container: string | null;
  docker_error: string | null;
  phase: StrataPhase;
  loading_info?: {
    stage_label: string;
    progress_pct?: number | null;
    engine?: StrataEngine;
  } | null;
  health: {
    model?: string;
    images?: boolean;
    loaded?: boolean;
    max_context?: number;
  } | null;
  engine_telemetry?: Record<string, unknown> | null;
  desired: {
    id: string;
    family: string;
    model: string;
    context: number;
    vision: boolean;
    loop?: boolean;
    reinstall_pending: boolean;
    install_only: boolean;
    low_ram: string;
    known: boolean;
    valid: boolean;
    engine?: StrataEngine;
    origin: string;
    setup_id: string | null;
    catalog_key: string | null;
  };
  down_while_owner: boolean;
  installed: string[];
  installed_context: number | null;
  quants: StrataQuant[];
  families: StrataFamily[];
  served_catalog_key: string | null;
  active_variant_id: string | null;
  catalog: {
    schema_version: number;
    source: string;
    source_revision: string;
    feed_revision: string | null;
    fetched_at: string;
    last_attempt_at: string | null;
    last_error: string | null;
    warnings: string[];
    refreshing: boolean;
    stale: boolean;
  };
  ram_plan: StrataRamPlan | null;
  reserve_choices: number[];
  contexts: number[];
  disk_free_gb: number | null;
  storage_disks?: StorageDiskInfo[];
  ram_total_gb: number | null;
  log_tail: string[];
  switch_revision: string | null;
  runtime: {
    idle_unload_s: number;
    free_comfyui: boolean;
    min_free_vram_mib: number;
    parallel: number;
    conversation_cache_mib: number;
    ram_reserve_gb: number;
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
    loop_file_present?: boolean;
    loop_active?: boolean;
    auto_refresh_catalog?: boolean;
    auto_update_engines?: boolean;
    auto_update_model_files?: boolean;
  };
  idle_choices: number[];
  parallel_choices: number[];
  conversation_cache_choices: number[];
  external_url: string | null;
  bulk_update?: {
    running: boolean;
    current: string | null;
    total: number;
    completed: string[];
    failed: { id: string; error: string }[];
    remaining: string[];
  } | null;
}

export interface StrataLoadPlan {
  id: string;
  catalog_key: string;
  context: number;
  vision: boolean;
  loop?: boolean;
  setup_pass: boolean;
  ram_plan: StrataRamPlan;
  follow: StrataSlotPlanItem[];
  blockers: string[];
  warnings: string[];
}

export interface StrataAccess {
  url: string | null;
  openai_base_url: string | null;
  api_key: string | null;
}

export interface StrataSlotPlanItem {
  slot: string;
  label: string;
  current_model: string | null;
  move: boolean;
  reason: string;
}
