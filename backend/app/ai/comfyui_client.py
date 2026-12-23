"""Async client for an external ComfyUI server (image generation / editing).

The drawings studio offloads heavy raster work (Qwen-Image-Edit, FLUX.2,
Ideogram, text→image, inpainting, cleanup) to a ComfyUI node. This module is
the low-level driver; the Celery task ``tasks.image_generation`` orchestrates a
full job on top of it.

Node resolution reuses the provider registry (DB → YAML → env) so the same node
configured in ``/settings/models`` / ``/settings/comfyui`` is used everywhere.
Because manufacturing drawings are confidential, the node MUST be local/on-prem;
``resolve_node`` refuses a non-local node (mirrors the AIRouter cloud guard).

Standard ComfyUI HTTP flow:
    POST /upload/image  → stored input filename
    POST /prompt        → prompt_id (queued)
    GET  /history/{id}  → outputs once finished (poll, backed by /queue liveness)
    GET  /view          → output image bytes
"""

from __future__ import annotations

import copy
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import httpx
import structlog

from app.ai import provider_registry
from app.ai.schemas import ProviderKind

logger = structlog.get_logger()

_IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff", ".gif")

_PASSTHROUGH_TEXT_KEYS = (
    "source",
    "value",
    "prompt",
    "text",
    "string",
    "input",
    "on_false",
    "on_true",
    "a",
    "b",
)
_PASSTHROUGH_SCALAR_KEYS = (
    "source",
    "value",
    "input",
    "on_false",
    "on_true",
)
_COMPUTE_DIMENSION_CLASSES = (
    "getimagesize",
    "imagesize",
    "getlatentsize",
    "latentsize",
)


class ComfyUIError(RuntimeError):
    """Raised for connection / workflow / confidentiality failures."""


class ComfyUITransientError(ComfyUIError):
    """Node unreachable / timed out / restarted — worth retrying (Celery autoretry).

    Distinct from a plain ``ComfyUIError`` (e.g. missing model, rejected graph),
    which is a final failure that retrying would not fix.
    """


@dataclass
class ComfyOutput:
    filename: str
    subfolder: str
    type: str  # "output" | "temp" | "input"


def _node_inputs(node: Any) -> dict[str, Any]:
    if isinstance(node, dict) and isinstance(node.get("inputs"), dict):
        return node["inputs"]
    return {}


def _node_title(node: Any) -> str:
    if isinstance(node, dict) and isinstance(node.get("_meta"), dict):
        return str(node["_meta"].get("title") or "")
    return ""


def _generic_text_input_names() -> tuple[str, ...]:
    return (
        "prompt",
        "text",
        "string",
        "text_l",
        "text_g",
        "clip_l",
        "clip_g",
        "t5xxl",
        "text_positive",
        "text_negative",
        "positive_text",
        "negative_text",
    )


def _is_link_value(value: Any) -> bool:
    return isinstance(value, list) and len(value) >= 1 and not isinstance(value[0], (list, dict))


def _is_string_primitive_node(node: Any) -> bool:
    if not isinstance(node, dict):
        return False
    cls = str(node.get("class_type") or "").lower()
    if any(tok in cls for tok in ("boolean", "int", "float", "number", "seed")):
        return False
    if not (
        "primitivestring" in cls
        or cls in {"string", "stringliteral", "string (multiline)", "text multiline"}
        or ("string" in cls and "primitive" in cls)
    ):
        return False
    inputs = _node_inputs(node)
    for k in ("value", "string", "text", "prompt"):
        val = inputs.get(k)
        if isinstance(val, str):
            return True
    return False


def _is_prompt_processor_class(class_type: str) -> bool:
    """Nodes that transform/rewrite a wired prompt rather than holding a static widget."""
    cls = class_type.lower()
    return "magicprompt" in cls or "promptschedule" in cls or "promptupsampler" in cls


def _looks_like_text_class(class_type: str) -> bool:
    cls = class_type.lower()
    if _is_prompt_processor_class(cls):
        return False
    return (
        "textencode" in cls
        or "text_encode" in cls
        or "cliptext" in cls
        or "prompt" in cls
        or cls.startswith("text")
        or cls.endswith("text")
    )


def _looks_like_text_node(
    node: Any, graph: dict[str, Any] | None = None, node_id: str | None = None
) -> bool:
    if not isinstance(node, dict):
        return False
    if _is_string_primitive_node(node):
        title = _node_title(node).lower()
        if any(
            tok in title for tok in ("prompt", "positive", "negative", "text", "промпт", "текст")
        ):
            return True
        if graph is not None and node_id is not None:
            return (
                _downstream_role_score(graph, node_id, "positive") > 0
                or _downstream_role_score(graph, node_id, "negative") > 0
                or _downstream_reaches_text_encode(graph, node_id)
            )
        return True
    cls = str(node.get("class_type") or "").lower()
    inputs = _node_inputs(node)
    if _is_prompt_processor_class(cls):
        # Only treat a prompt-processor node as a text node if its prompt/text
        # input is a literal string (not wired from an upstream PrimitiveString).
        return any(
            k in inputs and isinstance(inputs.get(k), str) for k in ("prompt", "text", "string")
        )
    return _looks_like_text_class(cls) or any(k in inputs for k in _generic_text_input_names())


def _literal_text_input_names(node: Any) -> tuple[str, ...]:
    """Return text input names on ``node`` that currently hold a literal value (not a wire)."""
    inputs = _node_inputs(node)
    if _is_string_primitive_node(node):
        return tuple(
            k for k in ("value", "string", "text", "prompt") if isinstance(inputs.get(k), str)
        )
    candidates = _preferred_text_inputs(node)
    return tuple(
        k
        for k in candidates
        if k in inputs
        and not _is_link_value(inputs.get(k))
        and not isinstance(inputs.get(k), (bool, int, float, dict))
    )


def _has_literal_text_input(
    node: Any,
    graph: dict[str, Any] | None = None,
    node_id: str | None = None,
) -> bool:
    if not _looks_like_text_node(node, graph=graph, node_id=node_id):
        return False
    inputs = _node_inputs(node)
    if _literal_text_input_names(node):
        return True
    # Allow an empty-inputs CLIPTextEncode/Qwen text node (synthetic templates
    # without prefilled text) as long as its preferred text slot isn't wired.
    if _is_string_primitive_node(node):
        return False
    preferred = _preferred_text_inputs(node)
    if any(k in inputs and _is_link_value(inputs.get(k)) for k in preferred):
        return False
    return _looks_like_text_class(str(node.get("class_type") or ""))


def _downstream_reaches_text_encode(graph: dict[str, Any], source_id: str) -> bool:
    queue: list[tuple[str, int]] = [(source_id, 0)]
    visited: set[str] = set()
    while queue:
        nid, depth = queue.pop(0)
        if nid in visited or depth > 6:
            continue
        visited.add(nid)
        for target_id, node in graph.items():
            for value in _node_inputs(node).values():
                if not _is_link_value(value) or str(value[0]) != nid:
                    continue
                tcls = str(node.get("class_type") or "").lower()
                if "textencode" in tcls or "cliptext" in tcls or "magicprompt" in tcls:
                    return True
                if str(target_id) not in visited:
                    queue.append((str(target_id), depth + 1))
    return False


def _looks_like_short_negative_prompt(text: str) -> bool:
    stripped = text.strip()
    if not stripped or len(stripped) > 260:
        return False
    negative_tokens = (
        "worst",
        "bad",
        "blur",
        "blurry",
        "artifact",
        "artifacts",
        "low quality",
        "deformed",
        "noise",
        "noisy",
        "shadow",
        "shadows",
        "лишн",
        "размыт",
        "артефакт",
        "шум",
        "тень",
    )
    return any(token in stripped for token in negative_tokens)


def _looks_negative_text_node(node: Any) -> bool:
    inputs = _node_inputs(node)
    text = " ".join(
        str(inputs.get(name) or "")
        for name in (*_generic_text_input_names(), "value")
        if isinstance(inputs.get(name), str)
    ).lower()
    cls = str(node.get("class_type") or "").lower() if isinstance(node, dict) else ""
    title = _node_title(node).lower()
    haystack = f"{cls} {title} {text}"
    if any(token in haystack for token in ("negative", "negative_prompt", "neg prompt", "негатив")):
        return True
    if any(token in cls for token in ("negative", "negprompt")):
        return True
    return _looks_like_short_negative_prompt(text)


def _preferred_text_inputs(node: Any) -> tuple[str, ...]:
    """Return likely real text input names for this ComfyUI text node."""
    if _is_string_primitive_node(node):
        inputs = _node_inputs(node)
        existing = tuple(
            k for k in ("value", "string", "text", "prompt") if isinstance(inputs.get(k), str)
        )
        return existing or ("value", "string", "text")
    cls = str(node.get("class_type") or "").lower() if isinstance(node, dict) else ""
    if "qwen" in cls and "text" in cls:
        return ("prompt", "text", "string")
    if "cliptextencode" in cls:
        return ("text", "prompt", "string")
    inputs = _node_inputs(node)
    existing = tuple(
        name
        for name in _generic_text_input_names()
        if name in inputs and not isinstance(inputs.get(name), (list, dict))
    )
    if existing:
        return existing + tuple(
            name for name in _generic_text_input_names() if name not in existing
        )
    return _generic_text_input_names()


def _set_text_value(node: Any, value: Any, preferred_input: str | None = None) -> str:
    inputs = _node_inputs(node)
    if (
        preferred_input
        and preferred_input in inputs
        and not _is_link_value(inputs.get(preferred_input))
    ):
        cls = str(node.get("class_type") or "").lower() if isinstance(node, dict) else ""
        if "qwen" in cls and "text" in cls:
            input_name = "prompt"
        elif "cliptextencode" in cls:
            input_name = "text"
        else:
            input_name = preferred_input
    else:
        input_name = _preferred_text_inputs(node)[0]
    inputs[input_name] = value
    # Drop stale aliases created by earlier import heuristics for known text
    # node families. This keeps the API graph from carrying both an old
    # template prompt and the user's replacement under different names.
    cls = str(node.get("class_type") or "").lower() if isinstance(node, dict) else ""
    if "qwen" in cls and "text" in cls and input_name == "prompt":
        inputs.pop("text", None)
        inputs.pop("string", None)
    elif "cliptextencode" in cls and input_name == "text":
        inputs.pop("prompt", None)
        inputs.pop("string", None)
    return input_name


def _resolve_static_switch_bool(graph: dict[str, Any], switch_node: dict[str, Any]) -> bool | None:
    """If a ComfySwitchNode's ``switch``/``select`` input resolves to a static
    boolean literal (directly or via a ``PrimitiveBoolean`` node), return it."""
    inputs = _node_inputs(switch_node)
    for key in ("switch", "select", "boolean"):
        if key not in inputs:
            continue
        val = inputs[key]
        if isinstance(val, bool):
            return val
        if _is_link_value(val):
            src = graph.get(str(val[0]))
            if isinstance(src, dict):
                s_cls = str(src.get("class_type") or "").lower()
                s_val = _node_inputs(src).get("value")
                if isinstance(s_val, bool) and ("bool" in s_cls or "primitive" in s_cls):
                    return s_val
    return None


def _trace_upstream_literal_target(
    graph: dict[str, Any],
    node_id: str,
    input_name: str,
    expected_kind: str,
) -> tuple[str, str] | None:
    """Follow a wired input ``[src_id, slot]`` upstream to a unique literal widget.

    Returns ``(leaf_node_id, leaf_input_name)`` if the wire originates from a
    single editable primitive/text literal node (e.g. ``PrimitiveStringMultiline``
    behind ``PreviewAny -> ComfySwitchNode -> Ideogram46MagicPrompt``, or
    ``PrimitiveInt`` feeding ``Flux2Scheduler.steps`` through a static
    ``ComfySwitchNode``). Returns ``None`` when the wire comes from a dynamic
    compute node (such as ``GetImageSize``) or branches across multiple distinct
    literal inputs.
    """
    start_node = graph.get(node_id)
    start_val = _node_inputs(start_node).get(input_name)
    if not _is_link_value(start_val):
        return None

    queue: list[tuple[str, int]] = [(str(start_val[0]), 0)]
    visited: set[str] = set()
    leaves: set[tuple[str, str]] = set()
    keys_to_follow = _PASSTHROUGH_TEXT_KEYS if expected_kind == "text" else _PASSTHROUGH_SCALAR_KEYS

    while queue:
        cur_id, depth = queue.pop(0)
        if cur_id in visited or depth > 8:
            continue
        visited.add(cur_id)
        node = graph.get(cur_id)
        if not isinstance(node, dict):
            continue
        cls = str(node.get("class_type") or "").lower()
        if any(comp in cls for comp in _COMPUTE_DIMENSION_CLASSES):
            return None

        inputs = _node_inputs(node)
        if expected_kind == "text" and _is_string_primitive_node(node):
            for k in ("value", "string", "text", "prompt"):
                if isinstance(inputs.get(k), str):
                    leaves.add((cur_id, k))
                    break
            continue
        if expected_kind in ("int", "float"):
            is_num_prim = (
                "primitiveint" in cls
                or "primitivefloat" in cls
                or "intconstant" in cls
                or "floatconstant" in cls
                or cls in {"int", "float"}
            )
            if is_num_prim:
                val = inputs.get("value")
                if isinstance(val, (int, float)) and not isinstance(val, bool):
                    leaves.add((cur_id, "value"))
                    continue
        if expected_kind == "bool" and ("primitivebool" in cls or cls == "boolean"):
            if isinstance(inputs.get("value"), bool):
                leaves.add((cur_id, "value"))
                continue

        # Active-branch resolution for ComfySwitchNode: when the switch boolean
        # is a static literal (e.g. PrimitiveBoolean=False), follow ONLY the
        # active branch (`on_false` or `on_true`) instead of failing on 2 leaves.
        if "switch" in cls and ("on_true" in inputs or "on_false" in inputs):
            static_cond = _resolve_static_switch_bool(graph, node)
            if static_cond is not None:
                branch_key = "on_true" if static_cond else "on_false"
                bval = inputs.get(branch_key)
                if _is_link_value(bval):
                    next_id = str(bval[0])
                    if next_id not in visited:
                        queue.append((next_id, depth + 1))
                elif (
                    expected_kind in ("int", "float")
                    and isinstance(bval, (int, float))
                    and not isinstance(bval, bool)
                ) or (expected_kind == "text" and isinstance(bval, str)):
                    leaves.add((cur_id, branch_key))
                continue

        followed_any = False
        for k in keys_to_follow:
            if k not in inputs:
                continue
            val = inputs[k]
            if _is_link_value(val):
                followed_any = True
                next_id = str(val[0])
                if next_id not in visited:
                    queue.append((next_id, depth + 1))
        if not followed_any and expected_kind == "text":
            for k in ("prompt", "text", "string"):
                if isinstance(inputs.get(k), str):
                    leaves.add((cur_id, k))
                    break

    if len(leaves) == 1:
        return next(iter(leaves))
    return None


def _expected_kind_for_key(key: str) -> str | None:
    if key in {"prompt", "negative", "sampler_name", "scheduler"}:
        return "text"
    if key in {"seed", "width", "height", "steps"}:
        return "int"
    if key in {"cfg", "denoise", "guidance", "lora_strength", "controlnet_strength", "megapixels"}:
        return "float"
    return None


def _fallback_inject_text(
    graph: dict[str, Any],
    key: str,
    value: Any,
    negative_node_ids: set[str],
    skip_ids: set[str] | None = None,
) -> None:
    """Inject prompt/negative into likely literal text nodes when a custom map is incomplete."""
    if value is None:
        return
    skip_ids = skip_ids or set()
    text_nodes = [
        (node_id, node)
        for node_id, node in graph.items()
        if _has_literal_text_input(node, graph=graph, node_id=str(node_id))
        and str(node_id) not in skip_ids
    ]
    if key == "negative":
        candidates = [item for item in text_nodes if _looks_negative_text_node(item[1])]
        if not candidates and len(text_nodes) > 1:
            candidates = [text_nodes[1]]
    else:
        candidates = [
            item
            for item in text_nodes
            if str(item[0]) not in negative_node_ids and not _looks_negative_text_node(item[1])
        ]
        if not candidates and text_nodes:
            candidates = [text_nodes[0]]
    if not candidates:
        return
    node_id, node = candidates[0]
    input_name = _set_text_value(node, value)
    logger.info("comfyui_prompt_fallback_injected", key=key, node=str(node_id), input=input_name)


def _targets_for_key(
    inject_map: dict[str, Any],
    key: str,
) -> list[dict[str, Any]]:
    target = (inject_map or {}).get(key)
    if not target:
        return []
    targets = target if isinstance(target, list) else [target]
    return [t for t in targets if isinstance(t, dict)]


def _downstream_role_score(graph: dict[str, Any], source_id: str, role: str) -> int:
    queue: list[tuple[str, int]] = [(source_id, 0)]
    visited: set[str] = set()
    score = 0
    while queue:
        node_id, depth = queue.pop(0)
        if node_id in visited or depth > 7:
            continue
        visited.add(node_id)
        for target_id, node in graph.items():
            for input_name, value in _node_inputs(node).items():
                if not _is_link_value(value) or str(value[0]) != node_id:
                    continue
                lowered = str(input_name).lower()
                if lowered == role or role in lowered:
                    score += max(20, 140 - depth * 20)
                if str(target_id) not in visited:
                    queue.append((str(target_id), depth + 1))
    return score


def _negative_text_node_ids(
    graph: dict[str, Any],
    inject_map: dict[str, Any],
) -> set[str]:
    out: set[str] = set()
    text_nodes = [
        (node_id, node)
        for node_id, node in graph.items()
        if _has_literal_text_input(node, graph=graph, node_id=str(node_id))
    ]
    text_node_ids = {str(node_id) for node_id, _node in text_nodes}
    for target in _targets_for_key(inject_map, "negative"):
        node_id = str(target.get("node", ""))
        if not node_id or node_id not in text_node_ids:
            continue
        if len(text_nodes) > 1:
            positive_score = _downstream_role_score(graph, node_id, "positive")
            negative_score = _downstream_role_score(graph, node_id, "negative")
            if positive_score > negative_score:
                logger.warning("comfyui_negative_map_ignored_positive_node", node=node_id)
                continue
        out.add(node_id)
    if len(text_nodes) <= 1:
        return out
    for node_id, node in text_nodes:
        node_id_str = str(node_id)
        positive_score = _downstream_role_score(graph, node_id_str, "positive")
        negative_score = _downstream_role_score(graph, node_id_str, "negative")
        if negative_score > positive_score:
            out.add(node_id_str)
        elif positive_score == negative_score and _looks_negative_text_node(node):
            out.add(node_id_str)
    if not out and len(text_nodes) > 1:
        out.add(str(text_nodes[1][0]))
    return out


def _replace_text_nodes(
    graph: dict[str, Any],
    key: str,
    value: Any,
    negative_node_ids: set[str],
    skip_ids: set[str] | None = None,
) -> int:
    if value is None:
        return 0
    skip_ids = skip_ids or set()
    changed = 0
    for node_id, node in graph.items():
        node_id_str = str(node_id)
        if node_id_str in skip_ids:
            continue
        if not _has_literal_text_input(node, graph=graph, node_id=node_id_str):
            continue
        is_negative = node_id_str in negative_node_ids
        if key == "prompt" and is_negative:
            continue
        if key == "negative" and not is_negative:
            continue
        _set_text_value(node, value)
        changed += 1
    if changed:
        logger.info("comfyui_text_nodes_replaced", key=key, count=changed)
    return changed


def sanitize_inject_map(
    graph: dict[str, Any],
    inject_map: dict[str, Any] | None,
) -> dict[str, Any]:
    """Ensure no inject_map target overwrites a wired graph link ``[node_id, slot]``.

    When an existing target points at a wired input, trace upstream to a unique
    editable literal widget (e.g. ``PrimitiveStringMultiline.value`` or
    ``PrimitiveInt.value``). If the wire comes from a dynamic compute node (such
    as ``GetImageSize``), drop the target so the link is preserved intact.
    """
    if not inject_map or not isinstance(graph, dict):
        return {}
    cleaned: dict[str, Any] = {}
    resolved_prompt_nodes: set[str] = set()

    # Process prompt before negative so negative can avoid colliding with prompt.
    ordered_keys = [k for k in ("prompt", "negative") if k in inject_map] + [
        k for k in inject_map if k not in {"prompt", "negative"}
    ]

    for key in ordered_keys:
        raw_target = inject_map.get(key)
        if not raw_target:
            continue
        is_list = isinstance(raw_target, list)
        targets = raw_target if is_list else [raw_target]
        new_targets: list[dict[str, str]] = []
        expected_kind = _expected_kind_for_key(key)

        for tgt in targets:
            if not isinstance(tgt, dict):
                continue
            nid = str(tgt.get("node", ""))
            inp = str(tgt.get("input", ""))
            node = graph.get(nid)
            if not nid or not inp or not isinstance(node, dict):
                # Keep missing-node target untouched? No — skip cleanly (build_workflow skips it anyway).
                continue
            inputs = _node_inputs(node)
            val = inputs.get(inp)
            if _is_link_value(val):
                traced = (
                    _trace_upstream_literal_target(graph, nid, inp, expected_kind)
                    if expected_kind
                    else None
                )
                if traced is None:
                    logger.info(
                        "comfyui_inject_drop_wired_target",
                        key=key,
                        node=nid,
                        input=inp,
                    )
                    continue
                nid, inp = traced
                node = graph.get(nid)
                if not isinstance(node, dict):
                    continue
            if key == "negative":
                if nid in resolved_prompt_nodes:
                    continue
                pos_score = _downstream_role_score(graph, nid, "positive")
                neg_score = _downstream_role_score(graph, nid, "negative")
                if pos_score > neg_score:
                    continue
            if key == "prompt":
                resolved_prompt_nodes.add(nid)
            entry = {"node": nid, "input": inp}
            if entry not in new_targets:
                new_targets.append(entry)

        if new_targets:
            cleaned[key] = new_targets if (is_list and len(new_targets) > 1) else new_targets[0]
    return cleaned


def autodetect_inject_map(graph: dict[str, Any]) -> dict[str, Any]:
    """Best-effort detection of literal (non-wired) inject targets from a ComfyUI API graph."""
    if not isinstance(graph, dict):
        return {}
    result: dict[str, Any] = {}

    def _first_literal_input(node: dict[str, Any], candidates: tuple[str, ...]) -> str | None:
        inputs = _node_inputs(node)
        for name in candidates:
            if name in inputs and not _is_link_value(inputs.get(name)):
                return name
        return None

    def _resolve_target(
        key: str, nid: str, node: dict[str, Any], candidates: tuple[str, ...]
    ) -> dict[str, str] | None:
        lit = _first_literal_input(node, candidates)
        if lit:
            return {"node": nid, "input": lit}
        expected_kind = _expected_kind_for_key(key)
        if not expected_kind:
            return None
        inputs = _node_inputs(node)
        for name in candidates:
            if name in inputs and _is_link_value(inputs.get(name)):
                traced = _trace_upstream_literal_target(graph, nid, name, expected_kind)
                if traced:
                    return {"node": traced[0], "input": traced[1]}
        return None

    def _set_or_trace(
        key: str, nid: str, node: dict[str, Any], candidates: tuple[str, ...]
    ) -> None:
        if key in result:
            return
        found = _resolve_target(key, nid, node, candidates)
        if found:
            result[key] = found

    # 1. Text nodes (literal prompt / negative, including PrimitiveStringMultiline)
    text_candidates: list[tuple[str, dict[str, Any], int, int, int]] = []
    for idx, (nid, node) in enumerate(graph.items()):
        nid_str = str(nid)
        if not isinstance(node, dict):
            continue
        if not _has_literal_text_input(node, graph=graph, node_id=nid_str):
            continue
        pos = _downstream_role_score(graph, nid_str, "positive")
        neg = _downstream_role_score(graph, nid_str, "negative")
        title = _node_title(node).lower()
        lit_names = _literal_text_input_names(node)
        text_val = str(_node_inputs(node).get(lit_names[0]) or "").strip() if lit_names else ""
        pos_score = (
            pos
            - neg
            + (8 if text_val else 0)
            + (15 if "prompt" in title and "neg" not in title else 0)
        )
        neg_score = (
            neg - pos + (30 if _looks_negative_text_node(node) else 0) + (0 if text_val else 2)
        )
        text_candidates.append((nid_str, node, pos_score, neg_score, idx))

    if text_candidates:
        best_pos = sorted(text_candidates, key=lambda x: (-x[2], x[4]))[0]
        pos_input = (_literal_text_input_names(best_pos[1]) or _preferred_text_inputs(best_pos[1]))[
            0
        ]
        result["prompt"] = {"node": best_pos[0], "input": pos_input}

        neg_pool = [
            item
            for item in text_candidates
            if item[0] != best_pos[0]
            and _downstream_role_score(graph, item[0], "positive")
            <= _downstream_role_score(graph, item[0], "negative")
        ]
        if neg_pool:
            best_neg = sorted(neg_pool, key=lambda x: (-x[3], x[4]))[0]
            neg_input = (
                _literal_text_input_names(best_neg[1]) or _preferred_text_inputs(best_neg[1])
            )[0]
            result["negative"] = {"node": best_neg[0], "input": neg_input}

    # 2. Image & Mask (keep mask strictly distinct from the primary source image)
    load_image_nodes: list[tuple[str, dict[str, Any]]] = []
    for nid, node in graph.items():
        if not isinstance(node, dict):
            continue
        nid_str = str(nid)
        cls = str(node.get("class_type") or "").lower()
        if "loadimagemask" in cls or "maskinput" in cls:
            _set_or_trace("mask", nid_str, node, ("image", "mask", "path", "filename"))
        elif "loadimage" in cls or "imageinput" in cls or "image load" in cls:
            load_image_nodes.append((nid_str, node))

    for nid_str, node in load_image_nodes:
        title = _node_title(node).lower()
        if "mask" in title or "маск" in title:
            _set_or_trace("mask", nid_str, node, ("image", "mask"))
        else:
            _set_or_trace("image", nid_str, node, ("image", "path", "filename"))
    # Fallback if all LoadImage nodes were titled neutrally and mask is still unset:
    # check if a second LoadImage feeds a downstream mask input.
    primary_img_node = (result.get("image") or {}).get("node")
    if "mask" not in result:
        for nid_str, node in load_image_nodes:
            if nid_str == primary_img_node:
                continue
            if _downstream_role_score(graph, nid_str, "mask") > 0:
                _set_or_trace("mask", nid_str, node, ("image", "mask"))
                break

    # 3. Seed (prioritize diffusion RandomNoise / KSampler over helper/LLM nodes)
    seed_ranked: list[tuple[int, int, str, dict[str, Any]]] = []
    for idx, (nid, node) in enumerate(graph.items()):
        if not isinstance(node, dict):
            continue
        nid_str = str(nid)
        cls = str(node.get("class_type") or "").lower()
        if "randomnoise" in cls:
            seed_ranked.append((0, idx, nid_str, node))
        elif "ksampler" in cls or "samplercustom" in cls:
            seed_ranked.append((1, idx, nid_str, node))
        elif "sampler" in cls:
            seed_ranked.append((2, idx, nid_str, node))
    for _prio, _idx, nid_str, node in sorted(seed_ranked):
        _set_or_trace("seed", nid_str, node, ("noise_seed", "seed"))
        if "seed" in result:
            break

    # 4. LoRA strength (prefer active model LoRA with strength_model != 0)
    lora_ranked: list[tuple[int, int, str, dict[str, Any]]] = []
    for idx, (nid, node) in enumerate(graph.items()):
        if not isinstance(node, dict):
            continue
        cls = str(node.get("class_type") or "").lower()
        if "loraloader" not in cls:
            continue
        val = _node_inputs(node).get("strength_model")
        if _is_link_value(val) or val is None:
            continue
        is_nonzero = isinstance(val, (int, float)) and float(val) != 0.0
        is_model_only = "modelonly" in cls
        prio = (0 if is_nonzero else 2) + (0 if is_model_only else 1)
        lora_ranked.append((prio, idx, str(nid), node))
    if lora_ranked:
        _prio, _idx, nid_str, node = sorted(lora_ranked)[0]
        _set_or_trace("lora_strength", nid_str, node, ("strength_model",))

    # 5. Sampler, Scheduler, Steps, CFG, Guidance, Denoise, Megapixels, Width/Height, ControlNet
    width_targets: list[dict[str, str]] = []
    height_targets: list[dict[str, str]] = []
    for nid, node in graph.items():
        if not isinstance(node, dict):
            continue
        nid_str = str(nid)
        cls = str(node.get("class_type") or "").lower()
        if "scheduler" in cls or "ksampler" in cls or "sampler" in cls:
            _set_or_trace("steps", nid_str, node, ("steps",))
            _set_or_trace("sampler_name", nid_str, node, ("sampler_name",))
            _set_or_trace("scheduler", nid_str, node, ("scheduler",))
            _set_or_trace("denoise", nid_str, node, ("denoise",))
        if "ksampler" in cls or "guider" in cls or "cfgnorm" in cls:
            _set_or_trace("cfg", nid_str, node, ("cfg",))
        if "guidance" in cls or "guider" in cls:
            _set_or_trace("guidance", nid_str, node, ("guidance",))
        _set_or_trace(
            "megapixels",
            nid_str,
            node,
            ("megapixels", "resolution.megapixels", "resize_type.megapixels"),
        )
        if "controlnet" in cls:
            _set_or_trace("controlnet_image", nid_str, node, ("image", "control_net_image"))
            _set_or_trace("controlnet_strength", nid_str, node, ("strength",))
        if "emptylatent" in cls or "emptyflux" in cls or "emptysd3" in cls or "scheduler" in cls:
            wt = _resolve_target("width", nid_str, node, ("width",))
            if wt and wt not in width_targets:
                width_targets.append(wt)
            ht = _resolve_target("height", nid_str, node, ("height",))
            if ht and ht not in height_targets:
                height_targets.append(ht)

    # Generic fallback for steps/cfg/denoise/guidance on non-standard custom node names
    for nid, node in graph.items():
        if not isinstance(node, dict):
            continue
        nid_str = str(nid)
        _set_or_trace("steps", nid_str, node, ("steps",))
        _set_or_trace("cfg", nid_str, node, ("cfg",))
        _set_or_trace("denoise", nid_str, node, ("denoise",))
        _set_or_trace("guidance", nid_str, node, ("guidance",))
        if not width_targets:
            wt = _resolve_target("width", nid_str, node, ("width",))
            if wt:
                width_targets.append(wt)
        if not height_targets:
            ht = _resolve_target("height", nid_str, node, ("height",))
            if ht:
                height_targets.append(ht)

    if width_targets:
        result["width"] = width_targets if len(width_targets) > 1 else width_targets[0]
    if height_targets:
        result["height"] = height_targets if len(height_targets) > 1 else height_targets[0]

    return sanitize_inject_map(graph, result)


_STANDARD_PARAM_LABELS: dict[str, str] = {
    "seed": "Seed (0 = случайный)",
    "steps": "Шаги",
    "cfg": "CFG",
    "guidance": "Guidance",
    "denoise": "Сила изменения (denoise)",
    "lora_strength": "Сила LoRA",
    "sampler_name": "Сэмплер",
    "scheduler": "Планировщик",
    "megapixels": "Мегапиксели",
    "width": "Ширина",
    "height": "Высота",
    "controlnet_strength": "Сила ControlNet",
}

_STANDARD_PARAM_DEFAULTS: dict[str, dict[str, Any]] = {
    "steps": {"min": 1, "max": 100, "step": 1},
    "cfg": {"min": 0.0, "max": 20.0, "step": 0.1},
    "guidance": {"min": 0.0, "max": 20.0, "step": 0.1},
    "denoise": {"min": 0.0, "max": 1.0, "step": 0.05},
    "lora_strength": {"min": 0.0, "max": 2.0, "step": 0.05},
    "megapixels": {"min": 0.25, "max": 16.0, "step": 0.25},
    "width": {"min": 256, "max": 4096, "step": 16},
    "height": {"min": 256, "max": 4096, "step": 16},
    "controlnet_strength": {"min": 0.0, "max": 2.0, "step": 0.05},
}

_COMPOSER_MANAGED_KEYS = {"prompt", "negative", "image", "mask", "controlnet_image"}


def _sanitize_param_key(node_id: str, input_name: str) -> str:
    import re

    clean_node = re.sub(r"[^a-zA-Z0-9]+", "_", str(node_id)).strip("_") or "n"
    clean_inp = re.sub(r"[^a-zA-Z0-9]+", "_", str(input_name)).strip("_").lower() or "val"
    return f"p_{clean_node}_{clean_inp}"


def _spec_from_object_info(
    object_info: dict[str, Any] | None,
    node_class: str,
    input_name: str,
    literal_value: Any,
) -> dict[str, Any]:
    """Infer Studio params_schema entry metadata (type, min, max, step, options)."""
    from app.ai.comfyui_models import extract_combo_options

    meta_out: dict[str, Any] = {}
    raw_spec = None
    if isinstance(object_info, dict) and node_class in object_info:
        inp_def = (object_info[node_class] or {}).get("input") or {}
        raw_spec = (inp_def.get("required") or {}).get(input_name) or (
            inp_def.get("optional") or {}
        ).get(input_name)

    options = extract_combo_options(raw_spec) if raw_spec is not None else []
    if options:
        meta_out["type"] = "str"
        if len(options) <= 200:
            meta_out["options"] = options
        return meta_out

    if isinstance(raw_spec, (list, tuple)) and raw_spec:
        kind = str(raw_spec[0]).upper()
        cfg = raw_spec[1] if len(raw_spec) > 1 and isinstance(raw_spec[1], dict) else {}
        if kind == "BOOLEAN":
            meta_out["type"] = "bool"
        elif kind == "INT":
            meta_out["type"] = "int"
        elif kind == "FLOAT":
            meta_out["type"] = "float"
        elif kind == "STRING":
            meta_out["type"] = "str"
        for k in ("min", "max", "step"):
            v = cfg.get(k)
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                # ComfyUI sometimes uses huge sentinel bounds like 18446744073709551615
                if abs(float(v)) < 1e9:
                    meta_out[k] = v
        if meta_out.get("type"):
            return meta_out

    # Fallback from literal Python value in the graph
    if isinstance(literal_value, bool):
        meta_out["type"] = "bool"
    elif isinstance(literal_value, int):
        meta_out["type"] = "int"
    elif isinstance(literal_value, float):
        meta_out["type"] = "float"
    else:
        meta_out["type"] = "str"
    return meta_out


def discover_workflow_parameters(
    graph: dict[str, Any],
    inject_map: dict[str, Any] | None = None,
    object_info: dict[str, Any] | None = None,
    operation: str | None = None,
) -> dict[str, Any]:
    """Discover all editable literal parameters across a ComfyUI workflow graph.

    Returns ``{candidates, recommended_params_schema, recommended_inject_map}``:
    - ``candidates`` lists every editable widget input on every node (grouped as
      ``standard``, ``primitive``, ``node``, or ``model``), enriched with
      ``object_info`` types, ranges, and COMBO options.
    - ``recommended_params_schema`` and ``recommended_inject_map`` contain a
      ready-to-use default parameter set (standard generation params + top-level
      ``PrimitiveBoolean``/``PrimitiveInt``/``PrimitiveFloat`` knobs + extra
      LoRA strengths).
    """
    from app.ai.comfyui_models import MODEL_NODE_INPUTS

    base_map = (
        sanitize_inject_map(graph, inject_map) if inject_map else autodetect_inject_map(graph)
    )
    # Index (node_id, input_name) -> logical key from base_map
    pair_to_key: dict[tuple[str, str], str] = {}
    for key, tgt in base_map.items():
        targets = tgt if isinstance(tgt, list) else [tgt]
        for t in targets:
            if isinstance(t, dict) and t.get("node") and t.get("input"):
                pair_to_key.setdefault((str(t["node"]), str(t["input"])), key)

    has_load_image = any(
        isinstance(n, dict) and "loadimage" in str(n.get("class_type") or "").lower()
        for n in (graph or {}).values()
    )
    is_t2i = operation in {"generate", "eskd"} or not has_load_image

    model_input_pairs: set[tuple[str, str]] = {
        (cls, inp_key) for cls, specs in MODEL_NODE_INPUTS.items() for inp_key, _cat in specs
    }

    candidates: list[dict[str, Any]] = []
    seen_keys: set[str] = set()

    for nid, node in (graph or {}).items():
        if not isinstance(node, dict):
            continue
        nid_str = str(nid)
        cls = str(node.get("class_type") or "")
        low_cls = cls.lower()
        title = _node_title(node)
        oi_display = (
            str((object_info or {}).get(cls, {}).get("display_name") or "")
            if isinstance(object_info, dict)
            else ""
        )
        display_node = title or oi_display or cls
        inputs = _node_inputs(node)

        for input_name, literal in inputs.items():
            if _is_link_value(literal):
                continue
            if not isinstance(literal, (bool, int, float, str)):
                continue

            mapped_key = pair_to_key.get((nid_str, input_name))
            # Skip inputs managed directly by Studio's prompt/image/mask controls.
            if mapped_key in _COMPOSER_MANAGED_KEYS:
                continue
            # Skip non-tunable boilerplate outputs/uploads
            if (
                low_cls in {"saveimage", "previewimage", "saveimageadvanced"}
                and input_name == "filename_prefix"
            ):
                continue
            if "loadimage" in low_cls and input_name in {"image", "upload"}:
                continue
            if _is_string_primitive_node(node) and input_name in {
                "value",
                "string",
                "text",
                "prompt",
            }:
                # Primary prompt/negative string primitives are handled by prompt box.
                if _has_literal_text_input(node, graph=graph, node_id=nid_str):
                    continue

            is_model_loader = (cls, input_name) in model_input_pairs
            is_primitive = any(
                tok in low_cls
                for tok in (
                    "primitiveboolean",
                    "primitiveint",
                    "primitivefloat",
                    "intconstant",
                    "floatconstant",
                )
            )
            is_lora_strength = "loraloader" in low_cls and input_name in {
                "strength_model",
                "strength_clip",
            }

            if mapped_key and mapped_key not in seen_keys:
                key = mapped_key
                group = "standard"
            else:
                key = _sanitize_param_key(nid_str, input_name)
                if key in seen_keys:
                    continue
                if is_model_loader:
                    group = "model"
                elif is_primitive:
                    group = "primitive"
                else:
                    group = "node"

            seen_keys.add(key)
            spec = _spec_from_object_info(object_info, cls, input_name, literal)
            if key in _STANDARD_PARAM_DEFAULTS:
                for dk, dv in _STANDARD_PARAM_DEFAULTS[key].items():
                    spec.setdefault(dk, dv)

            default_val: Any = 0 if key == "seed" else literal
            if key in _STANDARD_PARAM_LABELS:
                label = _STANDARD_PARAM_LABELS[key]
            elif (
                is_primitive
                and title
                and title.lower() not in {"primitiveboolean", "primitiveint", "primitivefloat"}
            ):
                label = title
            elif is_lora_strength:
                suffix = "модель" if input_name == "strength_model" else "CLIP"
                label = f"{display_node} ({suffix})"
            else:
                label = f"{display_node}: {input_name}"

            recommended = False
            if group == "standard":
                if key in {"width", "height"}:
                    recommended = is_t2i
                else:
                    recommended = True
            elif group == "primitive":
                # Expose top-level PrimitiveBoolean switches (e.g. Magic Prompt, Turbo mode)
                # and titled PrimitiveInt/PrimitiveFloat knobs automatically.
                recommended = isinstance(literal, bool) or bool(title)
            elif is_lora_strength and isinstance(literal, (int, float)) and float(literal) != 0.0:
                recommended = True

            cand: dict[str, Any] = {
                "key": key,
                "node": nid_str,
                "node_class": cls,
                "node_title": display_node,
                "input": input_name,
                "type": spec["type"],
                "default": default_val,
                "graph_value": literal,
                "label": label,
                "group": group,
                "recommended": recommended,
            }
            for opt_k in ("min", "max", "step", "options"):
                if opt_k in spec:
                    cand[opt_k] = spec[opt_k]
            candidates.append(cand)

    # Sort nicely: standard first, then primitive, then node, then model.
    group_order = {"standard": 0, "primitive": 1, "node": 2, "model": 3}
    candidates.sort(key=lambda c: (group_order.get(c["group"], 9), not c["recommended"], c["key"]))

    rec_schema: dict[str, Any] = {}
    rec_map: dict[str, Any] = copy.deepcopy(base_map)
    for c in candidates:
        if not c["recommended"]:
            continue
        entry: dict[str, Any] = {
            "type": c["type"],
            "default": c["default"],
            "label": c["label"],
        }
        for opt_k in ("min", "max", "step", "options"):
            if opt_k in c:
                entry[opt_k] = c[opt_k]
        rec_schema[c["key"]] = entry
        rec_map.setdefault(c["key"], {"node": c["node"], "input": c["input"]})

    return {
        "candidates": candidates,
        "recommended_params_schema": rec_schema,
        "recommended_inject_map": sanitize_inject_map(graph, rec_map),
    }


def normalize_visual_workflow(
    raw_obj: Any,
    object_info: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Convert an exported ComfyUI workflow (API or visual ``{nodes, links}``) to API graph.

    When ``object_info`` from a live ComfyUI server is supplied, visual-editor
    ``widgets_values`` are mapped accurately onto each node's required/optional
    widget inputs in ComfyUI's exact declaration order (including accounting for
    ``control_after_generate`` slots after seed widgets).
    """
    if not isinstance(raw_obj, dict):
        return None
    wrapped = raw_obj.get("prompt") or raw_obj.get("workflow") or raw_obj
    if isinstance(wrapped, dict) and any(
        isinstance(n, dict) and "class_type" in n for n in wrapped.values()
    ):
        return copy.deepcopy(wrapped)

    visual_root = (
        raw_obj
        if isinstance(raw_obj.get("nodes"), list)
        else (
            raw_obj.get("workflow")
            if isinstance(raw_obj.get("workflow"), dict)
            and isinstance(raw_obj["workflow"].get("nodes"), list)
            else None
        )
    )
    if not isinstance(visual_root, dict):
        return None

    links_by_id: dict[str, tuple[str, int]] = {}
    for link in visual_root.get("links") or []:
        if isinstance(link, list) and len(link) >= 3:
            links_by_id[str(link[0])] = (str(link[1]), int(link[2] or 0))

    # Resolve Reroute chains so downstream links point straight at the real source node.
    nodes_list = visual_root.get("nodes") or []
    reroute_upstream: dict[str, tuple[str, int]] = {}
    for node in nodes_list:
        if not isinstance(node, dict):
            continue
        if str(node.get("type") or "") == "Reroute":
            nid = str(node.get("id") or "")
            for inp in node.get("inputs") or []:
                if isinstance(inp, dict) and inp.get("link") is not None:
                    src = links_by_id.get(str(inp["link"]))
                    if src:
                        reroute_upstream[nid] = src
                        break

    def _resolve_src(src: tuple[str, int]) -> tuple[str, int]:
        seen: set[str] = set()
        cur = src
        while cur[0] in reroute_upstream and cur[0] not in seen:
            seen.add(cur[0])
            cur = reroute_upstream[cur[0]]
        return cur

    api_graph: dict[str, Any] = {}
    oi = object_info or {}

    for node in nodes_list:
        if not isinstance(node, dict):
            continue
        # Skip muted (mode=2) / bypassed (mode=4) / visual-only Note/Reroute nodes.
        if node.get("mode") in (2, 4):
            continue
        nid = str(node.get("id") or "")
        cls = str(node.get("type") or node.get("class_type") or "")
        if not nid or not cls or cls in {"Reroute", "Note", "MarkdownNote"}:
            continue

        inputs: dict[str, Any] = {}
        linked_input_names: set[str] = set()
        ui_inputs = node.get("inputs") if isinstance(node.get("inputs"), list) else []
        for inp in ui_inputs:
            if not isinstance(inp, dict):
                continue
            iname = str(inp.get("name") or "")
            link_id = inp.get("link")
            if iname and link_id is not None and str(link_id) in links_by_id:
                src_id, src_slot = _resolve_src(links_by_id[str(link_id)])
                inputs[iname] = [src_id, src_slot]
                linked_input_names.add(iname)

        widgets = node.get("widgets_values")
        if isinstance(widgets, dict):
            for k, v in widgets.items():
                if k not in linked_input_names:
                    inputs[k] = v
        elif isinstance(widgets, list):
            node_spec = oi.get(cls) if isinstance(oi, dict) else None
            if isinstance(node_spec, dict):
                input_def = node_spec.get("input") or {}
                ordered_specs: list[tuple[str, Any]] = []
                for section in ("required", "optional"):
                    sec = input_def.get(section)
                    if isinstance(sec, dict):
                        ordered_specs.extend(sec.items())
                w_idx = 0
                for iname, ispec in ordered_specs:
                    if w_idx >= len(widgets):
                        break
                    # Non-widget socket types (MODEL, CLIP, IMAGE, CONDITIONING, etc.)
                    is_widget = False
                    has_control = False
                    if isinstance(ispec, (list, tuple)) and ispec:
                        first = ispec[0]
                        meta = ispec[1] if len(ispec) > 1 and isinstance(ispec[1], dict) else {}
                        if isinstance(first, list) or first in {
                            "COMBO",
                            "INT",
                            "FLOAT",
                            "STRING",
                            "BOOLEAN",
                        }:
                            is_widget = True
                            if meta.get("control_after_generate") or (
                                first == "INT" and iname in {"seed", "noise_seed"}
                            ):
                                has_control = True
                    if not is_widget:
                        continue
                    if iname not in linked_input_names:
                        inputs[iname] = widgets[w_idx]
                    w_idx += 1
                    if has_control and w_idx < len(widgets) and isinstance(widgets[w_idx], str):
                        if widgets[w_idx] in {"fixed", "increment", "decrement", "randomize"}:
                            w_idx += 1
            else:
                # Minimal fallback when live object_info is unavailable.
                low = cls.lower()
                if (
                    _is_string_primitive_node({"class_type": cls, "inputs": {"value": ""}})
                    and widgets
                ):
                    inputs["value"] = widgets[0]
                elif _looks_like_text_class(low) and widgets:
                    key = "prompt" if ("qwen" in low and "text" in low) else "text"
                    if key not in linked_input_names:
                        inputs[key] = widgets[0]
                elif "loadimage" in low and widgets and "image" not in linked_input_names:
                    inputs["image"] = widgets[0]
                elif "saveimage" in low and widgets and "filename_prefix" not in linked_input_names:
                    inputs["filename_prefix"] = widgets[0]
                elif "randomnoise" in low and widgets and "noise_seed" not in linked_input_names:
                    inputs["noise_seed"] = widgets[0]

        entry: dict[str, Any] = {"class_type": cls, "inputs": inputs}
        if node.get("title"):
            entry["_meta"] = {"title": str(node["title"])}
        api_graph[nid] = entry

    return api_graph or None


def resolve_node(preferred_instance: str | None = None) -> provider_registry.ResolvedProvider:
    """Resolve the ComfyUI node to call, enforcing on-prem-only.

    Confidential drawings must never leave the local network, so a node that is
    not flagged ``is_local`` is rejected.
    """
    node = provider_registry.select_instance(
        ProviderKind.COMFYUI, preferred_instance=preferred_instance
    )
    if not node.base_url:
        raise ComfyUIError("ComfyUI узел не настроен (нет base_url).")
    if not node.is_local:
        raise ComfyUIError(
            "ComfyUI узел не помечен как локальный (is_local). "
            "Генерация чертежей разрешена только on-prem."
        )
    return node


def _coerce_injected_value(existing: Any, incoming: Any, key: str) -> Any:
    """Coerce an injected scalar value to match the ComfyUI node input's type."""
    if isinstance(existing, bool):
        if isinstance(incoming, bool):
            return incoming
        if isinstance(incoming, str):
            low = incoming.strip().lower()
            if low in {"true", "1", "yes", "on"}:
                return True
            if low in {"false", "0", "no", "off", ""}:
                return False
        return bool(incoming)
    if isinstance(existing, float):
        if isinstance(incoming, (int, float)) and not isinstance(incoming, bool):
            return float(incoming)
        if isinstance(incoming, str):
            try:
                return float(incoming)
            except ValueError:
                return incoming
    if isinstance(existing, int) and not isinstance(existing, bool):
        if key in {
            "cfg",
            "denoise",
            "guidance",
            "lora_strength",
            "controlnet_strength",
            "megapixels",
        }:
            if isinstance(incoming, (int, float)) and not isinstance(incoming, bool):
                return float(incoming)
            if isinstance(incoming, str):
                try:
                    return float(incoming)
                except ValueError:
                    return incoming
        else:
            if isinstance(incoming, (int, float)) and not isinstance(incoming, bool):
                return int(round(float(incoming)))
            if isinstance(incoming, str):
                try:
                    return int(round(float(incoming)))
                except ValueError:
                    return incoming
    return incoming


def build_workflow(
    graph_template: dict[str, Any],
    inject_map: dict[str, Any],
    values: dict[str, Any],
) -> dict[str, Any]:
    """Produce a ready-to-queue API graph by injecting values into the template.

    ``inject_map`` maps a logical key (``prompt``/``negative``/``image``/``mask``/
    ``seed``/``width``/``height``/...) to ``{"node": <id>, "input": <name>}``, or
    to a LIST of such targets when one value must land in several nodes (e.g.
    FLUX.2 t2i feeds width/height to BOTH EmptyFlux2LatentImage and
    Flux2Scheduler). Only keys present (and non-None) in ``values`` are injected,
    so a template keeps its defaults for everything the caller doesn't override.

    Wired graph links ``[node_id, slot]`` are NEVER overwritten: if an entry in
    ``inject_map`` points at a wired input, ``sanitize_inject_map`` traces
    upstream to its editable literal widget (or drops it for dynamic compute
    nodes such as ``GetImageSize``).
    """
    graph = copy.deepcopy(graph_template)
    effective_map = sanitize_inject_map(graph, inject_map or {})
    explicit_prompt_nodes: set[str] = set()
    explicit_negative_nodes: set[str] = set()

    for key, target in effective_map.items():
        if key not in values or values[key] is None:
            continue
        targets = target if isinstance(target, list) else [target]
        for tgt in targets:
            if not isinstance(tgt, dict):
                continue
            node_id = str(tgt.get("node", ""))
            input_name = str(tgt.get("input", ""))
            node = graph.get(node_id)
            if not node_id or not input_name or not isinstance(node, dict):
                logger.warning("comfyui_inject_skip", key=key, node=node_id, input=input_name)
                continue
            existing_val = _node_inputs(node).get(input_name)
            if _is_link_value(existing_val):
                logger.warning(
                    "comfyui_inject_skip_wired_input",
                    key=key,
                    node=node_id,
                    input=input_name,
                )
                continue
            if key in {"prompt", "negative"}:
                if not _has_literal_text_input(node, graph=graph, node_id=node_id):
                    logger.warning(
                        "comfyui_text_inject_skip_non_text_node",
                        key=key,
                        node=node_id,
                        input=input_name,
                        class_type=node.get("class_type"),
                    )
                    continue
                _set_text_value(node, values[key], preferred_input=input_name)
                if key == "prompt":
                    explicit_prompt_nodes.add(node_id)
                else:
                    explicit_negative_nodes.add(node_id)
                continue
            node.setdefault("inputs", {})[input_name] = _coerce_injected_value(
                existing_val, values[key], key
            )

    negative_node_ids = (
        _negative_text_node_ids(graph, effective_map) | explicit_negative_nodes
    ) - explicit_prompt_nodes
    prompt_changed = _replace_text_nodes(
        graph,
        "prompt",
        values.get("prompt"),
        negative_node_ids,
        skip_ids=explicit_prompt_nodes | explicit_negative_nodes,
    )
    if prompt_changed == 0 and not explicit_prompt_nodes:
        _fallback_inject_text(
            graph,
            "prompt",
            values.get("prompt"),
            negative_node_ids,
            skip_ids=explicit_negative_nodes,
        )
    if values.get("negative") is not None:
        negative_changed = _replace_text_nodes(
            graph,
            "negative",
            values.get("negative"),
            negative_node_ids,
            skip_ids=explicit_negative_nodes,
        )
        if negative_changed == 0 and not explicit_negative_nodes:
            _fallback_inject_text(
                graph,
                "negative",
                values.get("negative"),
                negative_node_ids,
                skip_ids=explicit_prompt_nodes,
            )
            if not negative_node_ids:
                text_node_count = sum(
                    1
                    for nid, n in graph.items()
                    if _has_literal_text_input(n, graph=graph, node_id=str(nid))
                )
                logger.warning(
                    "comfyui_negative_prompt_no_target",
                    reason="single_text_node"
                    if text_node_count <= 1
                    else "no_negative_node_detected",
                )
    return graph


def _format_prompt_rejection(status_code: int, text: str) -> str:
    """Turn ComfyUI's /prompt 400 JSON into a concise human-readable message."""
    import json as _json

    try:
        body = _json.loads(text)
    except Exception:  # noqa: BLE001
        return f"ComfyUI отклонил воркфлоу ({status_code}): {text[:500]}"
    if not isinstance(body, dict):
        return f"ComfyUI отклонил воркфлоу ({status_code}): {text[:500]}"

    parts: list[str] = []
    err = body.get("error")
    if isinstance(err, dict):
        msg = str(err.get("message") or "").strip()
        details = str(err.get("details") or "").strip()
        if msg:
            parts.append(f"{msg}: {details}" if details else msg)
    elif isinstance(err, str) and err.strip():
        parts.append(err.strip())

    node_errors = body.get("node_errors")
    if isinstance(node_errors, dict):
        for nid, nerr in list(node_errors.items())[:3]:
            if not isinstance(nerr, dict):
                continue
            cls = str(nerr.get("class_type") or "?")
            errs = nerr.get("errors") or []
            details_list = []
            for e in errs[:2]:
                if isinstance(e, dict):
                    em = str(e.get("message") or "").strip()
                    ed = str(e.get("details") or "").strip()
                    details_list.append(f"{em} ({ed})" if em and ed else (em or ed))
            if details_list:
                parts.append(f"узел #{nid} ({cls}): {'; '.join(details_list)}")
    if parts:
        return f"ComfyUI отклонил воркфлоу ({status_code}): " + " | ".join(parts)[:600]
    return f"ComfyUI отклонил воркфлоу ({status_code}): {text[:500]}"


class ComfyUIClient:
    """Thin async wrapper over the ComfyUI HTTP API for one node."""

    def __init__(
        self,
        base_url: str,
        api_key: str = "",
        timeout: float | None = None,
        lost_prompt_timeout: float | None = None,
    ) -> None:
        from app.config import settings

        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.timeout = float(timeout if timeout is not None else settings.comfyui_timeout_s)
        self.lost_prompt_timeout = float(
            lost_prompt_timeout
            if lost_prompt_timeout is not None
            else settings.comfyui_lost_prompt_timeout_s
        )
        self.client_id = uuid.uuid4().hex

    @classmethod
    def from_registry(cls, preferred_instance: str | None = None) -> ComfyUIClient:
        node = resolve_node(preferred_instance)
        return cls(base_url=node.base_url, api_key=node.api_key)

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}

    async def health(self) -> bool:
        try:
            async with httpx.AsyncClient(timeout=8.0) as client:
                resp = await client.get(f"{self.base_url}/system_stats", headers=self._headers())
                resp.raise_for_status()
            return True
        except Exception as exc:  # noqa: BLE001
            logger.warning("comfyui_health_failed", base_url=self.base_url, error=str(exc))
            return False

    async def object_info(self) -> dict[str, Any]:
        """Available nodes/models on the server (used by the workflow editor)."""
        async with httpx.AsyncClient(timeout=30.0) as client:
            resp = await client.get(f"{self.base_url}/object_info", headers=self._headers())
            resp.raise_for_status()
            return resp.json()

    async def upload_image(
        self,
        content: bytes,
        name: str,
        image_type: str = "input",
        overwrite: bool = True,
    ) -> str:
        """Upload an input image; returns the server-side filename to reference."""
        files = {"image": (name, content, "application/octet-stream")}
        data = {"type": image_type, "overwrite": "true" if overwrite else "false"}
        try:
            async with httpx.AsyncClient(timeout=60.0) as client:
                resp = await client.post(
                    f"{self.base_url}/upload/image",
                    files=files,
                    data=data,
                    headers=self._headers(),
                )
                resp.raise_for_status()
                body = resp.json()
        except (httpx.ConnectError, httpx.TimeoutException) as exc:
            raise ComfyUITransientError(f"ComfyUI недоступен при загрузке файла: {exc}") from exc
        sub = body.get("subfolder") or ""
        fname = body.get("name", name)
        return f"{sub}/{fname}" if sub else fname

    async def queue_workflow(self, graph: dict[str, Any]) -> str:
        """Queue an API-format graph; returns the prompt_id."""
        import asyncio

        try:
            from app.ai import gpu_lock

            await asyncio.to_thread(gpu_lock.unload_llm_servers)
        except Exception as exc:  # noqa: BLE001 — best-effort VRAM handoff
            logger.warning("comfyui_queue_llm_unload_failed", error=str(exc)[:160])
        payload = {"prompt": graph, "client_id": self.client_id}
        try:
            async with httpx.AsyncClient(timeout=60.0) as client:
                resp = await client.post(
                    f"{self.base_url}/prompt", json=payload, headers=self._headers()
                )
                if resp.status_code >= 400:
                    raise ComfyUIError(_format_prompt_rejection(resp.status_code, resp.text))
                body = resp.json()
        except (httpx.ConnectError, httpx.TimeoutException) as exc:
            raise ComfyUITransientError(
                f"ComfyUI недоступен при постановке в очередь: {exc}"
            ) from exc
        prompt_id = body.get("prompt_id")
        if not prompt_id:
            raise ComfyUIError(f"ComfyUI не вернул prompt_id: {body}")
        return prompt_id

    async def interrupt(self) -> bool:
        """Best-effort stop for the currently executing ComfyUI prompt."""
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                resp = await client.post(f"{self.base_url}/interrupt", headers=self._headers())
                return resp.status_code < 400
        except Exception as exc:  # noqa: BLE001
            logger.warning("comfyui_interrupt_failed", base_url=self.base_url, error=str(exc))
            return False

    async def get_history_entry(self, prompt_id: str) -> dict[str, Any] | None:
        """Fetch a single history entry from ``/history/{prompt_id}`` (or ``None``)."""
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.get(f"{self.base_url}/history/{prompt_id}", headers=self._headers())
            resp.raise_for_status()
            data = resp.json()
        if isinstance(data, dict):
            entry = data.get(prompt_id)
            return entry if isinstance(entry, dict) else None
        return None

    async def is_prompt_in_queue(
        self,
        prompt_id: str,
        client: httpx.AsyncClient | None = None,
    ) -> bool | None:
        """Return ``True`` if ``prompt_id`` is running/pending in ComfyUI ``/queue``.

        Returns ``None`` if ``/queue`` cannot be probed (e.g. older proxy or
        mocked unit test), so callers degrade gracefully to wall-clock deadline.
        """
        try:
            if client is not None:
                resp = await client.get(f"{self.base_url}/queue", headers=self._headers())
            else:
                async with httpx.AsyncClient(timeout=10.0) as own:
                    resp = await own.get(f"{self.base_url}/queue", headers=self._headers())
            if resp.status_code >= 400:
                return None
            body = resp.json()
        except Exception:  # noqa: BLE001
            return None
        if not isinstance(body, dict):
            return None
        for bucket in ("queue_running", "queue_pending"):
            items = body.get(bucket)
            if not isinstance(items, list):
                continue
            for item in items:
                if isinstance(item, list) and len(item) >= 2 and str(item[1]) == prompt_id:
                    return True
                if (
                    isinstance(item, dict)
                    and str(item.get("prompt_id") or item.get("id") or "") == prompt_id
                ):
                    return True
        return False

    @staticmethod
    def _status_has_error(status: dict[str, Any]) -> bool:
        if status.get("status_str") == "error":
            return True
        for msg in status.get("messages") or []:
            if isinstance(msg, (list, tuple)) and msg and msg[0] == "execution_error":
                return True
        return False

    @staticmethod
    def _format_execution_error(status: dict[str, Any]) -> str:
        for msg in status.get("messages") or []:
            if isinstance(msg, (list, tuple)) and len(msg) >= 2 and msg[0] == "execution_error":
                payload = msg[1] if isinstance(msg[1], dict) else {}
                node_type = str(payload.get("node_type") or "").strip()
                node_id = str(payload.get("node_id") or "").strip()
                exc_msg = str(payload.get("exception_message") or "").strip()
                exc_type = str(payload.get("exception_type") or "").strip()
                detail = exc_msg or exc_type
                if node_type or detail:
                    loc = f"{node_type} (#{node_id})" if node_id else (node_type or "ComfyUI")
                    return (
                        f"Ошибка узла ComfyUI {loc}: {detail}"
                        if detail
                        else f"Ошибка узла ComfyUI {loc}"
                    )
        return f"ComfyUI workflow error: {status}"

    async def wait_for_result(
        self,
        prompt_id: str,
        poll_interval: float = 1.5,
        timeout: float | None = None,
        should_cancel: Callable[[], Awaitable[bool]] | None = None,
    ) -> list[ComfyOutput]:
        """Poll ``/history/{prompt_id}`` until completion; returns produced images.

        Queue-aware: while ``prompt_id`` remains in ComfyUI's ``/queue``
        (running or pending), keeps waiting up to ``timeout`` (default 1800s).
        If ``prompt_id`` disappears from both ``/queue`` and ``/history`` for
        ``lost_prompt_timeout`` (e.g. ComfyUI restarted mid-run), raises
        ``ComfyUITransientError`` so Celery can retry cleanly.
        """
        import asyncio

        deadline_s = float(timeout if timeout is not None else self.timeout)
        started = time.monotonic()
        last_queue_check = started
        last_cancel_check = started
        missing_since: float | None = None
        queue_check_interval = max(5.0, poll_interval * 4.0)

        try:
            async with httpx.AsyncClient(timeout=20.0) as client:
                while (time.monotonic() - started) < deadline_s:
                    now = time.monotonic()
                    if should_cancel is not None and (now - last_cancel_check) >= 4.0:
                        last_cancel_check = now
                        if await should_cancel():
                            await self.interrupt()
                            raise ComfyUIError("Задача отменена пользователем.")

                    resp = await client.get(
                        f"{self.base_url}/history/{prompt_id}", headers=self._headers()
                    )
                    resp.raise_for_status()
                    payload = resp.json()
                    hist = payload.get(prompt_id) if isinstance(payload, dict) else None
                    if isinstance(hist, dict):
                        missing_since = None
                        status = hist.get("status") or {}
                        if self._status_has_error(status):
                            raise ComfyUIError(self._format_execution_error(status))

                        completed_flag = status.get("completed")
                        raw_outputs = hist.get("outputs") or {}
                        # Only accept outputs once completed is True, or when a
                        # legacy server omits the `completed` flag and final
                        # (non-temp) image outputs are already present.
                        if completed_flag is True:
                            outputs = self._extract_outputs(raw_outputs, include_temp_fallback=True)
                            if outputs:
                                return outputs
                            raise ComfyUIError(
                                "ComfyUI завершил воркфлоу без изображений. "
                                "Проверьте наличие узла SaveImage или PreviewImage."
                            )
                        if completed_flag is None:
                            outputs = self._extract_outputs(
                                raw_outputs, include_temp_fallback=False
                            )
                            if outputs:
                                return outputs
                    elif (now - last_queue_check) >= queue_check_interval:
                        last_queue_check = now
                        in_queue = await self.is_prompt_in_queue(prompt_id, client=client)
                        if in_queue is True:
                            missing_since = None
                        elif in_queue is False:
                            # Race guard: ComfyUI pops /queue right before writing /history.
                            recheck = await client.get(
                                f"{self.base_url}/history/{prompt_id}", headers=self._headers()
                            )
                            recheck.raise_for_status()
                            recheck_payload = recheck.json()
                            if isinstance(recheck_payload, dict) and prompt_id in recheck_payload:
                                missing_since = None
                                continue
                            if missing_since is None:
                                missing_since = now
                            elif (now - missing_since) >= self.lost_prompt_timeout:
                                raise ComfyUITransientError(
                                    "ComfyUI потерял задачу из очереди "
                                    "(возможен перезапуск сервера ComfyUI)."
                                )

                    await asyncio.sleep(poll_interval)
        except (httpx.ConnectError, httpx.TimeoutException) as exc:
            raise ComfyUITransientError(
                f"ComfyUI недоступен во время ожидания результата: {exc}"
            ) from exc
        raise ComfyUIError(f"ComfyUI: превышено время ожидания ({deadline_s:.0f}s).")

    async def stream_progress(self, prompt_id: str, on_progress) -> None:
        """Best-effort live progress via ComfyUI's WebSocket. Calls
        ``on_progress({"value", "max", "node"})`` for sampling steps and node
        transitions of OUR prompt and returns when it finishes/errors. Any
        failure is swallowed — progress is a nicety; ``wait_for_result`` (HTTP
        poll) remains the source of truth for completion. Binary preview frames
        are ignored."""
        import json as _json

        ws_url = (
            self.base_url.replace("https://", "wss://", 1).replace("http://", "ws://", 1)
        ) + f"/ws?clientId={self.client_id}"
        headers = self._headers()
        try:
            import websockets

            async with websockets.connect(
                ws_url,
                additional_headers=headers or None,
                max_size=None,
                open_timeout=10,
                ping_interval=20,
                ping_timeout=60,
            ) as ws:
                async for raw in ws:
                    if isinstance(raw, (bytes, bytearray)):
                        continue  # preview image frame
                    try:
                        msg = _json.loads(raw)
                    except Exception:  # noqa: BLE001
                        continue
                    mtype = msg.get("type")
                    data = msg.get("data") or {}
                    if data.get("prompt_id") and data.get("prompt_id") != prompt_id:
                        continue
                    if mtype == "progress":
                        on_progress(
                            {
                                "value": data.get("value"),
                                "max": data.get("max"),
                                "node": data.get("node"),
                            }
                        )
                    elif mtype == "executing":
                        node_id = data.get("node")
                        if node_id is None:
                            return  # our prompt finished
                        on_progress({"value": None, "max": None, "node": node_id})
                    elif mtype in ("execution_success", "execution_error", "execution_interrupted"):
                        return
        except Exception as exc:  # noqa: BLE001
            logger.info("comfyui_ws_progress_unavailable", error=str(exc)[:120])

    @staticmethod
    def _is_image_output_item(item: Any) -> bool:
        if not isinstance(item, dict):
            return False
        fname = str(item.get("filename") or "").strip()
        if not fname:
            return False
        meta = item.get("metadata")
        if isinstance(meta, dict) and str(meta.get("kind") or "").lower() == "image":
            return True
        return fname.lower().endswith(_IMAGE_EXTS)

    @classmethod
    def _extract_outputs(
        cls,
        outputs: dict[str, Any],
        *,
        include_temp_fallback: bool = True,
    ) -> list[ComfyOutput]:
        """Extract produced image outputs across ComfyUI V1/V3 node schemas.

        Priority:
        1. Non-temp items under ``images`` (standard ``SaveImage``).
        2. Non-temp image items under other output keys (``gifs``, ``webp``,
           ``animated``, ``files``, V3 custom output keys).
        3. Temp image items (``PreviewImage``, ``ImageCompare.b_images``) ONLY
           when no saved output exists and ``include_temp_fallback=True``.
        """
        primary: list[ComfyOutput] = []
        secondary: list[ComfyOutput] = []
        temp_images: list[ComfyOutput] = []
        temp_other: list[ComfyOutput] = []

        if not isinstance(outputs, dict):
            return []

        for node_out in outputs.values():
            if not isinstance(node_out, dict):
                continue
            for key, items in node_out.items():
                if not isinstance(items, list):
                    continue
                for img in items:
                    if key == "images":
                        if not isinstance(img, dict) or not img.get("filename"):
                            continue
                    elif not cls._is_image_output_item(img):
                        continue
                    out_type = str(img.get("type") or "output")
                    entry = ComfyOutput(
                        filename=str(img.get("filename", "")),
                        subfolder=str(img.get("subfolder", "") or ""),
                        type=out_type,
                    )
                    if out_type == "temp":
                        if key == "images":
                            temp_images.append(entry)
                        elif key == "b_images":
                            # ImageCompare puts the processed result in b_images.
                            temp_other.insert(0, entry)
                        else:
                            temp_other.append(entry)
                    elif key == "images":
                        primary.append(entry)
                    else:
                        secondary.append(entry)

        if primary:
            return primary
        if secondary:
            return secondary
        if include_temp_fallback:
            return temp_images or temp_other
        return []

    async def fetch_image(self, output: ComfyOutput) -> bytes:
        params = {
            "filename": output.filename,
            "subfolder": output.subfolder,
            "type": output.type,
        }
        async with httpx.AsyncClient(timeout=120.0) as client:
            resp = await client.get(f"{self.base_url}/view", params=params, headers=self._headers())
            resp.raise_for_status()
            return resp.content
