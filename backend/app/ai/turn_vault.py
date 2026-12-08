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
from typing import Any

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


_PLAN_OP_LIST_KEYS = frozenset({"route_card", "ready_custom_operations", "operations"})
_HEAVY_NESTED_KEYS = frozenset(
    {"raw_text", "ai_raw", "passport", "used_in_tp", "cutting_parameters"}
)
_DROP_IF_COMPACT_KEYS = frozenset({"route_card_report", "operation_card_report"})
_PROTECTED_SCALAR_KEYS = frozenset(
    {
        "vault_ref",
        "_vault_note",
        "_reports_note",
        "document_id",
        "id",
        "plan_id",
        "process_plan_id",
        "status",
        "download_url",
        "file_name",
    }
)


def _compact_value(
    value: Any,
    *,
    depth: int,
    max_list: int,
    max_op_list: int,
    max_str: int,
    strip_heavy: bool,
    key_name: str = "",
) -> Any:
    if isinstance(value, str):
        if key_name in _PROTECTED_SCALAR_KEYS or len(value) <= max_str:
            return value
        return value[:max_str] + "...[truncated]"
    if isinstance(value, list):
        limit = max_op_list if key_name in _PLAN_OP_LIST_KEYS else max_list
        sliced = value[:limit]
        if depth >= 3:
            return [
                _compact_value(
                    item,
                    depth=depth + 1,
                    max_list=max_list,
                    max_op_list=max_op_list,
                    max_str=min(max_str, 160),
                    strip_heavy=True,
                )
                for item in sliced
            ]
        return [
            _compact_value(
                item,
                depth=depth + 1,
                max_list=max_list,
                max_op_list=max_op_list,
                max_str=min(max_str, 240) if key_name in _PLAN_OP_LIST_KEYS else max_str,
                strip_heavy=strip_heavy,
            )
            for item in sliced
        ]
    if isinstance(value, dict):
        if depth >= 4:
            return {
                k: (v[:120] + "..." if isinstance(v, str) and len(v) > 120 else v)
                for k, v in list(value.items())[:8]
                if not isinstance(v, (dict, list))
            }
        out: dict[str, Any] = {}
        drop_reports = any(
            k in value for k in ("route_card", "operation_card", "ready_custom_operations")
        )
        dropped_any_report = False
        for k, v in value.items():
            if drop_reports and k in _DROP_IF_COMPACT_KEYS:
                dropped_any_report = True
                continue
            if strip_heavy and k in _HEAVY_NESTED_KEYS:
                continue
            if isinstance(v, list):
                limit = max_op_list if k in _PLAN_OP_LIST_KEYS else max_list
                compacted_list = _compact_value(
                    v,
                    depth=depth + 1,
                    max_list=max_list,
                    max_op_list=max_op_list,
                    max_str=max_str,
                    strip_heavy=strip_heavy,
                    key_name=k,
                )
                out[k] = compacted_list
                if len(v) > limit:
                    out[f"{k}_total"] = len(v)
            else:
                out[k] = _compact_value(
                    v,
                    depth=depth + 1,
                    max_list=max_list,
                    max_op_list=max_op_list,
                    max_str=max_str,
                    strip_heavy=strip_heavy,
                    key_name=k,
                )
        if dropped_any_report and "vault_ref" in value:
            out["_reports_note"] = (
                "Таблицы route_card_report/operation_card_report сохранены в полном ответе (vault)."
            )
        return out
    return value


def compact_structured_payload(data: dict, max_chars: int = 4800) -> dict:
    """Recursively compact a structured dict payload into valid JSON <= max_chars.

    Preserves top-level decision keys (needs_clarification, route_card,
    ready_custom_operations, process_plan.operations, vault_ref) instead of
    falling through to raw character slicing.
    """
    passes = (
        (8, 15, 800, False),
        (4, 12, 260, True),
        (2, 10, 140, True),
        (1, 8, 90, True),
    )
    compacted: dict = data
    for max_list, max_op_list, max_str, strip_heavy in passes:
        compacted = _compact_value(
            data,
            depth=0,
            max_list=max_list,
            max_op_list=max_op_list,
            max_str=max_str,
            strip_heavy=strip_heavy,
        )
        if len(json.dumps(compacted, ensure_ascii=False)) <= max_chars:
            return compacted

    # Final tight pass: if an embedded drawing/operation_card payload still blows
    # the budget, summarize bulky non-essential sub-blocks while keeping critical keys.
    tight = dict(compacted)
    if isinstance(tight.get("operation_card"), list) and len(tight["operation_card"]) > 1:
        total_oc = tight.get("operation_card_total") or len(data.get("operation_card") or [])
        tight["operation_card"] = tight["operation_card"][:1]
        tight["operation_card_total"] = total_oc
    if isinstance(tight.get("drawing"), dict):
        d = tight["drawing"]
        keep_drawing = (
            "part_name",
            "designation",
            "material",
            "material_confidence",
            "mass_kg",
            "scale",
            "hardness_hrc",
            "part_class",
            "blank_type",
            "overall_length_mm",
            "overall_diameter_mm",
            "overall_width_mm",
            "overall_height_mm",
            "general_roughness_ra",
            "blank_recommendation",
            "surfaces_total",
        )
        slim = {k: d[k] for k in keep_drawing if k in d and d[k] is not None}
        if isinstance(data.get("drawing"), dict) and isinstance(
            data["drawing"].get("surfaces"), list
        ):
            slim["surfaces_count"] = len(data["drawing"]["surfaces"])
        tight["drawing"] = slim
    return tight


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
    if len(json.dumps(envelope, ensure_ascii=False)) > 4800:
        envelope = compact_structured_payload(envelope, max_chars=4600)
        envelope["vault_ref"] = vault_ref
        envelope.setdefault(
            "_vault_note",
            f"[{count}. Для отображения используй workspace.* (рекомендуется). "
            f"Для постраничного чтения: vault vault_ref='{vault_ref}' offset=0 limit=20.]",
        )
    return envelope
