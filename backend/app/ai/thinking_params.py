"""Single source of truth for translating (thinking, thinking_level) into the
HTTP parameters each provider family expects.

Every provider speaks a different dialect for chain-of-thought control:
  - Ollama: a ``think`` field — bool, or (for models that support it) a
    qualitative level string sent directly.
  - OpenAI-compatible reasoning-effort family (OpenAI o-series, gpt-oss on
    Ollama/vLLM, Groq, xAI, DashScope/Qwen, Cerebras, Ollama Cloud):
    ``reasoning_effort: "none"|"low"|"medium"|"high"``.
  - OpenRouter: ``reasoning: {enabled, effort}``.
  - llama.cpp / vLLM serving a Qwen3-family chat template: only a binary
    ``chat_template_kwargs.enable_thinking`` switch — no granular level.
  - Anthropic: ``thinking: {type, budget_tokens}`` — level maps to a token
    budget, not a string.

``thinking=False`` always yields the provider's hard-off params; ``level`` is
ignored in that case. Callers should already have clamped ``level`` to the
model's declared ``ModelCapability.thinking_levels`` (see
``AIRouter.run``/``agent_loop._thinking_level``) — this module does not know
about the model catalog, only about provider wire formats.
"""

from __future__ import annotations

import re
from typing import Any, Literal

ThinkingLevel = Literal["low", "medium", "high", "max", "xhigh"]

# Providers whose OpenAI-compatible surface accepts a `reasoning_effort`
# string. Shared between the AIRouter path (providers/openai_compatible.py,
# keyed by ProviderKind.value) and the builtin-agent chat loop
# (agent_loop.py, keyed by the user-configured provider string — a superset
# that also includes the "qwen" alias for DashScope/Qwen).
REASONING_EFFORT_PROVIDERS = frozenset(
    {
        "ollama_cloud",
        "openai",
        "groq",
        "xai",
        "dashscope",
        "qwen",
        "cerebras",
        # Gemini (совместимый эндпоинт): reasoning_effort none/minimal/low/high
        # проверены живым вызовом 2026-09-28; до этого рассуждение не
        # передавалось вовсе.
        "gemini",
        # Strata: reasoning_effort none/low/medium/high (serve/server.py,
        # SHARED_KEYS) — "none" is its hard off.
        "strata",
    }
)

# Anthropic extended-thinking budget table. Levels are a UX convenience over
# the raw token budget the API actually wants; "medium" (4096) intentionally
# differs from the historical flat default (2048) — see _DEFAULT_THINKING_BUDGET
# for the value used when no level is resolved (e.g. no catalog entry marks
# the model as level-capable yet), which stays exactly what it was before this
# module existed, for backward compatibility.
ANTHROPIC_THINKING_BUDGET_TOKENS: dict[str, int] = {
    "low": 1024,
    "medium": 4096,
    "high": 16384,
}
ANTHROPIC_DEFAULT_THINKING_BUDGET = 2048


def _anthropic_takes_budget_tokens(provider_model: str) -> bool:
    """Does THIS Claude model still accept ``thinking.budget_tokens``?

    Anthropic replaced the fixed thinking budget with adaptive thinking. On
    every model from the 4.6 generation onward the old shape is not merely
    deprecated: ``{"type": "enabled", "budget_tokens": N}`` returns a 400 on
    Opus 5 / 4.8 / 4.7, Sonnet 5 and the Fable/Mythos 5 family. We were sending
    exactly that shape to every Claude model, so any request with thinking on
    failed at the wire and the router silently moved to the next candidate —
    the cloud model looked "not chosen" rather than "rejected".

    Only Haiku 4.5 and older still take a budget. Anything we cannot parse is
    treated as current-generation: every model released from here on is
    adaptive, so that is the guess that ages correctly.
    """
    name = (provider_model or "").lower()
    # Two naming orders have shipped: "claude-opus-4-6" (family first) and the
    # older "claude-3-5-sonnet" (version first). Both must parse, or a 3.x model
    # falls through to the adaptive branch it cannot accept.
    match = re.search(r"claude-(?:[a-z]+)-(\d+)(?:[-.](\d+))?", name) or re.search(
        r"claude-(\d+)(?:[-.](\d+))?-[a-z]", name
    )
    if not match:
        return False
    major = int(match.group(1))
    minor = int(match.group(2) or 0)
    return (major, minor) < (4, 6)


def anthropic_thinking_payload(provider_model: str, level: ThinkingLevel | None) -> dict[str, Any]:
    """Request fields that turn thinking ON for one Claude model.

    Returns the adaptive shape plus a reasoning effort for current models, and
    the legacy budget for pre-4.6 ones. ``max_tokens`` is the caller's business
    — only the legacy branch needs it raised, and only the caller knows what it
    already asked for.
    """
    if _anthropic_takes_budget_tokens(provider_model):
        budget = ANTHROPIC_THINKING_BUDGET_TOKENS.get(level, ANTHROPIC_DEFAULT_THINKING_BUDGET)
        return {"thinking": {"type": "enabled", "budget_tokens": budget}}
    payload: dict[str, Any] = {"thinking": {"type": "adaptive"}}
    if level:
        # `effort` lives inside output_config, not at the top level.
        payload["output_config"] = {"effort": level}
    return payload


# Provider kinds where the level parameter is a documented, provider-level
# wire guarantee — ANY thinking-capable model on these providers safely
# accepts a level (Anthropic: real numeric budget_tokens; the
# reasoning_effort family + OpenRouter: an optional/ignorable field per
# their own API contracts). No per-model curation needed — this class of
# provider is why the level is safe to auto-offer with zero admin/YAML
# involvement, unlike Ollama below.
LEVEL_GUARANTEED_PROVIDER_KINDS = (
    frozenset({"anthropic", "openrouter"}) | REASONING_EFFORT_PROVIDERS
)


def effective_thinking_levels(
    thinking_supported: bool, provider_kind: str, curated_levels: list[str]
) -> list[str]:
    """Levels actually offered for a model in the UI/resolution.

    Explicit catalog curation (``ModelCapability.thinking_levels`` set in
    YAML or via the auto-discovery name-hint) always wins. Otherwise, for
    providers in ``LEVEL_GUARANTEED_PROVIDER_KINDS`` the level is derived
    automatically — no YAML edit, no admin action, works immediately for
    every existing thinking-capable model on that provider (e.g. Claude
    Sonnet/Haiku already in the catalog get levels the moment this function
    is read, without touching model_registry.yaml).

    Local providers (Ollama/llama.cpp/vLLM) are deliberately NOT
    auto-derived here. Empirically verified 2026-08-17 against a live
    Ollama instance: qwen3.8:27b accepts a string ``think`` level
    (HTTP 200, no type error) but does not honor it — three repeated
    ``think:true`` calls on the same prompt produced 386-419 chars of
    reasoning, and low/medium/high produced 410/430/216 — no monotonic
    trend, fully within that same sampling-noise band. Ollama being lenient
    about accepting the field is not evidence the model's template actually
    implements graduated reasoning effort; only gpt-oss is documented to.
    Offering a level selector that silently no-ops would be worse than not
    offering one, so local models stay level-less unless the (conservative)
    gpt-oss name-hint or explicit manual curation sets thinking_levels.
    """
    if curated_levels:
        return curated_levels
    if thinking_supported and provider_kind in LEVEL_GUARANTEED_PROVIDER_KINDS:
        return ["low", "medium", "high"]
    return []


def thinking_request_params(
    provider: str, thinking: bool, level: ThinkingLevel | None
) -> dict[str, Any]:
    """Provider-specific HTTP params for a resolved (thinking, level) pair.

    ``provider`` is a lowercase provider identifier (``ProviderKind.value`` or
    one of the equivalent free-form strings used by the builtin-agent config,
    e.g. "ollama", "vllm", "llamacpp", "openrouter", "openai", "groq", "xai",
    "dashscope", "qwen", "cerebras", "ollama_cloud", "anthropic").
    """
    if provider == "ollama":
        if not thinking:
            # Ollama is lenient and ignores unknown fields, so send both knobs.
            return {"think": False, "chat_template_kwargs": {"enable_thinking": False}}
        if level:
            # Ollama accepts a qualitative level string directly for models
            # that support it (currently the gpt-oss family). Callers must
            # only pass a level here when the model's catalog entry declares
            # thinking_levels — this function does not validate that itself.
            return {"think": level}
        return {"think": True}

    if provider in ("llamacpp", "vllm"):
        # The Qwen3 chat template exposes only a binary enable_thinking
        # switch — no granular level in the template itself. `level` has no
        # effect here; this is a known provider limitation, not a bug.
        return {"chat_template_kwargs": {"enable_thinking": thinking}}

    if provider == "openrouter":
        if not thinking:
            return {"reasoning": {"enabled": False}}
        return {"reasoning": {"enabled": True, **({"effort": level} if level else {})}}

    if provider in REASONING_EFFORT_PROVIDERS:
        if not thinking:
            return {"reasoning_effort": "none"}
        return {"reasoning_effort": level or "medium"}

    if provider == "anthropic":
        # Anthropic's payload shape (`thinking: {type, budget_tokens}`) is
        # built directly in providers/anthropic_provider.py — it doesn't fit
        # the flat dict-merge pattern the other branches use (max_tokens must
        # be raised alongside it). Callers for Anthropic should use
        # ANTHROPIC_THINKING_BUDGET_TOKENS/ANTHROPIC_DEFAULT_THINKING_BUDGET
        # directly instead of this function.
        return {}

    # Provider without a documented CoT knob — avoid a 400 on a strict
    # endpoint by sending nothing (matches prior behaviour for these).
    return {}


_LING32_FORBIDDEN_SAMPLING_KEYS = (
    "min_p",
    "repetition_penalty",
    "frequency_penalty",
    "presence_penalty",
    "logprobs",
    "top_logprobs",
)


def minimum_safe_temperature(provider: str, model: str | None) -> float | None:
    """Return the provider/engine minimum safe sampling temperature for ``model``, or ``None``.

    Centralizes engine-level sampling constraints so callers never hardcode
    model-name checks when requesting deterministic low temperatures.
    """
    if provider != "strata" or not model:
        return None
    low = model.lower()
    if "ling-3.2-air" in low or "ling_3_2" in low:
        return 0.6
    return None


def apply_ling32_sampling_guards(
    payload: dict[str, Any],
    *,
    provider: str,
    model: str | None,
    explicit_temp: bool = False,
) -> None:
    """Apply Ling-3.2-Air sampling constraints on Strata endpoints in-place.

    Strata's Ling-3.2-Air engine rejects min_p, penalty params, and logprobs,
    and performs poorly below temperature 0.6 without top_p/top_k defaults.
    """
    min_temp = minimum_safe_temperature(provider, model)
    if min_temp is None:
        return
    for key in _LING32_FORBIDDEN_SAMPLING_KEYS:
        payload.pop(key, None)
    payload.setdefault("top_p", 0.95)
    payload.setdefault("top_k", 20)
    if not explicit_temp:
        raw_temp = payload.get("temperature")
        try:
            temp = 0.1 if raw_temp is None else float(raw_temp)
        except (TypeError, ValueError):
            temp = 0.1
        if temp <= 0.25:
            payload["temperature"] = min_temp


def _resolve_strata_variant_for_sampling(model: str | None) -> str | None:
    """Resolve the active or matching Strata/Project Maya variant id for ``model``."""
    try:
        from app.ai.providers import strata_manager
    except Exception:  # noqa: BLE001
        return None
    desired = strata_manager.read_desired()
    desired_id = desired.get("id")
    low = (model or "").strip().lower()
    if desired_id and desired_id in strata_manager.QUANTS:
        if not low:
            return desired_id
        if desired_id.lower() == low:
            return desired_id
        fam = strata_manager.FAMILIES.get(strata_manager.QUANTS[desired_id]["family"]) or {}
        if low in {
            str(fam.get("served_model") or "").lower(),
            str(fam.get("catalog_key") or "").lower(),
        }:
            return desired_id
    if not low:
        return desired_id if desired_id in strata_manager.QUANTS else None
    for vid, spec in strata_manager.QUANTS.items():
        if vid.lower() == low:
            return vid
        fam = strata_manager.FAMILIES.get(spec["family"]) or {}
        if low in {
            str(fam.get("served_model") or "").lower(),
            str(fam.get("catalog_key") or "").lower(),
        }:
            return vid
    return None


def apply_strata_recommended_sampling(
    payload: dict[str, Any],
    *,
    provider: str,
    model: str | None,
    explicit_temp: bool = False,
    prefer_greedy: bool = False,
    thinking_active: bool = False,
) -> None:
    """Apply Strata/Project Maya recommended sampling defaults to ``payload`` in-place."""
    apply_ling32_sampling_guards(
        payload,
        provider=provider,
        model=model,
        explicit_temp=explicit_temp,
    )
    if provider != "strata" or prefer_greedy:
        return
    if explicit_temp and not thinking_active:
        return
    vid = _resolve_strata_variant_for_sampling(model)
    if not vid:
        return
    try:
        from app.ai.providers import strata_manager

        eff = strata_manager.effective_variant_settings(vid)
    except Exception:  # noqa: BLE001
        return
    sampling = eff.get("sampling") or {}
    if not isinstance(sampling, dict) or not sampling:
        return
    is_ling32 = bool(model and "ling-3.2-air" in model.lower())
    user_temp_set = bool(eff.get("user_temperature_set"))
    for key in ("temperature", "top_p", "top_k", "min_p"):
        if key not in sampling or sampling[key] is None:
            continue
        if key == "min_p" and (is_ling32 or float(sampling[key]) <= 0):
            continue
        if key == "top_k" and int(sampling[key]) <= 0:
            continue
        if key == "temperature":
            raw_temp = payload.get("temperature")
            if user_temp_set:
                payload["temperature"] = float(sampling[key])
            elif raw_temp is None or (
                isinstance(raw_temp, (int, float)) and float(raw_temp) <= 0.25
            ):
                if not explicit_temp or (thinking_active and not is_ling32):
                    payload["temperature"] = float(sampling[key])
        else:
            payload.setdefault(key, sampling[key])
