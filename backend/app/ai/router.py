"""AI Router — single entry point for all AI calls.

Business code must import only from this module, not from ollama_client directly.
This allows swapping models and backends without touching business logic.
"""

from __future__ import annotations

import asyncio as _asyncio
import json
import re
import time as _time
from dataclasses import dataclass
from typing import Any

import structlog

from app.ai.extraction_prompts import (
    CLASSIFY_PROMPT,
    CLASSIFY_SYSTEM,
    EXTRACT_GENERIC_PROMPT,
    EXTRACT_GENERIC_SYSTEM,
    EXTRACT_INVOICE_PROMPT,
    EXTRACT_INVOICE_SYSTEM,
    GENERIC_FIELD_HINTS,
    SUMMARIZE_PROMPT,
    SUMMARIZE_SYSTEM,
)
from app.ai.model_registry import ModelRegistry
from app.ai.ollama_client import generate_json, reasoning_generate
from app.ai.providers.anthropic_provider import AnthropicProvider
from app.ai.providers.base import AIProvider
from app.ai.providers.ollama import OllamaProvider
from app.ai.providers.openai_compatible import OpenAICompatibleProvider
from app.ai.providers.openrouter import OpenRouterProvider
from app.ai.providers.vllm import VLLMProvider
from app.ai.schemas import (
    AIRequest,
    AIResponse,
    AITask,
    ChatMessage,
    ModelCapability,
    ProviderConfig,
    ProviderKind,
)
from app.domain.work_budget_usage import capture_ollama_usage

logger = structlog.get_logger()

# Tasks a bound durable budget context deliberately does not account for.
_UNBUDGETED_RETRIEVAL_TASKS = frozenset({AITask.EMBEDDING, AITask.RERANKING})

# Per-dispatch deadline for cheap vector tasks, and a budget for the whole
# fallback chain. Conversational tasks keep the provider's own timeout: a
# reasoning model legitimately takes minutes, an embedding never does.
_FAST_TASK_DISPATCH_TIMEOUT: dict[AITask, float] = {
    AITask.EMBEDDING: 25.0,
    AITask.RERANKING: 25.0,
}
_FAST_TASK_CHAIN_BUDGET: dict[AITask, float] = {
    AITask.EMBEDDING: 40.0,
    AITask.RERANKING: 40.0,
}


class AIConfidentialityPolicyError(RuntimeError):
    """Raised when an AI request would violate local-only/confidential policy."""


class AIGpuBusyError(RuntimeError):
    """Raised when a local-GPU route is requested while the GPU is held by an
    exclusive job (LoRA training). Fail-fast with a clear message beats
    OOM-ing the training run; cloud routes are unaffected."""


class AIStructuredOutputValidationError(RuntimeError):
    """Raised when a critical structured AI response does not validate."""


_EMAIL_SYSTEM = """Ты — AI-сотрудник {agent_name}. Пишешь деловые письма на русском языке
для промышленного предприятия. Отвечай строго в JSON."""

_EMAIL_PROMPT = """Составь деловое письмо по следующему контексту:

{context_json}

Ответь в JSON:
{{
  "subject": "<тема письма>",
  "body_text": "<тело письма в plain text>",
  "body_html": "<тело письма в HTML>",
  "tone": "formal",
  "risk_flags": []
}}"""

_NL_QUERY_SYSTEM = """Ты — SQL-ассистент. Преобразуй запрос на естественном языке
в структурированный JSON-фильтр. Отвечай строго в JSON."""

_NL_QUERY_PROMPT = """Преобразуй запрос в структурированный фильтр.
Схема данных: {schema_json}

Запрос: {nl_text}

Ответь в JSON:
{{
  "filters": {{"<field>": "<value>"}},
  "sort_by": "<field or null>",
  "sort_order": "desc",
  "limit": 50
}}"""

_CHAT_TITLE_SYSTEM = """Ты называешь чаты в интерфейсе AI-сотрудника.
Ответь только коротким названием на русском языке без кавычек и пояснений."""

_CHAT_TITLE_PROMPT = """Сформулируй краткое название чата по первому запросу пользователя.

Требования:
- 2-5 слов
- до 45 символов
- без точки в конце
- без кавычек
- отражай основной смысл запроса

Запрос:
{message}

Название:"""


def _runtime_ocr_model() -> str:
    """Resolve OCR/extraction model name from runtime AI config (legacy helper)."""
    from app.ai.model_resolver import get_ocr_model

    return get_ocr_model().model


def _runtime_ocr_model_and_provider() -> tuple[str, str]:
    """Resolve OCR/extraction model + provider from runtime AI config."""
    from app.ai.model_resolver import get_ocr_model

    cfg = get_ocr_model()
    return cfg.model, cfg.provider


def _clean_chat_title(title: str, *, fallback: str) -> str:
    cleaned = re.sub(r"\s+", " ", (title or "").strip().strip("\"'«»“”"))
    cleaned = re.sub(r"[.!?…]+$", "", cleaned).strip()
    if not cleaned or len(cleaned) > 80:
        cleaned = _fallback_chat_title(fallback)
    if len(cleaned) > 45:
        cleaned = cleaned[:45].rsplit(" ", 1)[0].strip() or cleaned[:45].strip()
    return cleaned or "Новый чат"


def _fallback_chat_title(first_message: str) -> str:
    text = re.sub(r"\s+", " ", (first_message or "").strip())
    if not text:
        return "Новый чат"
    text = re.sub(
        r"^(пожалуйста|света|выведи|покажи|сделай|напиши|расскажи|найди)\s+",
        "",
        text,
        flags=re.IGNORECASE,
    )
    words = text.split()[:5]
    return " ".join(words)[:45].strip(" ,.;:!?") or "Новый чат"


@dataclass
class CoerceVerdict:
    """Удалось ли привести ответ к запрошенной форме.

    Отдельный тип, а не исключение: «не сошлось» — ещё не приговор кандидату,
    сначала стоит починить локально и переспросить.
    """

    ok: bool
    response: AIResponse
    error: str | None


class AIRouter:
    """Unified AI router — routes tasks to appropriate models.

    The legacy convenience methods below are kept for existing invoice/document
    code. New code should call ``run(AIRequest(...))`` so model choice,
    local-only policy, structured output validation, and tool allowlisting stay
    in one place.
    """

    def __init__(
        self,
        registry: ModelRegistry | None = None,
        providers: dict[ProviderKind, AIProvider] | None = None,
    ) -> None:
        self.registry = registry or ModelRegistry.from_yaml(
            "backend/app/ai/config/model_registry.yaml"
        )
        # Default-node providers, one per kind (keeps the legacy single-node path
        # and lets tests inject stubs by iterating ``providers``). Calls that
        # target a *named* node (multi-machine) build a fresh provider per call —
        # see _resolve_provider.
        # Явно переданные провайдеры (тесты, встраивание) должны выигрывать
        # ВСЕГДА. Раньше их обходил _resolve_provider, как только у провайдера
        # появлялся второй узел: select_instance возвращал именованный узел, и
        # роутер строил настоящего провайдера поверх подставленного. Шов для
        # подмены исчезал молча — тест начинал ходить в живую модель и
        # проверять не то, что заявлено.
        self._injected_kinds: set[ProviderKind] = set()
        if providers is not None:
            self.providers = providers
            self._injected_kinds = set(providers)
        else:
            self.providers = {}
            for kind in self.registry.providers:
                try:
                    self.providers[kind] = self._build_provider(kind, self._default_resolved(kind))
                except Exception:  # noqa: BLE001 — placeholder kinds may be unbuildable
                    pass

    def reload_registry(self) -> int:
        """Перечитать каталог моделей в живом процессе.

        ``ai_router`` — модульный синглтон, а реестр читался единственный раз в
        ``__init__``. Модель, подтянутая через /refresh-models или обнаруженная
        в /live-models, немедленно появлялась в каталоге для GUI и назначалась
        на слот — но резолвер её не видел до перезапуска контейнера. Со стороны
        человека это выглядело так: назначил модель, ничего не изменилось,
        сообщений нет.

        Возвращает число моделей в перечитанном каталоге.
        """
        fresh = ModelRegistry.from_yaml("backend/app/ai/config/model_registry.yaml")
        self.registry = fresh
        # Провайдеры, подставленные снаружи (тесты, встраивание), не трогаем —
        # иначе перезагрузка каталога незаметно вернула бы живые HTTP-вызовы.
        for kind in fresh.providers:
            if kind in self._injected_kinds or kind in self.providers:
                continue
            try:
                self.providers[kind] = self._build_provider(kind, self._default_resolved(kind))
            except Exception:  # noqa: BLE001 — placeholder kinds may be unbuildable
                pass
        logger.info("ai_router_registry_reloaded", models=len(fresh.models))
        return len(fresh.models)

    def use_providers(self, providers: dict[ProviderKind, AIProvider]) -> None:
        """Подменить провайдеров после создания роутера (тесты, встраивание).

        Присваивание ``router.providers = {...}`` со стороны выглядит так же,
        но не помечает провайдеров подставленными — и роутер продолжает
        выбирать УЗЕЛ по живому инвентарю, падая «модель не обслуживается ни
        одним узлом» на имени, которое никуда не уходит. Шов должен быть явным.
        """
        self.providers = providers
        self._injected_kinds = set(providers)

    def _default_resolved(self, kind: ProviderKind):
        from app.ai.provider_registry import select_instance

        return select_instance(kind)

    def _build_provider(self, kind: ProviderKind, resolved) -> AIProvider:
        """Construct a provider bound to a resolved node (base_url + api_key)."""
        base_config = self.registry.providers.get(kind)
        timeout = base_config.timeout_seconds if base_config else 180.0
        extra = resolved.extra or {}
        config = ProviderConfig(
            kind=kind,
            base_url=resolved.base_url,
            api_key=resolved.api_key or None,
            api_key_env=base_config.api_key_env if base_config else None,
            timeout_seconds=timeout,
            is_local=resolved.is_local,
            extra_headers=(extra.get("headers") or {}) if isinstance(extra, dict) else {},
        )
        # A node signed in through the provider's site speaks the protocol its
        # token belongs to (app/ai/provider_oauth.py), whatever its kind.
        api = extra.get("api") if isinstance(extra, dict) else None
        if api == "responses":
            from app.ai.providers.openai_responses import OpenAIResponsesProvider

            return OpenAIResponsesProvider(config)
        if api == "anthropic":
            return AnthropicProvider(config, bearer_auth=True)
        if kind == ProviderKind.OLLAMA:
            return OllamaProvider(config)
        if kind == ProviderKind.VLLM:
            return VLLMProvider(config)
        if kind == ProviderKind.ANTHROPIC:
            return AnthropicProvider(config)
        if kind == ProviderKind.OPENROUTER:
            return OpenRouterProvider(config)
        # Everything else (llama.cpp, LM Studio, OpenAI, and all OpenAI-compatible
        # cloud gateways: Kimi/Moonshot, MiniMax, DashScope, Mistral, Groq,
        # Together, Fireworks, xAI, Cohere, Perplexity, DeepInfra, Cerebras,
        # SambaNova, Nebius, Novita, Hyperbolic, Ollama Cloud, DeepSeek, Gemini)
        # speaks the OpenAI Chat Completions API.
        return OpenAICompatibleProvider(config)

    def _resolve_provider(self, model: ModelCapability):
        """Pick the node for a model and build its provider. Returns (provider, resolved)."""
        from app.ai.provider_registry import _default_instance, select_instance

        if model.provider in self._injected_kinds:
            # Провайдер подставлен снаружи — узел выбирать не из чего и не для
            # чего. Раньше select_instance звали всё равно, и он падал
            # «модель не обслуживается ни одним узлом» на имени, которое
            # никуда не уходит: тест с фиктивным провайдером зависел от того,
            # что реально установлено на живых узлах.
            return self.providers[model.provider], _default_instance(model.provider)

        resolved = select_instance(model.provider, model.provider_model, model.preferred_instance)
        cached = self.providers.get(model.provider)
        # Reuse the cached default-node provider (and any test-injected stub)
        # unless the call targets a specific named node — then build fresh so
        # the right base_url/api_key is used (multi-machine routing).
        if cached is not None and (
            resolved.instance_id is None or model.provider in self._injected_kinds
        ):
            return cached, resolved
        return self._build_provider(model.provider, resolved), resolved

    async def run(self, request: AIRequest) -> AIResponse:
        """Run one AI task through the routing config and validate the result.

        Candidate models and the local/cloud policy come from ``task_routing``
        (the single source of truth, editable from the UI), not from the static
        YAML ``fallback_chain``. The per-call ``confidential`` flag can only
        tighten the configured policy, never loosen it.
        """
        from app.ai.task_routing import get_routing_for
        from app.ai.work_budget_context import current_airouter_budget_context

        routing = get_routing_for(request.task)
        budget_context = current_airouter_budget_context()
        if request.task in _UNBUDGETED_RETRIEVAL_TASKS:
            # Embedding/reranking are retrieval infrastructure, not generation:
            # they are outside the llm_calls dimension. Failing them closed
            # stopped every durable chat turn at its first memory/recipe lookup
            # (live, 2026-10-05); counting them would exhaust the shared call
            # budget on lookups. Explicitly unaccounted, not silently.
            budget_context = None
        # Работаем ТОЛЬКО на модели, которую выбрал оператор. Автоматического
        # запаса нет — решение принято по итогам разбора, и оно снимает целый
        # класс дефектов сразу.
        #
        # Что давала цепочка на практике. Диагноз называл чужую модель: на
        # живом чтении чертежа 10 из 13 упавших вопросов сообщили «Model
        # gemma4:e4b is not served», хотя отвечать пыталась голова, а gemma4
        # просто не скачана. Проба возможностей мерила не ту модель: ответ
        # запасного засчитывался проверяемой. Политика обрывала ход, называя
        # причиной облачную запись из хвоста. И главное — подмена молчаливая:
        # оператор видит в настройках одну модель, а работает другая, и по
        # результату этого не понять.
        #
        # Запас, который нужен осознанно, остаётся: слот «Повторное извлечение»
        # (`ocr_large`) читает второй элемент цепочки САМ и вызывает модель
        # напрямую — это отдельный шаг конвейера, а не тихая замена при сбое.
        # Поэтому хвост по-прежнему хранится, просто роутер его не обходит.
        head = routing.models[0] if routing.models else None
        chosen = request.preferred_model or head
        # Битая ссылка — не выбор оператора. `preferred_model` приходит из
        # agent_config и из резолва слота, где хранится сырое имя модели, и
        # может отстать от каталога. Тогда действующим назначением остаётся
        # маршрут задачи: это не подмена одной рабочей модели другой, а
        # разыменование ссылки, которая никуда не указывает.
        if chosen and chosen != head:
            try:
                self.registry.get_model(chosen)
            except Exception:  # noqa: BLE001 — нет в каталоге
                logger.warning(
                    "ai_route_preferred_model_unknown",
                    task=request.task.value,
                    preferred=chosen,
                    using=head,
                )
                chosen = head
        candidates = [chosen] if chosen else []

        # Merge per-call request with the task's configured policy.
        #
        # Обычно вызов может только ужесточить политику: место вызова знает, что
        # содержимое чувствительно, и ставит confidential=True. Единственное
        # исключение — явное решение оператора, записанное в маршруте
        # (`cloud_override`): оно принимается на экране моделей под
        # предупреждением и должно действовать, иначе выбор облачной модели для
        # такой задачи остаётся декоративным — назначение видно, а вызов всё
        # равно уходит локально или падает политикой.
        operator_allows_cloud = routing.cloud_override and not routing.local_only
        # Второй способ сказать то же самое — для ролей агента. Их модель живёт
        # в agent_config, а не в маршруте задачи: слот «Быстрая» и слот
        # «Оркестратор» делят одну задачу orchestrator_planning, и облачная
        # модель, назначенная только быстрой роли, не могла быть выражена в
        # маршруте — оркестратор остаётся локальным. Место вызова знает, какую
        # именно модель ему дал оператор, и заявляет это явно: названная модель
        # плюс allow_cloud=True. Ослабить политику так можно только для задач
        # вне CONFIDENTIAL_TASKS и только для модели, названной поимённо.
        from app.ai.task_routing import CONFIDENTIAL_TASKS

        caller_named_cloud_model = (
            bool(request.preferred_model)
            and request.allow_cloud
            and request.task not in CONFIDENTIAL_TASKS
        )
        eff_confidential = (routing.local_only and not caller_named_cloud_model) or (
            request.confidential and not (operator_allows_cloud or caller_named_cloud_model)
        )
        eff_allow_cloud = (not eff_confidential) and (request.allow_cloud or routing.allow_cloud)
        if (eff_confidential, eff_allow_cloud) != (request.confidential, request.allow_cloud):
            request = request.model_copy(
                update={"confidential": eff_confidential, "allow_cloud": eff_allow_cloud}
            )

        last_error: Exception | None = None

        # Vector calls answer in seconds or are broken — they must not inherit
        # the provider's 180s conversational timeout. Measured live: a hung
        # Ollama /api/embed held a chat turn for minutes per candidate while the
        # GPU sat idle, and the fallback chain multiplied that by the number of
        # embedding models configured.
        per_call_timeout = _FAST_TASK_DISPATCH_TIMEOUT.get(request.task)
        chain_budget = _FAST_TASK_CHAIN_BUDGET.get(request.task)
        chain_started = _time.perf_counter()

        import contextlib

        from app.ai import gpu_auto_switch

        filtered_candidates = [name for name in candidates if name]
        for model_name in filtered_candidates:
            if chain_budget is not None and _time.perf_counter() - chain_started > chain_budget:
                logger.warning(
                    "ai_route_chain_budget_exhausted",
                    task=request.task.value,
                    budget_seconds=chain_budget,
                    tried=filtered_candidates[: filtered_candidates.index(model_name)],
                )
                break
            # An unknown/unresolvable candidate (e.g. an agent slot pointing at a
            # model no longer in the catalog) must not abort the whole turn — skip
            # to the next configured candidate. Confidentiality policy errors are
            # NOT caught here: they propagate as a hard stop (below).
            use_auto_switch = False
            try:
                model = self.registry.get_model(model_name)
                provider, resolved = self._resolve_provider(model)
                use_auto_switch = bool(
                    (
                        request.precision_auto_switch
                        or request.task in gpu_auto_switch.PRECISION_AUTO_SWITCH_TASKS
                    )
                    and model.provider not in getattr(self, "_injected_kinds", ())
                )
                if not use_auto_switch and model.provider not in getattr(
                    self, "_injected_kinds", ()
                ):
                    # GPU-Ollama and Strata never share the card: the one that
                    # does not own it right now is refused with the reason.
                    from app.ai import gpu_runtime

                    has_explicit_gpu = resolved is not None and "gpu_device" in (
                        getattr(resolved, "extra", None) or {}
                    )
                    if has_explicit_gpu:
                        gpu_runtime.check_call(
                            model.provider.value,
                            getattr(resolved, "base_url", None),
                            model.provider_model,
                            device_id=resolved.gpu_device_id,
                        )
                    else:
                        gpu_runtime.check_call(
                            model.provider.value,
                            getattr(resolved, "base_url", None),
                            model.provider_model,
                        )
            except (KeyError, ValueError, RuntimeError) as exc:
                # RuntimeError сюда добавлен по живому разбору: «модель не
                # обслуживается ни одним узлом» приходит именно им, и раньше
                # она НЕ ловилась. Достаточно было, чтобы второй кандидат
                # цепочки оказался не скачан, — и он обрывал перебор, подменяя
                # собой настоящую причину. В журнале оцифровки чертежа стояло
                # «Model qwen3-vl … is not served by any enabled ollama node»,
                # тогда как в действительности первый кандидат упёрся в
                # дневной лимит облачного провайдера. Диагноз указывал на
                # чужую модель.
                last_error = exc
                logger.warning(
                    "ai_route_model_unresolved",
                    task=request.task.value,
                    model=model_name,
                    error=str(exc) or exc.__class__.__name__,
                )
                continue
            self._enforce_policy(
                request, model, resolved
            )  # policy errors are not per-model failures
            # Resolve effective thinking: per-call override → per-assignment
            # (task_routing.thinking) → model catalog default. The per-task layer
            # lets the same model reason in one slot and not in another.
            eff_thinking = request.thinking
            if eff_thinking is None:
                eff_thinking = routing.thinking
            if eff_thinking is None:
                eff_thinking = model.thinking_enabled if model.thinking_supported else False
            if request.thinking is not eff_thinking:
                request = request.model_copy(update={"thinking": eff_thinking})
            # Resolve effective reasoning-effort level: per-call → per-assignment
            # (task_routing.thinking_level) → model catalog default. Only
            # meaningful when thinking is ON and the model offers levels
            # (explicit curation, or auto-derived for providers where the
            # level parameter is a guaranteed wire feature — see
            # effective_thinking_levels); a hard "thinking off" always wins.
            from app.ai.thinking_params import effective_thinking_levels

            model_levels = effective_thinking_levels(
                model.thinking_supported, model.provider.value, model.thinking_levels
            )
            eff_level: str | None = None
            if eff_thinking and model_levels:
                eff_level = request.thinking_level
                if eff_level is None:
                    eff_level = routing.thinking_level
                if eff_level is None:
                    eff_level = model.thinking_level_default or "medium"
                if eff_level not in model_levels:
                    eff_level = model_levels[0]  # clamp: defensive against stale overrides
            if request.thinking_level != eff_level:
                request = request.model_copy(update={"thinking_level": eff_level})
            eff_loop: bool | None = None
            if getattr(model, "loop_supported", False):
                eff_loop = request.loop
                if eff_loop is None:
                    eff_loop = routing.loop
                if eff_loop is None:
                    eff_loop = bool(getattr(model, "loop_enabled", False))
            if request.loop is not eff_loop:
                request = request.model_copy(update={"loop": eff_loop})
            logical_call_no = None
            if budget_context is not None:
                # This check deliberately precedes server startup/client creation.
                # The bound durable slice supports proven single-POST chat/structured
                # paths (local Ollama/Strata, and cloud single-POST when opted in).
                extra_kwargs = (
                    {"cloud_override": True} if getattr(routing, "cloud_override", False) else {}
                )
                logical_call_no = await budget_context.begin_airouter_call(
                    provider=model.provider.value,
                    task=request.task.value,
                    has_images=bool(request.images),
                    **extra_kwargs,
                )
            # Container-bound servers (vLLM/llama.cpp) are started on demand and
            # auto-stopped when idle; bring the target up before dispatching.
            try:
                from app.ai import server_lifecycle

                await server_lifecycle.ensure_running(model.provider.value)
            except Exception as exc:
                logger.debug("ensure_server_running_failed", model=model_name, error=str(exc))
            started = _time.perf_counter()
            switch_cm = (
                gpu_auto_switch.precision_gpu_session(
                    model.provider.value,
                    model.provider_model,
                    base_url=getattr(resolved, "base_url", None),
                    reason=request.task.value,
                )
                if use_auto_switch
                else contextlib.nullcontext()
            )
            try:
                async with switch_cm:
                    if use_auto_switch:
                        from app.ai import gpu_runtime

                        has_explicit_gpu = resolved is not None and "gpu_device" in (
                            getattr(resolved, "extra", None) or {}
                        )
                        if has_explicit_gpu:
                            gpu_runtime.check_call(
                                model.provider.value,
                                getattr(resolved, "base_url", None),
                                model.provider_model,
                                device_id=resolved.gpu_device_id,
                            )
                        else:
                            gpu_runtime.check_call(
                                model.provider.value,
                                getattr(resolved, "base_url", None),
                                model.provider_model,
                            )
                    deadline = chain_started + chain_budget if chain_budget is not None else None
                    response = await self._run_candidate(
                        provider,
                        request,
                        model,
                        per_call_timeout=per_call_timeout,
                        deadline=deadline,
                        budget_context=budget_context,
                        logical_call_no=logical_call_no,
                    )
                response.proposed_tool_calls = self._filter_tool_calls(request, response)
                # Reranking providers deliberately return scores=[] instead of
                # raising when a model technically responds but can't produce a
                # real relevance signal (e.g. a reranker GGUF whose /api/embed
                # yields an all-zero vector on some Ollama builds — see
                # OllamaProvider.rerank). Treated as success that response would
                # short-circuit the whole fallback_chain on the very first
                # candidate, silently disabling reranking everywhere even though
                # later candidates in the chain work fine. Fall through instead,
                # same as any other failed candidate; only give up and return
                # the empty response once every candidate has been tried.
                if (
                    request.task == AITask.RERANKING
                    and not response.scores
                    and (request.metadata or {}).get("documents")
                ):
                    last_error = None
                    logger.warning(
                        "ai_route_reranker_empty_scores",
                        task=request.task.value,
                        model=model_name,
                    )
                    if model_name != filtered_candidates[-1]:
                        continue
                # Успех записан внутри `_run_candidate` — по попытке, а не по
                # кандидату: иначе переспросы и спуски по лестнице формата не
                # видны в счётчиках. Второй записи здесь быть не должно, и
                # именно она удваивала латентность, токены и стоимость каждого
                # успешного вызова.
                return response
            except Exception as exc:
                last_error = exc
                # Several exceptions that matter here stringify to "" —
                # httpx.ReadTimeout most of all — which turned a deadline into
                # an empty log line and an unexplained fallback. Always carry
                # the type so the reason survives.
                error_text = str(exc) or exc.__class__.__name__
                self._record_telemetry(request, model, started, ok=False, error=error_text)
                logger.warning(
                    "ai_route_model_failed",
                    task=request.task.value,
                    model=model_name,
                    error=error_text,
                    error_type=exc.__class__.__name__,
                )

        if last_error:
            raise last_error
        raise KeyError(f"No model configured for task {request.task.value}")

    def _record_telemetry(
        self,
        request: AIRequest,
        model: ModelCapability,
        started: float,
        *,
        ok: bool,
        response: AIResponse | None = None,
        error: str | None = None,
    ) -> None:

        try:
            from app.ai import telemetry
            from app.observability import tracing

            usage = response.usage if response else None
            latency_ms = int((_time.perf_counter() - started) * 1000)
            trace_ctx = tracing.current_trace_context()
            trace_id = trace_ctx.trace_id if trace_ctx is not None else None
            in_tok = usage.input_tokens if usage else None
            out_tok = usage.output_tokens if usage else None
            cr_tok = usage.cache_read_input_tokens if usage else None
            cw_tok = usage.cache_creation_input_tokens if usage else None
            telemetry.record_call(
                task=request.task.value,
                model=model.name,
                provider=model.provider.value,
                latency_ms=latency_ms,
                ok=ok,
                input_tokens=in_tok,
                output_tokens=out_tok,
                cache_read_tokens=cr_tok,
                cache_creation_tokens=cw_tok,
                trace_id=trace_id,
                error=error,
            )
            operation = "embeddings" if request.task == AITask.EMBEDDING else "chat"
            tracing.record_genai_span(
                operation=operation,
                system=model.provider.value,
                model=model.provider_model or model.name,
                task=request.task.value,
                latency_ms=latency_ms,
                ok=ok,
                input_tokens=in_tok,
                output_tokens=out_tok,
                cache_read_tokens=cr_tok,
                cache_creation_tokens=cw_tok,
                error=error,
            )
            if ok and response and not model.local_only and usage is not None:
                from app.ai.cloud_spend_guard import estimate_and_record_cloud_call_cost

                estimate_and_record_cloud_call_cost(
                    model.name,
                    usage.input_tokens,
                    usage.output_tokens,
                    usage.cache_read_input_tokens,
                    usage.cache_creation_input_tokens,
                )
        except Exception as exc:
            logger.debug("ai_telemetry_record_failed", model=model.name, error=str(exc))

    def _enforce_policy(self, request: AIRequest, model: ModelCapability, resolved=None) -> None:
        if resolved is not None:
            is_local = resolved.is_local
        else:
            provider = self.registry.providers.get(model.provider)
            is_local = provider.is_local if provider else False
        cloud_requested = not is_local or not model.local_only
        if request.confidential and cloud_requested:
            raise AIConfidentialityPolicyError(
                f"Confidential task {request.task.value} cannot use non-local model {model.name}"
            )
        if cloud_requested and not request.allow_cloud:
            raise AIConfidentialityPolicyError(
                f"Cloud model {model.name} requires allow_cloud=True"
            )
        if cloud_requested:
            from app.ai.cloud_spend_guard import enforce_daily_cloud_spend_limit

            enforce_daily_cloud_spend_limit()
        if is_local:
            # Soft GPU lock: while LoRA training holds the card, local
            # inference fails fast with a human-readable reason instead of
            # OOM-ing the training container. Best-effort — a Redis hiccup
            # must not take down normal routing.
            try:
                from app.ai import gpu_lock

                dev_id = getattr(resolved, "gpu_device_id", 0) if resolved is not None else 0
                if dev_id is not None:
                    locked = (
                        gpu_lock.is_locked()
                        if dev_id == 0
                        else gpu_lock.is_locked(device_id=dev_id)
                    )
                    if locked:
                        raise AIGpuBusyError(gpu_lock.LOCK_MESSAGE)
            except AIGpuBusyError:
                raise
            except Exception:  # noqa: BLE001
                pass

    async def _dispatch(
        self,
        provider: AIProvider,
        request: AIRequest,
        model: ModelCapability,
    ) -> AIResponse:
        provider_model = model.provider_model
        # Провайдер знает только имя модели, а формат ответа зависит от её
        # возможностей: строгую JSON-схему принимает не каждая. Передаём факт
        # из каталога, чтобы OpenAI-совместимый шлюз не выбирал вслепую.
        request = request.model_copy(
            update={
                "metadata": {
                    **(request.metadata or {}),
                    # Поля запроса и ключи metadata — один и тот же канал,
                    # сведённый здесь: провайдеры читают metadata, а вызывающий
                    # волен пользоваться типизованными полями. Поле выигрывает у
                    # ключа, потому что оно явнее.
                    **(
                        {"num_predict": request.max_output_tokens}
                        if request.max_output_tokens is not None
                        else {}
                    ),
                    **(
                        {"inference_params": request.inference_params}
                        if request.inference_params is not None
                        else {}
                    ),
                    "structured_output_supported": bool(model.supports_structured_output),
                    # Окно контекста модели знает только каталог, а ограничивает
                    # его провайдер — до сих пор одной константой на всех.
                    # Модель с окном 131072 получала 65536, а модель с окном
                    # 8192 могла получить запрос вчетверо больше, чем держит.
                    "model_max_context_tokens": model.max_context_tokens,
                }
            }
        )
        # Inject inference parameters from profile unless caller explicitly set them
        if not request.metadata.get("inference_params"):
            try:
                from app.ai.parameter_profiles import get_inference_params

                params = get_inference_params(request.task)
                request = request.model_copy(
                    update={"metadata": {**request.metadata, "inference_params": params}}
                )
            except Exception:
                pass

        if request.task == AITask.EMBEDDING:
            return await provider.embedding(request, provider_model)
        if request.task == AITask.RERANKING:
            return await provider.rerank(request, provider_model)

        pii_session = None
        if not getattr(provider, "is_local", True) and request.metadata.get("pii_vault", True):
            from app.ai.pii_vault import detokenize_ai_response, tokenize_ai_request

            request, pii_session = tokenize_ai_request(request)

        if request.task == AITask.TOOL_CALLING:
            response = await provider.tool_calling(request, provider_model)
        # Vision only when images are actually supplied — a model having the
        # vision modality must still serve text-only requests via chat.
        elif request.images:
            response = await provider.vision(request, provider_model)
        elif request.response_schema is not None:
            response = await provider.structured_extract(request, provider_model)
        else:
            response = await provider.chat(request, provider_model)

        if pii_session is not None and pii_session.mapping_size() > 0:
            return detokenize_ai_response(response, pii_session)
        return response

    async def _run_candidate(
        self,
        provider: AIProvider,
        request: AIRequest,
        model: ModelCapability,
        *,
        per_call_timeout: float | None,
        deadline: float | None,
        budget_context: Any | None = None,
        logical_call_no: int | None = None,
    ) -> AIResponse:
        """Одна модель, но несколько попыток получить от неё нужный формат.

        Раньше невалидный ответ означал переход к СЛЕДУЮЩЕЙ модели цепочки —
        то есть модель, которая прекрасно прочитала лист и лишь оформила ответ
        не так, теряла свою работу целиком. На живом чтении чертежа это стоило
        трёх проходов из пяти.

        Порядок восстановления: локальный ремонт (снять markdown-обёртку,
        достать JSON из прозы) → один переспрос с текстом ошибки → спуск на
        ступень ниже по лестнице принуждения → и только затем следующий
        кандидат. Отказ ПРОВОДА (400 на само требование формата) переспрос не
        тратит: он лечится спуском немедленно.

        Жёсткие стопы (политика конфиденциальности, занятый GPU) сюда не
        попадают — они поднимаются из `_enforce_policy` до вызова.
        """
        from app.ai import output_format as fmt

        contract = fmt.initial_contract(request, model, model.provider.value)
        attempt_request = fmt.attach(request, contract) if contract else request
        if contract is not None:
            logger.debug(
                "ai_format_contract",
                task=request.task.value,
                model=model.name,
                mechanism=contract.mechanism.value,
                ladder=[m.value for m in contract.ladder],
            )
        max_reasks = self._max_reasks(request)
        reasks = 0
        provider_attempt = 0

        while True:
            started = _time.perf_counter()
            provider_attempt += 1

            async def dispatch_once() -> AIResponse:
                if budget_context is None:
                    return await self._dispatch(provider, attempt_request, model)
                operation_key = await budget_context.prepare_provider_call(
                    logical_call_no=logical_call_no,
                    provider=model.provider.value,
                    provider_attempt=provider_attempt,
                    request={
                        "task": request.task.value,
                        "model": model.name,
                        "provider_model": model.provider_model,
                        "provider_attempt": provider_attempt,
                        "request": attempt_request.model_dump(mode="json"),
                    },
                )
                with capture_ollama_usage(
                    provider=model.provider.value, model=model.provider_model
                ) as usage:
                    try:
                        response = await self._dispatch(provider, attempt_request, model)
                    except BaseException:
                        # Once provider dispatch was crossed, both an error and task
                        # cancellation consume the reservation. Revalidate before a
                        # format retry/fallback can be considered by the caller.
                        await budget_context.charge_provider_call(
                            operation_key, usage_evidence=usage.evidence
                        )
                        await budget_context.assert_airouter_current()
                        raise
                    await budget_context.charge_provider_call(
                        operation_key, usage_evidence=usage.evidence
                    )
                await budget_context.assert_airouter_current()
                return response

            try:
                response = await (
                    _asyncio.wait_for(
                        dispatch_once(),
                        timeout=per_call_timeout,
                    )
                    if per_call_timeout is not None
                    else dispatch_once()
                )
            except Exception as exc:
                if contract is not None and fmt.classify_wire_rejection(exc):
                    lower = fmt.degrade(contract)
                    if lower is not None and self._budget_left(deadline, started):
                        logger.warning(
                            "ai_format_degraded",
                            task=request.task.value,
                            model=model.name,
                            **{"from": contract.mechanism.value},
                            to=lower.mechanism.value,
                            cause="wire_rejection",
                        )
                        contract = lower
                        attempt_request = fmt.attach(request, contract)
                        continue
                raise

            verdict = self._coerce_structured_output(attempt_request, response)
            if verdict.ok:
                self._record_telemetry(request, model, started, ok=True, response=verdict.response)
                return verdict.response

            self._record_telemetry(request, model, started, ok=True, response=response)

            if reasks < max_reasks and self._budget_left(deadline, started):
                reasks += 1
                logger.warning(
                    "ai_format_reask",
                    task=request.task.value,
                    model=model.name,
                    attempt=reasks,
                    max_reasks=max_reasks,
                    error=str(verdict.error)[:300],
                )
                attempt_request = self._with_correction(
                    attempt_request, response, verdict.error, contract
                )
                if contract is not None:
                    contract = fmt.with_attempt(contract, reasks)
                continue

            lower = fmt.degrade(contract) if contract is not None else None
            if lower is not None and self._budget_left(deadline, started):
                logger.warning(
                    "ai_format_degraded",
                    task=request.task.value,
                    model=model.name,
                    **{"from": contract.mechanism.value},
                    to=lower.mechanism.value,
                    cause="schema_mismatch",
                )
                contract = lower
                attempt_request = fmt.attach(request, contract)
                reasks = 0
                continue

            logger.warning(
                "ai_format_exhausted",
                task=request.task.value,
                model=model.name,
                error=str(verdict.error)[:300],
            )
            return self._final_verdict(request, verdict)

    @staticmethod
    def _budget_left(deadline: float | None, last_started: float) -> bool:
        """Хватит ли бюджета цепочки ещё на одну попытку такой же длины.

        Без этой оценки переспрос съедал бы бюджет, отведённый на ВСЮ цепочку,
        и следующие кандидаты не пробовались бы вовсе.
        """
        if deadline is None:
            return True
        now = _time.perf_counter()
        return now + (now - last_started) < deadline

    @staticmethod
    def _max_reasks(request: AIRequest) -> int:
        """Сколько раз переспрашивать ОДНУ модель при невалидном ответе."""
        per_call = (request.metadata or {}).get("format_max_reasks")
        if isinstance(per_call, int) and per_call >= 0:
            return per_call
        try:
            from app.config import settings

            return max(0, int(getattr(settings, "ai_format_max_reasks", 1)))
        except Exception:  # noqa: BLE001 — настройка не должна ронять маршрут
            return 1

    @staticmethod
    def _with_correction(
        request: AIRequest,
        response: AIResponse,
        error: str | None,
        contract: Any,
    ) -> AIRequest:
        """Тот же запрос плюс неудачный ответ и требование его исправить.

        Именно ДОБАВЛЕННЫЕ сообщения, а не заменённый промпт: подмена промпта
        потеряла бы картинку и системную часть — то есть у читателя чертежа не
        осталось бы ни листа, ни роли.

        Последним обязан быть `user`: заканчивать историю сообщением
        ассистента — это assistant prefill, который на всех актуальных моделях
        Claude возвращает 400.
        """
        from app.ai.schemas import ChatMessage
        from app.ai.structured_output import correction_prompt

        schema = getattr(contract, "schema", None) or request.response_schema
        failed = (response.text or "")[:2000]
        messages = [*request.messages]
        if failed:
            messages.append(ChatMessage(role="assistant", content=failed))
        messages.append(
            ChatMessage(
                role="user", content=correction_prompt(error or "ответ не по схеме", schema)
            )
        )
        return request.model_copy(update={"messages": messages})

    def _coerce_structured_output(self, request: AIRequest, response: AIResponse) -> CoerceVerdict:
        """Привести ответ к запрошенной схеме, ничего не бросая.

        Отделено от `_final_verdict`, потому что «не сошлось» — ещё не приговор:
        сначала стоит починить локально и переспросить, и только потом решать,
        считать ли кандидата провалившимся.
        """
        from app.ai.structured_output import parse_json_output

        schema = request.response_schema
        if schema is not None:
            if isinstance(response.data, schema):
                return CoerceVerdict(True, response, None)
            payload = response.data
            if payload is None or isinstance(payload, str):
                text = response.text or "{}"
                payload = parse_json_output(text)
                if payload is None:
                    try:
                        payload = json.loads(text)
                    except Exception:
                        payload = {}
            try:
                response.data = schema.model_validate(payload)
            except Exception as exc:
                # Данные были, но схему не прошли — раньше текст ответа тут не
                # пробовали вовсе, хотя починка часто спасает именно его.
                repaired = parse_json_output(response.text or "")
                if repaired is not None and repaired is not payload:
                    try:
                        response.data = schema.model_validate(repaired)
                        return CoerceVerdict(True, response, None)
                    except Exception:  # noqa: BLE001 — ремонт не помог
                        pass
                logger.warning(
                    "structured_output_validation_failed",
                    schema=getattr(schema, "__name__", str(schema)),
                    error=str(exc),
                )
                return CoerceVerdict(False, response, str(exc))
            return CoerceVerdict(True, response, None)

        # Схема пришла словарём (весь cad_recognize так и делает) — раньше
        # такой запрос роутер не проверял ВООБЩЕ, и негодный ответ молча
        # уходил вызывающему как успех.
        from app.ai.output_format import requested_schema
        from app.ai.structured_output import validate_against_schema

        raw_schema = requested_schema(request)
        if raw_schema is None:
            return CoerceVerdict(True, response, None)
        payload = response.data if isinstance(response.data, dict) else None
        if payload is None:
            payload = parse_json_output(response.text or "")
        if payload is None:
            return CoerceVerdict(False, response, "ответ не разобран как JSON")
        problem = validate_against_schema(payload, raw_schema)
        if problem:
            return CoerceVerdict(False, response, problem)
        return CoerceVerdict(True, response, None)

    def _final_verdict(self, request: AIRequest, verdict: CoerceVerdict) -> AIResponse:
        """Что делать, когда починить формат не удалось.

        Правило прежнее: для конфиденциальных задач и извлечения невалидный
        ответ — отказ кандидата, для остальных — предупреждение и ответ как
        есть.
        """
        if request.response_schema is not None and (
            request.confidential
            or request.task
            in {
                AITask.INVOICE_OCR,
                AITask.STRUCTURED_EXTRACTION,
                AITask.DRAWING_ANALYSIS,
                AITask.DRAWING_ANALYSIS_VLM,
            }
        ):
            raise AIStructuredOutputValidationError(
                f"Structured output validation failed for {request.task.value}: {verdict.error}"
            )
        return verdict.response

    def _validate_structured_output(self, request: AIRequest, response: AIResponse) -> AIResponse:
        schema = request.response_schema
        if schema is None:
            return response
        if schema and isinstance(response.data, schema):
            return response

        # Try Pydantic validation on data first
        payload: Any = response.data
        if payload is None:
            # Fall back to structured_output extractor for weak model text responses
            from app.ai.structured_output import parse_json_output

            text = response.text or "{}"
            payload = parse_json_output(text)
            if payload is None:
                try:
                    payload = json.loads(text)
                except Exception:
                    payload = {}

        try:
            response.data = schema.model_validate(payload)
        except Exception as exc:
            logger.warning(
                "structured_output_validation_failed",
                schema=schema.__name__ if hasattr(schema, "__name__") else str(schema),
                error=str(exc),
            )
            if request.confidential or request.task in {
                AITask.INVOICE_OCR,
                AITask.STRUCTURED_EXTRACTION,
                AITask.DRAWING_ANALYSIS,
                AITask.DRAWING_ANALYSIS_VLM,
            }:
                raise AIStructuredOutputValidationError(
                    f"Structured output validation failed for {request.task.value}: {exc}"
                ) from exc
        return response

    def _filter_tool_calls(
        self,
        request: AIRequest,
        response: AIResponse,
    ):
        if not request.tools:
            return []
        allowed = {tool.name for tool in request.tools}
        return [call for call in response.proposed_tool_calls if call.name in allowed]

    def _ocr_model_and_provider(self) -> tuple[str, str]:
        """Return (model, provider) for OCR tasks via model_resolver (A5: this
        already reads task_routing, not ai_config — the docstring said
        "from ai_config" after the call beneath it had already migrated)."""
        from app.ai.model_resolver import get_ocr_model

        cfg = get_ocr_model()
        return cfg.model, cfg.provider

    def _ocr_temperature(self, task: AITask = AITask.INVOICE_OCR) -> float:
        """Return temperature for OCR/classification tasks from the active profile."""
        try:
            from app.ai.parameter_profiles import get_inference_params

            return float(get_inference_params(task).get("temperature", 0.0))
        except Exception:
            return 0.0

    async def extract_invoice(self, text: str) -> dict:
        model, provider = self._ocr_model_and_provider()
        logger.info("extract_invoice_model", model=model, provider=provider)
        prompt = EXTRACT_INVOICE_PROMPT.format(text=text[:24000])
        return await generate_json(
            prompt,
            model=model,
            provider=provider,
            system=EXTRACT_INVOICE_SYSTEM,
            temperature=self._ocr_temperature(AITask.INVOICE_OCR),
            max_tokens=8192,
            timeout_seconds=240.0,
        )

    async def extract_invoice_with_model(self, text: str, model: str, provider: str) -> dict:
        """Re-extract invoice using a specific (usually larger) model."""
        logger.info("extract_invoice_fallback_model", model=model, provider=provider)
        prompt = EXTRACT_INVOICE_PROMPT.format(text=text[:24000])
        return await generate_json(
            prompt,
            model=model,
            provider=provider,
            system=EXTRACT_INVOICE_SYSTEM,
            temperature=0.0,
            max_tokens=8192,
            timeout_seconds=300.0,
        )

    async def extract_document_fields(self, text: str, doc_type: str) -> dict:
        """Extract editable fields from a non-invoice document (letter/contract/etc.).

        Returns ``{"summary": str, "fields": [{"name", "value", "confidence"}]}``.
        Strictly local (confidential OCR model), same as invoice extraction.
        """
        model, provider = self._ocr_model_and_provider()
        logger.info("extract_generic_model", model=model, provider=provider, doc_type=doc_type)
        hints = GENERIC_FIELD_HINTS.get(doc_type, "key parties, dates, numbers, amounts, subject")
        prompt = EXTRACT_GENERIC_PROMPT.format(
            doc_type=doc_type, text=text[:8000], field_hints=hints
        )
        return await generate_json(
            prompt,
            model=model,
            provider=provider,
            system=EXTRACT_GENERIC_SYSTEM,
            temperature=self._ocr_temperature(AITask.INVOICE_OCR),
            max_tokens=4096,
            timeout_seconds=180.0,
        )

    async def classify_document(self, text: str) -> dict:
        model, provider = self._ocr_model_and_provider()
        logger.info("classify_document_model", model=model, provider=provider)
        prompt = CLASSIFY_PROMPT.format(text=text[:3000])
        return await generate_json(
            prompt,
            model=model,
            provider=provider,
            system=CLASSIFY_SYSTEM,
            temperature=self._ocr_temperature(AITask.CLASSIFICATION),
            max_tokens=160,
        )

    async def summarize_document(self, text: str) -> dict:
        model, provider = self._ocr_model_and_provider()
        prompt = SUMMARIZE_PROMPT.format(text=text[:4000])
        return await generate_json(
            prompt,
            model=model,
            provider=provider,
            system=SUMMARIZE_SYSTEM,
            temperature=self._ocr_temperature(AITask.LONG_CONTEXT_SUMMARIZATION),
        )

    async def generate_email(self, context: dict) -> dict:
        import json

        from app.ai.agent_config import get_builtin_agent_config

        prompt = _EMAIL_PROMPT.format(context_json=json.dumps(context, ensure_ascii=False))
        raw = await reasoning_generate(
            prompt,
            system=_EMAIL_SYSTEM.format(agent_name=get_builtin_agent_config().agent_name),
            format_json=True,
            confidential=True,
        )
        import json as _json

        try:
            return _json.loads(raw) if isinstance(raw, str) else raw
        except Exception:
            return {"subject": "", "body_text": raw, "body_html": None, "risk_flags": []}

    async def generate_chat_title(self, first_message: str) -> str:
        response = await self.run(
            AIRequest(
                task=AITask.CLASSIFICATION,
                messages=[
                    ChatMessage(role="system", content=_CHAT_TITLE_SYSTEM),
                    ChatMessage(
                        role="user",
                        content=_CHAT_TITLE_PROMPT.format(message=first_message[:1500]),
                    ),
                ],
                confidential=True,
                allow_cloud=False,
            )
        )
        return _clean_chat_title(response.text or "", fallback=first_message)

    async def analyze_email_style(self, emails_text: str, count: int) -> dict:
        from app.ai.model_resolver import get_ocr_model

        ocr_cfg = get_ocr_model()
        system = """You are a communication style analyzer for business emails.
Analyze the writing style of emails and provide recommendations. Respond in JSON only."""
        prompt = f"""Analyze the writing style of these {count} emails:

{emails_text[:3000]}

Respond with JSON:
{{
  "tone": "formal|friendly|neutral",
  "language": "ru|en|mixed",
  "greeting_style": "<typical greeting>",
  "closing_style": "<typical closing>",
  "avg_length": <average word count>,
  "recommendations": ["<recommendation 1>", "<recommendation 2>"]
}}"""
        return await generate_json(
            prompt,
            model=ocr_cfg.model,
            provider=ocr_cfg.provider,
            system=system,
            timeout_seconds=30.0,
        )

    async def nl_to_query(self, nl: str, schema: dict | None = None) -> dict:
        import json

        prompt = _NL_QUERY_PROMPT.format(
            nl_text=nl,
            schema_json=json.dumps(schema or {}, ensure_ascii=False),
        )
        raw = await reasoning_generate(prompt, system=_NL_QUERY_SYSTEM, format_json=True)
        import json as _json

        try:
            return _json.loads(raw) if isinstance(raw, str) else raw
        except Exception:
            return {"filters": {}, "sort_by": None, "sort_order": "desc", "limit": 50}


ai_router = AIRouter()
