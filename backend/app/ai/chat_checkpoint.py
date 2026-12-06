"""Versioned execution snapshots; persistence is not permission to replay tools."""

import hashlib
import json

MAX_CHECKPOINT_BYTES = 16_000_000
PHASES = {
    "tools_planned",
    "tool_started",
    "tool_recorded",
    "confirmation_required",
    "verified_commit_ready",
    "turn_finished",
}


class ChatCheckpointError(BaseException):
    """Cross model recovery handlers when durable state cannot be recorded."""


class ChatNonterminalToolResult(BaseException):
    """Carry a persisted v1 nonterminal ToolResult across recovery boundaries."""

    def __init__(self, result: dict) -> None:
        super().__init__(str(result.get("status")))
        self.result = result


class ChatWaitingApprovalToolResult(ChatNonterminalToolResult):
    """A recorded recipient wait bound to one durable logical action.

    This is deliberately distinct from pre-dispatch confirmation: the source
    call already ran and therefore cannot be replayed after an approval.
    """

    def __init__(self, result: dict, *, action_id: str, call_id: str, function: dict) -> None:
        super().__init__(result)
        self.action_id = action_id
        self.call_id = call_id
        self.function = function


class ChatOutcomeUnknown(ChatNonterminalToolResult):
    """Backward-compatible signal for a persisted uncertain tool outcome."""


_CHECKPOINT_BLOAT_KEYS = frozenset(
    {"screenshot_b64", "image_base64", "page_images_b64", "html", "raw_html", "content_b64"}
)


def _compact_checkpoint_value(obj, *, max_str: int, max_list: int, depth: int = 0):
    if depth > 8:
        return str(obj)[:max_str]
    if isinstance(obj, str):
        return obj[:max_str] + f"…[truncated from {len(obj)} chars]" if len(obj) > max_str else obj
    if isinstance(obj, list):
        out = [
            _compact_checkpoint_value(x, max_str=max_str, max_list=max_list, depth=depth + 1)
            for x in obj[:max_list]
        ]
        if len(obj) > max_list:
            out.append({"_truncated_items": len(obj) - max_list})
        return out
    if isinstance(obj, dict):
        return {
            k: (
                f"[omitted:{len(str(v))} chars]"
                if k in _CHECKPOINT_BLOAT_KEYS
                else _compact_checkpoint_value(
                    v, max_str=max_str, max_list=max_list, depth=depth + 1
                )
            )
            for k, v in obj.items()
        }
    return obj


def pack_checkpoint(state: dict) -> dict:
    if state.get("phase") not in PHASES:
        raise ValueError("Unknown checkpoint phase")
    if not isinstance(state.get("messages"), list) or not isinstance(
        state.get("pending_calls"), list
    ):
        raise ValueError("Invalid checkpoint conversation")
    pending = state["pending_calls"]
    if any(not isinstance(call, dict) for call in pending):
        raise ValueError("Invalid pending tool call")
    ids = [call.get("id") for call in pending]
    if any(not isinstance(call_id, str) or not call_id for call_id in ids) or len(set(ids)) != len(
        ids
    ):
        raise ValueError("Pending tool calls require unique stable IDs")
    if state.get("in_flight_call_id") and state["in_flight_call_id"] not in ids:
        raise ValueError("In-flight tool is not pending")
    payload = {**state, "version": 1, "can_resume": False}
    raw = json.dumps(
        payload, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":")
    )
    if len(raw.encode()) > MAX_CHECKPOINT_BYTES:
        raise ValueError("Checkpoint exceeds storage limit")
    # JSON round-trip prevents subsequent message mutations changing the snapshot.
    return {"payload": json.loads(raw), "sha256": hashlib.sha256(raw.encode()).hexdigest()}


def unpack_checkpoint(envelope: dict) -> dict:
    payload = envelope.get("payload") or {}
    if payload.get("version") != 1:
        raise ValueError("Unsupported checkpoint version")
    packed = pack_checkpoint(payload)
    if packed["sha256"] != envelope.get("sha256"):
        raise ValueError("Checkpoint integrity mismatch")
    return packed["payload"]
