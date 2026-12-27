"""Runtime configuration for the built-in agent."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field, model_validator

from app.ai.gateway_config import gateway_config

_CONFIG_FILE = Path(__file__).parent.parent.parent / "data" / "agent_config.json"
_REDIS_KEY = "agent_config"


class BuiltinAgentConfig(BaseModel):
    @model_validator(mode="after")
    def retire_implicit_execution(self):
        self.allow_capability_builder = False
        self.capability_builder_requires_approval = True
        self.fallback_providers = []
        return self

    enabled: bool = True
    agent_name: str = "Света"
    model: str = "qwen3.5:9b"
    orchestrator_model: str | None = None
    orchestrator_model_key: str | None = None
    orchestrator_provider: str | None = None
    # Переопределение рассуждения для роли (три состояния). Поле называется
    # `disable_*`, то есть хранит ОТРИЦАНИЕ — читать его напрямую неудобно и
    # легко перепутать. Для чтения и записи есть аксессоры без отрицания:
    # thinking_enabled_for() / with_thinking_enabled_for() ниже.
    #
    #   None  → как у модели (ModelCapability.thinking_enabled)
    #   True  → рассуждение выключено для этой роли
    #   False → рассуждение включено для этой роли
    #
    # Роли с вызовом инструментов по умолчанию None: на модели без рассуждения
    # это даёт «выключено», а модель, помеченную оператором как думающую, —
    # включает. У builder значение False, то есть рассуждение включено всегда.
    orchestrator_disable_thinking: bool | None = None
    # Per-role reasoning-effort override (tri-state), same defer-if-None
    # semantics as the *_disable_thinking fields above. Only meaningful when
    # the role's thinking resolves ON and the model declares thinking_levels.
    orchestrator_thinking_level: Literal["low", "medium", "high", "max", "xhigh"] | None = None
    worker_model: str | None = None
    worker_provider: str | None = None
    worker_disable_thinking: bool | None = None
    worker_thinking_level: Literal["low", "medium", "high", "max", "xhigh"] | None = None
    auditor_model: str | None = None
    auditor_model_key: str | None = None
    auditor_provider: str | None = None
    auditor_disable_thinking: bool | None = None
    auditor_thinking_level: Literal["low", "medium", "high", "max", "xhigh"] | None = None
    # Allow the semantic auditor to use a cloud model (e.g. claude_*_anthropic
    # from the registry). Default False — quality checks stay local; the AI
    # router still hard-blocks any confidential content from cloud routes.
    # Protected setting: changing it requires an explicit human decision.
    auditor_allow_cloud: bool = False
    # Full read access of every model, cloud ones included, to every table but
    # the secret ones, through the agent SQL pipeline. The operator's explicit
    # decision on the Models screen; protected (policy_engine), default off.
    sql_full_access: bool = False
    # Slots the operator opened to cloud models (providers_api per-slot
    # opt-in). Lived only in the Redis set providers:slot_allow_cloud, while
    # its mirror auditor_allow_cloud was reset from Postgres on every start.
    cloud_allowed_slots: list[str] = Field(default_factory=list)
    # One model for (almost) everything: the «основная модель» on the
    # assignment screen (catalog key) and the slots that follow it. None =
    # never chosen: the screen offers the agent's model and the slots already
    # on it.
    main_model: str | None = None
    main_model_slots: list[str] | None = None
    # Per-slot Strata 2-pass Loop overrides for agent slots (agent_orchestrator, agent_worker, etc.)
    slot_loop_overrides: dict[str, bool] = Field(default_factory=dict)
    # LLM provider: ollama, vllm, lmstudio, openai-compatible or supported cloud provider.
    provider: str = "ollama"
    # Ordered fallback chain tried when primary provider fails
    fallback_providers: list[str] = Field(default_factory=list)
    # Inject Anthropic prompt-cache breakpoints (effective with provider="anthropic")
    prompt_cache_enabled: bool = True
    # Package R2: reversible Rust PII Turn Vault on outbound cloud LLM calls
    cloud_pii_vault_enabled: bool = True
    max_daily_cloud_cost_usd: float | None = Field(default=None, ge=0.0)
    disable_thinking: bool = True
    # Global reasoning-effort fallback when no per-role override/catalog
    # default applies. None → "medium" at resolution time.
    thinking_level: Literal["low", "medium", "high", "max", "xhigh"] | None = None
    ollama_url: str = "http://localhost:11434"
    llamacpp_url: str = "http://localhost:11436"
    vllm_url: str = "http://localhost:8001/v1"
    lmstudio_url: str = "http://localhost:1234/v1"
    openai_compatible_url: str = "http://localhost:8001/v1"
    backend_url: str = "http://localhost:8000"
    temperature: float = Field(0.1, ge=0.0, le=2.0)
    max_steps: int = Field(48, ge=1, le=200)
    llm_timeout_seconds: int = Field(600, ge=10, le=1800)
    backend_timeout_seconds: int = Field(30, ge=5, le=300)
    approval_timeout_seconds: int = Field(120, ge=10, le=1800)
    # Orchestrator LLM planning timeout. On qwen3.5:9b under load the previous
    # hardcoded 5s was too tight and silently dropped to the heuristic planner.
    # Ceiling raised 30→180 2026-08-15: a thinking-capable planning model
    # (e.g. qwen3.8:27b) genuinely deliberates for 20-80s+ on this call — that
    # is a deliberate quality/latency trade the operator can opt into per
    # model, not a bug to hide by silently falling back to the heuristic
    # planner. The 8s *default* is unchanged; only operators who pick a slow
    # planning model need to raise this.
    orchestrator_plan_timeout_seconds: float = Field(8.0, ge=2.0, le=180.0)
    max_worker_steps: int = Field(64, ge=1, le=200)
    # CAD digitization agent settings (P2.4)
    cad_agent_max_steps: int = Field(200, ge=1, le=1000)
    cad_agent_budget_s: int = Field(7200, ge=0, le=86400)
    cad_agent_max_images: int = Field(3, ge=1, le=12)
    cad_agent_compact_every: int = Field(15, ge=3, le=200)
    cad_agent_max_output_tokens: int = Field(12288, ge=2048, le=32768)
    cad_agent_tool_protocol: Literal["native", "json"] = "native"
    cad_agent_disable_thinking: bool | None = None
    cad_agent_thinking_level: Literal["low", "medium", "high", "max", "xhigh"] | None = None
    # After a completed multi-step order a background model call may propose a
    # procedure for the owner to approve (hermes-agent's self-written skills).
    procedure_autopropose_enabled: bool = False
    # Capabilities not sent with every request: the model finds them through
    # the `tools` meta-tool (list / describe / call). None of these was called
    # in 30 days of chat or in E52 (2026-10-20); they were a quarter of the
    # tool descriptions. hermes-agent's deferred tools; empty list = all sent.
    deferred_capabilities: list[str] = Field(
        default_factory=lambda: [
            "image_studio",
            "normalization",
            "mcp",
            "vault",
        ]
    )
    # One-time migration marker for universal engineering autonomy defaults.
    agent_autonomy_v2_migrated: bool = False
    memory_enabled: bool = True
    audit_enabled: bool = True
    # Learned recipes replay their recorded calls without the model. Off: the
    # three active ones carried literal arguments (a fixed 100000 threshold, a
    # stale «152 шт.» title) and never replayed once; they stay a hint to the
    # model. On only after recipes learn parameters (owner's audit 2026-10-16).
    recipe_replay_enabled: bool = False
    # Retired (E48): generated capabilities are gone. The fields stay so stored
    # configs and old clients still load; the validator above pins them off.
    allow_capability_builder: bool = False
    capability_builder_requires_approval: bool = True
    autonomy_mode: str = "max_autonomy"
    permission_mode: str = "workspace_write"
    safe_auto_apply_enabled: bool = True
    max_history_messages: int = Field(40, ge=4, le=200)
    exposed_skills: list[str] = Field(default_factory=list)
    approval_gates: list[str] = Field(default_factory=list)
    system_prompt: str | None = None
    context_compression_enabled: bool = True
    context_compression_threshold: float = Field(0.85, ge=0.5, le=0.98)
    compression_model: str | None = None  # None = use primary model
    compression_model_key: str | None = None
    # Провайдер модели сжатия. Без него сжатие всегда уходило провайдеру
    # worker'а: имя модели брали из настроек, а адрес — из чужой роли,
    # и облачное имя молча отправлялось в локальную Ollama.
    compression_provider: str | None = None  # None = провайдер worker'а
    mcp_servers: list[dict] = Field(default_factory=list)  # [{name, transport, ...}]
    # Ф7 (AGENT_AUTONOMY_ROADMAP.md): a pure response-style modifier — the
    # wording/register of the final answer only. Deliberately NOT in
    # PROTECTED_SETTINGS (see that set's own comment in policy_engine.py):
    # it never touches system_prompt, capability access, approval gates, or
    # any decision/outcome logic — the same objective evaluated under two
    # tones must reach the same decision, only phrased differently (see
    # test_agent_tone.py's identical-outcome test). Applies immediately via
    # the existing non-protected config-proposal path, no risk diff needed.
    agent_tone: Literal["neutral", "friendly", "formal", "concise"] = "neutral"


class BuiltinAgentConfigUpdate(BaseModel):
    enabled: bool | None = None
    agent_name: str | None = None
    model: str | None = None
    orchestrator_model: str | None = None
    orchestrator_model_key: str | None = None
    orchestrator_provider: str | None = None
    orchestrator_disable_thinking: bool | None = None
    orchestrator_thinking_level: Literal["low", "medium", "high", "max", "xhigh"] | None = None
    worker_model: str | None = None
    worker_provider: str | None = None
    worker_disable_thinking: bool | None = None
    worker_thinking_level: Literal["low", "medium", "high", "max", "xhigh"] | None = None
    auditor_model: str | None = None
    auditor_model_key: str | None = None
    auditor_provider: str | None = None
    auditor_disable_thinking: bool | None = None
    auditor_thinking_level: Literal["low", "medium", "high", "max", "xhigh"] | None = None
    auditor_allow_cloud: bool | None = None
    sql_full_access: bool | None = None
    cloud_allowed_slots: list[str] | None = None
    main_model: str | None = None
    main_model_slots: list[str] | None = None
    slot_loop_overrides: dict[str, bool] | None = None
    provider: str | None = None
    fallback_providers: list[str] | None = None
    prompt_cache_enabled: bool | None = None
    cloud_pii_vault_enabled: bool | None = None
    max_daily_cloud_cost_usd: float | None = Field(default=None, ge=0.0)
    disable_thinking: bool | None = None
    thinking_level: Literal["low", "medium", "high", "max", "xhigh"] | None = None
    ollama_url: str | None = None
    llamacpp_url: str | None = None
    vllm_url: str | None = None
    lmstudio_url: str | None = None
    openai_compatible_url: str | None = None
    backend_url: str | None = None
    temperature: float | None = Field(default=None, ge=0.0, le=2.0)
    max_steps: int | None = Field(default=None, ge=1, le=200)
    llm_timeout_seconds: int | None = Field(default=None, ge=10, le=1800)
    backend_timeout_seconds: int | None = Field(default=None, ge=5, le=300)
    approval_timeout_seconds: int | None = Field(default=None, ge=10, le=1800)
    orchestrator_plan_timeout_seconds: float | None = Field(default=None, ge=2.0, le=180.0)
    max_worker_steps: int | None = Field(default=None, ge=1, le=200)
    cad_agent_max_output_tokens: int | None = Field(default=None, ge=2048, le=32768)
    procedure_autopropose_enabled: bool | None = None
    deferred_capabilities: list[str] | None = None
    memory_enabled: bool | None = None
    audit_enabled: bool | None = None
    recipe_replay_enabled: bool | None = None
    allow_capability_builder: bool | None = None
    capability_builder_requires_approval: bool | None = None
    autonomy_mode: str | None = None
    permission_mode: str | None = None
    safe_auto_apply_enabled: bool | None = None
    max_history_messages: int | None = Field(default=None, ge=4, le=200)
    exposed_skills: list[str] | None = None
    approval_gates: list[str] | None = None
    system_prompt: str | None = None
    context_compression_enabled: bool | None = None
    context_compression_threshold: float | None = Field(default=None, ge=0.5, le=0.98)
    compression_model: str | None = None
    compression_model_key: str | None = None
    compression_provider: str | None = None
    mcp_servers: list[dict] | None = None
    agent_tone: Literal["neutral", "friendly", "formal", "concise"] | None = None


_registry_skill_names_cache: list[str] | None = None
_registry_skill_names_mtime: float = 0.0


def _all_registry_skill_names() -> list[str]:
    """Return all skill names from YAML registry.

    mtime-cached — same pattern as route_table._table(): this reads and
    re-parses the full skill registry (52 skills' worth of capability specs)
    on every call otherwise (~250ms measured), and get_builtin_agent_config()
    (which calls this) is itself called several times per request by some
    callers (e.g. providers_api.py's /assignment-draft builds each slot's
    thinking-override state by re-deriving the full agent config per slot —
    found while investigating a ~4s response time on that endpoint, unrelated
    to this session's remediation-plan changes). Caching here fixes the root
    cost regardless of how many times a caller re-invokes it.
    """
    global _registry_skill_names_cache, _registry_skill_names_mtime
    try:
        registry_path = gateway_config.registry_path
        if not registry_path.exists():
            return []
        mtime = registry_path.stat().st_mtime
        if _registry_skill_names_cache is not None and mtime == _registry_skill_names_mtime:
            return _registry_skill_names_cache
        data = yaml.safe_load(registry_path.read_text(encoding="utf-8")) or {}
        skills = data.get("skills") or data.get("tools") or []
        names = sorted(
            {
                str(skill.get("name", "")).strip()
                for skill in skills
                if str(skill.get("name", "")).strip()
            }
        )
        _registry_skill_names_cache = names
        _registry_skill_names_mtime = mtime
        return names
    except Exception:
        return []


def _default_config() -> BuiltinAgentConfig:
    registry_skills = _all_registry_skill_names()
    default_skills = registry_skills or sorted(gateway_config.exposed_skills)
    return BuiltinAgentConfig(
        agent_name=gateway_config.agent_name,
        model=gateway_config.reasoning_model,
        ollama_url=gateway_config.reasoning_base_url,
        backend_url=gateway_config.backend_url,
        backend_timeout_seconds=gateway_config.backend_timeout,
        exposed_skills=default_skills,
        approval_gates=sorted(gateway_config.approval_gates),
    )


def _redis_get_agent_config() -> dict | None:
    try:
        from app.utils.redis_client import get_sync_redis

        r = get_sync_redis()
        raw = r.get(_REDIS_KEY)
        if raw:
            return json.loads(raw)
    except Exception:
        pass
    return None


def _redis_set_agent_config(data: dict) -> None:
    try:
        from app.utils.redis_client import get_sync_redis

        r = get_sync_redis()
        r.set(_REDIS_KEY, json.dumps(data, ensure_ascii=False))
    except Exception:
        pass


def _env_overrides() -> dict:
    """Values that MUST come from environment, never from saved file.

    URL settings for local providers are always read from env vars so that the
    correct Docker-internal hostnames win over whatever was saved in Redis/file
    (which may have been set from a browser session running on the host).
    """
    overrides: dict = {}

    # Primary provider URLs — always override saved config
    _url_vars = [
        ("OLLAMA_URL", "ollama_url"),
        # llamacpp URL must come from env when running inside Docker —
        # saved config may hold localhost:11436 which is unreachable from containers.
        ("LLAMACPP_URL", "llamacpp_url"),
        ("VLLM_URL", "vllm_url"),
        ("LMSTUDIO_URL", "lmstudio_url"),
        ("OPENAI_COMPATIBLE_URL", "openai_compatible_url"),
    ]
    for env_var, config_key in _url_vars:
        val = os.environ.get(env_var, "").strip()
        if val:
            overrides[config_key] = val.rstrip("/")

    fastapi_url = os.environ.get("FASTAPI_URL", "").strip()
    if fastapi_url:
        overrides["backend_url"] = fastapi_url.rstrip("/")

    return overrides


def get_builtin_agent_config() -> BuiltinAgentConfig:
    """Load config from Redis → local file → defaults. Env vars always win for URLs."""
    defaults = _default_config().model_dump()
    registry_skills = _all_registry_skill_names()

    # Load saved overrides (Redis first, then file)
    saved: dict = {}
    redis_data = _redis_get_agent_config()
    if redis_data:
        saved = redis_data
    elif _CONFIG_FILE.exists():
        try:
            saved = json.loads(_CONFIG_FILE.read_text(encoding="utf-8"))
            # Migrate to Redis
            _redis_set_agent_config(saved)
        except Exception:
            pass

    merged = {**defaults, **saved}

    # If exposed_skills is empty, fallback to full registry.
    if not merged.get("exposed_skills"):
        merged["exposed_skills"] = registry_skills or sorted(gateway_config.exposed_skills)
    elif registry_skills:
        # Keep runtime configs forward-compatible with newly generated skills.
        merged["exposed_skills"] = sorted(set(merged["exposed_skills"]) | set(registry_skills))
    if not merged.get("approval_gates"):
        merged["approval_gates"] = sorted(gateway_config.approval_gates)
    else:
        # Approval gates are safety invariants; never let an older saved config
        # silently drop gates required by the current gateway/registry contract.
        merged["approval_gates"] = sorted(
            set(merged["approval_gates"]) | set(gateway_config.approval_gates)
        )

    # Environment always wins for connection URLs
    merged.update(_env_overrides())

    # Model from env: OLLAMA_MODEL_REASONING is a DEFAULT, applied only when the
    # user has NOT deliberately chosen a model in settings (Redis/file). A saved
    # UI choice always wins — "настройки = реальность". The env still seeds the
    # model on a fresh install / when nothing was saved yet.
    env_reasoning_model = os.environ.get("OLLAMA_MODEL_REASONING", "").strip()
    user_chose_model = bool(str(saved.get("model") or "").strip())
    if env_reasoning_model and not user_chose_model:
        merged["model"] = env_reasoning_model

    # One-time upgrade for older saved configs still pinned to tiny E52 caps
    # or hiding engineering capabilities (tech/engineering/cad_review/sheets).
    if saved and not saved.get("agent_autonomy_v2_migrated"):
        changed = False
        if int(merged.get("max_steps") or 0) <= 16:
            merged["max_steps"] = 48
            changed = True
        if int(merged.get("max_worker_steps") or 0) <= 18:
            merged["max_worker_steps"] = 64
            changed = True
        raw_deferred = list(merged.get("deferred_capabilities") or [])
        promoted = {"tech", "engineering", "cad_review", "cad_editor", "sheets", "workbench"}
        cleaned_deferred = [c for c in raw_deferred if c not in promoted]
        if cleaned_deferred != raw_deferred:
            merged["deferred_capabilities"] = cleaned_deferred
            changed = True
        merged["agent_autonomy_v2_migrated"] = True
        if changed:
            saved_copy = {
                **saved,
                **{
                    k: merged[k]
                    for k in (
                        "max_steps",
                        "max_worker_steps",
                        "deferred_capabilities",
                        "agent_autonomy_v2_migrated",
                    )
                },
            }
            _redis_set_agent_config(saved_copy)

    return BuiltinAgentConfig(**merged)


def save_builtin_agent_config(config: BuiltinAgentConfig) -> BuiltinAgentConfig:
    data = config.model_dump()
    _redis_set_agent_config(data)
    _CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
    _CONFIG_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return config


def update_builtin_agent_config(
    patch: BuiltinAgentConfigUpdate,
) -> BuiltinAgentConfig:
    current = get_builtin_agent_config()
    updates = patch.model_dump(exclude_unset=True)
    return save_builtin_agent_config(current.model_copy(update=updates))


def reset_builtin_agent_config() -> BuiltinAgentConfig:
    gateway_config.reload()
    config = _default_config()
    save_builtin_agent_config(config)
    return config


# ── Рассуждение ролей: чтение и запись без отрицания ─────────────────────────
#
# Поля называются `*_disable_thinking`, и это единственное место в системе с
# обратной полярностью: в каталоге моделей и в маршрутизации задач тот же
# смысл выражен прямо (`thinking_enabled`, `TaskRouting.thinking`). Двойное
# отрицание уже приводило к рассинхрону, поэтому вызывающие работают через
# аксессоры, а не с полем напрямую.

ROLE_THINKING_FIELDS: dict[str, str] = {
    "orchestrator": "orchestrator_disable_thinking",
    "worker": "worker_disable_thinking",
    "auditor": "auditor_disable_thinking",
    "cad_agent": "cad_agent_disable_thinking",
}

ROLE_THINKING_LEVEL_FIELDS: dict[str, str] = {
    "orchestrator": "orchestrator_thinking_level",
    "worker": "worker_thinking_level",
    "auditor": "auditor_thinking_level",
    "cad_agent": "cad_agent_thinking_level",
}


def thinking_enabled_for(config: BuiltinAgentConfig, role: str) -> bool | None:
    """Включено ли рассуждение у роли. None = как у модели."""
    field = ROLE_THINKING_FIELDS.get(role)
    if field is None:
        return None
    disabled = getattr(config, field, None)
    return None if disabled is None else (not disabled)


def with_thinking_enabled_for(
    config: BuiltinAgentConfig, role: str, enabled: bool | None
) -> BuiltinAgentConfig:
    """Копия конфига с новым состоянием рассуждения роли (None = как у модели)."""
    field = ROLE_THINKING_FIELDS.get(role)
    if field is None:
        return config
    return config.model_copy(update={field: None if enabled is None else (not enabled)})


def thinking_level_for(config: BuiltinAgentConfig, role: str) -> str | None:
    field = ROLE_THINKING_LEVEL_FIELDS.get(role)
    return getattr(config, field, None) if field else None
