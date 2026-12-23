"""Unit tests for the ComfyUI client (workflow injection + on-prem guard)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.ai import comfyui_client
from app.ai.comfyui_client import ComfyUIError, build_workflow, resolve_node
from app.ai.provider_registry import ResolvedProvider
from app.ai.schemas import ProviderKind


def test_build_workflow_injects_only_present_keys():
    template = {
        "6": {"class_type": "CLIPTextEncode", "inputs": {"text": "", "clip": ["38", 0]}},
        "3": {"class_type": "KSampler", "inputs": {"seed": 0, "steps": 20}},
        "78": {"class_type": "LoadImage", "inputs": {"image": "input.png"}},
    }
    inject_map = {
        "prompt": {"node": "6", "input": "text"},
        "seed": {"node": "3", "input": "seed"},
        "image": {"node": "78", "input": "image"},
        "mask": {"node": "99", "input": "image"},  # missing node → skipped
    }
    graph = build_workflow(
        template,
        inject_map,
        {"prompt": "draw a flange", "seed": 42, "image": "src.png", "mask": None},
    )
    assert graph["6"]["inputs"]["text"] == "draw a flange"
    assert graph["3"]["inputs"]["seed"] == 42
    assert graph["78"]["inputs"]["image"] == "src.png"
    # Original template untouched (deep copy).
    assert template["6"]["inputs"]["text"] == ""


def test_build_workflow_skips_missing_node_gracefully():
    template = {"1": {"class_type": "X", "inputs": {}}}
    graph = build_workflow(template, {"prompt": {"node": "404", "input": "text"}}, {"prompt": "hi"})
    assert graph == {"1": {"class_type": "X", "inputs": {}}}


def test_build_workflow_fallback_injects_prompt_when_map_missing():
    template = {
        "1": {
            "class_type": "TextEncodeQwenImageEditPlus",
            "inputs": {"prompt": "template prompt"},
        },
        "2": {
            "class_type": "TextEncodeQwenImageEditPlus",
            "inputs": {"prompt": "negative blur"},
        },
    }

    graph = build_workflow(template, {}, {"prompt": "user edit instruction"})

    assert graph["1"]["inputs"]["prompt"] == "user edit instruction"
    assert graph["2"]["inputs"]["prompt"] == "negative blur"
    assert template["1"]["inputs"]["prompt"] == "template prompt"


def test_build_workflow_replaces_template_prompt_even_when_map_hits_wrong_text_node():
    template = {
        "1": {
            "class_type": "CLIPTextEncode",
            "inputs": {"text": "template positive prompt"},
        },
        "2": {
            "class_type": "CLIPTextEncode",
            "inputs": {"text": "template negative blur"},
        },
        "3": {
            "class_type": "CLIPTextEncode",
            "inputs": {"text": "unused side prompt"},
        },
    }

    graph = build_workflow(
        template,
        {
            "prompt": {"node": "3", "input": "text"},
            "negative": {"node": "2", "input": "text"},
        },
        {"prompt": "user prompt", "negative": None},
    )

    assert graph["1"]["inputs"]["text"] == "user prompt"
    assert graph["3"]["inputs"]["text"] == "user prompt"
    assert graph["2"]["inputs"]["text"] == "template negative blur"


def test_build_workflow_normalizes_old_qwen_text_alias_to_prompt():
    template = {
        "76": {
            "class_type": "TextEncodeQwenImageEditPlus",
            "inputs": {"text": "old imported positive"},
        },
        "77": {
            "class_type": "TextEncodeQwenImageEditPlus",
            "inputs": {"text": "negative blur"},
        },
    }

    graph = build_workflow(
        template,
        {
            "prompt": {"node": "76", "input": "text"},
            "negative": {"node": "77", "input": "text"},
        },
        {"prompt": "new user prompt", "negative": "new negative"},
    )

    assert graph["76"]["inputs"]["prompt"] == "new user prompt"
    assert "text" not in graph["76"]["inputs"]
    assert graph["77"]["inputs"]["prompt"] == "new negative"
    assert "text" not in graph["77"]["inputs"]


def test_build_workflow_single_flux_text_node_is_positive_even_if_old_map_marks_negative():
    template = {
        "123": {
            "class_type": "CLIPTextEncode",
            "inputs": {
                "clip": ["124", 0],
                "text": (
                    "Restore a scanned drawing. Remove blur, noise, artifacts, shadows "
                    "and low quality scan defects while preserving geometry."
                ),
            },
        },
        "124": {
            "class_type": "CLIPLoader",
            "inputs": {"type": "flux2", "clip_name": "mistral_3_small_flux2_bf16.safetensors"},
        },
    }

    graph = build_workflow(
        template,
        {"negative": {"node": "123", "input": "text"}},
        {"prompt": "user edit instruction", "negative": None},
    )

    assert graph["123"]["inputs"]["text"] == "user edit instruction"


def test_build_workflow_injects_generic_prompt_like_text_inputs():
    template = {
        "10": {
            "class_type": "Flux2AdvancedTextEncoder",
            "inputs": {"clip_l": "template prompt", "clip": ["11", 0]},
        },
    }

    graph = build_workflow(template, {}, {"prompt": "new user prompt"})

    assert graph["10"]["inputs"]["clip_l"] == "new user prompt"


def test_build_workflow_ignores_bad_prompt_map_to_sampler_positive():
    template = {
        "3": {
            "class_type": "KSampler",
            "inputs": {"positive": ["111", 0], "negative": ["110", 0], "seed": 1},
        },
        "110": {
            "class_type": "TextEncodeQwenImageEditPlus",
            "inputs": {"prompt": "", "image1": ["93", 0]},
        },
        "111": {
            "class_type": "TextEncodeQwenImageEditPlus",
            "inputs": {"prompt": "template positive", "image1": ["93", 0]},
        },
    }

    graph = build_workflow(
        template,
        {
            "prompt": {"node": "3", "input": "positive"},
            "negative": {"node": "110", "input": "prompt"},
        },
        {"prompt": "new user prompt", "negative": None},
    )

    assert graph["3"]["inputs"]["positive"] == ["111", 0]
    assert graph["111"]["inputs"]["prompt"] == "new user prompt"
    assert graph["110"]["inputs"]["prompt"] == ""


def test_build_workflow_detects_qwen_positive_negative_from_graph_links_without_map():
    template = {
        "3": {
            "class_type": "KSampler",
            "inputs": {"positive": ["111", 0], "negative": ["110", 0], "seed": 1},
        },
        "110": {
            "class_type": "TextEncodeQwenImageEditPlus",
            "inputs": {"prompt": "", "image1": ["93", 0]},
        },
        "111": {
            "class_type": "TextEncodeQwenImageEditPlus",
            "inputs": {"prompt": "template positive", "image1": ["93", 0]},
        },
    }

    graph = build_workflow(template, {}, {"prompt": "new user prompt", "negative": None})

    assert graph["111"]["inputs"]["prompt"] == "new user prompt"
    assert graph["110"]["inputs"]["prompt"] == ""


def test_build_workflow_detects_qwen_roles_through_intermediate_conditioning_nodes():
    template = {
        "3": {
            "class_type": "KSampler",
            "inputs": {"positive": ["86", 0], "negative": ["87", 0], "seed": 1},
        },
        "76": {
            "class_type": "TextEncodeQwenImageEditPlus",
            "inputs": {"prompt": "", "image1": ["78", 0]},
        },
        "77": {
            "class_type": "TextEncodeQwenImageEditPlus",
            "inputs": {"prompt": "", "image1": ["78", 0]},
        },
        "86": {
            "class_type": "FluxKontextMultiReferenceLatentMethod",
            "inputs": {"conditioning": ["76", 0]},
        },
        "87": {
            "class_type": "FluxKontextMultiReferenceLatentMethod",
            "inputs": {"conditioning": ["77", 0]},
        },
    }

    graph = build_workflow(template, {}, {"prompt": "new user prompt", "negative": None})

    assert graph["76"]["inputs"]["prompt"] == "new user prompt"
    assert graph["77"]["inputs"]["prompt"] == ""


def test_build_workflow_does_not_treat_sampler_or_kontext_nodes_as_text_nodes():
    template = {
        "3": {
            "class_type": "KSampler",
            "inputs": {"positive": ["86", 0], "negative": ["87", 0], "seed": 1},
        },
        "76": {
            "class_type": "TextEncodeQwenImageEditPlus",
            "inputs": {"prompt": "", "image1": ["78", 0]},
        },
        "77": {
            "class_type": "TextEncodeQwenImageEditPlus",
            "inputs": {"prompt": "", "image1": ["78", 0]},
        },
        "86": {
            "class_type": "FluxKontextMultiReferenceLatentMethod",
            "inputs": {"conditioning": ["76", 0]},
        },
        "87": {
            "class_type": "FluxKontextMultiReferenceLatentMethod",
            "inputs": {"conditioning": ["77", 0]},
        },
    }

    graph = build_workflow(
        template,
        {"prompt": {"node": "3", "input": "positive"}},
        {"prompt": "new user prompt", "negative": None},
    )

    assert graph["3"]["inputs"]["positive"] == ["86", 0]
    assert "prompt" not in graph["3"]["inputs"]
    assert "prompt" not in graph["86"]["inputs"]
    assert graph["76"]["inputs"]["prompt"] == "new user prompt"


def test_build_workflow_ignores_negative_map_when_it_points_to_positive_text_node():
    template = {
        "2": {
            "class_type": "KSampler",
            "inputs": {"positive": ["3", 0], "negative": ["4", 0], "seed": 1},
        },
        "3": {
            "class_type": "TextEncodeQwenImageEditPlus",
            "inputs": {"prompt": "template positive", "image1": ["13", 0]},
        },
        "4": {
            "class_type": "TextEncodeQwenImageEditPlus",
            "inputs": {"prompt": "negative template"},
        },
    }

    graph = build_workflow(
        template,
        {
            "prompt": {"node": "2", "input": "positive"},
            "negative": {"node": "3", "input": "prompt"},
        },
        {"prompt": "new user prompt", "negative": None},
    )

    assert graph["2"]["inputs"]["positive"] == ["3", 0]
    assert graph["3"]["inputs"]["prompt"] == "new user prompt"
    assert graph["4"]["inputs"]["prompt"] == "negative template"


def test_build_workflow_controlnet_image_optional():
    """A workflow declaring controlnet_image in inject_map must stay valid
    whether or not the caller supplies it — the ControlNet path is opt-in."""
    template = {
        "96": {"class_type": "ControlNetApplyAdvanced", "inputs": {"strength": 0.6}},
        "97": {"class_type": "LoadImage", "inputs": {"image": "placeholder.png"}},
    }
    inject_map = {
        "controlnet_image": {"node": "97", "input": "image"},
        "controlnet_strength": {"node": "96", "input": "strength"},
    }

    without = build_workflow(template, inject_map, {})
    assert without["97"]["inputs"]["image"] == "placeholder.png"  # untouched
    assert without["96"]["inputs"]["strength"] == 0.6  # untouched

    with_cn = build_workflow(
        template, inject_map, {"controlnet_image": "edges.png", "controlnet_strength": 0.8}
    )
    assert with_cn["97"]["inputs"]["image"] == "edges.png"
    assert with_cn["96"]["inputs"]["strength"] == 0.8


def test_build_workflow_honors_explicit_negative_map_on_single_text_node():
    """A single-CLIPTextEncode template with an explicit negative map entry
    must actually receive the negative text — not silently drop it because
    the graph-wide heuristic only compares roles across >=2 text nodes."""
    template = {
        "1": {"class_type": "CLIPTextEncode", "inputs": {"text": "template positive"}},
        "2": {"class_type": "CLIPTextEncode", "inputs": {"text": "template negative"}},
    }

    graph = build_workflow(
        template,
        {
            "prompt": {"node": "1", "input": "text"},
            "negative": {"node": "2", "input": "text"},
        },
        {"prompt": "user prompt", "negative": "user negative"},
    )

    assert graph["1"]["inputs"]["text"] == "user prompt"
    assert graph["2"]["inputs"]["text"] == "user negative"


def test_build_workflow_drops_negative_safely_with_no_target_node():
    """A single text node with no explicit negative mapping has nowhere to
    put a negative prompt — it must not clobber the positive prompt node."""
    template = {
        "1": {"class_type": "CLIPTextEncode", "inputs": {"text": "template prompt"}},
    }

    graph = build_workflow(
        template,
        {"prompt": {"node": "1", "input": "text"}},
        {"prompt": "user prompt", "negative": "blurry, low quality"},
    )

    assert graph["1"]["inputs"]["text"] == "user prompt"


def test_build_workflow_honors_explicit_prompt_map_over_heuristic_guess():
    """An admin-configured prompt target that correctly names a text node
    must be honored, not silently discarded in favor of the heuristic."""
    template = {
        "1": {"class_type": "CLIPTextEncode", "inputs": {"text": "template a"}},
        "2": {"class_type": "CLIPTextEncode", "inputs": {"text": "template b"}},
        "3": {"class_type": "CLIPTextEncode", "inputs": {"text": "template c"}},
    }

    graph = build_workflow(
        template,
        {"prompt": {"node": "2", "input": "text"}},
        {"prompt": "user prompt", "negative": None},
    )

    assert graph["2"]["inputs"]["text"] == "user prompt"


def test_resolve_node_rejects_non_local(monkeypatch):
    monkeypatch.setattr(
        comfyui_client.provider_registry,
        "select_instance",
        lambda *a, **k: ResolvedProvider(
            kind=ProviderKind.COMFYUI, base_url="http://cloud:8188", is_local=False
        ),
    )
    with pytest.raises(ComfyUIError):
        resolve_node()


def test_resolve_node_requires_base_url(monkeypatch):
    monkeypatch.setattr(
        comfyui_client.provider_registry,
        "select_instance",
        lambda *a, **k: ResolvedProvider(kind=ProviderKind.COMFYUI, base_url="", is_local=True),
    )
    with pytest.raises(ComfyUIError):
        resolve_node()


def test_resolve_node_accepts_local(monkeypatch):
    monkeypatch.setattr(
        comfyui_client.provider_registry,
        "select_instance",
        lambda *a, **k: ResolvedProvider(
            kind=ProviderKind.COMFYUI, base_url="http://comfyui:8188", is_local=True
        ),
    )
    node = resolve_node()
    assert node.base_url == "http://comfyui:8188"


def _repo_root() -> Path:
    # tests/ai/this_file → backend/ → repo root
    return Path(__file__).resolve().parents[3]


def test_builtin_workflow_templates_are_consistent():
    """Every shipped template's inject_map must reference nodes in its graph."""
    wf_dir = _repo_root() / "aiagent/config/comfyui_workflows"
    files = list(wf_dir.glob("*.json"))
    assert files, "no builtin workflow templates found"
    for path in files:
        data = json.loads(path.read_text(encoding="utf-8"))
        assert data.get("key") and data.get("graph") and data.get("inject_map")
        graph = data["graph"]
        for key, target in data["inject_map"].items():
            targets = target if isinstance(target, list) else [target]
            for item in targets:
                node = str(item["node"])
                assert node in graph, f"{path.name}: inject '{key}' -> unknown node {node}"


def _ideogram46_template() -> dict:
    return {
        "5": {
            "class_type": "PrimitiveStringMultiline",
            "inputs": {"value": "Restore this scanned technical drawing."},
            "_meta": {"title": "Prompt"},
        },
        "6": {
            "class_type": "PrimitiveBoolean",
            "inputs": {"value": True},
        },
        "7": {
            "class_type": "Ideogram46MagicPrompt",
            "inputs": {
                "prompt": ["5", 0],
                "seed": 42,
                "width": ["60", 0],
                "height": ["60", 1],
                "images.image1": ["55", 0],
            },
        },
        "8": {
            "class_type": "ComfySwitchNode",
            "inputs": {"switch": ["6", 0], "on_false": ["5", 0], "on_true": ["7", 0]},
        },
        "52": {
            "class_type": "PreviewAny",
            "inputs": {"source": ["8", 0]},
        },
        "9": {
            "class_type": "CLIPTextEncode",
            "inputs": {"text": ["52", 0], "clip": ["2", 0]},
        },
        "11": {
            "class_type": "RandomNoise",
            "inputs": {"noise_seed": 123},
        },
        "15": {
            "class_type": "Ideogram4Scheduler",
            "inputs": {"steps": 12, "width": ["60", 0], "height": ["60", 1]},
        },
        "55": {
            "class_type": "LoadImage",
            "inputs": {"image": "IMG_8339.JPG"},
        },
        "59": {
            "class_type": "ReferenceMultiLatent",
            "inputs": {"positive": ["9", 0], "images.image0": ["55", 0]},
        },
        "60": {
            "class_type": "GetImageSize",
            "inputs": {"image": ["55", 0]},
        },
    }


def test_ideogram46_autodetect_and_build_preserve_all_wires():
    template = _ideogram46_template()
    broken_legacy_map = {
        "prompt": {"node": "9", "input": "text"},
        "negative": {"node": "7", "input": "prompt"},
        "image": {"node": "55", "input": "image"},
        "seed": {"node": "11", "input": "noise_seed"},
        "width": {"node": "7", "input": "width"},
        "height": {"node": "7", "input": "height"},
        "steps": {"node": "15", "input": "steps"},
    }

    sanitized = comfyui_client.sanitize_inject_map(template, broken_legacy_map)
    assert sanitized["prompt"] == {"node": "5", "input": "value"}
    assert "negative" not in sanitized
    assert "width" not in sanitized
    assert "height" not in sanitized
    assert sanitized["image"] == {"node": "55", "input": "image"}
    assert sanitized["seed"] == {"node": "11", "input": "noise_seed"}
    assert sanitized["steps"] == {"node": "15", "input": "steps"}

    detected = comfyui_client.autodetect_inject_map(template)
    assert detected["prompt"] == {"node": "5", "input": "value"}
    assert "negative" not in detected
    assert "width" not in detected
    assert "height" not in detected

    built = build_workflow(
        template,
        broken_legacy_map,
        {
            "prompt": "clean up shaft drawing",
            "negative": "blur, noise",
            "image": "uploaded.png",
            "seed": 999,
            "width": 1024,
            "height": 768,
            "steps": 16,
        },
    )
    assert built["5"]["inputs"]["value"] == "clean up shaft drawing"
    assert built["6"]["inputs"]["value"] is True
    assert built["7"]["inputs"]["prompt"] == ["5", 0]
    assert built["7"]["inputs"]["width"] == ["60", 0]
    assert built["7"]["inputs"]["height"] == ["60", 1]
    assert built["9"]["inputs"]["text"] == ["52", 0]
    assert built["11"]["inputs"]["noise_seed"] == 999
    assert built["15"]["inputs"]["steps"] == 16
    assert built["55"]["inputs"]["image"] == "uploaded.png"


def test_wired_scheduler_steps_traces_upstream_primitive_int_without_severing_getimagesize():
    template = {
        "133": {"class_type": "PrimitiveInt", "inputs": {"value": 20}},
        "135": {"class_type": "GetImageSize", "inputs": {"image": ["46", 0]}},
        "118": {
            "class_type": "Flux2Scheduler",
            "inputs": {"width": ["135", 0], "height": ["135", 1], "steps": ["133", 0]},
        },
        "46": {"class_type": "LoadImage", "inputs": {"image": "src.png"}},
    }
    legacy_map = {
        "width": {"node": "118", "input": "width"},
        "height": {"node": "118", "input": "height"},
        "steps": {"node": "118", "input": "steps"},
    }
    sanitized = comfyui_client.sanitize_inject_map(template, legacy_map)
    assert "width" not in sanitized
    assert "height" not in sanitized
    assert sanitized["steps"] == {"node": "133", "input": "value"}

    built = build_workflow(template, legacy_map, {"width": 512, "height": 512, "steps": 8})
    assert built["118"]["inputs"]["width"] == ["135", 0]
    assert built["118"]["inputs"]["height"] == ["135", 1]
    assert built["118"]["inputs"]["steps"] == ["133", 0]
    assert built["133"]["inputs"]["value"] == 8


def test_extract_outputs_prefers_saved_and_falls_back_to_temp_preview_or_compare():
    # Both SaveImage and ImageCompare present -> SaveImage wins.
    outputs_both = {
        "52": {"text": ["caption"]},
        "18": {"images": [{"filename": "final.png", "subfolder": "", "type": "output"}]},
        "63": {
            "a_images": [{"filename": "cmp_a.png", "subfolder": "", "type": "temp"}],
            "b_images": [{"filename": "cmp_b.png", "subfolder": "", "type": "temp"}],
        },
    }
    res = comfyui_client.ComfyUIClient._extract_outputs(outputs_both)
    assert len(res) == 1
    assert res[0].filename == "final.png"
    assert res[0].type == "output"

    # Only PreviewImage / ImageCompare present -> temp fallback succeeds instead of erroring.
    outputs_temp_only = {
        "63": {
            "a_images": [{"filename": "cmp_a.png", "subfolder": "", "type": "temp"}],
            "b_images": [{"filename": "cmp_b.png", "subfolder": "", "type": "temp"}],
        }
    }
    res_temp = comfyui_client.ComfyUIClient._extract_outputs(outputs_temp_only)
    assert res_temp[0].filename == "cmp_b.png"
    assert res_temp[0].type == "temp"


@pytest.mark.asyncio
async def test_wait_for_result_waits_for_completed_flag_and_formats_execution_error(monkeypatch):
    import httpx

    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.startswith("/history/p1"):
            calls["n"] += 1
            if calls["n"] == 1:
                # Partial in-progress entry with PreviewAny text only
                return httpx.Response(
                    200,
                    json={
                        "p1": {
                            "status": {"completed": False},
                            "outputs": {"52": {"text": ["working..."]}},
                        }
                    },
                )
            return httpx.Response(
                200,
                json={
                    "p1": {
                        "status": {"status_str": "success", "completed": True},
                        "outputs": {
                            "18": {
                                "images": [
                                    {"filename": "done.png", "subfolder": "", "type": "output"}
                                ]
                            }
                        },
                    }
                },
            )
        if request.url.path.startswith("/history/p_err"):
            return httpx.Response(
                200,
                json={
                    "p_err": {
                        "status": {
                            "status_str": "error",
                            "completed": False,
                            "messages": [
                                [
                                    "execution_error",
                                    {
                                        "node_id": "13",
                                        "node_type": "SamplerCustomAdvanced",
                                        "exception_message": "CUDA out of memory",
                                    },
                                ]
                            ],
                        },
                        "outputs": {},
                    }
                },
            )
        return httpx.Response(200, json={"queue_running": [], "queue_pending": []})

    class _FakeAsyncClient(httpx.AsyncClient):
        def __init__(self, *args, **kwargs):
            kwargs["transport"] = httpx.MockTransport(handler)
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(comfyui_client.httpx, "AsyncClient", _FakeAsyncClient)
    client = comfyui_client.ComfyUIClient("http://comfy:8188", timeout=30.0)

    outs = await client.wait_for_result("p1", poll_interval=0.01)
    assert len(outs) == 1 and outs[0].filename == "done.png"

    with pytest.raises(ComfyUIError, match="SamplerCustomAdvanced.*CUDA out of memory"):
        await client.wait_for_result("p_err", poll_interval=0.01)


@pytest.mark.asyncio
async def test_wait_for_result_raises_transient_when_prompt_lost_from_queue(monkeypatch):
    import httpx

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.startswith("/history/"):
            return httpx.Response(200, json={})
        if request.url.path == "/queue":
            return httpx.Response(200, json={"queue_running": [], "queue_pending": []})
        return httpx.Response(404)

    class _FakeAsyncClient(httpx.AsyncClient):
        def __init__(self, *args, **kwargs):
            kwargs["transport"] = httpx.MockTransport(handler)
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(comfyui_client.httpx, "AsyncClient", _FakeAsyncClient)
    # Fast-forward monotonic clock so queue probe + lost_prompt_timeout trigger immediately.
    clock = {"t": 0.0}

    def fake_monotonic():
        clock["t"] += 10.0
        return clock["t"]

    monkeypatch.setattr(comfyui_client.time, "monotonic", fake_monotonic)
    client = comfyui_client.ComfyUIClient(
        "http://comfy:8188", timeout=1800.0, lost_prompt_timeout=15.0
    )

    with pytest.raises(comfyui_client.ComfyUITransientError, match="потерял задачу"):
        await client.wait_for_result("lost-id", poll_interval=0.001)


def test_static_comfy_switch_resolves_active_branch_steps_and_lora():
    graph = {
        "45": {
            "class_type": "ImageScaleToTotalPixels",
            "inputs": {"upscale_method": "lanczos", "megapixels": 1.0, "image": ["46", 0]},
        },
        "46": {"class_type": "LoadImage", "inputs": {"image": "input.png"}},
        "120": {"class_type": "KSamplerSelect", "inputs": {"sampler_name": "euler"}},
        "123": {"class_type": "CLIPTextEncode", "inputs": {"text": "clean up", "clip": ["124", 0]}},
        "125": {"class_type": "RandomNoise", "inputs": {"noise_seed": 12345}},
        "127": {
            "class_type": "FluxGuidance",
            "inputs": {"guidance": 4.0, "conditioning": ["123", 0]},
        },
        "128": {
            "class_type": "LoraLoaderModelOnly",
            "inputs": {
                "lora_name": "turbo.safetensors",
                "strength_model": 1.0,
                "model": ["129", 0],
            },
        },
        "131": {"class_type": "PrimitiveInt", "inputs": {"value": 8}},
        "132": {"class_type": "PrimitiveInt", "inputs": {"value": 20}},
        "133": {
            "class_type": "ComfySwitchNode",
            "inputs": {"switch": ["138", 0], "on_false": ["132", 0], "on_true": ["131", 0]},
        },
        "135": {"class_type": "GetImageSize", "inputs": {"image": ["45", 0]}},
        "138": {
            "class_type": "PrimitiveBoolean",
            "inputs": {"value": False},
            "_meta": {"title": "Turbo 8 steps"},
        },
        "118": {
            "class_type": "Flux2Scheduler",
            "inputs": {"steps": ["133", 0], "width": ["135", 0], "height": ["135", 1]},
        },
    }
    detected = comfyui_client.autodetect_inject_map(graph)
    assert detected["steps"] == {"node": "132", "input": "value"}
    assert detected["lora_strength"] == {"node": "128", "input": "strength_model"}
    assert detected["sampler_name"] == {"node": "120", "input": "sampler_name"}
    assert detected["megapixels"] == {"node": "45", "input": "megapixels"}
    assert detected["guidance"] == {"node": "127", "input": "guidance"}
    assert "width" not in detected
    assert "height" not in detected

    # Flipping PrimitiveBoolean to True follows on_true (node 131, 8 steps).
    graph["138"]["inputs"]["value"] = True
    detected_turbo = comfyui_client.autodetect_inject_map(graph)
    assert detected_turbo["steps"] == {"node": "131", "input": "value"}


def test_discover_workflow_parameters_and_type_coercion_on_ideogram46():
    template = _ideogram46_template()
    template["10"] = {"class_type": "KSamplerSelect", "inputs": {"sampler_name": "euler"}}
    template["59"]["inputs"]["resolution"] = "resize"
    template["59"]["inputs"]["resolution.megapixels"] = 4
    template["61"] = {
        "class_type": "Ideogram46Snapback",
        "inputs": {
            "change_threshold": 15,
            "blur": 0,
            "feather": 0,
            "shade_match": True,
            "image": ["14", 0],
            "reference": ["55", 0],
        },
    }
    template["6"]["_meta"] = {"title": "Magic prompt (rewrite the prompt into a caption)"}

    discovery = comfyui_client.discover_workflow_parameters(
        template,
        operation="cleanup",
        object_info={
            "KSamplerSelect": {
                "input": {
                    "required": {"sampler_name": ["COMBO", {"options": ["euler", "dpmpp_2m"]}]}
                }
            }
        },
    )
    schema = discovery["recommended_params_schema"]
    rec_map = discovery["recommended_inject_map"]
    assert rec_map["seed"] == {"node": "11", "input": "noise_seed"}
    assert rec_map["steps"] == {"node": "15", "input": "steps"}
    assert rec_map["sampler_name"] == {"node": "10", "input": "sampler_name"}
    assert rec_map["megapixels"] == {"node": "59", "input": "resolution.megapixels"}
    assert "p_6_value" in schema
    assert schema["p_6_value"]["type"] == "bool"
    assert schema["p_6_value"]["default"] is True
    assert schema["sampler_name"]["options"] == ["euler", "dpmpp_2m"]
    # Non-recommended node params are still present in candidates for 1-click selection.
    cand_keys = {c["key"] for c in discovery["candidates"]}
    assert "p_61_change_threshold" in cand_keys
    assert "p_61_shade_match" in cand_keys

    # Type coercion in build_workflow for stringified int/bool/float params.
    built = build_workflow(
        template,
        {**rec_map, "p_61_change_threshold": {"node": "61", "input": "change_threshold"}},
        {"steps": "16", "p_6_value": "false", "p_61_change_threshold": "20.0"},
    )
    assert built["15"]["inputs"]["steps"] == 16 and isinstance(built["15"]["inputs"]["steps"], int)
    assert built["6"]["inputs"]["value"] is False
    assert built["61"]["inputs"]["change_threshold"] == 20
