"""Native Ideogram 4.6 structured JSON captioning, normalization, and graph repair.

ComfyUI's ``Ideogram46MagicPrompt`` (``comfy_extras/nodes_ideogram4.py``) expands
short prompts into single-line minified JSON captions that the Ideogram 4.6 DiT
was trained on:

- Edit / cleanup (with reference image):
  ``{"instruction_caption":{"high_level_instruction":"...",
  "content_change_instructions":[{"type":"...","desc":"..."}],
  "content_that_stay_the_same":[{"type":"...","desc":"..."}],
  "style_change_instructions":[{"type":"...","desc":"..."}],
  "style_that_stay_the_same":[{"type":"...","desc":"..."}]}}``

- Text-to-image (no reference):
  ``{"high_level_description":"...",
  "compositional_deconstruction":{"background":"...","elements":[...]}}``

Running ``Ideogram46MagicPrompt`` on dense engineering drawings shrinks the
reference image to 1024px JPEG q=90 and samples Qwen3-VL-8B stochastically at
``temperature=0.7``. Passing a deterministic, contradiction-free JSON caption
directly to ``CLIPTextEncode (no LoRA)`` with Magic Prompt switched off avoids
both the stochastic rewrite and the LoRA overhead while matching the DiT's exact
training distribution.
"""

from __future__ import annotations

import copy
import json
import re
from typing import Any

# Exact key orders from ComfyUI's nodes_ideogram4.py.
INSTRUCTION_KEYS = (
    "high_level_instruction",
    "content_change_instructions",
    "content_that_stay_the_same",
    "style_change_instructions",
    "style_that_stay_the_same",
)
ELEMENT_KEYS = ("type", "text", "desc", "color_palette")

IDEOGRAM46_DRAWING_CLEANUP_DICT: dict[str, Any] = {
    "instruction_caption": {
        "high_level_instruction": (
            "Perform an exact 1:1 orthographic restoration and background cleanup "
            "of the Russian GOST/ESKD technical drawing in image 1 into a crisp, "
            "pure black-and-white CAD blueprint without altering any geometry, "
            "dimensions, frames, title blocks, or Cyrillic text."
        ),
        "content_change_instructions": [
            {
                "type": "background_removal",
                "desc": (
                    "Remove all physical paper aging, yellowing, sepia or diazo "
                    "tint, stains, dirt, shadows, uneven lighting, fold creases, "
                    "paper grain, bleed-through, smudges, and any desk or surface "
                    "outside the drawing sheet, replacing all paper and empty "
                    "background areas with pure uniform solid white (#FFFFFF)."
                ),
            },
            {
                "type": "general_edits",
                "desc": (
                    "Restore faded, broken, or low-contrast ink strokes from "
                    "image 1 into sharp, clean, solid pure black (#000000) "
                    "technical drafting lines with crisp edges and zero grayscale "
                    "halos or blur, while preserving GOST line-weight hierarchy "
                    "(thick main contours, thin dimension/hatching/leader lines, "
                    "dashed hidden lines, dash-dot centerlines)."
                ),
            },
        ],
        "content_that_stay_the_same": [
            {
                "type": "layout_reference",
                "desc": (
                    "Keep the exact 1:1 spatial layout, proportions, scale, "
                    "orthographic views, cross-sections, hatching angles and "
                    "spacing, circles, arcs, fillets, centerlines, dimension "
                    "lines, extension lines, arrowheads, leader lines, ESKD frame "
                    "borders, and GOST title block table from image 1 in their "
                    "exact positions without geometric warping, shifting, adding, "
                    "or removing any element."
                ),
            },
            {
                "type": "text_reference",
                "desc": (
                    "Preserve every single Russian Cyrillic letter, word, "
                    "abbreviation, number, decimal, tolerance, fraction, diameter "
                    "symbol (⌀), degree sign (°), roughness mark, section label, "
                    "stamp, and title block entry from image 1 verbatim in its "
                    "exact position, orientation, size, and GOST technical "
                    "lettering without translation, Latin transliteration, "
                    "respelling, or character substitution."
                ),
            },
        ],
        "style_change_instructions": [
            {
                "type": "style_transfer",
                "desc": (
                    "From a degraded, stained, creased, or unevenly lit "
                    "photograph or scan of paper to a clean, high-resolution "
                    "monochrome black-ink-on-pure-white technical CAD drawing "
                    "sheet."
                ),
            }
        ],
        "style_that_stay_the_same": [
            {
                "type": "style_reference",
                "desc": (
                    "Authentic Russian GOST 2.303 / ESKD engineering drafting "
                    "conventions, line types, arrow styles, and Cyrillic Type B "
                    "technical font proportions."
                ),
            }
        ],
    }
}

_CONTRADICTORY_REMOVE_CLAUSE_RE = re.compile(
    r"\n?\s*Remove all dimensions,\s*dimension lines,\s*extension lines,"
    r"\s*dimension arrows,\s*measurement annotations,\s*size labels,"
    r"\s*title blocks,\s*stamps,\s*frames,\s*borders and sheet margins\."
    r"(?:\s*Do not add any new stamps,\s*title blocks,\s*frames,\s*borders,"
    r"\s*labels or annotations\.)?\s*",
    re.IGNORECASE,
)


def is_ideogram4_graph(graph: dict[str, Any] | None) -> bool:
    """True if ``graph`` is an Ideogram 4 / 4.6 ComfyUI API graph."""
    if not isinstance(graph, dict):
        return False
    for node in graph.values():
        if not isinstance(node, dict):
            continue
        cls = str(node.get("class_type") or "")
        if cls in {"Ideogram4Scheduler", "Ideogram46MagicPrompt", "Ideogram46Snapback"}:
            return True
        inputs = node.get("inputs") or {}
        if not isinstance(inputs, dict):
            continue
        if cls == "CLIPLoader" and str(inputs.get("type") or "").lower() == "ideogram4":
            return True
        if "ideogram_4" in str(inputs.get("unet_name") or "").lower():
            return True
    return False


def _is_link(val: Any) -> bool:
    return isinstance(val, list) and len(val) == 2 and isinstance(val[0], (str, int))


def find_magic_prompt_switch(graph: dict[str, Any] | None) -> tuple[str, str] | None:
    """Locate the ``PrimitiveBoolean`` controlling ``Ideogram46MagicPrompt``."""
    if not isinstance(graph, dict):
        return None
    magic_nodes = {
        str(nid)
        for nid, n in graph.items()
        if isinstance(n, dict) and n.get("class_type") == "Ideogram46MagicPrompt"
    }
    if not magic_nodes:
        return None
    for node in graph.values():
        if not isinstance(node, dict) or node.get("class_type") != "ComfySwitchNode":
            continue
        inputs = node.get("inputs") or {}
        if not isinstance(inputs, dict):
            continue
        on_true = inputs.get("on_true")
        sw = inputs.get("switch")
        if _is_link(on_true) and str(on_true[0]) in magic_nodes and _is_link(sw):
            sw_id = str(sw[0])
            sw_node = graph.get(sw_id)
            if isinstance(sw_node, dict) and isinstance(sw_node.get("inputs"), dict):
                if "value" in sw_node["inputs"]:
                    return sw_id, "value"
    return None


def is_magic_prompt_enabled(graph: dict[str, Any] | None) -> bool:
    """Return True only when an Ideogram Magic Prompt switch is active."""
    found = find_magic_prompt_switch(graph)
    if not found or not isinstance(graph, dict):
        return False
    node_id, input_name = found
    val = (graph.get(node_id) or {}).get("inputs", {}).get(input_name)
    return bool(val)


def _extract_json_dict(text: str) -> dict[str, Any] | None:
    raw = (text or "").strip()
    if not raw or "{" not in raw:
        return None
    if raw.startswith("```"):
        raw = re.sub(r"^```[a-zA-Z0-9_-]*\s*", "", raw)
        raw = re.sub(r"\s*```$", "", raw).strip()
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            return parsed
    except Exception:
        pass
    start = raw.find("{")
    end = raw.rfind("}")
    if start >= 0 and end > start:
        try:
            parsed = json.loads(raw[start : end + 1])
            if isinstance(parsed, dict):
                return parsed
        except Exception:
            pass
    return None


def normalize_ideogram46_caption_dict(
    data: dict[str, Any], *, has_reference: bool = True
) -> dict[str, Any] | None:
    """Validate and order keys to match Ideogram 4.6's training schema."""
    if not isinstance(data, dict):
        return None

    if has_reference:
        instruction = data.get("instruction_caption")
        if not isinstance(instruction, dict):
            if "high_level_instruction" in data:
                instruction = data
            else:
                return None
        ordered: dict[str, Any] = {}
        for key in INSTRUCTION_KEYS:
            if key not in instruction:
                if key == "high_level_instruction":
                    continue
                ordered[key] = []
                continue
            val = instruction[key]
            if key == "high_level_instruction":
                ordered[key] = str(val or "").strip()
            elif isinstance(val, list):
                cleaned_items: list[dict[str, str]] = []
                for entry in val:
                    if isinstance(entry, dict) and entry.get("desc"):
                        item: dict[str, str] = {}
                        if entry.get("type"):
                            item["type"] = str(entry["type"]).strip()
                        item["desc"] = str(entry["desc"]).strip()
                        cleaned_items.append(item)
                ordered[key] = cleaned_items
            else:
                ordered[key] = []
        if not ordered.get("high_level_instruction"):
            return None
        return {"instruction_caption": ordered}

    # Text-to-image caption schema
    comp = data.get("compositional_deconstruction")
    desc = data.get("high_level_description")
    if not isinstance(desc, str) or not desc.strip() or not isinstance(comp, dict):
        return None
    elements_out: list[dict[str, Any]] = []
    for elem in comp.get("elements") or []:
        if not isinstance(elem, dict):
            continue
        ordered_el = {
            k: elem[k]
            for k in [*ELEMENT_KEYS, *elem.keys()]
            if k in elem and k != "bbox" and elem[k] is not None
        }
        if ordered_el:
            elements_out.append(ordered_el)
    return {
        "high_level_description": desc.strip(),
        "compositional_deconstruction": {
            "background": str(comp.get("background") or "").strip(),
            "elements": elements_out,
        },
    }


def compose_ideogram46_edit_dict(
    instruction_text: str, *, operation: str = "edit"
) -> dict[str, Any]:
    """Deterministically wrap a plain-language RU/EN request into an Ideogram 4.6
    ``instruction_caption`` dict that locks 1:1 GOST geometry & Cyrillic text."""
    clean = (instruction_text or "").strip()
    if operation == "cleanup":
        base = copy.deepcopy(IDEOGRAM46_DRAWING_CLEANUP_DICT)
        if clean:
            ic = base["instruction_caption"]
            ic["high_level_instruction"] = (
                f"{ic['high_level_instruction']} Additional user requirement: {clean}"
            )
            ic["content_change_instructions"].append({"type": "general_edits", "desc": clean})
        return base

    return {
        "instruction_caption": {
            "high_level_instruction": (
                f"Edit the Russian technical drawing in image 1 strictly as requested: {clean}"
            ),
            "content_change_instructions": [
                {"type": "general_edits", "desc": clean},
            ],
            "content_that_stay_the_same": [
                {
                    "type": "layout_reference",
                    "desc": (
                        "Keep all unrequested geometry, orthographic views, "
                        "proportions, hatching, dimension lines, arrows, ESKD "
                        "frame borders, and GOST title block from image 1 "
                        "unchanged in their exact 1:1 positions."
                    ),
                },
                {
                    "type": "text_reference",
                    "desc": (
                        "Preserve all unrequested Russian Cyrillic text, "
                        "numbers, tolerances, and engineering symbols from "
                        "image 1 verbatim without transliteration or garbling."
                    ),
                },
            ],
            "style_change_instructions": [],
            "style_that_stay_the_same": [
                {
                    "type": "style_reference",
                    "desc": (
                        "Clean monochrome black-on-white GOST/ESKD technical "
                        "CAD line drawing style matching image 1."
                    ),
                }
            ],
        }
    }


def serialize_ideogram46_caption(data: dict[str, Any], *, pretty: bool = False) -> str:
    if pretty:
        return json.dumps(data, ensure_ascii=False, indent=2)
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"))


def ensure_ideogram46_caption(
    prompt_text: str | None,
    operation: str = "cleanup",
    *,
    has_reference: bool = True,
    pretty: bool = False,
) -> str:
    """Return a schema-valid Ideogram 4.6 JSON caption string.

    - Already-valid Ideogram JSON (even pretty-printed or with unordered keys)
      is normalized and serialized.
    - Empty prompt on ``cleanup`` yields ``IDEOGRAM46_DRAWING_CLEANUP_DICT``.
    - Plain Russian/English text is deterministically wrapped into the exact
      training schema so Magic Prompt can stay off by default.
    """
    raw = (prompt_text or "").strip()
    parsed = _extract_json_dict(raw) if raw else None
    if parsed is not None:
        normalized = normalize_ideogram46_caption_dict(parsed, has_reference=has_reference)
        if normalized is not None:
            return serialize_ideogram46_caption(normalized, pretty=pretty)

    if has_reference:
        if not raw and operation == "cleanup":
            return serialize_ideogram46_caption(IDEOGRAM46_DRAWING_CLEANUP_DICT, pretty=pretty)
        return serialize_ideogram46_caption(
            compose_ideogram46_edit_dict(raw, operation=operation), pretty=pretty
        )

    return serialize_ideogram46_caption(
        {
            "high_level_description": raw or "Clean black-and-white GOST/ESKD technical drawing.",
            "compositional_deconstruction": {
                "background": "Pure solid white (#FFFFFF) clean technical drawing sheet background.",
                "elements": [
                    {
                        "type": "obj",
                        "desc": raw or "Monochrome CAD technical drawing in GOST/ESKD style.",
                    }
                ],
            },
        },
        pretty=pretty,
    )


def strip_contradictory_cleanup_clause(text: str) -> tuple[str, bool]:
    """Remove the legacy 'Remove all dimensions... title blocks, stamps, frames'
    clause when the same prompt also asks to preserve text/dimensions/frames."""
    if not text or "remove all dimensions" not in text.lower():
        return text, False
    low = text.lower()
    has_preserve_intent = any(
        marker in low
        for marker in (
            "проверь весь текст",
            "текст размеров",
            "соответствовать ескд",
            "preserve every cyrillic",
            "preserve only the existing",
        )
    )
    if not has_preserve_intent:
        return text, False
    updated, count = _CONTRADICTORY_REMOVE_CLAUSE_RE.subn("\n\n", text)
    if count == 0:
        return text, False
    updated = re.sub(r"\n{3,}", "\n\n", updated).strip()
    return updated, updated != text


def upgrade_ideogram46_workflow_dict(
    graph: dict[str, Any],
    inject_map: dict[str, Any],
    params_schema: dict[str, Any],
    *,
    operation: str = "cleanup",
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], bool]:
    """Idempotently upgrade an Ideogram 4.6 edit/cleanup workflow:

    1. Insert ``ImageScaleToTotalPixels`` (32px-aligned Lanczos) right after
       ``LoadImage`` and wire ``ReferenceMultiLatent`` (``keep resolution``),
       ``GetImageSize`` → ``Ideogram4Scheduler``, ``Ideogram46Snapback``, and
       ``ImageCompare`` to that single resized image so the scheduler's logSNR
       shift matches the actual latent resolution.
    2. For ``cleanup``, set ``Ideogram46Snapback`` to ``change_threshold=0`` and
       ``shade_match=False`` so dirty yellow paper never bleeds/tints back.
    3. Default ``Magic prompt`` switch to ``False``, replace legacy contradictory
       text prompts with canonical Ideogram 4.6 JSON, and bump default steps
       from 12 to 16.
    """
    if not is_ideogram4_graph(graph):
        return graph, inject_map, params_schema, False

    new_graph = copy.deepcopy(graph)
    new_map = copy.deepcopy(inject_map or {})
    new_schema = copy.deepcopy(params_schema or {})
    changed = False

    # Locate key nodes by class_type (supports both standard IDs and renumbered graphs).
    load_id = next(
        (
            str(nid)
            for nid, n in new_graph.items()
            if isinstance(n, dict) and n.get("class_type") == "LoadImage"
        ),
        None,
    )
    ref_id = next(
        (
            str(nid)
            for nid, n in new_graph.items()
            if isinstance(n, dict) and n.get("class_type") == "ReferenceMultiLatent"
        ),
        None,
    )
    scale_id = next(
        (
            str(nid)
            for nid, n in new_graph.items()
            if isinstance(n, dict) and n.get("class_type") == "ImageScaleToTotalPixels"
        ),
        None,
    )

    if load_id and ref_id:
        ref_inputs = new_graph[ref_id].setdefault("inputs", {})
        if scale_id is None:
            # Pick a free node ID ("58" if available).
            scale_id = (
                "58"
                if "58" not in new_graph
                else str(max((int(k) for k in new_graph if k.isdigit()), default=100) + 1)
            )
            cur_mp = ref_inputs.get("resolution.megapixels", 4.0)
            try:
                cur_mp = float(cur_mp)
            except (TypeError, ValueError):
                cur_mp = 4.0
            new_graph[scale_id] = {
                "class_type": "ImageScaleToTotalPixels",
                "inputs": {
                    "image": [load_id, 0],
                    "upscale_method": "lanczos",
                    "megapixels": cur_mp,
                    "resolution_steps": 32,
                },
                "_meta": {"title": "Scale Image to Total Pixels"},
            }
            changed = True

        scale_link = [scale_id, 0]
        if ref_inputs.get("resolution") != "keep resolution":
            ref_inputs["resolution"] = "keep resolution"
            changed = True
        if ref_inputs.pop("resolution.megapixels", None) is not None:
            changed = True
        if ref_inputs.get("images.image0") != scale_link:
            ref_inputs["images.image0"] = scale_link
            changed = True

        # Rewire GetImageSize, Ideogram46Snapback, and ImageCompare to the scaled reference.
        for nid, node in new_graph.items():
            if not isinstance(node, dict):
                continue
            cls = node.get("class_type")
            inputs = node.setdefault("inputs", {})
            if cls == "GetImageSize" and inputs.get("image") == [load_id, 0]:
                inputs["image"] = scale_link
                changed = True
            elif cls == "Ideogram46Snapback":
                if inputs.get("reference") == [load_id, 0]:
                    inputs["reference"] = scale_link
                    changed = True
                if operation == "cleanup":
                    if inputs.get("change_threshold") != 0:
                        inputs["change_threshold"] = 0
                        changed = True
                    if inputs.get("shade_match") is not False:
                        inputs["shade_match"] = False
                        changed = True
            elif cls == "ImageCompare" and inputs.get("image_a") == [load_id, 0]:
                inputs["image_a"] = scale_link
                changed = True

        if new_map.get("megapixels") != {"node": scale_id, "input": "megapixels"}:
            new_map["megapixels"] = {"node": scale_id, "input": "megapixels"}
            changed = True
        mp_spec = new_schema.get("megapixels")
        if not isinstance(mp_spec, dict) or mp_spec.get("type") != "float":
            cur_default = float(new_graph[scale_id]["inputs"].get("megapixels", 4.0))
            new_schema["megapixels"] = {
                "type": "float",
                "default": cur_default,
                "min": 0.5,
                "max": 8.0,
                "step": 0.25,
                "label": "Мегапиксели",
            }
            changed = True

    # Default Magic Prompt switch to False (deterministic native JSON caption).
    sw = find_magic_prompt_switch(new_graph)
    if sw:
        sw_id, sw_inp = sw
        if new_graph[sw_id]["inputs"].get(sw_inp) is True:
            new_graph[sw_id]["inputs"][sw_inp] = False
            changed = True
        for pkey, target in new_map.items():
            if (
                isinstance(target, dict)
                and str(target.get("node")) == sw_id
                and target.get("input") == sw_inp
            ):
                if (
                    isinstance(new_schema.get(pkey), dict)
                    and new_schema[pkey].get("default") is True
                ):
                    new_schema[pkey]["default"] = False
                    changed = True

    # Replace legacy contradictory cleanup text prompt with canonical Ideogram JSON.
    prompt_target = new_map.get("prompt")
    if isinstance(prompt_target, dict) and operation == "cleanup":
        p_nid = str(prompt_target.get("node") or "")
        p_inp = str(prompt_target.get("input") or "")
        p_node = new_graph.get(p_nid)
        if isinstance(p_node, dict) and isinstance(p_node.get("inputs"), dict):
            cur_text = str(p_node["inputs"].get(p_inp) or "")
            if "remove all dimensions" in cur_text.lower() or not cur_text.strip():
                p_node["inputs"][p_inp] = serialize_ideogram46_caption(
                    IDEOGRAM46_DRAWING_CLEANUP_DICT, pretty=True
                )
                changed = True

    # Bump default steps from 12 to 16 on Ideogram4Scheduler for crisper thin lines & glyphs.
    for nid, node in new_graph.items():
        if isinstance(node, dict) and node.get("class_type") == "Ideogram4Scheduler":
            if node.get("inputs", {}).get("steps") == 12:
                node["inputs"]["steps"] = 16
                changed = True
                if (
                    isinstance(new_schema.get("steps"), dict)
                    and new_schema["steps"].get("default") == 12
                ):
                    new_schema["steps"]["default"] = 16
                    changed = True

    return new_graph, new_map, new_schema, changed
