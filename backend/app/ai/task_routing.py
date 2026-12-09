"""Single source of truth for task → models routing.

Every AI call resolves "which models to try, with what inference profile and
local/cloud policy" through this store. It replaces the legacy split between
``ai_config`` (model_ocr / model_reasoning / ...) and the hard-coded
``model_registry.yaml`` ``fallback_chain``.

Per-task config (:class:`TaskRouting`):
  - ``models``  — ordered catalog keys; ``models[0]`` is primary, the rest are
                  fallbacks tried in order by :meth:`AIRouter.run`.
  - ``profile`` — inference parameter profile name (see ``parameter_profiles``).
  - ``local_only`` / ``allow_cloud`` — confidentiality policy.

Storage: Redis key ``task_routing`` (JSON), overlaid on defaults derived from
``model_registry.yaml`` routes + ``parameter_profiles.TASK_DEFAULT_PROFILE``.
The YAML remains the canonical defaults source; ``reset_task_routing`` returns
to it.
"""

from __future__ import annotations

import json
from typing import Any, Literal

import structlog
from pydantic import BaseModel, Field

from app.ai.parameter_profiles import TASK_DEFAULT_PROFILE, get_all_profiles
from app.ai.schemas import AITask

logger = structlog.get_logger()

_REDIS_KEY = "task_routing"
_REGISTRY_PATH = "backend/app/ai/config/model_registry.yaml"

# Tasks that process confidential documents → must stay strictly local.
# For these, local_only is forced True and cloud is never allowed (UI locks it).
CONFIDENTIAL_TASKS: set[AITask] = {
    AITask.INVOICE_OCR,
    AITask.STRUCTURED_EXTRACTION,
    AITask.DRAWING_ANALYSIS,
    AITask.DRAWING_ANALYSIS_VLM,
    AITask.EMBEDDING,
    AITask.RERANKING,
    # Drawing content is confidential — spec read/draft stay local-only.
    AITask.CAD_DRAWING_GRAPH_READ,
    AITask.CAD_DRAWING_GRAPH_LAYOUT,
    AITask.CAD_DRAWING_GRAPH_FRAGMENT_READ,
    AITask.CAD_DRAWING_GRAPH_EVIDENCE_VERIFY,
    AITask.CAD_SPEC_READ,
    AITask.CAD_SPEC_DRAFT,
    AITask.CAD_TEXT_OCR,
    # Через эти три проходит содержимое документов, писем и чертежей, а
    # разрешения на облако для них нигде не давалось — в отличие от
    # planner/auditor и генерации писем, которые CLAUDE.md разрешает явно.
    # Поэтому здесь жёсткий запрет, а не cloud-opt-in слота: настройка,
    # которую можно снять галочкой, не защищает от случайного снятия галочки.
    #
    #   classification            — читает документ целиком, чтобы решить, что это;
    #   long_context_summarization — сжимает длинный документ или переписку;
    #   engineering_reasoning      — рассуждает по содержимому чертежа.
    AITask.CLASSIFICATION,
    AITask.LONG_CONTEXT_SUMMARIZATION,
    AITask.ENGINEERING_REASONING,
}

# Задачи, которым облако разрешено CLAUDE.md (planner/auditor, письма), но
# через которые тоже проходит пользовательский контент. Жёсткого запрета у них
# нет — вместо него слоты `agent_*` объявлены local_only, и облако включается
# отдельным защищённым действием. Список существует, чтобы это решение было
# записано, а не выводилось из отсутствия имён в CONFIDENTIAL_TASKS.
CLOUD_OPT_IN_TASKS: set[AITask] = {
    AITask.EMAIL_DRAFTING,
    AITask.ORCHESTRATOR_PLANNING,
    AITask.TOOL_CALLING,
    # W4: page text is public, but the question that drives the search may
    # carry the company's context — local until the operator decides.
    AITask.WEB_RESEARCH,
}

# Coordinate extraction is a constrained observation task.  Keep the routing
# default aligned with the explicit reader call so the UI and captured manifest
# reproduce the actual no-thinking invocation.
TASK_DEFAULT_THINKING: dict[AITask, bool] = {
    AITask.CAD_DRAWING_GRAPH_READ: False,
    AITask.CAD_DRAWING_GRAPH_LAYOUT: False,
    AITask.CAD_DRAWING_GRAPH_FRAGMENT_READ: False,
    AITask.CAD_DRAWING_GRAPH_EVIDENCE_VERIFY: False,
    # Structured CAD output must be returned in the answer field.  With a
    # thinking model left on, Ollama can put the entire JSON in ``thinking``
    # and return an empty answer, wasting the full reader budget.  Keep these
    # assignments explicitly off by default; the settings UI may override each
    # slot independently.
    AITask.CAD_SPEC_READ: False,
    AITask.CAD_SPEC_DRAFT: False,
    AITask.CAD_TEXT_OCR: False,
    # Same failure, found again on catalog parsing: qwen3.5:9b reasons by
    # default, and the whole 4096-token budget went into ``thinking`` — every
    # page came back with zero rows in ~57 s. Extraction is transcription, not
    # reasoning, so this slot (invoice fields and catalog rows alike) is off.
    AITask.STRUCTURED_EXTRACTION: False,
    # W4: a brief and facts with quotes are structured answers; thinking spent
    # the output budget before the JSON (same failure as extraction above).
    AITask.WEB_RESEARCH: False,
}


class TaskRouting(BaseModel):
    """Resolved routing for a single task."""

    task: str
    models: list[str] = Field(default_factory=list)  # primary = models[0]
    profile: str = "balanced"
    local_only: bool = True
    allow_cloud: bool = False
    # Per-assignment thinking/CoT override (tri-state). None → defer to the
    # model's catalog default; True/False force reasoning on/off for THIS task
    # only, so one model can run with reasoning in one slot and without in another.
    thinking: bool | None = None
    # Per-assignment reasoning-effort override (tri-state), same defer-if-None
    # semantics as ``thinking``. Only meaningful when ``thinking`` resolves to
    # True and the model declares ``thinking_levels``.
    thinking_level: Literal["low", "medium", "high", "max", "xhigh"] | None = None
    # Per-assignment Strata 2-pass Loop override (tri-state): None -> model default.
    loop: bool | None = None
    # Явное решение оператора отправить ЭТУ задачу в облако, несмотря на то что
    # она читает содержимое документов. Ставится только назначением модели через
    # экран моделей, где решение подписано предупреждением; по умолчанию False,
    # то есть конфиденциальная задача остаётся локальной.
    #
    # Без этого поля выбор облачной модели для такой задачи был декоративным:
    # интерфейс её предлагал, а `_enforce_confidential` молча возвращал
    # local_only, после чего `_validate` отвергал назначение целиком.
    cloud_override: bool = False
    # Оператор выключил этот слот: стадия не выполняется вовсе. Отдельное
    # состояние, а не пустой список моделей и не сброс к дефолту — сброс
    # (`reset_task_routing`) возвращает цепочку из model_registry.yaml, то есть
    # снова включает стадию, а пустой список неотличим от «ещё не настроено».
    #
    # Осмысленно только для слотов, без которых конвейер работает: текстовый
    # слой чертежа умная vision-модель читает сама, и платить за отдельный
    # проход незачем. Слот чтения чертежа выключить нельзя — см. `_SLOTS`.
    disabled: bool = False

    @property
    def primary(self) -> str | None:
        return self.models[0] if self.models else None


# ---------------------------------------------------------------------------
# Redis helpers
# ---------------------------------------------------------------------------


def _redis_get() -> dict[str, dict] | None:
    try:
        from app.utils.redis_client import get_sync_redis

        raw = get_sync_redis().get(_REDIS_KEY)
        return json.loads(raw) if raw else None
    except Exception:
        return None


def _redis_set(value: dict[str, dict]) -> None:
    try:
        from app.utils.redis_client import get_sync_redis

        get_sync_redis().set(_REDIS_KEY, json.dumps(value, ensure_ascii=False))
    except Exception as exc:
        logger.warning("task_routing_redis_write_failed", error=str(exc))


# ---------------------------------------------------------------------------
# Catalog helpers (defaults + validation)
# ---------------------------------------------------------------------------

_defaults_cache: dict[str, TaskRouting] | None = None


def _registry() -> Any:
    from app.ai.model_registry import ModelRegistry

    return ModelRegistry.from_yaml(_REGISTRY_PATH)


def invalidate_defaults_cache() -> None:
    """Сбросить кэш YAML-дефолтов маршрутизации.

    Кэш заполнялся один раз за жизнь процесса и не инвалидировался никогда,
    поэтому правка `routes:` в model_registry.yaml требовала перезапуска
    контейнера, ничем себя не обнаруживая.
    """
    global _defaults_cache
    _defaults_cache = None


def _registry_defaults() -> dict[str, TaskRouting]:
    """Default routing per task from the YAML registry (routes never change at runtime)."""
    global _defaults_cache
    if _defaults_cache is not None:
        return _defaults_cache
    out: dict[str, TaskRouting] = {}
    try:
        reg = _registry()
        routes = reg.routes
    except Exception as exc:
        logger.warning("task_routing_registry_unavailable", error=str(exc))
        routes = {}
    for task in AITask:
        route = routes.get(task)
        models = list(route.fallback_chain) if route else []
        local_only = route.local_only if route else True
        out[task.value] = _enforce_confidential(
            task,
            TaskRouting(
                task=task.value,
                models=models,
                profile=TASK_DEFAULT_PROFILE.get(task, "balanced"),
                local_only=local_only,
                allow_cloud=not local_only,
                thinking=TASK_DEFAULT_THINKING.get(task),
            ),
        )
    _defaults_cache = out
    return out


def known_model_keys() -> set[str]:
    """All catalog model keys, including runtime-added (overlay) entries."""
    try:
        return set(_registry().models.keys())
    except Exception:
        return set()


_LOCAL_PROVIDER_KINDS = {"ollama", "llamacpp", "vllm", "openai_compatible", "lmstudio", "strata"}


def _is_local_key(key: str) -> bool:
    """True if a catalog model key resolves to a local provider."""
    try:
        cap = _registry().models.get(key)
        return cap is not None and cap.provider.value in _LOCAL_PROVIDER_KINDS
    except Exception:
        return True  # be permissive if catalog unavailable


def policy_filtered_tail(task: AITask, primary_key: str, tail: list[str]) -> list[str]:
    """Fallbacks that can actually run under the policy the primary implies.

    Assigning a model also decides the task's local/cloud policy: a local
    primary makes a confidential task local-only. The FALLBACK chain used to be
    carried over untouched, so a chain left over from a cloud assignment kept
    its cloud entries — and ``_validate`` then refused the whole assignment with
    "Confidential task ... cannot use non-local models", naming models the
    operator had not just chosen and was not trying to keep.

    Live on this stand: ``cad_text_ocr`` held
    ``[ollama_cloud deepseek-v3.1, openrouter minimax-m3:free, glm_ocr]``.
    Picking the local glm-ocr as primary — the fix for a slot that needs vision
    — was rejected because of the two cloud entries behind it. The operator
    could not get OUT of the cloud assignment through the screen at all.

    Those entries are not merely invalid on paper: under a local-only policy the
    router rejects each of them at dispatch, so they are dead weight either way.
    Dropping them is the only reading that lets the assignment mean what it says.
    """
    if task in CONFIDENTIAL_TASKS and _is_local_key(primary_key):
        kept = [key for key in tail if _is_local_key(key)]
        dropped = [key for key in tail if key not in kept]
        if dropped:
            logger.info(
                "task_routing_cloud_fallbacks_dropped",
                task=task.value,
                dropped=dropped,
                reason="локальная модель назначена первой — облачный запас недостижим",
            )
        return kept
    return list(tail)


def _invalidate_lifecycle_cache() -> None:
    """Drop the pinned-model cache so orchestrator changes take effect."""
    try:
        from app.ai.model_lifecycle import invalidate_cache

        invalidate_cache()
    except Exception:
        pass


# Задачи, для которых решение об облаке уже названо в журнале. Сбрасывается
# при снятии разрешения, поэтому повторное включение снова будет видно.
_cloud_override_logged: set[str] = set()


def _enforce_confidential(task: AITask, routing: TaskRouting) -> TaskRouting:
    if task in CONFIDENTIAL_TASKS and routing.cloud_override:
        # Оператор решил иначе, и решение записано в маршруте. Понижать его
        # молча нельзя — это ровно тот случай, когда настройка «не работает»
        # без единого следа.
        #
        # Пишем один раз на задачу, а не на каждое чтение: `get_task_routing`
        # зовётся из каждого запроса и из фонового опроса, и предупреждение на
        # каждый вызов забило журнал так, что настоящие ошибки чтения чертежа
        # в нём было не найти. Момент, который стоит видеть, — включение
        # решения, а не факт его существования.
        if task.value not in _cloud_override_logged:
            _cloud_override_logged.add(task.value)
            logger.warning(
                "task_routing_cloud_override_active",
                task=task.value,
                reason="оператор явно разрешил облако для задачи с содержимым документов",
                models=list(routing.models)[:3],
            )
        return routing
    _cloud_override_logged.discard(task.value)
    if task in CONFIDENTIAL_TASKS and (not routing.local_only or routing.allow_cloud):
        # Понижение видно в журнале: человек, назначивший облачную модель,
        # иначе увидит в интерфейсе локальную и решит, что настройка не
        # сохранилась, — вместо того чтобы узнать, что задача конфиденциальна.
        logger.warning(
            "task_routing_forced_local",
            task=task.value,
            reason="задача читает содержимое документов — облако для неё закрыто",
            models=list(routing.models)[:3],
        )
        return routing.model_copy(update={"local_only": True, "allow_cloud": False})
    return routing


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def get_task_routing() -> dict[AITask, TaskRouting]:
    """Return effective routing for every task (defaults overlaid with Redis)."""
    defaults = _registry_defaults()
    overlay = _redis_get() or {}
    result: dict[AITask, TaskRouting] = {}
    for task in AITask:
        base = defaults.get(task.value) or TaskRouting(task=task.value)
        ov = overlay.get(task.value)
        if ov:
            merged = {**base.model_dump(), **ov, "task": task.value}
            try:
                routing = TaskRouting(**merged)
            except Exception:
                routing = base
        else:
            routing = base
        result[task] = _enforce_confidential(task, routing)
    return result


def get_routing_for(task: AITask) -> TaskRouting:
    return get_task_routing()[task]


def resolve_model(task: AITask) -> tuple[str | None, str | None]:
    """Resolve a task's primary catalog key to ``(provider_model, provider_str)``.

    Used by direct-call sites (drawing_extractor, telegram, extraction helpers,
    reasoning_generate) that don't go through :meth:`AIRouter.run` but must read
    the same routing store. Returns ``(None, None)`` if unresolved.
    """
    key = get_routing_for(task).primary
    if not key:
        return None, None
    try:
        cap = _registry().models.get(key)
    except Exception:
        cap = None
    if cap is not None:
        return cap.provider_model, cap.provider.value
    return None, None


def _validate(task: AITask, routing: TaskRouting) -> None:
    keys = known_model_keys()
    unknown = [m for m in routing.models if m not in keys]
    if unknown:
        raise ValueError(f"Unknown model keys: {', '.join(unknown)}")
    if routing.profile not in get_all_profiles():
        raise ValueError(f"Unknown inference profile: {routing.profile}")
    # Confidential tasks must reference only local models — a cloud model would
    # be blocked at dispatch and abort the whole call.
    if task in CONFIDENTIAL_TASKS and not routing.cloud_override:
        cloud = [m for m in routing.models if not _is_local_key(m)]
        if cloud:
            raise ValueError(
                f"Confidential task {task.value} cannot use non-local models: {', '.join(cloud)}"
            )


def save_task_routing(task: AITask, routing: TaskRouting) -> TaskRouting:
    """Persist a per-task routing override (validated, confidentiality enforced)."""
    routing = routing.model_copy(update={"task": task.value})
    routing = _enforce_confidential(task, routing)
    _validate(task, routing)
    overlay = _redis_get() or {}
    overlay[task.value] = routing.model_dump()
    _redis_set(overlay)
    _invalidate_lifecycle_cache()
    logger.info(
        "task_routing_saved",
        task=task.value,
        models=routing.models,
        profile=routing.profile,
    )
    return routing


def reset_task_routing(task: AITask) -> TaskRouting:
    """Drop the override for a task, reverting to the YAML default."""
    overlay = _redis_get() or {}
    overlay.pop(task.value, None)
    _redis_set(overlay)
    _invalidate_lifecycle_cache()
    return get_routing_for(task)


# ---------------------------------------------------------------------------
# One-time migration from legacy ai_config (model_ocr / model_vlm / ...)
# ---------------------------------------------------------------------------

# Legacy ai_config field → tasks it used to drive.
# These fields hold raw provider model names (+ a "<field>_provider" sibling).
_LEGACY_FIELD_TASKS: dict[str, list[AITask]] = {
    "model_ocr": [AITask.INVOICE_OCR, AITask.CLASSIFICATION, AITask.STRUCTURED_EXTRACTION],
    "model_vlm": [AITask.DRAWING_ANALYSIS, AITask.DRAWING_ANALYSIS_VLM],
    "model_reasoning": [AITask.ENGINEERING_REASONING, AITask.EMAIL_DRAFTING],
}

# These legacy fields already store a *catalog key* (not a raw name), have no
# "_provider" sibling, and always resolve to local (confidential) tasks.
_LEGACY_KEY_FIELD_TASKS: dict[str, list[AITask]] = {
    "embedding_model": [AITask.EMBEDDING],
    "reranker_model": [AITask.RERANKING],
}


def _catalog_key_for(model_name: str, provider: str) -> str | None:
    """Find a catalog key whose provider_model + provider matches a legacy raw name."""
    try:
        reg = _registry()
    except Exception:
        return None
    for key, cap in reg.models.items():
        if cap.provider_model == model_name and cap.provider.value == provider:
            return key
    return None


def migrate_from_ai_config() -> dict[str, Any]:
    """If no task_routing override exists yet, seed it from the legacy ai_config.

    Best-effort: legacy values are stored as raw model names + provider strings.
    We resolve each to a catalog key; unresolved entries are skipped (the task
    keeps its YAML default) and logged. Idempotent — does nothing once an
    override exists.
    """
    if _redis_get():
        return {"migrated": False, "reason": "task_routing already present"}

    try:
        from app.api.ai_settings import get_ai_config

        cfg = get_ai_config()
    except Exception as exc:
        return {"migrated": False, "reason": f"ai_config unavailable: {exc}"}

    overlay: dict[str, dict] = {}
    resolved: list[str] = []
    skipped: list[str] = []
    defaults = _registry_defaults()

    for field, tasks in _LEGACY_FIELD_TASKS.items():
        model_name = (cfg.get(field) or "").strip()
        provider = (cfg.get(f"{field}_provider") or "ollama").strip()
        if not model_name:
            continue
        key = _catalog_key_for(model_name, provider)
        if not key:
            skipped.append(f"{field}={model_name}({provider})")
            continue
        is_cloud = provider not in _LOCAL_PROVIDER_KINDS
        for task in tasks:
            base = defaults.get(task.value) or TaskRouting(task=task.value)
            # Put the legacy model first; keep YAML fallbacks after it.
            chain = [key] + [m for m in base.models if m != key]
            update: dict[str, Any] = {"models": chain}
            # A cloud legacy model is only honoured for non-confidential tasks;
            # _enforce_confidential re-locks confidential ones to local.
            if is_cloud:
                update["local_only"] = False
                update["allow_cloud"] = True
            routing = _enforce_confidential(task, base.model_copy(update=update))
            overlay[task.value] = routing.model_dump()
            resolved.append(f"{task.value}→{key}")

    # Catalog-key valued fields (embedding / reranker) — value is the key itself.
    known = known_model_keys()
    for field, tasks in _LEGACY_KEY_FIELD_TASKS.items():
        key = (cfg.get(field) or "").strip()
        if not key:
            continue
        if key not in known:
            skipped.append(f"{field}={key}(unknown key)")
            continue
        for task in tasks:
            base = defaults.get(task.value) or TaskRouting(task=task.value)
            chain = [key] + [m for m in base.models if m != key]
            routing = _enforce_confidential(task, base.model_copy(update={"models": chain}))
            overlay[task.value] = routing.model_dump()
            resolved.append(f"{task.value}→{key}")

    if overlay:
        _redis_set(overlay)
    logger.info("task_routing_migrated", resolved=resolved, skipped=skipped)
    return {"migrated": bool(overlay), "resolved": resolved, "skipped": skipped}
