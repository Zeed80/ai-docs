"""Anthropic provider for the AIRouter (structured extraction, reasoning).

Uses the Anthropic Messages API directly via httpx so that the `anthropic`
SDK is optional.  Prompt caching is injected via the
``anthropic-beta: prompt-caching-2024-07-31`` header.
"""

from __future__ import annotations

import json
import os
import time
from typing import Any

import httpx

from app.ai.output_format import (
    FormatMechanism,
    contract_of,
    inline_schema_defs,
    schema_hint_text,
)
from app.ai.providers.base import AIProvider
from app.ai.schemas import (
    AIRequest,
    AIResponse,
    AIUsage,
    ProposedToolCall,
    ProviderConfig,
    ProviderKind,
)

_ANTHROPIC_API = "https://api.anthropic.com/v1"
_ANTHROPIC_VERSION = "2023-06-01"
_MAX_TOKENS = 4096
# Anthropic's own ceiling on the current generation. Clamping here beats a 400
# from the wire when a caller asks for more than the model can produce.
_MAX_TOKENS_CEILING = 128000


def _resolve_max_tokens(request: AIRequest) -> int:
    """Output ceiling the CALLER asked for, not a constant.

    ``max_tokens`` was hardcoded at 4096 while the drawing reader asks for 6000
    and 8000 — every structured read through Claude was truncated mid-JSON and
    counted as a failed pass. Both channels the rest of the project uses are
    honoured: ``inference_params.max_tokens`` and ``metadata["num_predict"]``.
    """
    meta = request.metadata or {}
    params = meta.get("inference_params") or {}
    requested = params.get("max_tokens") or meta.get("num_predict")
    try:
        value = int(requested)
    except (TypeError, ValueError):
        return _MAX_TOKENS
    return max(256, min(value, _MAX_TOKENS_CEILING))


def _cache_control(request: AIRequest) -> dict[str, Any]:
    """Пометить запрос как повторяющийся, чтобы префикс кэшировался.

    Чтение чертежа делает пять проходов с ОДНИМ и тем же префиксом: та же
    картинка, тот же вопрос, та же схема. Это идеальный случай для кэша —
    повторное чтение префикса стоит около десятой доли обычного.

    Флагом, а не всегда: запись в кэш дороже обычного чтения примерно на
    четверть, и на одиночном вызове платить эту четверть не за что. Ставит его
    то место, которое ЗНАЕТ, что повторит запрос.

    Верхнеуровневый ``cache_control`` кэширует последний пригодный блок сам —
    отдельные отметки на блоках здесь не нужны и только промахивались бы мимо
    картинки, которая и составляет основной объём.
    """
    if (request.metadata or {}).get("cache_prefix"):
        return {"cache_control": {"type": "ephemeral"}}
    return {}


def _system_and_question(request: AIRequest) -> tuple[str, str]:
    """System text and the user's question, read from ``messages`` first.

    Same defect that was fixed for the OpenAI-compatible provider: the question
    was taken only from ``prompt``/``input_text``, while the drawing reader asks
    through ``messages``. On this path that meant Claude received the sheet with
    no question attached at all, and the system prompt was dropped outright.
    """
    system_text = ""
    user_parts: list[str] = []
    for message in request.messages:
        if message.role == "system":
            system_text = message.text_content()
        elif message.role in ("user", "assistant"):
            user_parts.append(message.text_content())
    question = "\n\n".join(user_parts) or request.prompt or request.input_text or ""
    return system_text, question


def _format_payload(request: AIRequest) -> dict[str, Any]:
    """Поля запроса, которые требуют от Claude нужной формы ответа.

    Схема не передавалась ВООБЩЕ: ни параметром, ни инструментом, ни словами.
    Модель получала просьбу «ответь JSON» только в том виде, в каком её написал
    вызывающий, — то есть как пожелание. Ollama в это время клала схему в
    `format` и получала JSON принудительно.

    Три ступени, потому что ни одна не работает везде:
      * `output_config.format` — настоящий структурированный вывод (устаревший
        top-level `output_format` не использовать);
      * принудительный инструмент — на новейших моделях `tool_choice` типа
        `tool`/`any` возвращает 400, поэтому он средняя ступень, не вершина;
      * схема словами — когда не осталось ничего.
    """
    contract = contract_of(request)
    if contract is None or not contract.schema:
        return {}
    if contract.mechanism is FormatMechanism.NATIVE_SCHEMA:
        return {"output_config": {"format": inline_schema_defs(contract.schema)}}
    if contract.mechanism is FormatMechanism.FORCED_TOOL:
        return {
            "tools": [
                {
                    "name": contract.schema_name,
                    "description": "Верни ответ строго по этой схеме.",
                    "input_schema": inline_schema_defs(contract.schema),
                }
            ],
            "tool_choice": {"type": "tool", "name": contract.schema_name},
        }
    return {}


def _answer_from_forced_tool(body: dict, request: AIRequest) -> tuple[str, dict | None]:
    """Ответ, отданный принудительным инструментом, — как текст И как данные.

    Текстовый разбор ниже по потоку рассчитан на строку, поэтому аргументы
    инструмента сериализуются обратно: иначе ответ, полученный самым надёжным
    способом, оказался бы единственным, который никто не читает.
    """
    contract = contract_of(request)
    if contract is None or contract.mechanism is not FormatMechanism.FORCED_TOOL:
        return "", None
    for block in body.get("content") or []:
        if block.get("type") == "tool_use" and block.get("name") == contract.schema_name:
            data = block.get("input")
            if isinstance(data, dict):
                return json.dumps(data, ensure_ascii=False), data
    return "", None


class AnthropicProvider(AIProvider):
    """Anthropic Messages API provider.

    Tool format is converted internally from the OpenAI convention used
    by the rest of the codebase.
    """

    kind = ProviderKind.ANTHROPIC

    @classmethod
    def from_env(cls, prompt_cache: bool = True) -> AnthropicProvider:
        config = ProviderConfig(
            kind=ProviderKind.ANTHROPIC,
            base_url=_ANTHROPIC_API,
            api_key_env="ANTHROPIC_API_KEY",
            timeout_seconds=180.0,
            is_local=False,
        )
        return cls(config, prompt_cache=prompt_cache)

    def __init__(
        self,
        config: ProviderConfig,
        *,
        bearer_auth: bool = False,
        prompt_cache: bool = True,
    ) -> None:
        super().__init__(config)
        self._prompt_cache: bool = prompt_cache
        # Anthropic-compatible endpoints signed in through the provider's site
        # (MiniMax OAuth) take the token as "Authorization: Bearer", not x-api-key.
        self._bearer_auth = bearer_auth
        self.kind = config.kind

    def _api_key(self) -> str:
        # Prefer the runtime-resolved key (from the provider_instances DB row),
        # then fall back to the environment variable.
        if self.config.api_key:
            return self.config.api_key
        env = self.config.api_key_env or "ANTHROPIC_API_KEY"
        return os.getenv(env, "")

    def _base(self) -> str:
        base = str(self.config.base_url or _ANTHROPIC_API).rstrip("/")
        # Allow either ".../v1" or bare host in the registry/instance.
        return base if base.endswith("/v1") else f"{base}/v1"

    def _headers(self, stream: bool = False) -> dict[str, str]:
        h = {
            "anthropic-version": _ANTHROPIC_VERSION,
            "content-type": "application/json",
            **(self.config.extra_headers or {}),
        }
        if self._bearer_auth:
            h["Authorization"] = f"Bearer {self._api_key()}"
        else:
            h["x-api-key"] = self._api_key()
        if stream:
            h["accept"] = "text/event-stream"
        return h

    def _build_system(self, system_text: str) -> str | list[dict]:
        if not self._prompt_cache or not system_text:
            return system_text
        return [{"type": "text", "text": system_text, "cache_control": {"type": "ephemeral"}}]

    @staticmethod
    def _openai_tools_to_anthropic(tools: list[Any]) -> list[dict]:
        result = []
        for t in tools:
            fn = t.get("function", {}) if isinstance(t, dict) else {}
            result.append(
                {
                    "name": fn.get("name", ""),
                    "description": fn.get("description", ""),
                    "input_schema": fn.get("parameters", {"type": "object", "properties": {}}),
                }
            )
        return result

    @staticmethod
    def _content_to_anthropic(content: Any) -> str | list[dict[str, Any]]:
        if isinstance(content, str):
            return content
        if not isinstance(content, list):
            return str(content or "")
        blocks: list[dict[str, Any]] = []
        for part in content:
            if not isinstance(part, dict):
                continue
            ptype = part.get("type")
            if ptype == "text":
                txt = str(part.get("text") or "")
                if txt:
                    blocks.append({"type": "text", "text": txt})
            elif ptype == "image":
                url = str(part.get("url") or "").strip()
                b64 = str(part.get("b64") or "").strip()
                media_type = str(part.get("media_type") or "image/png")
                if url.startswith(("http://", "https://")):
                    blocks.append({"type": "image", "source": {"type": "url", "url": url}})
                else:
                    raw = b64 or url
                    if raw.startswith("data:") and ";base64," in raw:
                        head, raw = raw.split(";base64,", 1)
                        media_type = head.split(":", 1)[1].split(";", 1)[0] or media_type
                    blocks.append(
                        {
                            "type": "image",
                            "source": {
                                "type": "base64",
                                "media_type": media_type,
                                "data": raw,
                            },
                        }
                    )
        return blocks if blocks else ""

    @staticmethod
    def _openai_msgs_to_anthropic(
        messages: list[Any],
    ) -> tuple[str, list[dict]]:
        """Convert OpenAI-format message list to (system_text, anthropic_messages)."""
        system_parts: list[str] = []
        result: list[dict] = []
        pending_ids: list[str] = []
        pending_results: list[dict] = []

        def _flush_results() -> None:
            if pending_results:
                result.append({"role": "user", "content": list(pending_results)})
                pending_results.clear()
                pending_ids.clear()

        for msg in messages:
            role = msg.get("role", "")
            raw_content = msg.get("content", "")
            content = AnthropicProvider._content_to_anthropic(raw_content)
            tool_calls = msg.get("tool_calls") or []

            if role == "system":
                if isinstance(content, list):
                    sys_txt = "\n".join(
                        b.get("text", "") for b in content if b.get("type") == "text"
                    )
                    if sys_txt:
                        system_parts.append(sys_txt)
                elif content:
                    system_parts.append(content)
                continue

            if role in ("user", "assistant") and pending_results:
                _flush_results()

            if role == "user":
                result.append({"role": "user", "content": content})
            elif role == "assistant":
                if tool_calls:
                    blocks: list[dict] = []
                    if isinstance(content, list):
                        blocks.extend(content)
                    elif content:
                        blocks.append({"type": "text", "text": content})
                    for i, tc in enumerate(tool_calls):
                        fn = tc.get("function") or {}
                        name = fn.get("name") or tc.get("name") or "unknown"
                        args = fn.get("arguments") if fn else tc.get("arguments", {})
                        tc_id = tc.get("id") or f"toolu_{name}_{i}"
                        pending_ids.append(tc_id)
                        blocks.append(
                            {
                                "type": "tool_use",
                                "id": tc_id,
                                "name": name,
                                "input": args
                                if isinstance(args, dict)
                                else json.loads(args or "{}"),
                            }
                        )
                    result.append({"role": "assistant", "content": blocks})
                elif content:
                    result.append({"role": "assistant", "content": content})
            elif role == "tool":
                explicit_id = msg.get("tool_call_id")
                if explicit_id:
                    if explicit_id in pending_ids:
                        pending_ids.remove(explicit_id)
                    tc_id = explicit_id
                else:
                    tc_id = (
                        pending_ids.pop(0)
                        if pending_ids
                        else f"toolu_unknown_{len(pending_results)}"
                    )
                pending_results.append(
                    {
                        "type": "tool_result",
                        "tool_use_id": tc_id,
                        "content": content,
                    }
                )

        _flush_results()
        return "\n\n".join(p for p in system_parts if p), result

    async def chat(self, request: AIRequest, model: str) -> AIResponse:
        started = time.perf_counter()
        system_text = ""
        if request.messages:
            msgs = [m.model_dump() for m in request.messages]
            system_text, anthropic_msgs = self._openai_msgs_to_anthropic(msgs)
        else:
            text = request.prompt or request.input_text or ""
            anthropic_msgs = [{"role": "user", "content": text}]

        payload: dict[str, Any] = {
            "model": model,
            "messages": anthropic_msgs,
            "max_tokens": _resolve_max_tokens(request),
            **_format_payload(request),
            **_cache_control(request),
        }
        hint = schema_hint_text(contract_of(request))
        if hint and anthropic_msgs:
            # Схема словами дописывается к ПОСЛЕДНЕМУ сообщению пользователя:
            # прикреплённая к первому, она уезжает из внимания модели на длинном
            # диалоге ровно тогда, когда нужна больше всего.
            for message in reversed(anthropic_msgs):
                if message.get("role") == "user":
                    if isinstance(message.get("content"), str):
                        message["content"] = f"{message['content']}{hint}"
                        break
                    if isinstance(message.get("content"), list):
                        message["content"].append({"type": "text", "text": hint})
                        break
        # Extended thinking: enabled when the caller/catalog asks for CoT.
        # Which shape the model accepts depends on its generation — see
        # thinking_params.anthropic_thinking_payload.
        if request.thinking:
            from app.ai.thinking_params import anthropic_thinking_payload

            thinking_payload = anthropic_thinking_payload(model, request.thinking_level)
            payload.update(thinking_payload)
            budget = (thinking_payload.get("thinking") or {}).get("budget_tokens")
            if budget:
                # The legacy budget is spent out of max_tokens, so the ceiling
                # has to clear it or the answer itself has no room left.
                payload["max_tokens"] = max(payload["max_tokens"], int(budget) + 1024)
        if system_text:
            payload["system"] = self._build_system(system_text)
        if request.tools:
            payload["tools"] = self._openai_tools_to_anthropic(
                [
                    {
                        "function": {
                            "name": t.name,
                            "description": t.description,
                            "parameters": t.input_schema,
                        }
                    }
                    for t in request.tools
                ]
            )
            if payload["tools"] and self._prompt_cache:
                payload["tools"][-1] = {
                    **payload["tools"][-1],
                    "cache_control": {"type": "ephemeral"},
                }

        from app.domain.work_budget_usage import record_anthropic_body, record_ollama_http_error

        async with httpx.AsyncClient(timeout=self.config.timeout_seconds) as client:
            resp = await client.post(
                f"{self._base()}/messages",
                headers=self._headers(),
                json=payload,
            )
            try:
                resp.raise_for_status()
            except Exception:
                record_ollama_http_error()
                raise
            body = resp.json()
        record_anthropic_body(body)

        text_out = ""
        tool_calls: list[ProposedToolCall] = []
        for block in body.get("content") or []:
            if block.get("type") == "text":
                text_out += block.get("text", "")
            elif block.get("type") == "tool_use":
                tool_calls.append(
                    ProposedToolCall(
                        id=block.get("id"),
                        name=block.get("name", ""),
                        arguments=block.get("input", {}),
                    )
                )

        forced_text, forced_data = _answer_from_forced_tool(body, request)
        if forced_text:
            # Ответ пришёл принудительным инструментом: отдаём его и текстом, и
            # данными — весь разбор ниже по потоку рассчитан на строку. Из
            # `proposed_tool_calls` его надо убрать: там это читалось бы как
            # «модель просит вызвать инструмент», чего она не делала.
            text_out = forced_text
            answer_name = contract_of(request).schema_name
            tool_calls = [call for call in tool_calls if call.name != answer_name]

        return AIResponse(
            task=request.task,
            provider=self.kind,
            model=model,
            text=text_out or None,
            data=forced_data,
            proposed_tool_calls=tool_calls,
            usage=self._build_usage(body, started),
            raw=body,
        )

    @staticmethod
    def _build_usage(body: dict[str, Any], started: float) -> AIUsage:
        usage = body.get("usage")
        usage = usage if isinstance(usage, dict) else {}
        raw_in = usage.get("input_tokens")
        cache_read = usage.get("cache_read_input_tokens")
        cache_write = usage.get("cache_creation_input_tokens")
        out_tok = usage.get("output_tokens")
        eff_in = (
            (raw_in or 0) + (cache_read or 0) + (cache_write or 0) if raw_in is not None else None
        )
        total = (eff_in + out_tok) if (eff_in is not None and out_tok is not None) else None
        return AIUsage(
            input_tokens=eff_in,
            output_tokens=out_tok,
            cache_read_input_tokens=cache_read,
            cache_creation_input_tokens=cache_write,
            total_tokens=total,
            latency_ms=int((time.perf_counter() - started) * 1000),
        )

    async def vision(self, request: AIRequest, model: str) -> AIResponse:
        started = time.perf_counter()
        content: list[dict] = []
        for img in request.images:
            if img.startswith("data:"):
                media, b64 = img.split(",", 1)
                media_type = media.split(";")[0].split(":")[1]
                content.append(
                    {
                        "type": "image",
                        "source": {"type": "base64", "media_type": media_type, "data": b64},
                    }
                )
            else:
                content.append({"type": "image", "source": {"type": "url", "url": img}})
        system_text, question = _system_and_question(request)
        content.append({"type": "text", "text": question + schema_hint_text(contract_of(request))})

        payload: dict[str, Any] = {
            "model": model,
            "messages": [{"role": "user", "content": content}],
            "max_tokens": _resolve_max_tokens(request),
            **_format_payload(request),
            **_cache_control(request),
        }
        if system_text:
            payload["system"] = self._build_system(system_text)
        if request.thinking:
            from app.ai.thinking_params import anthropic_thinking_payload

            thinking_payload = anthropic_thinking_payload(model, request.thinking_level)
            payload.update(thinking_payload)
            budget = (thinking_payload.get("thinking") or {}).get("budget_tokens")
            if budget:
                payload["max_tokens"] = max(payload["max_tokens"], int(budget) + 1024)

        from app.domain.work_budget_usage import record_anthropic_body, record_ollama_http_error

        async with httpx.AsyncClient(timeout=self.config.timeout_seconds) as client:
            resp = await client.post(
                f"{self._base()}/messages", headers=self._headers(), json=payload
            )
            try:
                resp.raise_for_status()
            except Exception:
                record_ollama_http_error()
                raise
            body = resp.json()
        record_anthropic_body(body)

        text_out = "".join(
            b.get("text", "") for b in body.get("content", []) if b.get("type") == "text"
        )
        tool_text, tool_data = _answer_from_forced_tool(body, request)
        if tool_text:
            text_out = tool_text
        return AIResponse(
            task=request.task,
            provider=self.kind,
            model=model,
            text=text_out or None,
            data=tool_data,
            usage=self._build_usage(body, started),
            raw=body,
        )

    async def embedding(self, request: AIRequest, model: str) -> AIResponse:
        raise NotImplementedError("Anthropic does not provide embedding endpoints")
