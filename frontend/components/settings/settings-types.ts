// Settings page API types and graph helpers (extracted from app/settings/page.tsx, ARCH-02).
import { tz } from "@/lib/user-time";

/**
 * Поведенческая часть ai_config — та, что этот экран действительно правит.
 *
 * Здесь же лежали одиннадцать полей выбора моделей (model_ocr, model_vlm,
 * embedding_model, …): они фетчились и типизировались, но ни одного контрола
 * для них на экране не было — модели назначаются в /settings/models, а
 * читатели давно ходят в маршрутизацию задач, а не сюда.
 */
export interface AiConfig {
  auto_approve_confidence_threshold: number;
  auto_verify_enabled: boolean;
  auto_approve_doc_types?: Record<string, boolean>;
  auto_approve_generic_confidence_threshold?: number;
  auto_approve_ignored_fields?: string[];
}

export interface EmbeddingProfile {
  model_key: string;
  provider_model: string;
  collection_name: string;
  dimension: number;
  distance_metric: string;
  normalize: boolean;
}

export interface EmbeddingStats {
  active_model: string;
  active_collection: string;
  dimension: number;
  counts_by_status: Record<string, number>;
  total: number;
}

export interface NtdControlConfig {
  mode: "manual" | "auto";
  updated_by: string | null;
  updated_at: string | null;
}

export interface GraphInsight {
  id: string;
  insight_type: string;
  title: string;
  summary: string;
  confidence: number;
  metadata: Record<string, unknown> | null;
}

export interface GraphStats {
  nodes: number;
  edges: number;
  last_run_at: string | null;
  insight_count: number;
}

export interface GraphAnalyticsSettingsState {
  enabled: boolean;
  interval_seconds: number;
}

export const GRAPH_INSIGHT_LABELS: Record<string, string> = {
  god_nodes: "Самые связанные узлы",
  cluster: "Кластер",
  surprising_connection: "Неожиданная связь",
  unknown: "Прочее",
};

export const GRAPH_INTERVAL_PRESETS = [
  { label: "30 минут", seconds: 1_800 },
  { label: "1 час", seconds: 3_600 },
  { label: "6 часов", seconds: 21_600 },
  { label: "Сутки", seconds: 86_400 },
  { label: "Неделя", seconds: 604_800 },
];

export function formatGraphDate(iso: string | null): string {
  if (!iso) return "ещё не запускалась";
  try {
    return new Date(iso).toLocaleString("ru-RU", { timeZone: tz() });
  } catch {
    return iso;
  }
}

export interface AgentConfig {
  enabled: boolean;
  agent_name: string;
  model: string;
  orchestrator_model: string | null;
  orchestrator_provider: string | null;
  orchestrator_disable_thinking: boolean;
  worker_model: string | null;
  worker_provider: string | null;
  worker_disable_thinking: boolean;
  auditor_model: string | null;
  auditor_provider: string | null;
  auditor_disable_thinking: boolean;
  provider: string;
  fallback_providers: string[];
  prompt_cache_enabled: boolean;
  disable_thinking: boolean;
  ollama_url: string;
  vllm_url: string;
  lmstudio_url: string;
  openai_compatible_url: string;
  backend_url: string;
  temperature: number;
  max_steps: number;
  llm_timeout_seconds: number;
  backend_timeout_seconds: number;
  approval_timeout_seconds: number;
  max_worker_steps: number;
  memory_enabled: boolean;
  procedure_autopropose_enabled?: boolean;
  audit_enabled: boolean;
  allow_capability_builder: boolean;
  capability_builder_requires_approval: boolean;
  autonomy_mode: string;
  permission_mode: string;
  safe_auto_apply_enabled: boolean;
  max_history_messages: number;
  exposed_skills: string[];
  approval_gates: string[];
  system_prompt: string | null;
  context_compression_enabled: boolean;
  context_compression_threshold: number;
  compression_model: string | null;
  mcp_servers: Array<{
    name: string;
    transport: "stdio" | "http";
    command?: string;
    args?: string[];
    url?: string;
  }>;
}

export interface AgentSkill {
  name: string;
  description: string;
  method: string;
  path: string;
  enabled: boolean;
  approval_required: boolean;
  gate_actions?: string[];
}

export interface AgentControlPlaneStatus {
  ok: boolean;
  autonomy_mode: string;
  permission_mode: string;
  safe_auto_apply_enabled: boolean;
  protected_settings: string[];
  skills_total: number;
  approval_gates_total: number;
  plugins_total: number;
  plugins_enabled: number;
  tasks_open: number;
  tasks_proposed: number;
  tasks_running: number;
  crons_enabled: number;
  memory_facts_total: number;
  memory_promotions_pending: number;
  web_sources_proposed: number;
  learning_rules_proposed: number;
  mcp_servers_total: number;
  capability_proposals_open: number;
}

export interface AgentRuntimeStatus {
  ok: boolean;
  models: {
    provider: string;
    orchestrator_model: string | null;
    worker_model: string | null;
    auditor_model: string | null;
    compression_model: string | null;
    fallback_providers: string[];
  };
  counters: {
    llm_calls_24h: number;
    tool_calls_24h: number;
    errors_24h: number;
    avg_llm_duration_ms_24h: number | null;
    last_error: string | null;
    last_error_at: string | null;
  };
  memory: {
    enabled: boolean;
    episodic_facts_total: number;
    pinned_facts_total: number;
    memory_facts_total: number;
    graph_nodes_total: number;
    graph_edges_total: number;
    chunks_total: number;
    evidence_total: number;
    embeddings_total: number;
    embeddings_by_status: Record<string, number>;
    active_embedding_model: string | null;
    active_embedding_collection: string | null;
    qdrant_points: number | null;
    last_episodic_at: string | null;
  };
  recent_actions: Array<{
    id: string;
    session_id: string;
    action_type: string;
    tool_name: string | null;
    model_name: string | null;
    duration_ms: number | null;
    error: string | null;
    created_at: string;
  }>;
}

export interface AgentConfigProposal {
  id: string;
  setting_path: string;
  proposed_value: unknown;
  current_value: unknown;
  reason: string;
  risk_level: string;
  protected: boolean;
  status: string;
  requested_by: string;
  decided_by: string | null;
  decided_at: string | null;
  decision_comment: string | null;
  created_at: string;
  impact?: string | null;
  age_days?: number;
  stale?: boolean;
  current_changed?: boolean;
}

export interface CapabilityProposal {
  id: string;
  title: string;
  missing_capability: string;
  reason: string;
  suggested_artifact: string;
  status: string;
  risk_level: string;
  sandbox_status: string;
  test_status: string;
  audit_status: string;
  draft: Record<string, unknown>;
  rollback_plan: string[] | null;
  requested_by: string;
  decided_by?: string | null;
  decision_comment?: string | null;
  created_at: string;
}

export interface AgentTask {
  id: string;
  objective: string;
  description: string | null;
  role: string;
  status: string;
  output: string | null;
  metadata?: Record<string, unknown> | null;
  created_at: string;
}

export interface MemoryFact {
  id: string;
  scope: string;
  kind: string;
  title: string;
  summary: string;
  source: string;
  confidence: number;
  pinned: boolean;
  metadata?: Record<string, unknown> | null;
}

export interface MemoryPromotionEvaluation {
  fact_id: string;
  status: string;
  passed: boolean;
  checks: Array<{ name: string; passed: boolean; message?: string }>;
  diagnostics: string[];
}

export interface LearningRule {
  id: string;
  rule_type: string;
  entity_type: string;
  field_name: string;
  match_old_value: string | null;
  replacement_value: string | null;
  confidence: number;
  occurrences: number;
  status: string;
  suggested_by: string;
  metadata?: Record<string, unknown> | null;
  created_at: string;
}

export interface AgentTeam {
  id: string;
  name: string;
  purpose: string | null;
  status: string;
  created_at: string;
}

export interface AgentCron {
  id: string;
  schedule: string;
  prompt: string;
  description: string | null;
  enabled: boolean;
  last_run_at: string | null;
  run_count: number;
  created_at: string;
}

export interface AgentPlugin {
  id: string;
  plugin_key: string;
  name: string;
  version: string;
  description: string | null;
  enabled: boolean;
  risk_level: string;
  created_at: string;
}
