"""Reversible PII Turn Vault for safe cloud frontier LLM routing (Package R2).

Tokenizes commercial secrets (legal entities, checksum-validated INNs, KPPs,
20-digit bank accounts, emails, phones, and custom dictionary terms) into
deterministic `[CAT_NNN]` placeholders before sending prompts to non-local cloud
providers, and restores them transparently across SSE streaming deltas and tool
call arguments via the Rust `aidocs_fastcore` engine.

Note: `app.ai.turn_vault` is the Redis large-tool-result vault (`vault:v2:...`);
this module is strictly the PII redaction/detokenization gateway.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from typing import Any

import structlog

from app.ai import secret_box

logger = structlog.get_logger()

LOCAL_PROVIDERS = frozenset({"ollama", "strata", "vllm", "llamacpp", "lmstudio"})


def _load_native():
    try:
        import aidocs_fastcore

        return aidocs_fastcore
    except ImportError:
        return None


def is_rust_pii_vault_active() -> bool:
    """Return True when the native Rust ``aidocs_fastcore`` PiiTurnVault is available."""
    return _load_native() is not None


class PiiVaultSession:
    """Turn-scoped reversible PII mapping backed by Rust `aidocs_fastcore.PiiTurnVault`."""

    def __init__(
        self,
        custom_terms: list[tuple[str, str]] | None = None,
        *,
        _native: Any = None,
    ) -> None:
        if _native is not None:
            self._vault = _native
        else:
            mod = _load_native()
            if mod is None:
                self._vault = None
            else:
                self._vault = mod.PiiTurnVault(custom_terms or [])

    @property
    def active(self) -> bool:
        return self._vault is not None

    @property
    def redacted_count(self) -> int:
        return self.mapping_size()

    def mapping_size(self) -> int:
        if self._vault is None:
            return 0
        return int(self._vault.mapping_size())

    def token_map(self) -> dict[str, str]:
        if self._vault is None:
            return {}
        return dict(self._vault.token_map())

    def tokenize(self, text: str) -> str:
        if not text or self._vault is None:
            return text
        return str(self._vault.tokenize(text))

    def detokenize(self, text: str) -> str:
        if not text or self._vault is None or self.mapping_size() == 0:
            return text
        return str(self._vault.detokenize(text))

    def new_stream_detokenizer(self) -> Any:
        if self._vault is None:
            return None
        return self._vault.new_stream_detokenizer()

    def export_encrypted(self) -> str:
        """Encrypt the mapping table under HKDF-SHA256 secret_box for WorkOrder checkpoints."""
        if self._vault is None:
            return ""
        return secret_box.encrypt(self._vault.export_json())

    @classmethod
    def from_encrypted(cls, ciphertext: str) -> PiiVaultSession:
        raw = secret_box.decrypt(ciphertext)
        mod = _load_native()
        if not raw or mod is None:
            return cls()
        return cls(_native=mod.PiiTurnVault.from_json(raw))


def _tokenize_value(val: Any, vault: PiiVaultSession) -> Any:
    if isinstance(val, str):
        return vault.tokenize(val)
    if isinstance(val, list):
        return [_tokenize_value(item, vault) for item in val]
    if isinstance(val, dict):
        out: dict[str, Any] = {}
        for k, v in val.items():
            # Preserve structural keys (role, type, id, name, tool_call_id) verbatim.
            if k in ("role", "type", "id", "tool_call_id", "name", "mime_type", "media_type"):
                out[k] = v
            else:
                out[k] = _tokenize_value(v, vault)
        return out
    return val


def _detokenize_value(val: Any, vault: PiiVaultSession) -> Any:
    if isinstance(val, str):
        return vault.detokenize(val)
    if isinstance(val, list):
        return [_detokenize_value(item, vault) for item in val]
    if isinstance(val, dict):
        return {k: _detokenize_value(v, vault) for k, v in val.items()}
    return val


def tokenize_chat_turn(
    messages: list[dict],
    system_prompt: str | None,
    custom_terms: list[tuple[str, str]] | None = None,
) -> tuple[list[dict], str | None, PiiVaultSession]:
    """Tokenize outbound messages and system prompt into fresh copies."""
    vault = PiiVaultSession(custom_terms=custom_terms)
    if not vault.active:
        return messages, system_prompt, vault
    masked_system = vault.tokenize(system_prompt) if system_prompt else system_prompt
    masked_messages = [_tokenize_value(m, vault) for m in messages]
    return masked_messages, masked_system, vault


def detokenize_provider_result(result: dict, vault: PiiVaultSession) -> dict:
    """Restore PII placeholders in content, thinking, and tool_calls arguments."""
    if not isinstance(result, dict) or vault.mapping_size() == 0:
        return result
    out = dict(result)
    if isinstance(out.get("content"), str):
        out["content"] = vault.detokenize(out["content"])
    if isinstance(out.get("thinking"), str):
        out["thinking"] = vault.detokenize(out["thinking"])
    if isinstance(out.get("tool_calls"), list):
        restored_calls = []
        for tc in out["tool_calls"]:
            if not isinstance(tc, dict):
                restored_calls.append(tc)
                continue
            tc_copy = dict(tc)
            fn = tc_copy.get("function")
            if isinstance(fn, dict):
                fn_copy = dict(fn)
                args = fn_copy.get("arguments")
                if isinstance(args, str):
                    # Restore JSON-encoded arguments safely (preserve valid JSON escaping).
                    try:
                        parsed_args = json.loads(args)
                        fn_copy["arguments"] = json.dumps(
                            _detokenize_value(parsed_args, vault), ensure_ascii=False
                        )
                    except json.JSONDecodeError:
                        fn_copy["arguments"] = vault.detokenize(args)
                elif isinstance(args, dict):
                    fn_copy["arguments"] = _detokenize_value(args, vault)
                tc_copy["function"] = fn_copy
            restored_calls.append(tc_copy)
        out["tool_calls"] = restored_calls
    return out


def wrap_stream_callback(
    cb: Callable[[str], Awaitable[None]] | None,
    vault: PiiVaultSession,
) -> tuple[Callable[[str], Awaitable[None]] | None, Callable[[], Awaitable[None]]]:
    """Wrap an async SSE delta callback with chunk-boundary-safe Rust detokenization."""
    if cb is None or vault.mapping_size() == 0:

        async def _noop() -> None:
            return None

        return cb, _noop

    detok = vault.new_stream_detokenizer()

    async def _wrapped(delta: str) -> None:
        if not delta:
            return
        restored = detok.feed(delta)
        if restored:
            await cb(restored)

    async def _flush() -> None:
        tail = detok.flush()
        if tail:
            await cb(tail)

    return _wrapped, _flush


async def call_cloud_streaming_with_pii_vault(
    *,
    messages: list[dict],
    system_prompt: str | None,
    on_token: Callable[[str], Awaitable[None]],
    on_thinking: Callable[[str], Awaitable[None]] | None,
    invoke: Callable[
        [
            list[dict],
            str | None,
            Callable[[str], Awaitable[None]],
            Callable[[str], Awaitable[None]] | None,
        ],
        Awaitable[dict],
    ],
    custom_terms: list[tuple[str, str]] | None = None,
) -> dict:
    """Run a cloud streaming call with transparent PII tokenization & SSE detokenization."""
    out_messages, out_system, vault = tokenize_chat_turn(
        messages, system_prompt, custom_terms=custom_terms
    )
    if vault.redacted_count == 0:
        return await invoke(messages, system_prompt, on_token, on_thinking)

    wrapped_token, flush_token = wrap_stream_callback(on_token, vault)
    wrapped_thinking, flush_thinking = wrap_stream_callback(on_thinking, vault)
    assert wrapped_token is not None

    logger.info("pii_vault_redacted", redacted_entities=vault.redacted_count)
    result = await invoke(out_messages, out_system, wrapped_token, wrapped_thinking)
    await flush_token()
    await flush_thinking()
    return detokenize_provider_result(result, vault)


def tokenize_ai_request(request: Any) -> tuple[Any, PiiVaultSession]:
    """Tokenize an `AIRequest` for non-streaming cloud AIRouter dispatch."""
    vault = PiiVaultSession()
    if not vault.active:
        return request, vault
    updates: dict[str, Any] = {}
    if getattr(request, "prompt", None):
        updates["prompt"] = vault.tokenize(request.prompt)
    if getattr(request, "system_prompt", None):
        updates["system_prompt"] = vault.tokenize(request.system_prompt)
    if getattr(request, "messages", None):
        new_msgs = []
        for msg in request.messages:
            if hasattr(msg, "model_copy") and isinstance(getattr(msg, "content", None), str):
                new_msgs.append(msg.model_copy(update={"content": vault.tokenize(msg.content)}))
            elif hasattr(msg, "model_copy") and isinstance(getattr(msg, "content", None), list):
                new_parts = []
                for part in msg.content:
                    if hasattr(part, "model_copy") and getattr(part, "type", None) == "text":
                        new_parts.append(
                            part.model_copy(update={"text": vault.tokenize(part.text)})
                        )
                    elif (
                        isinstance(part, dict)
                        and part.get("type") == "text"
                        and isinstance(part.get("text"), str)
                    ):
                        new_parts.append({**part, "text": vault.tokenize(part["text"])})
                    else:
                        new_parts.append(part)
                new_msgs.append(msg.model_copy(update={"content": new_parts}))
            else:
                new_msgs.append(msg)
        updates["messages"] = new_msgs
    if vault.redacted_count == 0:
        return request, vault
    logger.info("pii_vault_redacted", redacted_entities=vault.redacted_count)
    return request.model_copy(update=updates), vault


def detokenize_ai_response(response: Any, vault: PiiVaultSession) -> Any:
    """Restore PII placeholders in an `AIResponse` returned by a cloud provider."""
    if vault.mapping_size() == 0:
        return response
    updates: dict[str, Any] = {}
    if isinstance(getattr(response, "content", None), str):
        updates["content"] = vault.detokenize(response.content)
    if getattr(response, "data", None) is not None:
        updates["data"] = _detokenize_value(response.data, vault)
    if getattr(response, "tool_calls", None):
        updates["tool_calls"] = _detokenize_value(response.tool_calls, vault)
    return response.model_copy(update=updates) if updates else response
