"""Provider streaming adapters for the built-in agent loop.

Extracted verbatim from ``app.ai.agent_loop`` (ARCH-02): Ollama, OpenAI-compatible,
OpenAI Responses and Anthropic streaming calls plus the provider dispatcher
``_call_provider_streaming``. ``agent_loop`` re-exports every name, so existing
imports and ``monkeypatch.setattr(agent_loop, ...)`` keep working. Agent-config
helpers are proxied back to ``agent_loop`` at call time to avoid an import cycle
and to keep test patches on ``agent_loop`` effective.
"""

from __future__ import annotations

import json
import os
from collections.abc import Awaitable, Callable
from typing import Any

import httpx
import structlog

from app.ai.agent_config import BuiltinAgentConfig
from app.ai.streaming_scrubber import StreamingContextScrubber
from app.ai.thinking_params import apply_ling32_sampling_guards
from app.ai.thinking_params import thinking_request_params as _thinking_request_params
from app.config import settings as _settings
from app.domain.work_budget_usage import (
    ollama_usage_from_body,
    record_ollama_http_error,
    record_ollama_terminal_body,
)

logger = structlog.get_logger()


def _get_agent_model(*args: Any, **kwargs: Any) -> Any:
    """Resolved through agent_loop at call time (tests patch agent_loop._get_agent_model)."""
    from app.ai import agent_loop

    return agent_loop._get_agent_model(*args, **kwargs)


def _get_agent_provider(*args: Any, **kwargs: Any) -> Any:
    """Resolved through agent_loop at call time (tests patch agent_loop._get_agent_provider)."""
    from app.ai import agent_loop

    return agent_loop._get_agent_provider(*args, **kwargs)


def _thinking_disabled(*args: Any, **kwargs: Any) -> Any:
    """Resolved through agent_loop at call time (tests patch agent_loop._thinking_disabled)."""
    from app.ai import agent_loop

    return agent_loop._thinking_disabled(*args, **kwargs)


def _thinking_level(*args: Any, **kwargs: Any) -> Any:
    """Resolved through agent_loop at call time (tests patch agent_loop._thinking_level)."""
    from app.ai import agent_loop

    return agent_loop._thinking_level(*args, **kwargs)


# ── Ollama client (streaming) ─────────────────────────────────────────────────


SYSTEM_NOTE_PREFIX = "[Служебная заметка системы, не слова пользователя]"


def _merge_system_messages(system_prompt: str, messages: list[dict]) -> list[dict]:
    """One leading system message; inline ``system`` entries stay in place.

    ``AgentSession.inject_orchestrator_hint`` (and other mid-turn hints) stash
    their text as a ``system``-role entry inside the rolling ``self.messages``
    history, appended *after* prior user/assistant turns. Recent Ollama builds
    (0.32.x+) strictly validate chat-template role ordering and reject the
    request with ``system message must be at the beginning`` whenever a system
    message shows up anywhere but index 0 — which broke virtually every
    worker-dispatched turn. Mirrors the merge `_convert_messages_to_anthropic`
    already does for the Anthropic path.

    Folding them into the leading message changed the head of the request
    with every hint and the time note, so the server re-read the whole
    prompt. They go in their place as notes in the user role instead.
    """
    out = [{"role": "system", "content": system_prompt}]
    for m in messages:
        if m.get("role") != "system":
            out.append(m)
        elif m.get("content"):
            out.append({"role": "user", "content": f"{SYSTEM_NOTE_PREFIX}\n{m['content']}"})
    return out


async def _call_ollama_streaming(
    messages: list[dict],
    tools: list[dict],
    system_prompt: str,
    config: BuiltinAgentConfig,
    on_token: Callable[[str], Awaitable[None]],
    model_override: str | None = None,
    disable_thinking: bool | None = None,
    thinking_level: str | None = None,
    max_tokens: int | None = None,
) -> dict:
    """Stream Ollama response; calls on_token for each text chunk."""
    model = _get_agent_model(config, model_override=model_override)
    ollama_url = config.ollama_url.rstrip("/")
    options: dict[str, Any] = {"temperature": config.temperature}
    if max_tokens:
        options["num_predict"] = int(max_tokens)
    payload = {
        "model": model,
        "messages": _merge_system_messages(system_prompt, messages),
        "tools": tools,
        "stream": True,
        "options": options,
    }
    disabled = _thinking_disabled(config, disable_thinking, model_name=model)
    if disabled:
        payload["think"] = False
    else:
        # A level is only sent when the model's catalog entry declares
        # thinking_levels — otherwise think is left unset (prior behaviour:
        # rely on the model/server default rather than force True).
        level = _thinking_level(
            config, disabled=False, level_override=thinking_level, model_name=model
        )
        if level:
            payload["think"] = level

    full_content = ""
    final_message: dict = {}
    accumulated_tool_calls: list | None = None
    scrubber = StreamingContextScrubber()

    async with httpx.AsyncClient(timeout=float(config.llm_timeout_seconds)) as client:
        async with client.stream("POST", f"{ollama_url}/api/chat", json=payload) as resp:
            try:
                resp.raise_for_status()
            except Exception:
                record_ollama_http_error()
                raise
            async for line in resp.aiter_lines():
                if not line:
                    continue
                try:
                    chunk = json.loads(line)
                except json.JSONDecodeError:
                    continue

                msg = chunk.get("message", {})
                token: str = msg.get("content", "") or ""

                if msg.get("tool_calls"):
                    accumulated_tool_calls = msg["tool_calls"]

                visible = scrubber.feed(token)
                if visible:
                    full_content += visible
                    await on_token(visible)

                if chunk.get("done"):
                    record_ollama_terminal_body(chunk)
                    trailing = scrubber.flush()
                    if trailing:
                        full_content += trailing
                        await on_token(trailing)
                    final_message = msg
                    final_message["content"] = full_content
                    if chunk.get("done_reason"):
                        final_message["_finish_reason"] = str(chunk["done_reason"])
                    if accumulated_tool_calls and not final_message.get("tool_calls"):
                        final_message["tool_calls"] = accumulated_tool_calls
                    # Б15: Ollama's final streaming chunk carries token counts as
                    # documented top-level fields (sibling to "message", not
                    # nested in it) — cheap to read, previously dropped
                    # entirely. Only Ollama is captured in this pass; the
                    # OpenAI-compatible and Anthropic streaming paths need
                    # their own (differently-shaped) usage parsing, deferred —
                    # see AGENT_SYSTEM_REMEDIATION_PLAN.md Б15.
                    if "prompt_eval_count" in chunk or "eval_count" in chunk:
                        # Strict counters: a malformed value is unknown (None),
                        # never coerced and never a crash that drops the answer.
                        evidence = ollama_usage_from_body(chunk)
                        final_message["_usage"] = {
                            "input_tokens": evidence.input_tokens.units,
                            "output_tokens": evidence.output_tokens.units,
                        }
                    break

    return final_message


# ── OpenAI-compatible streaming (OpenRouter / DeepSeek) ──────────────────────


def _openai_compatible_provider_config(
    provider: str,
    config: BuiltinAgentConfig,
    model_name: str | None = None,
) -> tuple[str, str, dict[str, str]]:
    mapping: dict[str, tuple[str, str, dict[str, str]]] = {
        "openrouter": (
            "https://openrouter.ai/api/v1",
            "OPENROUTER_API_KEY",
            {
                "HTTP-Referer": "https://ai-workspace.local",
                "X-Title": "AI Manufacturing Workspace",
            },
        ),
        "deepseek": ("https://api.deepseek.com/v1", "DEEPSEEK_API_KEY", {}),
        "openai": ("https://api.openai.com/v1", "OPENAI_API_KEY", {}),
        "gemini": (
            "https://generativelanguage.googleapis.com/v1beta/openai",
            "GEMINI_API_KEY",
            {},
        ),
        "mistral": ("https://api.mistral.ai/v1", "MISTRAL_API_KEY", {}),
        "groq": ("https://api.groq.com/openai/v1", "GROQ_API_KEY", {}),
        "together": ("https://api.together.xyz/v1", "TOGETHER_API_KEY", {}),
        "fireworks": ("https://api.fireworks.ai/inference/v1", "FIREWORKS_API_KEY", {}),
        "xai": ("https://api.x.ai/v1", "XAI_API_KEY", {}),
        "cohere": ("https://api.cohere.ai/compatibility/v1", "COHERE_API_KEY", {}),
        "perplexity": ("https://api.perplexity.ai", "PERPLEXITY_API_KEY", {}),
        "minimax": ("https://api.minimax.io/v1", "MINIMAX_API_KEY", {}),
        "kimi": ("https://api.moonshot.ai/v1", "MOONSHOT_API_KEY", {}),
        "qwen": (
            "https://dashscope-intl.aliyuncs.com/compatible-mode/v1",
            "DASHSCOPE_API_KEY",
            {},
        ),
    }
    node = _oauth_node(provider)
    if node is not None and (node.extra or {}).get("api") == "openai":
        return node.base_url, node.api_key, dict((node.extra or {}).get("headers") or {})
    local_mapping: dict[str, tuple[str, str, dict[str, str]]] = {
        # llamacpp: llama-server speaks OpenAI-compatible API at /v1/*
        # settings.llamacpp_url = http://llama-server:8080 (Docker) — must append /v1
        "llamacpp": (_settings.llamacpp_url.rstrip("/") + "/v1", "", {}),
        "vllm": (config.vllm_url.rstrip("/"), "VLLM_API_KEY", {}),
        "lmstudio": (config.lmstudio_url.rstrip("/"), "LMSTUDIO_API_KEY", {}),
        "openai_compatible": (
            config.openai_compatible_url.rstrip("/"),
            "OPENAI_COMPATIBLE_API_KEY",
            {},
        ),
    }
    if provider in {**mapping, **local_mapping}:
        base_url, env_key, extra = {**mapping, **local_mapping}[provider]
        return base_url, os.environ.get(env_key, ""), extra
    if provider == "strata":
        # Strata serves its OpenAI surface under /v1; the node URL (DB → env)
        # is the bare server address, like llama.cpp's.
        from app.ai.provider_registry import select_instance
        from app.ai.schemas import ProviderKind

        preferred = None
        if model_name:
            try:
                from app.ai.model_registry import load_registry

                reg = load_registry()
                for cap in reg.models.values():
                    if cap.provider == ProviderKind.STRATA and (
                        cap.provider_model == model_name or cap.name == model_name
                    ):
                        preferred = cap.preferred_instance
                        break
            except Exception:
                pass
        resolved = select_instance(
            ProviderKind.STRATA,
            provider_model=model_name,
            preferred_instance=preferred,
        )
        return resolved.base_url.rstrip("/").removesuffix("/v1") + "/v1", resolved.api_key, {}
    # Any other provider kind registered in model_registry.yaml — resolve its
    # endpoint and (DB-stored or env) API key through the provider registry.
    try:
        from app.ai.provider_registry import select_instance
        from app.ai.schemas import ProviderKind

        resolved = select_instance(ProviderKind(provider))
        if resolved.base_url:
            return resolved.base_url, resolved.api_key, {}
    except Exception:
        pass
    raise ValueError(f"Unsupported openai-compatible provider: {provider}")


# How each provider family controls chain-of-thought (from their API docs).
#   reasoning_effort:"none"|"low"|"medium"|"high" — Ollama (local+cloud),
#                             OpenAI o-series, Groq, xAI, DashScope/Qwen,
#                             Cerebras (OpenAI-compat surface).
#   reasoning:{enabled,effort} — OpenRouter extension.
#   chat_template_kwargs — llama.cpp/vLLM (Qwen3 template, binary only).
# Providers without a documented knob get nothing (avoid 400 on strict endpoints).
# _REASONING_EFFORT_PROVIDERS is imported at module top from
# app.ai.thinking_params — the single source of truth shared with
# providers/openai_compatible.py.


def _provider_instance_extra(provider: str, model_name: str | None = None) -> dict[str, Any]:
    """Return the provider node's UI-configured extra ({headers, body})."""
    try:
        from app.ai.provider_registry import select_instance
        from app.ai.schemas import ProviderKind

        return select_instance(ProviderKind(provider), provider_model=model_name).extra or {}
    except Exception:
        return {}


def _reasoning_params(provider: str, thinking: bool, level: str | None) -> dict[str, Any]:
    """CoT params for a provider family, on/off + optional reasoning-effort
    level. Ollama and llama.cpp both serve Qwen3-family templates over the
    OpenAI-compatible endpoint; the CoT switch is the template kwarg
    ``enable_thinking`` (Ollama also accepts ``think``). Without this the
    tool-call path left thinking ON even when the role had it disabled, so the
    model wrapped its tool args in <think>… and mangled the JSON.
    """
    return _thinking_request_params(provider, thinking, level)


def _normalize_openai_messages(messages: list[dict]) -> list[dict]:
    """Make a message list strictly OpenAI-compliant for cloud endpoints.

    The OpenAI spec requires ``tool_calls[].function.arguments`` to be a JSON
    **string**. The agent carries it as a dict (Ollama's native format), which
    lenient gateways accept but strict ones (Ollama Cloud, OpenAI) reject with
    ``cannot unmarshal object … of type string``. Serialise any dict/list args.
    """
    out: list[dict] = []
    for msg in messages:
        calls = msg.get("tool_calls")
        if not calls:
            out.append(msg)
            continue
        new_msg = dict(msg)
        new_calls = []
        for call in calls:
            call = dict(call)
            fn = dict(call.get("function") or {})
            args = fn.get("arguments")
            if isinstance(args, (dict, list)):
                fn["arguments"] = json.dumps(args, ensure_ascii=False)
            elif args is None:
                fn["arguments"] = "{}"
            call["function"] = fn
            new_calls.append(call)
        new_msg["tool_calls"] = new_calls
        out.append(new_msg)
    return out


async def _call_openai_streaming(
    messages: list[dict],
    tools: list[dict],
    system_prompt: str,
    config: BuiltinAgentConfig,
    on_token: Callable[[str], Awaitable[None]],
    provider: str,
    model_override: str | None = None,
    disable_thinking: bool | None = None,
    thinking_level: str | None = None,
    on_thinking: Callable[[str], Awaitable[None]] | None = None,
    max_tokens: int | None = None,
    loop_override: bool | None = None,
) -> dict:
    """Stream an OpenAI-compatible SSE endpoint (OpenRouter, DeepSeek).

    Returns a normalised message dict identical to the Ollama format so that
    the rest of AgentSession._run() needs no changes.

    ``on_thinking`` — optional async callback invoked with each ``reasoning_content``
    chunk emitted by thinking models (Qwen3, DeepSeek-R1, etc.).  Use it to send
    keepalive / status frames through the WebSocket so idle-connection timeouts
    (Traefik default ~180 s) do not drop the connection during long think phases.
    """
    model = _get_agent_model(config, model_override=model_override)
    base_url, api_key, extra = _openai_compatible_provider_config(
        provider, config, model_name=model
    )

    headers = {"Content-Type": "application/json", **extra}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    payload: dict[str, Any] = {
        "model": model,
        "messages": _normalize_openai_messages(_merge_system_messages(system_prompt, messages)),
        "stream": True,
        "temperature": config.temperature,
    }
    if max_tokens:
        payload["max_tokens"] = int(max_tokens)
    if tools:
        payload["tools"] = tools
    if provider in _USAGE_STREAM_PROVIDERS:
        # T4: the final chunk then carries the counters (llama.cpp server).
        payload["stream_options"] = {"include_usage": True}
    _disabled = _thinking_disabled(config, disable_thinking, model_name=model)
    # The knob to control reasoning is provider-specific (per their docs).
    # Sending the wrong one to a strict endpoint returns 400, so dispatch by
    # provider family and stay silent for providers without a known knob.
    if _disabled:
        payload.update(_reasoning_params(provider, False, None))
    else:
        _level = _thinking_level(
            config, disabled=False, level_override=thinking_level, model_name=model
        )
        if _level:
            payload.update(_reasoning_params(provider, True, _level))

    if provider == "strata":
        try:
            from app.ai import gpu_runtime
            from app.ai.model_registry import load_registry
            from app.ai.providers import strata_manager
            from app.ai.schemas import ProviderKind

            reg = load_registry()
            cap = next(
                (
                    c
                    for c in reg.models.values()
                    if c.provider == ProviderKind.STRATA
                    and (c.provider_model == model or c.name == model)
                ),
                None,
            )
            if cap is not None and cap.loop_supported:
                slot_overrides = getattr(config, "slot_loop_overrides", None) or {}
                eff_loop = loop_override
                if eff_loop is None:
                    eff_loop = slot_overrides.get("agent_worker")
                if eff_loop is None:
                    eff_loop = slot_overrides.get("agent_orchestrator")
                if eff_loop is None:
                    eff_loop = bool(cap.loop_enabled)
                if gpu_runtime.is_embedded_strata(base_url):
                    if strata_manager.loop_configured():
                        payload["loop_passes"] = 2 if eff_loop else 1
                elif eff_loop:
                    payload["loop_passes"] = 2
        except Exception:
            pass

    # Per-provider extra headers / body params configured in the UI
    # (provider_instances.extra = {headers:{...}, body:{...}}).
    inst_extra = _provider_instance_extra(provider, model_name=model)
    headers.update(inst_extra.get("headers") or {})
    payload.update(inst_extra.get("body") or {})
    apply_ling32_sampling_guards(payload, provider=provider, model=model)

    full_content = ""
    scrubber = StreamingContextScrubber()
    # Accumulate streamed tool calls: index → {id, name, arguments}
    tool_acc: dict[int, dict[str, str]] = {}
    finish_reason: str | None = None
    stream_usage: dict[str, int | None] | None = None

    async with httpx.AsyncClient(timeout=float(config.llm_timeout_seconds)) as client:
        async with client.stream(
            "POST", f"{base_url}/chat/completions", headers=headers, json=payload
        ) as resp:
            if resp.status_code >= 400:
                record_ollama_http_error()
                # Surface the provider's actual error body (e.g. "model requires a
                # subscription", "unknown parameter") instead of a bare 4xx/5xx.
                body = (await resp.aread()).decode("utf-8", "replace")[:500]
                raise RuntimeError(f"{provider} ({model}) → HTTP {resp.status_code}: {body}")
            async for line in resp.aiter_lines():
                if not line or not line.startswith("data: "):
                    continue
                data_str = line[6:]
                if data_str.strip() == "[DONE]":
                    break
                try:
                    chunk = json.loads(data_str)
                except json.JSONDecodeError:
                    continue

                if isinstance(chunk.get("usage"), dict):
                    from app.domain.work_budget_usage import record_openai_compatible_body

                    usage_raw = chunk["usage"]
                    record_openai_compatible_body(
                        {"usage": usage_raw, "choices": [{"finish_reason": "stop"}]}
                    )
                    prompt_details = usage_raw.get("prompt_tokens_details")
                    cached_tok: int | None = None
                    if (
                        isinstance(prompt_details, dict)
                        and isinstance(prompt_details.get("cached_tokens"), int)
                        and not isinstance(prompt_details.get("cached_tokens"), bool)
                    ):
                        cached_tok = prompt_details["cached_tokens"]
                    elif isinstance(
                        usage_raw.get("prompt_cache_hit_tokens"), int
                    ) and not isinstance(usage_raw.get("prompt_cache_hit_tokens"), bool):
                        cached_tok = usage_raw["prompt_cache_hit_tokens"]
                    in_tok = usage_raw.get("prompt_tokens")
                    out_tok = usage_raw.get("completion_tokens")
                    stream_usage = {
                        "input_tokens": (
                            in_tok
                            if isinstance(in_tok, int) and not isinstance(in_tok, bool)
                            else None
                        ),
                        "output_tokens": (
                            out_tok
                            if isinstance(out_tok, int) and not isinstance(out_tok, bool)
                            else None
                        ),
                        "cache_read_input_tokens": cached_tok,
                    }
                choice = (chunk.get("choices") or [{}])[0]
                if choice.get("finish_reason"):
                    finish_reason = str(choice["finish_reason"])
                delta = choice.get("delta", {})

                token: str = delta.get("content") or ""
                visible = scrubber.feed(token)
                if visible:
                    full_content += visible
                    await on_token(visible)

                # reasoning_content (thinking phase) — forward to on_thinking callback
                # so the caller can send keepalive/status frames during long think phases.
                thinking_token: str = delta.get("reasoning_content") or ""
                if thinking_token and on_thinking:
                    await on_thinking(thinking_token)

                for tc_delta in delta.get("tool_calls") or []:
                    idx: int = tc_delta.get("index", 0)
                    if idx not in tool_acc:
                        tool_acc[idx] = {"id": "", "name": "", "arguments": ""}
                    if tc_delta.get("id"):
                        tool_acc[idx]["id"] = tc_delta["id"]
                    fn = tc_delta.get("function", {})
                    if fn.get("name"):
                        tool_acc[idx]["name"] += fn["name"]
                    if fn.get("arguments"):
                        tool_acc[idx]["arguments"] += fn["arguments"]

    trailing = scrubber.flush()
    if trailing:
        full_content += trailing
        await on_token(trailing)

    normalized_tool_calls = []
    for idx in sorted(tool_acc.keys()):
        tc = tool_acc[idx]
        try:
            args: Any = json.loads(tc["arguments"]) if tc["arguments"] else {}
        except json.JSONDecodeError:
            args = {}
        normalized_tool_calls.append(
            {
                "type": "function",  # Required by llama.cpp when replaying tool-call history
                "id": tc["id"],
                "function": {"name": tc["name"], "arguments": args},
            }
        )

    result: dict[str, Any] = {
        "role": "assistant",
        "content": full_content,
        "tool_calls": normalized_tool_calls or None,
        # "length" = the answer hit max_tokens mid-sentence; the turn must not
        # deliver it as a complete reply (live W4: ended on "указывается в
        # паспорте/" and read as a finished answer).
        "_finish_reason": finish_reason,
    }
    if stream_usage is not None:
        if provider not in ("ollama", "strata", "vllm", "llamacpp", "lmstudio"):
            from app.ai.cloud_spend_guard import estimate_and_record_cloud_call_cost

            estimate_and_record_cloud_call_cost(
                model,
                stream_usage.get("input_tokens"),
                stream_usage.get("output_tokens"),
                cache_read_tokens=stream_usage.get("cache_read_input_tokens"),
            )
        result["_usage"] = stream_usage
    return result


def _oauth_node(provider: str):
    """The node for ``provider`` if it is signed in through the provider's site."""
    try:
        from app.ai.provider_registry import select_instance
        from app.ai.schemas import ProviderKind

        node = select_instance(ProviderKind(provider))
    except Exception:  # noqa: BLE001 — unknown alias or no node: not an OAuth node
        return None
    return node if (node.extra or {}).get("oauth") else None


async def _call_responses_streaming(
    messages: list[dict],
    tools: list[dict],
    system_prompt: str,
    config: BuiltinAgentConfig,
    on_token: Callable[[str], Awaitable[None]],
    *,
    node: Any,
    model_override: str | None = None,
    disable_thinking: bool | None = None,
    thinking_level: str | None = None,
    on_thinking: Callable[[str], Awaitable[None]] | None = None,
) -> dict:
    """Stream a Responses-API node (ChatGPT/Codex or xAI sign-in).

    Same normalised result as the other streaming calls.
    """
    from app.ai.providers.openai_responses import (
        ResponsesStream,
        build_body,
        chat_to_responses,
        chat_tools_to_responses,
        is_codex,
        iter_sse,
        responses_url,
    )

    model = _get_agent_model(config, model_override=model_override)
    instructions, items = chat_to_responses(_merge_system_messages(system_prompt, messages))
    disabled = _thinking_disabled(config, disable_thinking, model_name=model)
    effort = None
    if not disabled:
        effort = _thinking_level(
            config, disabled=False, level_override=thinking_level, model_name=model
        )
    body = build_body(
        model=model,
        instructions=instructions,
        items=items,
        tools=chat_tools_to_responses(tools),
        reasoning_effort=effort,
        codex=is_codex(node.base_url),
    )
    headers = {
        "Content-Type": "application/json",
        "Accept": "text/event-stream",
        "Authorization": f"Bearer {node.api_key}",
        **((node.extra or {}).get("headers") or {}),
    }
    stream = ResponsesStream()
    scrubber = StreamingContextScrubber()
    full_content = ""
    async with httpx.AsyncClient(timeout=float(config.llm_timeout_seconds)) as client:
        async with client.stream(
            "POST", responses_url(node.base_url), headers=headers, json=body
        ) as resp:
            if resp.status_code >= 400:
                text = (await resp.aread()).decode("utf-8", "replace")[:400]
                raise RuntimeError(f"Responses API HTTP {resp.status_code}: {text}")
            async for event in iter_sse(resp):
                delta, reasoning = stream.feed(event)
                if delta:
                    clean = scrubber.feed(delta)
                    if clean:
                        full_content += clean
                        await on_token(clean)
                if reasoning and on_thinking:
                    await on_thinking(reasoning)
    if stream.error:
        raise RuntimeError(f"Responses API: {stream.error}")
    trailing = scrubber.flush()
    if trailing:
        full_content += trailing
        await on_token(trailing)
    tool_calls = []
    for call in stream.tool_calls():
        try:
            args: Any = json.loads(call["function"]["arguments"] or "{}")
        except json.JSONDecodeError:
            args = {}
        tool_calls.append(
            {"type": "function", "id": call["id"],
             "function": {"name": call["function"]["name"], "arguments": args}}
        )  # fmt: skip
    return {"role": "assistant", "content": full_content, "tool_calls": tool_calls or None}


def _convert_messages_to_anthropic(
    messages: list[dict],
    system_prompt: str,
) -> tuple[str, list[dict]]:
    """Convert OpenAI/Ollama-format messages to Anthropic Messages API format.

    Returns ``(system_text, anthropic_messages_list)``.
    """
    system_parts = [system_prompt] if system_prompt else []
    result: list[dict] = []
    pending_ids: list[str] = []
    pending_results: list[dict] = []

    def _flush() -> None:
        if pending_results:
            result.append({"role": "user", "content": list(pending_results)})
            pending_results.clear()
            pending_ids.clear()

    for msg in messages:
        role = msg.get("role", "")
        content: str = msg.get("content", "") or ""
        tool_calls = msg.get("tool_calls") or []

        if role == "system":
            system_parts.append(content)
            continue

        if role in ("user", "assistant") and pending_results:
            _flush()

        if role == "user":
            result.append({"role": "user", "content": content})

        elif role == "assistant":
            if tool_calls:
                blocks: list[dict] = []
                if content:
                    blocks.append({"type": "text", "text": content})
                for i, tc in enumerate(tool_calls):
                    fn = tc.get("function", {})
                    name = fn.get("name", "unknown")
                    raw_args = fn.get("arguments", {})
                    args_dict = (
                        raw_args if isinstance(raw_args, dict) else json.loads(raw_args or "{}")
                    )
                    tc_id = tc.get("id") or f"toolu_{name}_{i}"
                    pending_ids.append(tc_id)
                    blocks.append(
                        {
                            "type": "tool_use",
                            "id": tc_id,
                            "name": name,
                            "input": args_dict,
                        }
                    )
                result.append({"role": "assistant", "content": blocks})
            elif content:
                result.append({"role": "assistant", "content": content})

        elif role == "tool":
            # Link result to its call by id when available; fall back to FIFO
            # order only for legacy messages that carry no tool_call_id.
            msg_id = msg.get("tool_call_id") or ""
            if msg_id and msg_id in pending_ids:
                pending_ids.remove(msg_id)
                tc_id = msg_id
            elif pending_ids:
                tc_id = pending_ids.pop(0)
            else:
                tc_id = msg_id or f"toolu_unknown_{len(pending_results)}"
            pending_results.append(
                {
                    "type": "tool_result",
                    "tool_use_id": tc_id,
                    "content": content,
                }
            )

    _flush()
    return "\n\n".join(p for p in system_parts if p), result


def _convert_tools_to_anthropic(tools: list[dict]) -> list[dict]:
    result = []
    for t in tools:
        fn = t.get("function", {})
        result.append(
            {
                "name": fn.get("name", ""),
                "description": fn.get("description", ""),
                "input_schema": fn.get("parameters", {"type": "object", "properties": {}}),
            }
        )
    return result


async def _call_anthropic_streaming(
    messages: list[dict],
    tools: list[dict],
    system_prompt: str,
    config: BuiltinAgentConfig,
    on_token: Callable[[str], Awaitable[None]],
    max_tokens: int | None = None,
    node: Any = None,
    model_override: str | None = None,
    disable_thinking: bool | None = None,
    thinking_level: str | None = None,
    on_thinking: Callable[[str], Awaitable[None]] | None = None,
) -> dict:
    """Stream Anthropic Messages API response; normalises output to Ollama format.

    ``node``: an Anthropic-compatible node signed in through the provider's site
    (MiniMax OAuth) — its URL, Bearer token and headers replace Anthropic's.
    """
    from app.config import settings

    api_key = os.environ.get("ANTHROPIC_API_KEY") or settings.anthropic_api_key
    model = _get_agent_model(config, model_override=model_override)
    messages_url = "https://api.anthropic.com/v1/messages"
    if node is not None:
        api_key = node.api_key
        base = node.base_url.rstrip("/")
        messages_url = f"{base if base.endswith('/v1') else base + '/v1'}/messages"

    system_text, anthropic_msgs = _convert_messages_to_anthropic(messages, system_prompt)
    anthropic_tools = _convert_tools_to_anthropic(tools) if tools else []

    system_payload: Any = system_text
    if config.prompt_cache_enabled and system_text:
        system_payload = [
            {
                "type": "text",
                "text": system_text,
                "cache_control": {"type": "ephemeral"},
            }
        ]

    payload: dict[str, Any] = {
        "model": model,
        "messages": anthropic_msgs,
        "max_tokens": int(max_tokens) if max_tokens else 4096,
        "stream": True,
    }
    _disabled = _thinking_disabled(config, disable_thinking, model_name=model)
    if not _disabled:
        _level = _thinking_level(
            config, disabled=False, level_override=thinking_level, model_name=model
        )
        from app.ai.thinking_params import anthropic_thinking_payload

        thinking_payload = anthropic_thinking_payload(model, _level)
        payload.update(thinking_payload)
        budget = (thinking_payload.get("thinking") or {}).get("budget_tokens")
        if budget:
            payload["max_tokens"] = max(payload["max_tokens"], int(budget) + 1024)
    if system_text:
        payload["system"] = system_payload
    if anthropic_tools:
        if config.prompt_cache_enabled:
            anthropic_tools[-1] = {**anthropic_tools[-1], "cache_control": {"type": "ephemeral"}}
        payload["tools"] = anthropic_tools

    headers: dict[str, str] = {
        "anthropic-version": "2023-06-01",
        "content-type": "application/json",
        "accept": "text/event-stream",
    }
    if node is not None:
        headers.update((node.extra or {}).get("headers") or {})
        headers["Authorization"] = f"Bearer {api_key}"
    else:
        headers["x-api-key"] = api_key

    full_content = ""
    scrubber = StreamingContextScrubber()
    # Accumulate tool_use blocks: index → {id, name, input_json}
    tool_acc: dict[int, dict[str, str]] = {}
    current_idx: int = 0
    stop_reason: str | None = None
    msg_usage_observed = False
    merged_usage: dict[str, Any] = {}

    async with httpx.AsyncClient(timeout=float(config.llm_timeout_seconds)) as client:
        async with client.stream("POST", messages_url, headers=headers, json=payload) as resp:
            try:
                resp.raise_for_status()
            except Exception:
                record_ollama_http_error()
                raise
            async for line in resp.aiter_lines():
                if not line or not line.startswith("data: "):
                    continue
                data_str = line[6:]
                try:
                    event = json.loads(data_str)
                except json.JSONDecodeError:
                    continue

                etype = event.get("type", "")

                if etype == "message_start":
                    msg_usage = (event.get("message") or {}).get("usage")
                    if isinstance(msg_usage, dict):
                        msg_usage_observed = True
                        for key in (
                            "input_tokens",
                            "cache_read_input_tokens",
                            "cache_creation_input_tokens",
                            "output_tokens",
                        ):
                            if key in msg_usage:
                                merged_usage[key] = msg_usage[key]

                if etype == "message_delta":
                    stop_reason = (
                        str((event.get("delta") or {}).get("stop_reason") or "") or stop_reason
                    )
                    delta_usage = event.get("usage")
                    if isinstance(delta_usage, dict):
                        msg_usage_observed = True
                        if "output_tokens" in delta_usage:
                            merged_usage["output_tokens"] = delta_usage["output_tokens"]

                if etype == "content_block_start":
                    current_idx = event.get("index", 0)
                    block = event.get("content_block", {})
                    if block.get("type") == "tool_use":
                        tool_acc[current_idx] = {
                            "id": block.get("id", f"toolu_{current_idx}"),
                            "name": block.get("name", ""),
                            "input_json": "",
                        }

                elif etype == "content_block_delta":
                    idx = event.get("index", current_idx)
                    delta = event.get("delta", {})
                    dtype = delta.get("type", "")

                    if dtype == "text_delta":
                        token = delta.get("text", "")
                        visible = scrubber.feed(token)
                        if visible:
                            full_content += visible
                            await on_token(visible)
                    elif dtype == "thinking_delta":
                        thinking_chunk = delta.get("thinking", "")
                        if thinking_chunk and on_thinking:
                            await on_thinking(thinking_chunk)
                    elif dtype == "input_json_delta" and idx in tool_acc:
                        tool_acc[idx]["input_json"] += delta.get("partial_json", "")

    trailing = scrubber.flush()
    if trailing:
        full_content += trailing
        await on_token(trailing)

    normalized_tool_calls = []
    for idx in sorted(tool_acc.keys()):
        tc = tool_acc[idx]
        try:
            args_dict: Any = json.loads(tc["input_json"]) if tc["input_json"] else {}
        except json.JSONDecodeError:
            args_dict = {}
        normalized_tool_calls.append(
            {
                "id": tc["id"],
                "function": {"name": tc["name"], "arguments": args_dict},
            }
        )

    result: dict[str, Any] = {
        "role": "assistant",
        "content": full_content,
        "tool_calls": normalized_tool_calls or None,
        "_finish_reason": stop_reason,
    }
    if msg_usage_observed and stop_reason:
        from app.domain.work_budget_usage import record_anthropic_body

        record_anthropic_body({"usage": merged_usage, "stop_reason": stop_reason})
        raw_in = merged_usage.get("input_tokens")
        cache_read = merged_usage.get("cache_read_input_tokens")
        cache_write = merged_usage.get("cache_creation_input_tokens")
        out_val = merged_usage.get("output_tokens")
        in_int = raw_in if isinstance(raw_in, int) and not isinstance(raw_in, bool) else None
        cr_int = (
            cache_read if isinstance(cache_read, int) and not isinstance(cache_read, bool) else None
        )
        cw_int = (
            cache_write
            if isinstance(cache_write, int) and not isinstance(cache_write, bool)
            else None
        )
        out_int = out_val if isinstance(out_val, int) and not isinstance(out_val, bool) else None
        eff_in = (in_int + (cr_int or 0) + (cw_int or 0)) if in_int is not None else None
        from app.ai.cloud_spend_guard import estimate_and_record_cloud_call_cost

        estimate_and_record_cloud_call_cost(
            model,
            eff_in,
            out_int,
            cache_read_tokens=cr_int,
            cache_creation_tokens=cw_int,
        )
        result["_usage"] = {
            "input_tokens": eff_in,
            "output_tokens": out_int,
            "cache_read_input_tokens": cr_int,
            "cache_creation_input_tokens": cw_int,
        }
    return result


# ── Provider dispatcher ───────────────────────────────────────────────────────

# Providers whose streamed answer carries counters in the final chunk when
# asked (stream_options.include_usage) — receipts name them (T4).
_USAGE_STREAM_PROVIDERS = frozenset(
    {
        "strata",
        "openai",
        "deepseek",
        "openrouter",
        "gemini",
        "dashscope",
        "moonshot",
        "minimax",
        "vllm",
        "llamacpp",
        "lmstudio",
    }
)
_OPENAI_COMPATIBLE_PROVIDERS = frozenset(
    {
        # local OpenAI-compatible servers
        "vllm",
        "lmstudio",
        "openai_compatible",
        "llamacpp",
        "strata",
        # cloud OpenAI-compatible gateways (must match ProviderKind values)
        "openrouter",
        "deepseek",
        "openai",
        "gemini",
        "ollama_cloud",
        "moonshot",  # Kimi
        "minimax",
        "dashscope",  # Qwen (Alibaba)
        "mistral",
        "groq",
        "together",
        "fireworks",
        "xai",
        "cohere",
        "perplexity",
        "deepinfra",
        "cerebras",
        "sambanova",
        "nebius",
        "novita",
        "hyperbolic",
        # legacy aliases
        "kimi",
        "qwen",
    }
)
