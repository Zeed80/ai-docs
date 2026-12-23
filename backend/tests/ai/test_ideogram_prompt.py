"""Tests for native Ideogram 4.6 JSON captioning, normalization, and graph repair."""

from __future__ import annotations

import json

from app.ai.ideogram_prompt import (
    INSTRUCTION_KEYS,
    ensure_ideogram46_caption,
    is_ideogram4_graph,
    is_magic_prompt_enabled,
    strip_contradictory_cleanup_clause,
    upgrade_ideogram46_workflow_dict,
)


def _sample_legacy_ideogram_graph() -> dict:
    return {
        "1": {
            "class_type": "UNETLoader",
            "inputs": {"unet_name": "ideogram_4.6_int8_convrot.safetensors"},
        },
        "2": {
            "class_type": "CLIPLoader",
            "inputs": {"clip_name": "qwen3vl_8b_int8_convrot.safetensors", "type": "ideogram4"},
        },
        "3": {"class_type": "VAELoader", "inputs": {"vae_name": "flux2-vae.safetensors"}},
        "5": {
            "class_type": "PrimitiveStringMultiline",
            "inputs": {
                "value": (
                    "Restore this scanned Russian technical drawing.\n\n"
                    "Remove all dimensions, dimension lines, extension lines, "
                    "dimension arrows, measurement annotations, size labels, "
                    "title blocks, stamps, frames, borders and sheet margins. "
                    "Do not add any new stamps, title blocks, frames, borders, "
                    "labels or annotations.\n\n"
                    "Самое главное - проверь весь текст, особенно текст размеров."
                )
            },
        },
        "6": {"class_type": "PrimitiveBoolean", "inputs": {"value": True}},
        "7": {
            "class_type": "Ideogram46MagicPrompt",
            "inputs": {"prompt": ["5", 0], "images.image1": ["55", 0]},
        },
        "8": {
            "class_type": "ComfySwitchNode",
            "inputs": {"switch": ["6", 0], "on_false": ["5", 0], "on_true": ["7", 0]},
        },
        "14": {"class_type": "VAEDecode", "inputs": {"samples": ["13", 0], "vae": ["3", 0]}},
        "15": {
            "class_type": "Ideogram4Scheduler",
            "inputs": {"steps": 12, "width": ["60", 0], "height": ["60", 1]},
        },
        "18": {"class_type": "SaveImage", "inputs": {"images": ["61", 0]}},
        "55": {"class_type": "LoadImage", "inputs": {"image": "IMG_8339.JPG"}},
        "59": {
            "class_type": "ReferenceMultiLatent",
            "inputs": {
                "resolution": "resize",
                "resolution.megapixels": 4,
                "positive": ["9", 0],
                "vae": ["3", 0],
                "images.image0": ["55", 0],
            },
        },
        "60": {"class_type": "GetImageSize", "inputs": {"image": ["55", 0]}},
        "61": {
            "class_type": "Ideogram46Snapback",
            "inputs": {
                "image": ["14", 0],
                "reference": ["55", 0],
                "change_threshold": 15,
                "shade_match": True,
            },
        },
        "63": {
            "class_type": "ImageCompare",
            "inputs": {"image_a": ["55", 0], "image_b": ["18", 0]},
        },
    }


def test_is_ideogram4_graph_and_magic_prompt_detection():
    g = _sample_legacy_ideogram_graph()
    assert is_ideogram4_graph(g) is True
    assert is_magic_prompt_enabled(g) is True
    g["6"]["inputs"]["value"] = False
    assert is_magic_prompt_enabled(g) is False
    assert is_ideogram4_graph({"1": {"class_type": "KSampler", "inputs": {}}}) is False


def test_ensure_ideogram46_caption_produces_minified_training_json():
    out = ensure_ideogram46_caption("", "cleanup", has_reference=True, flat_2d=True, pretty=False)
    assert "\n" not in out
    parsed = json.loads(out)
    ic = parsed["instruction_caption"]
    assert tuple(ic.keys()) == INSTRUCTION_KEYS
    assert "keystone" in ic["high_level_instruction"].lower()
    assert "reverse-page paper bleed-through" in out.lower()
    assert "free-standing view" in out.lower()
    assert any(item["type"] == "text_reference" for item in ic["content_that_stay_the_same"])

    # For 3D / isometric drawings (flat_2d=False), preserves 3D angles instead of flattening.
    out_3d = ensure_ideogram46_caption(
        out, "cleanup", has_reference=True, flat_2d=False, pretty=False
    )
    assert "do not flatten 3d" in out_3d.lower()
    assert "keystone" not in out_3d.lower()

    # Plain Russian user instruction is wrapped deterministically while preserving locks.
    wrapped = ensure_ideogram46_caption(
        "Убери синюю печать АРХИВНЫЙ ЭКЗЕМПЛЯР справа внизу",
        "edit",
        has_reference=True,
        pretty=False,
    )
    parsed_edit = json.loads(wrapped)
    assert tuple(parsed_edit["instruction_caption"].keys()) == INSTRUCTION_KEYS
    assert "АРХИВНЫЙ ЭКЗЕМПЛЯР" in wrapped

    # Unordered pretty JSON provided by user gets re-ordered & minified.
    messy = json.dumps(
        {
            "instruction_caption": {
                "style_change_instructions": [],
                "high_level_instruction": "Clean scan",
                "content_change_instructions": [
                    {
                        "desc": "Whiten background",
                        "type": "background_removal",
                        "bbox": [0, 0, 1, 1],
                    }
                ],
            }
        },
        indent=2,
    )
    normalized = json.loads(ensure_ideogram46_caption(messy, "cleanup", has_reference=True))
    assert tuple(normalized["instruction_caption"].keys()) == INSTRUCTION_KEYS
    assert normalized["instruction_caption"]["content_change_instructions"] == [
        {"type": "background_removal", "desc": "Whiten background"}
    ]


def test_upgrade_ideogram46_workflow_fixes_scheduler_size_snapback_and_prompt():
    g = _sample_legacy_ideogram_graph()
    imap = {
        "prompt": {"node": "5", "input": "value"},
        "image": {"node": "55", "input": "image"},
        "steps": {"node": "15", "input": "steps"},
        "megapixels": {"node": "59", "input": "resolution.megapixels"},
        "p_6_value": {"node": "6", "input": "value"},
    }
    schema = {
        "steps": {"type": "int", "default": 12},
        "megapixels": {"type": "int", "default": 4},
        "p_6_value": {"type": "bool", "default": True},
    }

    ng, nm, ns, changed = upgrade_ideogram46_workflow_dict(g, imap, schema, operation="cleanup")
    assert changed is True
    assert ng["58"]["class_type"] == "ImageScaleToTotalPixels"
    assert ng["58"]["inputs"]["resolution_steps"] == 32
    assert ng["59"]["inputs"]["resolution"] == "keep resolution"
    assert ng["59"]["inputs"]["images.image0"] == ["58", 0]
    assert ng["60"]["inputs"]["image"] == ["58", 0]
    assert ng["61"]["inputs"]["reference"] == ["58", 0]
    assert ng["61"]["inputs"]["change_threshold"] == 0
    assert ng["61"]["inputs"]["shade_match"] is False
    assert ng["6"]["inputs"]["value"] is False
    assert ng["15"]["inputs"]["steps"] == 20
    assert nm["megapixels"] == {"node": "58", "input": "megapixels"}
    assert ns["megapixels"]["type"] == "float"
    assert ns["p_6_value"]["default"] is False
    assert ns["steps"]["default"] == 20
    prompt_val = ng["5"]["inputs"]["value"]
    assert "\n" not in prompt_val  # minified single-line JSON matches MagicPrompt training format
    parsed_prompt = json.loads(prompt_val)
    assert "instruction_caption" in parsed_prompt
    assert "remove all dimensions" not in prompt_val.lower()
    assert "free-standing view" in prompt_val.lower()
    bg_descs = [
        item["desc"]
        for item in parsed_prompt["instruction_caption"]["content_change_instructions"]
        if item.get("type") == "background_removal"
    ]
    assert bg_descs and "never erase" in bg_descs[0].lower()

    # Idempotent on second pass.
    _, _, _, changed_again = upgrade_ideogram46_workflow_dict(ng, nm, ns, operation="cleanup")
    assert changed_again is False


def test_strip_contradictory_cleanup_clause():
    text = (
        "Preserve every Cyrillic character.\n\n"
        "Remove all dimensions, dimension lines, extension lines, dimension arrows, "
        "measurement annotations, size labels, title blocks, stamps, frames, borders "
        "and sheet margins. Do not add any new stamps, title blocks, frames, borders, "
        "labels or annotations.\n\n"
        "Самое главное - проверь весь текст, особенно текст размеров."
    )
    cleaned, changed = strip_contradictory_cleanup_clause(text)
    assert changed is True
    assert "Remove all dimensions" not in cleaned
    assert "проверь весь текст" in cleaned
