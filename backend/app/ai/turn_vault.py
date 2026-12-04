"""Turn-local result vault — thin context / fat storage pattern.

Large tool results (> VAULT_THRESHOLD chars) are stored in Redis with a short
TTL instead of being dumped verbatim into the conversation history.

The conversation history receives a compact *envelope*:
  - ``vault_ref``   — opaque key to retrieve full data
  - ``total``       — total record count
  - preview items   — first PREVIEW_ITEMS rows so the agent sees the schema
  - ``_vault_note`` — instruction: prefer workspace.* for display, vault for paging

The agent can retrieve more records via the ``vault`` capability
(GET /api/agent/vault/page?vault_ref=…&offset=…&limit=…).

Workspace queries don't need the vault at all: workspace.* endpoints fetch
data directly from Postgres and publish to canvas — the history only needs
the compact envelope.
"""

from __future__ import annotations

import json
import logging
import uuid

logger = logging.getLogger(__name__)

# Results larger than this (chars) are vaulted; smaller ones use _trim_tool_result.
VAULT_THRESHOLD = 6_000

# Redis TTL for vault entries (seconds). One work-session turn.
VAULT_TTL = 900

# Number of preview items included in the compact envelope.
VAULT_PREVIEW_ITEMS = 3

# Keys in a result dict that hold list payloads. Shared with the history
# trimmer (agent_loop._trim_tool_result): web research returns "sources", and
# when only one of the two knew a key, the list was cut by characters and the
# model saw about one source of five.
LIST_KEYS = (
    "items",
    "results",
    "rows",
    "hits",
    "data",
    "sources",
    "facts",
    "elements",
    "fetched",
    "evidence_pack",
    "graph_nodes",
    "graph_edges",
    "nodes",
    "edges",
    "links",
    "extractions",
    "fields",
)
_LIST_KEYS = LIST_KEYS


def _list_key(data: dict) -> str | None:
    return next((k for k in _LIST_KEYS if isinstance(data.get(k), list)), None)


def _tool_envelope_data(result: object) -> dict | None:
    """Inner ``data`` of a ToolResult v1 envelope, else None.

    Tool results arrive as {"version": 1, "status", "data": {...}}. Reading
    only the top level found no list, reported 0 records and dropped "data"
    as a list key, so every large result reached the model as
    "[0 записей…]" with no rows (live 2026-10-05).
    """
    if (
        isinstance(result, dict)
        and result.get("version") == 1
        and "status" in result
        and isinstance(result.get("data"), dict)
    ):
        return result["data"]
    return None


def should_vault(content_json: str) -> bool:
    """Return True when the serialised result exceeds VAULT_THRESHOLD."""
    return len(content_json) > VAULT_THRESHOLD


async def vault_store(session_id: str, result: dict) -> str:
    """Persist *result* in Redis and return the opaque vault_ref key."""
    from app.domain.workspace import _owner
    from app.utils.redis_client import get_async_redis

    ref = f"vault:v2:{uuid.uuid4().hex}"
    r = get_async_redis()
    await r.set(
        ref, json.dumps({"owner_key": _owner(), "data": result}, ensure_ascii=False), ex=VAULT_TTL
    )
    logger.debug("vault_store ref=%s session=%s", ref, session_id)
    return ref


async def vault_get(ref: str, offset: int = 0, limit: int = 20) -> dict | None:
    """Retrieve a paginated slice of the vaulted result. Returns None if expired."""
    from app.domain.workspace import _owner
    from app.utils.redis_client import get_async_redis

    if not ref.startswith("vault:v2:") or len(ref) != 41:
        return None
    r = get_async_redis()
    raw = await r.get(ref)
    if not raw:
        return None
    stored = json.loads(raw)
    if not isinstance(stored, dict) or stored.get("owner_key") != _owner():
        return None
    data = stored["data"]
    inner = _tool_envelope_data(data)
    if inner is not None:
        page = _page(inner, offset, limit)
        return {**{k: v for k, v in data.items() if k != "data"}, "data": page}
    return _page(data, offset, limit)


def _computer_use_result(data: object) -> dict | None:
    """Inner ``result`` of a computer_use /execute response, else None."""
    if isinstance(data, dict) and "action_id" in data and isinstance(data.get("result"), dict):
        return data["result"]
    return None


def _page(data, offset: int, limit: int):
    offset, limit = max(0, offset), max(1, min(limit, 100))
    cu = _computer_use_result(data)
    if cu is not None:
        return {
            **{k: v for k, v in data.items() if k != "result"},
            "result": _page(cu, offset, limit),
        }
    lk = _list_key(data) if isinstance(data, dict) else None
    if lk:
        items: list = data[lk]
        page = items[offset : offset + limit]
        meta = {k: v for k, v in data.items() if k != lk}
        return {
            **meta,
            lk: page,
            "offset": offset,
            "limit": limit,
            "total_stored": len(items),
            "has_more": offset + limit < len(items),
        }
    return data


def make_vault_envelope(result: dict, vault_ref: str) -> dict:
    """Build the compact envelope that goes into conversation history.

    Includes a schema-revealing preview (first 3 items) so the model knows
    the data shape without seeing the full payload.
    """
    inner = _tool_envelope_data(result)
    if inner is not None:
        wrapper = {k: v for k, v in result.items() if k != "data"}
        return {**wrapper, "data": make_vault_envelope(inner, vault_ref)}
    cu = _computer_use_result(result)
    if cu is not None:
        wrapper = {k: v for k, v in result.items() if k != "result"}
        return {**wrapper, "result": make_vault_envelope(cu, vault_ref)}
    lk = _list_key(result)
    declared = result.get("total")
    total: int | None = (
        declared
        if isinstance(declared, int) and not isinstance(declared, bool)
        else (len(result[lk]) if lk else None)
    )
    # Copy all scalar/meta fields, drop the list payload; cap bulky text so
    # structured metadata (challenge, url, frames, status) is never cut off.
    envelope: dict = {}
    for k, v in result.items():
        if k in _LIST_KEYS:
            continue
        if k == "text" and isinstance(v, str) and len(v) > 1800:
            envelope[k] = v[:1800] + f"\n...[truncated from {len(v)} chars; full in vault]"
        else:
            envelope[k] = v
    envelope["vault_ref"] = vault_ref
    if total is not None:
        envelope["total"] = total
    if lk and result.get(lk):
        preview_n = 15 if lk == "elements" else VAULT_PREVIEW_ITEMS
        envelope[lk] = result[lk][:preview_n]
    count = f"{total} записей" if total is not None else "Полный результат сохранён"
    envelope["_vault_note"] = (
        f"[{count}. Для отображения используй workspace.* (рекомендуется). "
        f"Для постраничного чтения: vault vault_ref='{vault_ref}' offset=0 limit=20.]"
    )
    return envelope
