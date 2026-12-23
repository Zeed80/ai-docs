"""Model discovery + automatic resolution for ComfyUI workflows.

Two jobs:

1. ``available_models`` — read which model files a ComfyUI node actually offers
   (from ``/object_info``), grouped by loader class. Supports both ComfyUI V1
   combo specs (``[[opt, ...], {...}]``) and V3 node-schema specs
   (``["COMBO", {"options": [...]}]``).

2. ``auto_resolve_models`` — make a workflow graph runnable on *this* server: for
   every model-loader node (both known loader classes and any future/custom
   loader whose ``/object_info`` input exposes a COMBO list of model files), keep
   its filename if installed, normalize Windows/POSIX separators, or substitute
   the best-matching installed model of the same class (exact basename or token
   overlap). Anything that can't be resolved is reported as ``missing`` so the
   caller can tell the user exactly which model to download.
"""

from __future__ import annotations

import copy
import re
from dataclasses import dataclass
from typing import Any

import structlog

logger = structlog.get_logger()

# loader class → tuple of (input key holding the filename, logical model category)
MODEL_NODE_INPUTS: dict[str, tuple[tuple[str, str], ...]] = {
    "CheckpointLoaderSimple": (("ckpt_name", "checkpoints"),),
    "CheckpointLoader": (("ckpt_name", "checkpoints"),),
    "unCLIPCheckpointLoader": (("ckpt_name", "checkpoints"),),
    "ImageOnlyCheckpointLoader": (("ckpt_name", "checkpoints"),),
    "UNETLoader": (("unet_name", "diffusion_models"),),
    "UnetLoaderGGUF": (("unet_name", "diffusion_models"),),
    "CLIPLoader": (("clip_name", "text_encoders"),),
    "CLIPLoaderGGUF": (("clip_name", "text_encoders"),),
    "DualCLIPLoader": (
        ("clip_name1", "text_encoders"),
        ("clip_name2", "text_encoders"),
    ),
    "DualCLIPLoaderGGUF": (
        ("clip_name1", "text_encoders"),
        ("clip_name2", "text_encoders"),
    ),
    "TripleCLIPLoader": (
        ("clip_name1", "text_encoders"),
        ("clip_name2", "text_encoders"),
        ("clip_name3", "text_encoders"),
    ),
    "QuadrupleCLIPLoader": (
        ("clip_name1", "text_encoders"),
        ("clip_name2", "text_encoders"),
        ("clip_name3", "text_encoders"),
        ("clip_name4", "text_encoders"),
    ),
    "VAELoader": (("vae_name", "vae"),),
    "LoraLoader": (("lora_name", "loras"),),
    "LoraLoaderModelOnly": (("lora_name", "loras"),),
    "UpscaleModelLoader": (("model_name", "upscale_models"),),
    "ControlNetLoader": (("control_net_name", "controlnet"),),
    "DiffControlNetLoader": (("control_net_name", "controlnet"),),
    "CLIPVisionLoader": (("clip_name", "clip_vision"),),
    "StyleModelLoader": (("style_model_name", "style_models"),),
}

_MODEL_FILE_EXTS = (
    ".safetensors",
    ".ckpt",
    ".pt",
    ".pth",
    ".bin",
    ".gguf",
    ".onnx",
    ".sft",
)


@dataclass
class MissingModel:
    node: str
    node_class: str
    category: str
    requested: str

    def as_dict(self) -> dict:
        return {
            "node": self.node,
            "node_class": self.node_class,
            "category": self.category,
            "requested": self.requested,
        }


def _coerce_option_items(raw_items: list[Any]) -> list[str]:
    out: list[str] = []
    for item in raw_items:
        if item is None:
            continue
        if isinstance(item, dict):
            val = item.get("value")
            if val is not None:
                out.append(str(val))
        else:
            out.append(str(item))
    return out


def extract_combo_options(spec: Any) -> list[str]:
    """Extract allowed option strings from a ComfyUI /object_info input spec.

    Handles both legacy V1 (``[[opt1, opt2], {...}]``) and V3 node-schema
    (``["COMBO", {"options": [opt1, opt2], ...}]``) representations.
    """
    if isinstance(spec, (list, tuple)) and spec:
        first = spec[0]
        if isinstance(first, list):
            return _coerce_option_items(first)
        if first == "COMBO" and len(spec) >= 2 and isinstance(spec[1], dict):
            opts = spec[1].get("options")
            if not isinstance(opts, list):
                opts = spec[1].get("values")
            if isinstance(opts, list):
                return _coerce_option_items(opts)
    elif isinstance(spec, dict):
        opts = spec.get("options")
        if isinstance(opts, list):
            return _coerce_option_items(opts)
    return []


def _node_input_spec(object_info: dict, node_class: str, input_key: str) -> Any:
    info = object_info.get(node_class)
    if not isinstance(info, dict):
        return None
    input_def = info.get("input") or {}
    if not isinstance(input_def, dict):
        return None
    required = input_def.get("required") or {}
    optional = input_def.get("optional") or {}
    if input_key in required:
        return required[input_key]
    return optional.get(input_key)


def _node_input_options(object_info: dict, node_class: str, input_key: str) -> list[str]:
    return extract_combo_options(_node_input_spec(object_info, node_class, input_key))


def available_models(object_info: dict) -> dict[str, set[str]]:
    """Map loader category → set of installed model filenames (from object_info)."""
    out: dict[str, set[str]] = {}
    for node_class, input_specs in MODEL_NODE_INPUTS.items():
        for input_key, category in input_specs:
            opts = _node_input_options(object_info, node_class, input_key)
            if opts:
                out.setdefault(category, set()).update(opts)
    return out


_TOKEN_RE = re.compile(r"[^a-z0-9]+")


def _normalize_rel_path(name: str) -> str:
    return name.replace("\\", "/").lstrip("./")


def _basename(name: str) -> str:
    return _normalize_rel_path(name).rsplit("/", 1)[-1]


def _tokens(name: str) -> set[str]:
    base = _basename(name).rsplit(".", 1)[0].lower()
    return {t for t in _TOKEN_RE.split(base) if t and (not t.isdigit() or len(t) > 1)}


def _looks_like_model_filename(value: str) -> bool:
    low = value.strip().lower()
    return bool(low) and low.endswith(_MODEL_FILE_EXTS)


def _best_match(requested: str, candidates: set[str]) -> str | None:
    """Pick the installed model matching ``requested`` (exact, path/basename, or tokens)."""
    if requested in candidates:
        return requested
    norm_req = _normalize_rel_path(requested)
    for cand in candidates:
        if _normalize_rel_path(cand) == norm_req:
            return cand
    req_base = _basename(requested).lower()
    base_matches = [c for c in candidates if _basename(c).lower() == req_base]
    if len(base_matches) == 1:
        return base_matches[0]
    want = _tokens(requested)
    if not want:
        return None
    scored: list[tuple[int, str]] = []
    for cand in candidates:
        overlap = len(want & _tokens(cand))
        if overlap:
            scored.append((overlap, cand))
    if not scored:
        return None
    # Highest overlap wins; tie-break on the shorter (more specific) name.
    scored.sort(key=lambda s: (-s[0], len(s[1])))
    best_overlap, best = scored[0]
    # Require a meaningful overlap (≥2 shared tokens, or the only token).
    if best_overlap >= 2 or (len(want) == 1 and best_overlap == 1):
        return best
    return None


def auto_resolve_models(graph: dict, object_info: dict) -> tuple[dict, list[MissingModel]]:
    """Substitute installed model filenames into a graph; report unresolved ones.

    Returns a deep-copied (resolved) graph and a list of MissingModel for
    loaders whose requested file is absent and has no close installed substitute.
    """
    resolved = copy.deepcopy(graph)
    avail = available_models(object_info)
    missing: list[MissingModel] = []

    for node_id, node in resolved.items():
        if not isinstance(node, dict):
            continue
        node_class = str(node.get("class_type") or "")
        inputs = node.get("inputs")
        if not isinstance(inputs, dict):
            continue

        handled_keys: set[str] = set()
        known_specs = MODEL_NODE_INPUTS.get(node_class) or ()
        for input_key, category in known_specs:
            handled_keys.add(input_key)
            requested = inputs.get(input_key)
            if not isinstance(requested, str) or not requested.strip():
                continue  # wired from another node or unset
            # Prefer exact options advertised by this node class/input; fall back to category pool.
            node_opts = set(_node_input_options(object_info, node_class, input_key))
            candidates = node_opts or avail.get(category, set())
            if requested in candidates:
                continue
            match = _best_match(requested, candidates)
            if match:
                logger.info(
                    "comfyui_model_substituted",
                    node=node_id,
                    node_class=node_class,
                    category=category,
                    requested=requested,
                    used=match,
                )
                inputs[input_key] = match
            else:
                missing.append(
                    MissingModel(
                        node=str(node_id),
                        node_class=node_class,
                        category=category,
                        requested=requested,
                    )
                )

        # Future/custom ComfyUI loader nodes: any literal model-filename input
        # whose /object_info spec is a COMBO list is validated & resolved too.
        if node_class in object_info:
            for input_key, requested in list(inputs.items()):
                if input_key in handled_keys:
                    continue
                if not isinstance(requested, str) or not _looks_like_model_filename(requested):
                    continue
                node_opts = set(_node_input_options(object_info, node_class, input_key))
                if not node_opts:
                    continue
                if requested in node_opts:
                    continue
                match = _best_match(requested, node_opts)
                if match:
                    logger.info(
                        "comfyui_model_substituted",
                        node=node_id,
                        node_class=node_class,
                        category=input_key,
                        requested=requested,
                        used=match,
                    )
                    inputs[input_key] = match
                else:
                    missing.append(
                        MissingModel(
                            node=str(node_id),
                            node_class=node_class,
                            category=input_key,
                            requested=requested,
                        )
                    )

    return resolved, missing
