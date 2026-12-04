"""Cloud Batch API adapter (-50% async batch lane for Anthropic & OpenAI)."""

from __future__ import annotations

import json
import os
from collections.abc import Sequence
from contextlib import asynccontextmanager
from enum import Enum
from typing import Any

import httpx
from pydantic import BaseModel, Field

from app.ai.schemas import AITask, ProviderKind

_ANTHROPIC_BASE = "https://api.anthropic.com"
_ANTHROPIC_VERSION = "2023-06-01"
_OPENAI_BASE = "https://api.openai.com"
_BATCH_DISCOUNT = 0.5


class BatchStatus(str, Enum):
    SUBMITTED = "submitted"
    IN_PROGRESS = "in_progress"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELED = "canceled"
    EXPIRED = "expired"


class BatchRequestItem(BaseModel):
    custom_id: str
    model: str
    messages: list[dict[str, Any]]
    system: str | None = None
    max_tokens: int = 4096
    temperature: float | None = None
    tools: list[dict[str, Any]] | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class BatchJobHandle(BaseModel):
    batch_id: str
    provider: str
    status: BatchStatus
    request_count: int = 0
    created_at: str | None = None
    output_file_id: str | None = None
    results_url: str | None = None


class BatchResultItem(BaseModel):
    custom_id: str
    ok: bool
    text: str = ""
    usage: dict[str, int] = Field(default_factory=dict)
    error: str | None = None


def enforce_batch_policy(task: AITask, *, cloud_override: bool = False) -> None:
    """Enforce confidentiality & daily cloud spend limits before batch submission."""
    from app.ai.cloud_spend_guard import enforce_daily_cloud_spend_limit
    from app.ai.task_routing import CONFIDENTIAL_TASKS

    if task in CONFIDENTIAL_TASKS and not cloud_override:
        raise PermissionError(
            f"Confidential task {task.value} cannot be sent to Cloud Batch API "
            "without explicit cloud_override=True"
        )
    enforce_daily_cloud_spend_limit()


def _normalize_base_url(base_url: str | None, default: str) -> str:
    raw = (base_url or default).strip().rstrip("/")
    return raw.removesuffix("/v1").rstrip("/")


def _map_anthropic_status(data: dict[str, Any]) -> BatchStatus:
    proc = str(data.get("processing_status") or "").strip().lower()
    if proc in ("submitted",):
        return BatchStatus.SUBMITTED
    if proc in ("in_progress", "canceling"):
        return BatchStatus.IN_PROGRESS
    if proc == "ended":
        counts = data.get("request_counts") or {}
        succeeded = int(counts.get("succeeded") or 0)
        errored = int(counts.get("errored") or 0)
        canceled = int(counts.get("canceled") or 0)
        expired = int(counts.get("expired") or 0)
        if succeeded == 0:
            if canceled > 0:
                return BatchStatus.CANCELED
            if expired > 0:
                return BatchStatus.EXPIRED
            if errored > 0:
                return BatchStatus.FAILED
        return BatchStatus.SUCCEEDED
    return BatchStatus.IN_PROGRESS


def _map_openai_status(status: str | None) -> BatchStatus:
    norm = str(status or "").strip().lower()
    mapping = {
        "validating": BatchStatus.SUBMITTED,
        "submitted": BatchStatus.SUBMITTED,
        "in_progress": BatchStatus.IN_PROGRESS,
        "finalizing": BatchStatus.IN_PROGRESS,
        "cancelling": BatchStatus.IN_PROGRESS,
        "completed": BatchStatus.SUCCEEDED,
        "succeeded": BatchStatus.SUCCEEDED,
        "failed": BatchStatus.FAILED,
        "cancelled": BatchStatus.CANCELED,
        "canceled": BatchStatus.CANCELED,
        "expired": BatchStatus.EXPIRED,
    }
    return mapping.get(norm, BatchStatus.IN_PROGRESS)


def _anthropic_request_count(data: dict[str, Any], fallback: int = 0) -> int:
    counts = data.get("request_counts")
    if isinstance(counts, dict):
        total = sum(
            int(counts.get(k) or 0)
            for k in ("processing", "succeeded", "errored", "canceled", "expired")
        )
        if total > 0:
            return total
    return fallback


class CloudBatchClient:
    """Unified async client for Anthropic Message Batches and OpenAI Batch API."""

    def __init__(
        self,
        provider: str | ProviderKind,
        *,
        api_key: str = "",
        base_url: str | None = None,
        prompt_cache: bool = True,
        timeout_seconds: float = 60.0,
        transport: httpx.AsyncBaseTransport | None = None,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        raw_provider = provider.value if isinstance(provider, ProviderKind) else str(provider)
        norm_provider = raw_provider.strip().lower()
        if norm_provider == "anthropic":
            self.provider = "anthropic"
            self.base_url = _normalize_base_url(base_url, _ANTHROPIC_BASE)
            self.api_key = api_key or os.getenv("ANTHROPIC_API_KEY", "")
        elif norm_provider in ("openai", "openai_compatible"):
            self.provider = "openai" if norm_provider == "openai" else norm_provider
            self.base_url = _normalize_base_url(base_url, _OPENAI_BASE)
            self.api_key = api_key or os.getenv("OPENAI_API_KEY", "")
        else:
            raise ValueError(f"Unsupported Cloud Batch provider: {provider}")
        self.prompt_cache = prompt_cache
        self.timeout_seconds = timeout_seconds
        self._transport = transport
        self._http_client = http_client

    @asynccontextmanager
    async def _client(self):
        if self._http_client is not None:
            yield self._http_client
            return
        async with httpx.AsyncClient(
            timeout=self.timeout_seconds,
            transport=self._transport,
        ) as client:
            yield client

    def _anthropic_headers(self) -> dict[str, str]:
        headers = {
            "anthropic-version": _ANTHROPIC_VERSION,
            "content-type": "application/json",
        }
        if self.api_key:
            headers["x-api-key"] = self.api_key
        return headers

    def _openai_headers(self, *, json_content: bool = True) -> dict[str, str]:
        headers: dict[str, str] = {}
        if json_content:
            headers["content-type"] = "application/json"
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        return headers

    def _build_anthropic_item(self, item: BatchRequestItem) -> dict[str, Any]:
        system_parts: list[str] = []
        if item.system:
            system_parts.append(item.system)
        chat_msgs: list[dict[str, Any]] = []
        for msg in item.messages:
            if msg.get("role") == "system":
                content = msg.get("content")
                if content:
                    system_parts.append(str(content))
            else:
                chat_msgs.append(dict(msg))
        params: dict[str, Any] = {
            "model": item.model,
            "max_tokens": item.max_tokens,
            "messages": chat_msgs,
        }
        system_text = "\n\n".join(system_parts)
        if system_text:
            if self.prompt_cache:
                params["system"] = [
                    {
                        "type": "text",
                        "text": system_text,
                        "cache_control": {"type": "ephemeral"},
                    }
                ]
            else:
                params["system"] = system_text
        if item.temperature is not None:
            params["temperature"] = item.temperature
        if item.tools:
            params["tools"] = item.tools
        return {"custom_id": item.custom_id, "params": params}

    def _build_openai_jsonl(self, items: Sequence[BatchRequestItem]) -> bytes:
        lines: list[str] = []
        for item in items:
            msgs = [dict(m) for m in item.messages]
            if item.system and not any(m.get("role") == "system" for m in msgs):
                msgs.insert(0, {"role": "system", "content": item.system})
            body: dict[str, Any] = {
                "model": item.model,
                "messages": msgs,
                "max_tokens": item.max_tokens,
            }
            if item.temperature is not None:
                body["temperature"] = item.temperature
            if item.tools:
                body["tools"] = item.tools
            record = {
                "custom_id": item.custom_id,
                "method": "POST",
                "url": "/v1/chat/completions",
                "body": body,
            }
            lines.append(json.dumps(record, ensure_ascii=False))
        return ("\n".join(lines) + "\n").encode("utf-8")

    def _parse_anthropic_handle(
        self, data: dict[str, Any], fallback_count: int = 0
    ) -> BatchJobHandle:
        return BatchJobHandle(
            batch_id=str(data["id"]),
            provider="anthropic",
            status=_map_anthropic_status(data),
            request_count=_anthropic_request_count(data, fallback=fallback_count),
            created_at=str(data["created_at"]) if data.get("created_at") is not None else None,
            results_url=data.get("results_url"),
        )

    def _parse_openai_handle(self, data: dict[str, Any], fallback_count: int = 0) -> BatchJobHandle:
        counts = data.get("request_counts") or {}
        req_count = int(counts.get("total") or fallback_count or 0)
        return BatchJobHandle(
            batch_id=str(data["id"]),
            provider=self.provider,
            status=_map_openai_status(data.get("status")),
            request_count=req_count,
            created_at=str(data["created_at"]) if data.get("created_at") is not None else None,
            output_file_id=data.get("output_file_id"),
        )

    async def submit_batch(
        self,
        items: Sequence[BatchRequestItem],
        *,
        task: AITask | None = None,
        cloud_override: bool = False,
    ) -> BatchJobHandle:
        if task is not None:
            enforce_batch_policy(task, cloud_override=cloud_override)
        else:
            from app.ai.cloud_spend_guard import enforce_daily_cloud_spend_limit

            enforce_daily_cloud_spend_limit()

        if not items:
            raise ValueError("Batch items cannot be empty")

        async with self._client() as client:
            if self.provider == "anthropic":
                payload = {"requests": [self._build_anthropic_item(i) for i in items]}
                resp = await client.post(
                    f"{self.base_url}/v1/messages/batches",
                    headers=self._anthropic_headers(),
                    json=payload,
                )
                resp.raise_for_status()
                return self._parse_anthropic_handle(resp.json(), fallback_count=len(items))

            jsonl_bytes = self._build_openai_jsonl(items)
            file_resp = await client.post(
                f"{self.base_url}/v1/files",
                headers=self._openai_headers(json_content=False),
                data={"purpose": "batch"},
                files={"file": ("batch.jsonl", jsonl_bytes, "application/jsonl")},
            )
            file_resp.raise_for_status()
            input_file_id = str(file_resp.json()["id"])

            batch_resp = await client.post(
                f"{self.base_url}/v1/batches",
                headers=self._openai_headers(json_content=True),
                json={
                    "input_file_id": input_file_id,
                    "endpoint": "/v1/chat/completions",
                    "completion_window": "24h",
                },
            )
            batch_resp.raise_for_status()
            return self._parse_openai_handle(batch_resp.json(), fallback_count=len(items))

    async def get_batch_status(self, batch_id: str) -> BatchJobHandle:
        async with self._client() as client:
            if self.provider == "anthropic":
                resp = await client.get(
                    f"{self.base_url}/v1/messages/batches/{batch_id}",
                    headers=self._anthropic_headers(),
                )
                resp.raise_for_status()
                return self._parse_anthropic_handle(resp.json())

            resp = await client.get(
                f"{self.base_url}/v1/batches/{batch_id}",
                headers=self._openai_headers(json_content=False),
            )
            resp.raise_for_status()
            return self._parse_openai_handle(resp.json())

    async def cancel_batch(self, batch_id: str) -> BatchJobHandle:
        async with self._client() as client:
            if self.provider == "anthropic":
                resp = await client.post(
                    f"{self.base_url}/v1/messages/batches/{batch_id}/cancel",
                    headers=self._anthropic_headers(),
                )
                resp.raise_for_status()
                return self._parse_anthropic_handle(resp.json())

            resp = await client.post(
                f"{self.base_url}/v1/batches/{batch_id}/cancel",
                headers=self._openai_headers(json_content=False),
            )
            resp.raise_for_status()
            return self._parse_openai_handle(resp.json())

    async def fetch_batch_results(
        self, handle_or_batch_id: BatchJobHandle | str
    ) -> list[BatchResultItem]:
        handle = (
            await self.get_batch_status(handle_or_batch_id)
            if isinstance(handle_or_batch_id, str)
            else handle_or_batch_id
        )
        async with self._client() as client:
            if self.provider == "anthropic":
                results_url = handle.results_url
                if not results_url:
                    handle = await self.get_batch_status(handle.batch_id)
                    results_url = handle.results_url
                if not results_url:
                    return []
                resp = await client.get(results_url, headers=self._anthropic_headers())
                resp.raise_for_status()
                return _parse_anthropic_jsonl(resp.text)

            output_file_id = handle.output_file_id
            if not output_file_id:
                handle = await self.get_batch_status(handle.batch_id)
                output_file_id = handle.output_file_id
            if not output_file_id:
                return []
            resp = await client.get(
                f"{self.base_url}/v1/files/{output_file_id}/content",
                headers=self._openai_headers(json_content=False),
            )
            resp.raise_for_status()
            return _parse_openai_jsonl(resp.text)


def _parse_anthropic_jsonl(raw_text: str) -> list[BatchResultItem]:
    items: list[BatchResultItem] = []
    for line in raw_text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        row = json.loads(stripped)
        custom_id = str(row.get("custom_id") or "")
        result = row.get("result") or {}
        res_type = str(result.get("type") or "")
        if res_type == "succeeded":
            message = result.get("message") or {}
            text_parts = [
                str(block.get("text") or "")
                for block in (message.get("content") or [])
                if isinstance(block, dict) and block.get("type") == "text"
            ]
            usage_raw = message.get("usage") or {}
            raw_in = int(usage_raw.get("input_tokens") or 0)
            cache_read = int(usage_raw.get("cache_read_input_tokens") or 0)
            cache_write = int(usage_raw.get("cache_creation_input_tokens") or 0)
            out_tok = int(usage_raw.get("output_tokens") or 0)
            usage = {
                "input_tokens": raw_in + cache_read + cache_write,
                "output_tokens": out_tok,
                "cache_read_input_tokens": cache_read,
                "cache_creation_input_tokens": cache_write,
            }
            items.append(
                BatchResultItem(
                    custom_id=custom_id,
                    ok=True,
                    text="".join(text_parts),
                    usage=usage,
                )
            )
        else:
            err_obj = result.get("error") or {}
            err_msg = (
                err_obj.get("message")
                if isinstance(err_obj, dict)
                else str(err_obj or res_type or "batch_item_failed")
            )
            items.append(
                BatchResultItem(
                    custom_id=custom_id,
                    ok=False,
                    error=str(err_msg or res_type or "batch_item_failed"),
                )
            )
    return items


def _parse_openai_jsonl(raw_text: str) -> list[BatchResultItem]:
    items: list[BatchResultItem] = []
    for line in raw_text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        row = json.loads(stripped)
        custom_id = str(row.get("custom_id") or "")
        error_obj = row.get("error")
        response = row.get("response") or {}
        status_code = int(response.get("status_code") or 0)
        if error_obj or status_code >= 400:
            err_msg = (
                error_obj.get("message")
                if isinstance(error_obj, dict)
                else str(error_obj or f"HTTP {status_code}")
            )
            items.append(BatchResultItem(custom_id=custom_id, ok=False, error=str(err_msg)))
            continue
        body = response.get("body") or {}
        choices = body.get("choices") or []
        text = ""
        if choices and isinstance(choices[0], dict):
            msg = choices[0].get("message") or {}
            text = str(msg.get("content") or "")
        usage_raw = body.get("usage") or {}
        prompt_tok = int(usage_raw.get("prompt_tokens") or 0)
        comp_tok = int(usage_raw.get("completion_tokens") or 0)
        details = usage_raw.get("prompt_tokens_details") or {}
        cached_tok = int(details.get("cached_tokens") or 0)
        usage = {
            "input_tokens": prompt_tok,
            "output_tokens": comp_tok,
            "cache_read_input_tokens": cached_tok,
            "cache_creation_input_tokens": 0,
        }
        items.append(
            BatchResultItem(
                custom_id=custom_id,
                ok=True,
                text=text,
                usage=usage,
            )
        )
    return items


def record_batch_settlement_cost(model_name: str, results: Sequence[BatchResultItem]) -> float:
    """Compute and record USD spend for batch results with the 50% Batch API discount."""
    from app.ai.cloud_spend_guard import _lookup_model_pricing, record_cloud_spend_usd

    cap = _lookup_model_pricing(model_name)
    if cap is None or (cap.cost_per_1k_input is None and cap.cost_per_1k_output is None):
        return 0.0
    cost_in = float(cap.cost_per_1k_input or 0.0)
    cost_out = float(cap.cost_per_1k_output or 0.0)
    total_usd = 0.0
    for item in results:
        if not item.ok or not item.usage:
            continue
        in_tok = max(0, int(item.usage.get("input_tokens") or 0))
        out_tok = max(0, int(item.usage.get("output_tokens") or 0))
        cr_tok = max(0, int(item.usage.get("cache_read_input_tokens") or 0))
        cw_tok = max(0, int(item.usage.get("cache_creation_input_tokens") or 0))
        uncached_in = max(0, in_tok - cr_tok - cw_tok)
        item_usd = (
            (uncached_in / 1000.0) * cost_in
            + (cr_tok / 1000.0) * cost_in * 0.1
            + (cw_tok / 1000.0) * cost_in * 1.25
            + (out_tok / 1000.0) * cost_out
        ) * _BATCH_DISCOUNT
        total_usd += item_usd
    if total_usd > 0.0:
        record_cloud_spend_usd(total_usd)
    return total_usd
