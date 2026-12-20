"""Strata provider: GPU ownership guard and the settings file on its volume."""

from __future__ import annotations

import json
import struct
from types import SimpleNamespace

import pytest

from app.ai import gpu_runtime
from app.ai.providers import maya_lifecycle, strata_lifecycle, strata_manager
from app.ai.schemas import ProviderKind
from app.ai.thinking_params import thinking_request_params


@pytest.fixture
def owner(monkeypatch):
    state: dict[str, str | None] = {"owner": "ollama"}
    monkeypatch.setattr(gpu_runtime, "current_owner", lambda: state["owner"])
    monkeypatch.setattr(gpu_runtime, "is_gpu_ollama", lambda url: url != "http://ollama-cpu:11434")
    return state


def test_strata_refused_while_gpu_is_ollamas(owner):
    with pytest.raises(gpu_runtime.GpuRuntimeUnavailable, match="Strata выключена"):
        gpu_runtime.check_call("strata", "http://strata:8080")
    gpu_runtime.check_call("ollama", "http://host-gateway:11434")


def test_gpu_ollama_refused_while_gpu_is_stratas(owner):
    owner["owner"] = "strata"
    gpu_runtime.check_call("strata", "http://strata:8080")
    with pytest.raises(gpu_runtime.GpuRuntimeUnavailable, match="отдана Strata"):
        gpu_runtime.check_call("ollama", "http://host-gateway:11434")
    # The CPU node (embeddings/reranking) is not the GPU's: untouched by the switch.
    gpu_runtime.check_call("ollama", "http://ollama-cpu:11434")


def test_unknown_owner_refuses_nothing(owner):
    owner["owner"] = None
    gpu_runtime.check_call("strata", None)
    gpu_runtime.check_call("ollama", None)


def test_other_providers_never_guarded(owner):
    owner["owner"] = "strata"
    gpu_runtime.check_call("anthropic", None)
    gpu_runtime.check_call("llamacpp", None)


def test_guard_error_is_a_runtime_error_the_router_skips():
    # AIRouter catches (KeyError, ValueError, RuntimeError) per candidate.
    assert issubclass(gpu_runtime.GpuRuntimeUnavailable, RuntimeError)


def test_desired_settings_roundtrip(tmp_path, monkeypatch):
    monkeypatch.setenv("STRATA_DATA_DIR", str(tmp_path))
    base = {
        "id": "IQ2_XS",
        "family": "qwen",
        "model": "IQ2_XS",
        "low_ram": "auto",
        "known": True,
        "valid": True,
        "engine": "strata",
        "origin": "bundled",
        "setup_id": "IQ2_XS",
        "catalog_key": "strata_qwen3_8_flash_next",
        "loop": False,
    }
    assert strata_manager.read_desired() == {
        **base,
        "context": 65536,
        "vision": True,
        "reinstall_pending": False,
        "install_only": False,
    }
    strata_manager.write_desired(model="IQ2_XS", context=32768, vision=False, reinstall=True)
    text = (tmp_path / "aiw.env").read_text()
    assert "MODEL=IQ2_XS" in text and "VISION=no" in text and "REINSTALL=1" in text
    assert strata_manager.read_desired() == {
        **base,
        "context": 32768,
        "vision": False,
        "reinstall_pending": True,
        "install_only": False,
    }
    strata_manager.write_desired(
        model="IQ3_S", context=65536, vision=True, reinstall=False, install_only=True
    )
    assert strata_manager.read_desired()["install_only"] is True


def test_other_families_are_named_like_setup_names_them(tmp_path, monkeypatch):
    """FAMILY=qwen36 MODEL=UD-Q4_K_XL → setup's "qwen36-UD-Q4_K_XL" (config strata-qwen36-ud-q4_k_xl.json)."""
    monkeypatch.setenv("STRATA_DATA_DIR", str(tmp_path))
    strata_manager.write_desired(
        family="qwen36", model="UD-Q4_K_XL", context=65536, vision=True, reinstall=False
    )
    text = (tmp_path / "aiw.env").read_text()
    assert "FAMILY=qwen36" in text and "MODEL=UD-Q4_K_XL" in text
    desired = strata_manager.read_desired()
    assert desired["id"] == "qwen36-UD-Q4_K_XL" and desired["family"] == "qwen36"
    # The id alone is accepted as well (the panel sends ids).
    strata_manager.write_desired(model="qwen36-Q8_0", context=65536, vision=True, reinstall=False)
    assert strata_manager.read_desired()["model"] == "Q8_0"
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "strata-qwen36-ud-q4_k_xl.json").write_text(
        json.dumps({"args": ["--native", "x.gguf", "--max-context", "131072", "--vision"]})
    )
    assert strata_manager.installed_quants() == ["qwen36-UD-Q4_K_XL"]
    s = strata_manager.installed_settings("qwen36-UD-Q4_K_XL")
    assert s["context"] == 131072
    assert s["vision"] is True
    assert s["loop"] is None
    assert strata_manager.catalog_key("qwen36-UD-Q4_K_XL") == "strata_qwen3_6_35b"
    # Unsloth's files are the original model: same catalog entry.
    assert strata_manager.catalog_key("unsloth-UD-IQ4_XS") == "strata_qwen3_8_flash_next"


def test_desired_rejects_unknown_quant_and_context(tmp_path, monkeypatch):
    monkeypatch.setenv("STRATA_DATA_DIR", str(tmp_path))
    with pytest.raises(strata_manager.StrataError):
        strata_manager.write_desired(model="Q8_0", context=65536, vision=True, reinstall=False)
    with pytest.raises(strata_manager.StrataError):
        strata_manager.write_desired(model="IQ3_S", context=1000, vision=True, reinstall=False)


def test_unknown_desired_is_not_replaced_with_default(tmp_path, monkeypatch):
    monkeypatch.setenv("STRATA_DATA_DIR", str(tmp_path))
    (tmp_path / "aiw.env").write_text("FAMILY=qwen\nMODEL=RETIRED_VARIANT\n")
    desired = strata_manager.read_desired()
    assert desired["id"] == "RETIRED_VARIANT"
    assert desired["known"] is False
    assert desired["catalog_key"] is None


def test_unknown_run_config_is_visible_as_orphan(tmp_path, monkeypatch):
    monkeypatch.setenv("STRATA_DATA_DIR", str(tmp_path))
    (tmp_path / "install").mkdir()
    (tmp_path / "install" / "strata-retired-variant.json").write_text(json.dumps({"args": []}))
    assert strata_manager.installed_quants() == ["legacy__retired-variant"]
    assert strata_manager._orphan_installs([])[0]["origin"] == "orphan"


@pytest.mark.asyncio
async def test_active_variant_requires_loaded_health_and_served_match(tmp_path, monkeypatch):
    monkeypatch.setenv("STRATA_DATA_DIR", str(tmp_path))
    strata_manager.write_desired(model="IQ2_XS", context=65536, vision=True, reinstall=False)

    async def container():
        return {"Id": "c", "State": "running"}

    async def healthy():
        return {"loaded": True, "model": "qwen3.8-flash-next-iq2_xs"}

    async def no_server():
        return {"current": None, "latest": {}, "update_available": False, "job": None}

    monkeypatch.setattr(strata_manager, "_find_container", container)
    monkeypatch.setattr(strata_manager, "health", healthy)
    monkeypatch.setattr(strata_lifecycle, "update_info", no_server)
    monkeypatch.setattr(strata_lifecycle, "installer_status", no_server)
    result = await strata_manager.status()
    assert result["active_variant_id"] == "IQ2_XS"


@pytest.mark.asyncio
async def test_status_accepts_unknown_desired_and_exposes_orphan(tmp_path, monkeypatch):
    monkeypatch.setenv("STRATA_DATA_DIR", str(tmp_path))
    (tmp_path / "aiw.env").write_text("FAMILY=qwen\nMODEL=RETIRED_VARIANT\n")
    (tmp_path / "install").mkdir()
    (tmp_path / "install" / "strata-other-local.json").write_text("{}")

    async def no_container():
        return None

    async def no_server():
        return {"current": None, "latest": {}, "update_available": False, "job": None}

    monkeypatch.setattr(strata_manager, "_find_container", no_container)
    monkeypatch.setattr(strata_lifecycle, "update_info", no_server)
    monkeypatch.setattr(strata_lifecycle, "installer_status", no_container)
    result = await strata_manager.status()
    assert result["desired"]["known"] is False
    assert result["served_catalog_key"] is None
    assert result["ram_plan"] is None
    orphan = next(q for q in result["quants"] if q["id"] == "legacy__other-local")
    assert orphan["loadable"] is False and orphan["deletable"] is False


def test_installed_quants_are_the_finished_setups(tmp_path, monkeypatch):
    monkeypatch.setenv("STRATA_DATA_DIR", str(tmp_path))
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "strata-iq3_s.json").write_text(json.dumps({"args": []}))
    # A download in progress has model files but no run config yet.
    (tmp_path / "models" / "iq2_xs").mkdir(parents=True)
    assert strata_manager.installed_quants() == ["IQ3_S"]


def test_quant_that_does_not_fit_the_disk_is_refused(tmp_path, monkeypatch):
    monkeypatch.setenv("STRATA_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(strata_manager, "disk_free_gb", lambda: 50.0)
    with pytest.raises(strata_manager.StrataError, match="Мало места"):
        strata_manager.check_quant_fits_disk("IQ3_S")


def test_docker_log_stream_is_demultiplexed():
    def frame(kind: int, text: str) -> bytes:
        data = text.encode()
        return struct.pack(">BxxxI", kind, len(data)) + data

    raw = frame(1, "Setting up iq3_s\n") + frame(2, "downloading 40%\n")
    assert strata_manager._demux_docker_logs(raw) == "Setting up iq3_s\ndownloading 40%\n"


@pytest.mark.parametrize(
    ("state", "health", "logs", "phase"),
    [
        (None, None, [], "not_created"),
        ("exited", None, [], "stopped"),
        ("running", None, ["Setting up iq3_s: downloading the model"], "installing"),
        ("running", None, ["[strata] loading experts"], "loading"),
        ("running", {"loaded": True}, [], "ready"),
        ("running", {"loaded": False}, [], "unloaded"),
    ],
)
def test_phase(state, health, logs, phase):
    assert strata_manager._phase(state, health, logs) == phase


def test_install_only_run_is_never_serving():
    assert strata_manager._phase("running", None, ["[strata] loading"], True) == "installing"
    assert strata_manager._phase("exited", None, [], True) == "stopped"


def test_strata_is_a_local_reasoning_effort_provider():
    from app.ai.provider_registry import _LOCAL_KINDS

    assert ProviderKind.STRATA in _LOCAL_KINDS
    assert thinking_request_params("strata", False, None) == {"reasoning_effort": "none"}
    assert thinking_request_params("strata", True, "high") == {"reasoning_effort": "high"}


def test_catalog_has_the_strata_model():
    from app.ai.model_registry import ModelRegistry
    from app.ai.providers.strata_catalog import catalog_capability, load_bundled_catalog

    catalog = load_bundled_catalog()
    family = next(f for f in catalog.families if f.catalog_key == "strata_qwen3_8_flash_next")
    cap = catalog_capability(family)
    assert cap.provider == ProviderKind.STRATA
    assert "vision" in cap.modalities and cap.local_only
    assert (
        ProviderKind.STRATA
        in ModelRegistry.from_yaml("app/ai/config/model_registry.yaml").providers
    )


def test_unknown_family_capabilities_block_slot_transfer(monkeypatch):
    from app.api import providers_api as pa
    from app.api import strata_api

    cap = SimpleNamespace(
        capabilities_unknown=True, modalities={"text"}, supports_tool_calling=None
    )
    monkeypatch.setattr(pa, "_registry", lambda: SimpleNamespace(models={"new": cap}))
    assert "не подтверждены" in strata_api._capability_blocker("new", "text", vision=True)
    cap.capabilities_unknown = False
    assert strata_api._capability_blocker("new", "text", vision=True) is None
    assert "картинками" in strata_api._capability_blocker("new", "vision", vision=True)
    assert "инструментов" in strata_api._capability_blocker("new", "tool_calling", vision=True)


def test_restore_reaches_slots_that_share_a_chain(monkeypatch):
    """ocr_large is the 2nd element of the chain whose head is ocr_fast.

    Putting ocr_fast back re-exposes Strata in ocr_large; the restore must
    notice and put it back too — live, a one-pass restore left it on Strata.
    """
    import asyncio
    from types import SimpleNamespace

    from app.api import providers_api as pa
    from app.api import strata_api

    strata = strata_api.STRATA_MODEL_KEY
    chain = [strata, strata]  # invoice_ocr after the switch: [ocr_fast, ocr_large]
    state = {"agent_orchestrator": strata, "embedding": "emb"}

    def current(slot, _registry):
        if slot == "ocr_fast":
            return chain[0]
        if slot == "ocr_large":
            return chain[1] if chain[1] != chain[0] else None
        return state.get(slot)

    async def apply(_db, _user, target):
        for slot, model in target.items():
            if slot == "ocr_fast":
                chain[:] = [model, *[m for m in chain if m != model]][:2]
            elif slot == "ocr_large":
                chain[1] = model
            else:
                state[slot] = model
        return "rev"

    revision = SimpleNamespace(
        diff=[
            {"slot": "ocr_fast", "old_model": "q9", "new_model": strata},
            {"slot": "ocr_large", "old_model": "q27", "new_model": strata},
            {"slot": "agent_orchestrator", "old_model": "tc27", "new_model": strata},
        ]
    )

    async def get_revision(_db, _rid):
        return revision

    monkeypatch.setattr(pa, "_registry", lambda: None)
    monkeypatch.setattr(pa, "_slot_current_model", current)
    monkeypatch.setattr(strata_api, "_apply_slots", apply)
    monkeypatch.setattr(strata_api.model_runtime_store, "get_assignment_revision", get_revision)
    monkeypatch.setattr(strata_manager, "_get_switch_revision", lambda: "r1")
    monkeypatch.setattr(strata_manager, "set_switch_revision", lambda _rid: None)

    restored = asyncio.run(strata_api._restore_slots(None, None))
    assert chain == ["q9", "q27"]
    assert state["agent_orchestrator"] == "tc27"
    assert set(restored) == {"ocr_fast", "ocr_large", "agent_orchestrator"}


def test_ocr_large_assignment_is_persisted(monkeypatch):
    """ocr_large lives in the invoice_ocr chain; that chain must reach Postgres.

    Its affected label is not a task value, so nothing was written and the
    hydrate right after the apply restored the old fallback.
    """
    import asyncio

    from app.ai import model_runtime_store
    from app.api import providers_api as pa

    written: list[str] = []

    async def persist(_db, *, task, routing):
        written.append(task)

    monkeypatch.setattr(model_runtime_store, "persist_task_routing", persist)
    asyncio.run(pa._persist_slot_durable(None, "ocr_large"))
    assert written == ["invoice_ocr"]


def test_idle_unload_keys_land_in_every_installed_config(tmp_path, monkeypatch):
    monkeypatch.setenv("STRATA_DATA_DIR", str(tmp_path))
    (tmp_path / "install").mkdir()
    cfg_path = tmp_path / "install" / "strata-iq3_s.json"
    cfg_path.write_text(json.dumps({"args": ["--pack", "/data/packs/iq3_s"], "port": 8080}))

    # Default: unload after 5 min, ask ComfyUI to free VRAM before a reload.
    assert strata_manager.apply_runtime_keys() == ["IQ3_S"]
    cfg = json.loads(cfg_path.read_text())
    assert cfg["idle_unload_s"] == 300
    assert cfg["min_free_vram_mib"] == 12000
    assert cfg["before_load"][-1].endswith("/free")
    # Existing flags stay; the conversation cache is added after them.
    assert cfg["args"][:2] == ["--pack", "/data/packs/iq3_s"]
    assert cfg["args"][2:] == [
        "--conversation-cache-mib",
        "6144",
        "--conversation-cache-slots",
        "8",
        "--conversation-cache-min-tokens",
        "2048",
        "--prompt-cache-spread",
    ]
    assert cfg["parallel"] == 2
    assert strata_manager.apply_runtime_keys() == []  # idempotent

    strata_manager.write_runtime(idle_unload_s=0, free_comfyui=True)
    strata_manager.apply_runtime_keys()
    cfg = json.loads(cfg_path.read_text())
    assert "idle_unload_s" not in cfg and cfg["before_load"][-1].endswith("/free")

    strata_manager.write_runtime(idle_unload_s=0, free_comfyui=False)
    strata_manager.apply_runtime_keys()
    cfg = json.loads(cfg_path.read_text())
    assert "idle_unload_s" not in cfg and "before_load" not in cfg

    with pytest.raises(strata_manager.StrataError):
        strata_manager.write_runtime(idle_unload_s=7, free_comfyui=False)


def test_strata_is_unloaded_before_a_comfyui_run(monkeypatch):
    from app.ai import gpu_lock

    calls: list[str] = []
    monkeypatch.setattr(gpu_lock, "unload_ollama", lambda: calls.append("ollama") or 0)
    monkeypatch.setattr(gpu_lock, "unload_strata", lambda: calls.append("strata") or True)
    gpu_lock.unload_llm_servers()
    assert calls == ["ollama", "strata"]


def test_unload_strata_skips_a_model_that_is_not_loaded(monkeypatch):
    import io

    from app.ai import gpu_lock

    posted: list[str] = []

    def urlopen(req, timeout=0):
        url = req if isinstance(req, str) else req.full_url
        if url.endswith("/health"):
            return io.BytesIO(b'{"loaded": false}')
        posted.append(url)
        return io.BytesIO(b"{}")

    monkeypatch.setattr(gpu_lock.urllib.request, "urlopen", urlopen)
    assert gpu_lock.unload_strata() is False
    assert posted == []


def test_unload_strata_retries_on_409_busy_then_succeeds(monkeypatch):
    import io
    import urllib.error

    from app.ai import gpu_lock

    attempts = {"unload": 0}
    monkeypatch.setattr(gpu_lock.time, "sleep", lambda _s: None)

    def urlopen(req, timeout=0):
        url = req if isinstance(req, str) else req.full_url
        if url.endswith("/health"):
            return io.BytesIO(b'{"loaded": true}')
        attempts["unload"] += 1
        if attempts["unload"] == 1:
            raise urllib.error.HTTPError(url, 409, "busy", {}, None)
        return io.BytesIO(b'{"status": "unloaded"}')

    monkeypatch.setattr(gpu_lock.urllib.request, "urlopen", urlopen)
    assert gpu_lock.unload_strata(wait_busy_s=5.0) is True
    assert attempts["unload"] == 2


def test_unload_maya_skips_when_already_unloaded_and_unloads_when_loaded(monkeypatch):
    import io

    from app.ai import gpu_lock

    posted: list[str] = []
    state = {"unloaded": True}

    def urlopen(req, timeout=0):
        url = req if isinstance(req, str) else req.full_url
        if url.endswith("/health"):
            return io.BytesIO(json.dumps({"unloaded": state["unloaded"]}).encode())
        posted.append(url)
        return io.BytesIO(b'{"status": {"value": "unloaded"}}')

    monkeypatch.setattr(gpu_lock.urllib.request, "urlopen", urlopen)
    assert gpu_lock.unload_maya() is False
    assert posted == []

    state["unloaded"] = False
    assert gpu_lock.unload_maya() is True
    assert len(posted) == 1 and posted[0].endswith("/models/unload")


def test_unload_container_llm_servers_stops_running_llama_and_vllm(monkeypatch):
    import httpx

    from app.ai import gpu_lock
    from app.utils import docker_http

    stopped_paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/containers/json":
            flt = request.url.params.get("filters", "")
            if "llama-server" in flt:
                return httpx.Response(200, json=[{"Id": "cid-llama"}])
            if "vllm-server" in flt:
                return httpx.Response(200, json=[{"Id": "cid-vllm"}])
            return httpx.Response(200, json=[])
        if request.url.path.endswith("/stop"):
            stopped_paths.append(request.url.path)
            return httpx.Response(204)
        return httpx.Response(404)

    class _FakeClient(httpx.Client):
        def __init__(self, *args, **kwargs):
            kwargs["transport"] = httpx.MockTransport(handler)
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(gpu_lock, "_docker_uds_path", lambda: "/fake/docker.sock")
    monkeypatch.setattr(docker_http, "docker_socket_available", lambda _p: True)
    monkeypatch.setattr(
        docker_http,
        "docker_sync_client",
        lambda **_kw: _FakeClient(base_url="http://docker"),
    )

    stopped = gpu_lock.unload_container_llm_servers()
    assert stopped == ["llama-server", "vllm-server"]
    assert stopped_paths == ["/containers/cid-llama/stop", "/containers/cid-vllm/stop"]


def test_slotless_tasks_move_to_strata_and_come_back(monkeypatch):
    """engineering_reasoning (the work-order verifier) has no slot.

    Live: with the GPU on Strata the verifier still called GPU-Ollama directly
    and loaded a 35B model beside Strata. The switch must move such tasks and
    the restore must put back exactly their chains.
    """
    import asyncio

    from app.ai import model_runtime_store
    from app.ai.schemas import AITask
    from app.ai.task_routing import TaskRouting
    from app.api import providers_api as pa
    from app.api import strata_api

    strata = strata_api.STRATA_MODEL_KEY
    chains = {
        AITask.CODE_GENERATION: ["apex_ollama", "q9_ollama"],
        AITask.EMBEDDING: ["emb_ollama"],
        AITask.STRUCTURED_EXTRACTION: ["q9_ollama"],
    }

    def routing_for(task):
        return TaskRouting(task=task.value, models=chains.get(task, []))

    def save(task, routing):
        chains[task] = list(routing.models)
        return routing

    class Cap:
        provider = ProviderKind.OLLAMA
        provider_model = "m"
        preferred_instance = None

    class Db:
        async def commit(self):
            return None

    async def noop(*_a, **_k):
        return None

    saved_tasks: dict = {}
    monkeypatch.setattr("app.ai.task_routing.get_routing_for", routing_for)
    monkeypatch.setattr("app.ai.task_routing.save_task_routing", save)
    monkeypatch.setattr(
        "app.ai.task_routing.get_task_routing", lambda: {t: routing_for(t) for t in chains}
    )
    monkeypatch.setattr(
        pa,
        "_registry",
        lambda: type(
            "R", (), {"models": {"apex_ollama": Cap(), "emb_ollama": Cap(), "q9_ollama": Cap()}}
        )(),
    )
    monkeypatch.setattr(strata_api, "_on_gpu_ollama", lambda cap: True)
    monkeypatch.setattr(strata_api, "_capability_blocker", lambda *_a, **_k: None)
    monkeypatch.setattr(model_runtime_store, "persist_task_routing", noop)
    monkeypatch.setattr(model_runtime_store, "hydrate_runtime_cache", noop)
    monkeypatch.setattr(strata_manager, "get_switch_tasks", lambda: saved_tasks)
    monkeypatch.setattr(
        strata_manager,
        "set_switch_tasks",
        lambda v: saved_tasks.update(v) or (saved_tasks.clear() if not v else None),
    )

    plan = {p.slot: p for p in strata_api._task_plan(vision=True)}
    # Slot-covered (structured_extraction) and vector tasks are not listed.
    assert set(plan) == {"task:code_generation"}
    assert plan["task:code_generation"].move

    saved = asyncio.run(strata_api._move_tasks(Db(), ["code_generation"]))
    assert chains[AITask.CODE_GENERATION] == [strata, "apex_ollama", "q9_ollama"]
    saved_tasks.update(saved)

    restored = asyncio.run(strata_api._restore_tasks(Db()))
    assert restored == ["task:code_generation"]
    assert chains[AITask.CODE_GENERATION] == ["apex_ollama", "q9_ollama"]
    assert saved_tasks == {}


def test_direct_ollama_helpers_refuse_while_strata_owns_the_gpu(monkeypatch):
    import asyncio

    from app.ai import ollama_client

    monkeypatch.setattr(gpu_runtime, "current_owner", lambda: "strata")
    with pytest.raises(gpu_runtime.GpuRuntimeUnavailable):
        asyncio.run(ollama_client.generate("x", model="q9"))
    with pytest.raises(gpu_runtime.GpuRuntimeUnavailable):
        asyncio.run(ollama_client.generate_json("x", model="q9", provider="ollama"))


def test_same_model_on_the_cpu_node_is_used_while_strata_owns_the_gpu(monkeypatch):
    """qwen3-embedding:8b sits on both nodes; the GPU node came first and was refused."""
    from app.ai import provider_registry as pr

    gpu = pr.ResolvedProvider(
        kind=ProviderKind.OLLAMA,
        base_url="http://host-gateway:11434",
        is_local=True,
        name="ollama (default)",
    )
    cpu = pr.ResolvedProvider(
        kind=ProviderKind.OLLAMA,
        base_url="http://ollama-cpu:11434",
        is_local=True,
        name="ollama-cpu",
    )
    monkeypatch.setattr(pr, "list_instances", lambda kind: [gpu, cpu])
    monkeypatch.setattr(pr, "_models_on_node", lambda node: {"qwen3-embedding:8b"})
    monkeypatch.setattr(gpu_runtime, "is_gpu_ollama", lambda url: url == gpu.base_url)

    monkeypatch.setattr(gpu_runtime, "current_owner", lambda: "ollama")
    assert pr.select_instance(ProviderKind.OLLAMA, "qwen3-embedding:8b") is gpu
    monkeypatch.setattr(gpu_runtime, "current_owner", lambda: "strata")
    assert pr.select_instance(ProviderKind.OLLAMA, "qwen3-embedding:8b") is cpu


def test_delete_quant_removes_only_its_own_files(tmp_path, monkeypatch):
    import asyncio

    monkeypatch.setenv("STRATA_DATA_DIR", str(tmp_path))
    for d in ("models/IQ2_XS", "models/IQ3_S", "packs/iq2_xs", "packs/iq3_s", "config", "mtp/rt"):
        (tmp_path / d).mkdir(parents=True)
    (tmp_path / "models/IQ3_S/shard.gguf").write_bytes(b"x" * 1000)
    (tmp_path / "packs/iq3_s/experts.bin").write_bytes(b"x" * 1000)
    (tmp_path / "models/mmproj-Qwen3.8-Flash-Next-BF16.gguf").write_bytes(b"shared")
    for tag in ("iq2_xs", "iq3_s"):
        (tmp_path / f"config/strata-{tag}.json").write_text("{}")

    async def legacy_version():
        return {"version": "0.1.45"}

    monkeypatch.setattr(strata_lifecycle, "server_version", legacy_version)
    strata_manager.write_desired(model="IQ2_XS", context=65536, vision=True, reinstall=False)

    # The selected quant would just be downloaded again on the next start.
    with pytest.raises(strata_manager.StrataError, match="выбрана"):
        asyncio.run(strata_manager.delete_quant("IQ2_XS"))

    asyncio.run(strata_manager.delete_quant("IQ3_S"))
    assert not (tmp_path / "models/IQ3_S").exists()
    assert not (tmp_path / "packs/iq3_s").exists()
    assert not (tmp_path / "config/strata-iq3_s.json").exists()
    # Shared by every quant, and the other quant itself: untouched.
    assert (tmp_path / "models/mmproj-Qwen3.8-Flash-Next-BF16.gguf").exists()
    assert (tmp_path / "mtp/rt").exists()
    assert (tmp_path / "config/strata-iq2_xs.json").exists()
    assert strata_manager.installed_quants() == ["IQ2_XS"]

    with pytest.raises(strata_manager.StrataError, match="не скачана"):
        asyncio.run(strata_manager.delete_quant("IQ3_S"))


def test_runtime_file_carries_ready_config_keys_for_the_container(tmp_path, monkeypatch):
    """A context change re-runs Strata's setup, which rewrites the run config.

    The container merges these keys back at every start; without them the
    model would stop unloading when idle after such a change.
    """
    monkeypatch.setenv("STRATA_DATA_DIR", str(tmp_path))
    strata_manager.write_runtime(idle_unload_s=600, free_comfyui=True)
    body = json.loads((tmp_path / "aiw-runtime.json").read_text())
    keys = body["config_keys"]
    assert keys["idle_unload_s"] == 600
    assert keys["min_free_vram_mib"] == 12000
    assert keys["before_load"][-1].endswith("/free")

    strata_manager.write_runtime(idle_unload_s=0, free_comfyui=True)
    keys = json.loads((tmp_path / "aiw-runtime.json").read_text())["config_keys"]
    assert keys["idle_unload_s"] is None
    assert keys["min_free_vram_mib"] == 12000
    assert keys["before_load"][-1].endswith("/free")

    strata_manager.write_runtime(idle_unload_s=0, free_comfyui=False)
    keys = json.loads((tmp_path / "aiw-runtime.json").read_text())["config_keys"]
    assert keys == {
        "idle_unload_s": None,
        "min_free_vram_mib": None,
        "before_load": None,
        "parallel": 2,
        "env_to_user": True,
        "anthropic_thinking": "on_request",
        "effort_position": "end",
        "qwen4_mtp_mode": None,
        "loop_direct_t1": None,
        "ling32_mtp_mode": None,
    }
    assert strata_manager.read_runtime()["idle_unload_s"] == 0

    for extended in (3600, 7200, 14400):
        strata_manager.write_runtime(idle_unload_s=extended)
        assert strata_manager.read_runtime()["idle_unload_s"] == extended


def test_unwritable_volume_is_a_readable_error_not_a_500(tmp_path, monkeypatch):
    """Live: the volume was root-owned, the backend runs as appuser — the panel got a 500."""
    import os

    if os.geteuid() == 0:
        pytest.skip("root ignores directory permissions")
    monkeypatch.setenv("STRATA_DATA_DIR", str(tmp_path))
    tmp_path.chmod(0o555)
    try:
        with pytest.raises(strata_manager.StrataError, match="Нет прав на запись"):
            strata_manager.write_desired(
                model="IQ2_XS", context=65536, vision=True, reinstall=False
            )
    finally:
        tmp_path.chmod(0o755)


def test_permission_error_on_write_becomes_strata_error(tmp_path, monkeypatch):
    from pathlib import Path

    monkeypatch.setenv("STRATA_DATA_DIR", str(tmp_path))

    def deny(self, *_a, **_k):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(Path, "write_text", deny)
    with pytest.raises(strata_manager.StrataError, match="Нет прав на запись"):
        strata_manager.write_desired(model="IQ2_XS", context=65536, vision=True, reinstall=False)


def test_parallel_and_conversation_cache_become_config_keys_and_flags(tmp_path, monkeypatch):
    monkeypatch.setenv("STRATA_DATA_DIR", str(tmp_path))
    body = json.loads(
        (
            strata_manager._save_runtime(strata_manager.read_runtime())
            or tmp_path / "aiw-runtime.json"
        ).read_text()
    )
    assert body["config_keys"]["parallel"] == 2
    assert body["config_args"] == {
        "--conversation-cache-mib": "6144",
        "--conversation-cache-slots": "8",
        "--conversation-cache-min-tokens": "2048",
        "--prompt-cache-spread": True,
        "--turbo-ssd": None,
        "--vision-device": None,
        "--vision-max-pixels": None,
        "--vram-budget-gib": None,
    }
    strata_manager.write_runtime(parallel=1, conversation_cache_mib=0)
    body = json.loads((tmp_path / "aiw-runtime.json").read_text())
    assert body["config_keys"]["parallel"] is None
    assert body["config_args"] == {
        "--conversation-cache-mib": None,
        "--conversation-cache-slots": None,
        "--conversation-cache-min-tokens": None,
        "--prompt-cache-spread": True,
        "--turbo-ssd": None,
        "--vision-device": None,
        "--vision-max-pixels": None,
        "--vram-budget-gib": None,
    }
    # Unchanged settings stay as they were.
    assert strata_manager.read_runtime()["idle_unload_s"] == 300
    # Custom parallel count (e.g. 3) is allowed within engine bounds (1..8).
    strata_manager.write_runtime(parallel=3)
    assert strata_manager.read_runtime()["parallel"] == 3
    with pytest.raises(strata_manager.StrataError):
        strata_manager.write_runtime(parallel=0)
    with pytest.raises(strata_manager.StrataError):
        strata_manager.write_runtime(parallel=9)
    with pytest.raises(strata_manager.StrataError):
        strata_manager.write_runtime(conversation_cache_mib=1000)


def test_inkling_parallel_and_shape_engine_cache_policy(tmp_path, monkeypatch):
    monkeypatch.setenv("STRATA_DATA_DIR", str(tmp_path))
    strata_manager.write_desired(
        model="inkling-2-mini-SQ-20", context=32768, vision=True, reinstall=False
    )
    # Inkling supports parallel 1, 2, 4, 8, 32, 64 (global default 2 is valid).
    assert "PARALLEL=2" in (tmp_path / "aiw.env").read_text()

    strata_manager.write_runtime(parallel=4)
    body = json.loads((tmp_path / "aiw-runtime.json").read_text())
    assert body["config_keys"]["parallel"] == 4
    assert body["config_args"] == {
        "--conversation-cache-mib": None,
        "--conversation-cache-slots": None,
        "--conversation-cache-min-tokens": None,
        "--prompt-cache-spread": None,
        "--turbo-ssd": None,
        "--vision-device": None,
        "--vision-max-pixels": None,
        "--vram-budget-gib": None,
    }
    # Inkling supports any integer 1..64.
    strata_manager.write_runtime(parallel=3)
    assert json.loads((tmp_path / "aiw-runtime.json").read_text())["config_keys"]["parallel"] == 3
    with pytest.raises(strata_manager.StrataError):
        strata_manager.write_runtime(parallel=65)
    with pytest.raises(strata_manager.StrataError, match="не поддерживает"):
        strata_manager.write_runtime(conversation_cache_mib=2048)

    (tmp_path / "install").mkdir()
    cfg_path = tmp_path / "install" / "strata-inkling-2-mini-sq-20.json"
    cfg_path.write_text(
        json.dumps(
            {
                "args": [
                    "--conversation-cache-mib",
                    "2048",
                    "--conversation-cache-slots",
                    "4",
                ]
            }
        )
    )
    assert strata_manager.apply_runtime_keys() == ["inkling-2-mini-SQ-20"]
    cfg = json.loads(cfg_path.read_text())
    assert cfg["parallel"] == 3 and cfg["args"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("vid", "requested_context", "expected_context"),
    [
        ("IQ2_XS", 262144, 262144),
        ("qwen36-UD-Q4_K_XL", 262144, 65536),
        ("hy4-flash-SQ-64", 262144, 131072),
    ],
)
async def test_even_bundled_variant_gets_official_install_preflight(
    tmp_path, monkeypatch, vid, requested_context, expected_context
):
    monkeypatch.setenv("STRATA_DATA_DIR", str(tmp_path))
    calls = []

    async def no_installer():
        return None

    async def container():
        return {"Id": "c", "State": "stopped"}

    async def version(_container=None):
        return {"version": "0.2.20"}

    async def preflight(variant):
        calls.append(variant["id"])
        return {"ok": True}

    async def run_installer(vid, _env):
        calls.append(f"run:{vid}")

    monkeypatch.setattr(strata_lifecycle, "installer_variant", no_installer)
    monkeypatch.setattr(maya_lifecycle, "installer_variant", no_installer)
    monkeypatch.setattr(strata_manager, "_find_container", container)
    monkeypatch.setattr(strata_lifecycle, "server_version", version)
    monkeypatch.setattr(strata_manager, "check_quant_fits_disk", lambda _vid, **_kw: None)
    monkeypatch.setattr("app.ai.providers.strata_catalog_source.validate_install_plan", preflight)
    monkeypatch.setattr(strata_lifecycle, "run_installer", run_installer)

    assert await strata_manager.install_strata(vid, context=requested_context) == vid
    assert calls == [vid, f"run:{vid}"]
    assert (
        f"CONTEXT={expected_context}"
        in (tmp_path / strata_manager.INSTALL_ENV_FILE_NAME).read_text()
    )


def test_merge_run_config_sets_replaces_and_removes_flags():
    cfg = {
        "args": ["--pack", "/p", "--conversation-cache-mib", "2048", "--kv", "int8"],
        "user_args": ["--conversation-cache-mib", "2048"],
        "port": 8080,
    }
    merged = strata_manager.merge_run_config(
        cfg,
        {"parallel": 2, "idle_unload_s": None},
        {"--conversation-cache-mib": "6144", "--conversation-cache-slots": "4"},
    )
    assert merged["parallel"] == 2
    assert merged["args"] == [
        "--pack", "/p", "--kv", "int8",
        "--conversation-cache-mib", "6144", "--conversation-cache-slots", "4",
    ]  # fmt: skip
    assert "user_args" not in merged
    off = strata_manager.merge_run_config(
        merged,
        {"parallel": None},
        {"--conversation-cache-mib": None, "--conversation-cache-slots": None},
    )
    assert "parallel" not in off
    assert off["args"] == ["--pack", "/p", "--kv", "int8"]
    assert "user_args" not in off
    assert cfg["args"][2] == "--conversation-cache-mib"  # the input is not mutated
    assert cfg["user_args"] == ["--conversation-cache-mib", "2048"]

    manual = strata_manager.merge_run_config(
        {"user_args": ["--custom", "x", "--conversation-cache-mib", "2048"]},
        {},
        {"--conversation-cache-mib": None},
    )
    assert manual["user_args"] == ["--custom", "x"]


def test_container_merge_matches_the_backend(tmp_path, monkeypatch):
    """The strata service command applies aiw-runtime.json with its own copy of the rules."""
    import re
    import subprocess
    import sys
    import textwrap
    from pathlib import Path

    compose = (Path(__file__).parents[2] / "infra" / "docker-compose.yml").read_text()
    snippet = re.search(r"<<'PY'\n(.*?)\n\s*PY\n", compose, re.S).group(1)
    snippet = textwrap.dedent(snippet).replace("/data/", f"{tmp_path}/")

    monkeypatch.setenv("STRATA_DATA_DIR", str(tmp_path))
    (tmp_path / "install").mkdir()
    cfg_path = tmp_path / "install" / "strata-iq2_xs.json"
    cfg = {
        "args": ["--pack", "/p", "--conversation-cache-mib", "2048"],
        "user_args": ["--conversation-cache-mib", "2048"],
        "idle_unload_s": 60,
    }
    cfg_path.write_text(json.dumps(cfg))
    launch_path = tmp_path / "state" / "strata" / "launch" / "docker.json"
    launch_path.parent.mkdir(parents=True)
    launch_cfg = {
        "args": ["--conversation-cache-mib", "4096", "--conversation-cache-slots", "4"],
        "user_args": ["--conversation-cache-mib", "4096", "--conversation-cache-slots", "4"],
        "parallel": 2,
        "port": 8080,
    }
    launch_path.write_text(json.dumps(launch_cfg))
    strata_manager._save_runtime(strata_manager.read_runtime())
    runtime = json.loads((tmp_path / "aiw-runtime.json").read_text())

    subprocess.run([sys.executable, "-c", snippet, str(cfg_path)], check=True, capture_output=True)
    container = json.loads(cfg_path.read_text())
    backend = strata_manager.merge_run_config(cfg, runtime["config_keys"], runtime["config_args"])
    assert container == backend
    launch_container = json.loads(launch_path.read_text())
    launch_backend = strata_manager.merge_run_config(
        launch_cfg, runtime["config_keys"], runtime["config_args"]
    )
    assert launch_container == launch_backend
    assert launch_container["port"] == 8080


# ── Reload after the idle unload (live 2026-10-07: 86 s vs a 45 s router) ────


def _install_strata_health(monkeypatch, answers):
    """Health answers in order (None = down/loading); records /v1/load posts."""
    remaining = list(answers)
    loads: list[str] = []

    async def health():
        return remaining.pop(0) if len(remaining) > 1 else remaining[0]

    class Client:
        def __init__(self, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def post(self, url, **_kwargs):
            loads.append(url)

    monkeypatch.setattr(strata_manager, "health", health)
    monkeypatch.setattr(strata_manager.httpx, "AsyncClient", Client)
    monkeypatch.setattr(strata_manager, "_base_url", lambda: "http://strata:8080")
    return loads


@pytest.mark.asyncio
async def test_ensure_loaded_waits_until_strata_reports_loaded(monkeypatch):
    loads = _install_strata_health(monkeypatch, [{"loaded": False}, None, None, {"loaded": True}])
    assert await strata_manager.ensure_loaded(timeout_s=5, poll_s=0) is True
    assert loads == ["http://strata:8080/v1/load"]


@pytest.mark.asyncio
async def test_ensure_loaded_does_nothing_for_a_loaded_model(monkeypatch):
    loads = _install_strata_health(monkeypatch, [{"loaded": True}])
    assert await strata_manager.ensure_loaded(timeout_s=5, poll_s=0) is True
    assert loads == []


@pytest.mark.asyncio
async def test_ensure_loaded_reports_a_model_that_did_not_come_up(monkeypatch):
    _install_strata_health(monkeypatch, [{"loaded": False}])
    assert await strata_manager.ensure_loaded(timeout_s=0.05, poll_s=0.01) is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("owner", "health", "waits"),
    [
        (gpu_runtime.STRATA, {"loaded": False}, True),
        (gpu_runtime.STRATA, {"loaded": True}, False),
        (gpu_runtime.OLLAMA, {"loaded": False}, False),
    ],
)
async def test_chat_turn_waits_only_for_an_unloaded_strata(monkeypatch, owner, health, waits):
    from app.ai.orchestrator import AgentOrchestrator

    sent: list[dict] = []
    ensured: list[bool] = []

    async def fake_health():
        return health

    async def fake_ensure(**_kwargs):
        ensured.append(True)
        return True

    async def outer_send(message):
        sent.append(message)

    monkeypatch.setattr(gpu_runtime, "current_owner", lambda: owner)
    monkeypatch.setattr(strata_manager, "health", fake_health)
    monkeypatch.setattr(strata_manager, "ensure_loaded", fake_ensure)
    orchestrator = AgentOrchestrator.__new__(AgentOrchestrator)
    orchestrator._outer_send = outer_send

    await orchestrator._wait_for_strata_load(
        SimpleNamespace(worker_provider=None, provider="strata")
    )

    assert bool(ensured) is waits
    assert [m["type"] for m in sent] == (["status"] if waits else [])


@pytest.mark.asyncio
async def test_chat_turn_on_another_provider_does_not_load_strata(monkeypatch):
    """The GPU being Strata's said nothing about a MiniMax turn: it waited ~25 s
    and loaded 40 GB into RAM for nothing (live, 2026-10-20)."""
    from app.ai.orchestrator import AgentOrchestrator

    called: list[str] = []

    async def fake_health():
        called.append("health")
        return {"loaded": False}

    monkeypatch.setattr(gpu_runtime, "current_owner", lambda: gpu_runtime.STRATA)
    monkeypatch.setattr(strata_manager, "health", fake_health)
    orchestrator = AgentOrchestrator.__new__(AgentOrchestrator)
    await orchestrator._wait_for_strata_load(
        SimpleNamespace(worker_provider="minimax", provider="minimax")
    )
    assert called == []


@pytest.mark.asyncio
async def test_planner_waits_for_strata_only_when_it_plans_on_strata(monkeypatch):
    from app.ai import model_resolver
    from app.domain import work_planning

    ensured: list[bool] = []

    async def fake_ensure(**_kwargs):
        ensured.append(True)
        return True

    monkeypatch.setattr(gpu_runtime, "current_owner", lambda: gpu_runtime.STRATA)
    monkeypatch.setattr(strata_manager, "ensure_loaded", fake_ensure)
    monkeypatch.setattr(
        model_resolver, "get_reasoning_model", lambda: SimpleNamespace(provider="minimax")
    )
    await work_planning._wait_for_strata_load()
    assert ensured == []
    monkeypatch.setattr(
        model_resolver, "get_reasoning_model", lambda: SimpleNamespace(provider="strata")
    )
    await work_planning._wait_for_strata_load()
    assert ensured == [True]


def test_a_01_config_counts_as_installed_but_keys_go_to_the_02_one(tmp_path, monkeypatch):
    """Strata 0.1.x left run configs in config/; until 0.2's setup writes its own
    in install/, the model still shows as downloaded and nothing edits the old file."""
    monkeypatch.setenv("STRATA_DATA_DIR", str(tmp_path))
    (tmp_path / "config").mkdir()
    legacy = tmp_path / "config" / "strata-iq3_s.json"
    legacy.write_text(json.dumps({"args": ["--pack", "/data/packs/iq3_s"]}))
    assert strata_manager.installed_quants() == ["IQ3_S"]
    assert strata_manager.apply_runtime_keys() == []
    assert "idle_unload_s" not in json.loads(legacy.read_text())

    (tmp_path / "install").mkdir()
    new = tmp_path / "install" / "strata-iq3_s.json"
    new.write_text(json.dumps({"args": []}))
    assert strata_manager.apply_runtime_keys() == ["IQ3_S"]
    assert json.loads(new.read_text())["idle_unload_s"] == 300


def test_model_files_are_found_in_either_layout(tmp_path, monkeypatch):
    monkeypatch.setenv("STRATA_DATA_DIR", str(tmp_path))
    old = tmp_path / "models" / "IQ3_S"
    old.mkdir(parents=True)
    (old / "a.gguf").write_bytes(b"x" * 1000)
    assert strata_manager._model_dir("IQ3_S") == old
    new = tmp_path / "Strata-data" / "models" / "IQ3_S"
    new.mkdir(parents=True)
    assert strata_manager._model_dir("IQ3_S") == new


def test_parallel_change_reaches_the_launch_env(tmp_path, monkeypatch):
    """`strata launch` takes PARALLEL from aiw.env at start."""
    monkeypatch.setenv("STRATA_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(strata_manager, "check_vram_fit", lambda *a, **k: None)
    (tmp_path / "aiw.env").write_text("MODEL=IQ3_S\nPARALLEL=2\n")
    strata_manager.write_runtime(parallel=1)
    text = (tmp_path / "aiw.env").read_text()
    assert "PARALLEL=1" in text and "PARALLEL=2" not in text and "MODEL=IQ3_S" in text


@pytest.mark.asyncio
async def test_delete_quant_cleans_orphaned_family_files_only_when_last_variant(
    tmp_path, monkeypatch
):
    """Deleting the last variant of a family removes leftover shared files (e.g. Hy4 Engram/Vision),
    while keeping shared family files when another variant of the same family stays installed."""
    from app.ai.providers import strata_catalog_source

    monkeypatch.setenv("STRATA_DATA_DIR", str(tmp_path))
    (tmp_path / "aiw.env").write_text("FAMILY=swift\nMODEL=IQ3_XXS\n")
    (tmp_path / "install").mkdir()

    # Case 1: last variant of hy4-flash -> leftover Engram & Vision in family folder must be cleaned.
    hy4_cfg = tmp_path / "install" / "strata-hy4-flash-sq-64.json"
    hy4_cfg.write_text("{}")
    hy4_dir = tmp_path / "Strata-data" / "models" / "hy4-flash"
    hy4_dir.mkdir(parents=True)
    (hy4_dir / "Hy4-Flash-Engram-Q8.strata").write_bytes(b"x" * 2_000_000)
    (hy4_dir / "Hy4-Flash-Vision.strata").write_bytes(b"y" * 1_000_000)

    async def fake_version():
        return {"version": "0.2.27"}

    async def fake_installer():
        return None

    async def fake_remove(variant):
        cfg = tmp_path / "install" / f"strata-{variant['setup_id'].lower()}.json"
        if cfg.exists():
            cfg.unlink()
        return {"plan": {"model": variant["setup_id"].lower(), "gb": 62.0}, "failed": []}

    monkeypatch.setattr(strata_lifecycle, "server_version", fake_version)
    monkeypatch.setattr(strata_lifecycle, "installer_variant", fake_installer)
    monkeypatch.setattr(strata_catalog_source, "remove_official_variant", fake_remove)

    freed = await strata_manager.delete_quant("hy4-flash-SQ-64")
    assert freed >= 62.0
    assert not hy4_dir.exists()

    # Case 2: two variants of qwen4-35b-a3b installed -> removing one keeps shared family dir.
    q4_a = tmp_path / "install" / "strata-qwen4-35b-a3b-ud-iq4_xs.json"
    q4_b = tmp_path / "install" / "strata-qwen4-35b-a3b-ud-q4_k_xl.json"
    q4_a.write_text("{}")
    q4_b.write_text("{}")
    q4_dir = tmp_path / "Strata-data" / "models" / "qwen4-35b-a3b"
    q4_dir.mkdir(parents=True)
    shared = q4_dir / "mmproj-BF16.gguf"
    shared.write_bytes(b"z" * 1000)
    trunk_xs = q4_dir / "trunk40-UD-IQ4_XS.gguf"
    trunk_xs_prep = q4_dir / "trunk40-UD-IQ4_XS.gguf.prepared.json"
    trunk_xs.write_bytes(b"t" * 2000)
    trunk_xs_prep.write_text("{}")

    await strata_manager.delete_quant("qwen4-35b-a3b-UD-IQ4_XS")
    assert shared.exists()
    assert q4_b.exists()
    assert not trunk_xs.exists()
    assert not trunk_xs_prep.exists()


@pytest.mark.asyncio
async def test_shared_ple_shard_of_installed_qwen4_is_not_reported_or_deleted_as_partial(
    tmp_path, monkeypatch
):
    """UD-IQ4_XS references Qwen4-35B-A3B-UD-Q4_K_XL-00002-of-00002.gguf as --ple-gguf.
    It must never be shown as a partial of UD-Q4_K_XL or deleted by cleanup_partial."""
    from app.ai.providers import maya_lifecycle

    monkeypatch.setenv("STRATA_DATA_DIR", str(tmp_path))
    (tmp_path / "install").mkdir()
    (tmp_path / "install" / "strata-qwen4-35b-a3b-ud-iq4_xs.json").write_text(
        json.dumps(
            {
                "args": [
                    "--native",
                    "/data/Strata-data/models/qwen4-35b-a3b/trunk40-UD-IQ4_XS.gguf",
                    "--ple-gguf",
                    "/data/Strata-data/models/qwen4-35b-a3b/Qwen4-35B-A3B-UD-Q4_K_XL-00002-of-00002.gguf",
                ]
            }
        )
    )
    q4_dir = tmp_path / "Strata-data" / "models" / "qwen4-35b-a3b"
    q4_dir.mkdir(parents=True)
    ple = q4_dir / "Qwen4-35B-A3B-UD-Q4_K_XL-00002-of-00002.gguf"
    ple.write_bytes(b"p" * 2_000_000)
    (q4_dir / "Qwen4-35B-A3B-UD-Q4_K_XL-00002-of-00002.gguf.done").write_text("ok")

    assert (
        strata_manager._size_on_disk_gb(
            "qwen4-35b-a3b-UD-Q4_K_XL", include_shared=False, exclude_installed_refs=True
        )
        is None
    )

    async def no_dl():
        return None

    monkeypatch.setattr(strata_lifecycle, "installer_variant", no_dl)
    monkeypatch.setattr(maya_lifecycle, "installer_variant", no_dl)

    with pytest.raises(strata_manager.StrataError, match="не найдено"):
        await strata_manager.cleanup_partial("qwen4-35b-a3b-UD-Q4_K_XL")
    assert ple.exists()


@pytest.mark.asyncio
async def test_cleanup_partial_removes_interrupted_shape_download(tmp_path, monkeypatch):
    """Interrupted downloads of shape models (e.g. ling-3.2-air SQ-96) can be cleaned safely."""
    from app.ai.providers import maya_lifecycle

    monkeypatch.setenv("STRATA_DATA_DIR", str(tmp_path))
    ling_dir = tmp_path / "Strata-data" / "models" / "ling-3.2-air"
    ling_dir.mkdir(parents=True)
    (ling_dir / "Ling-3.2-Air-SQ-96.strata.part-01.part").write_bytes(b"a" * 2_000_000)
    (ling_dir / "Ling-3.2-Air-SQ-96.strata.part-01.part.chunks").write_text("1")
    install_env = tmp_path / "aiw-install.env"
    install_env.write_text("FAMILY=ling-3.2-air\nMODEL=SQ-96\nSETUP_ID=ling-3.2-air-SQ-96\n")

    async def no_dl():
        return None

    monkeypatch.setattr(strata_lifecycle, "installer_variant", no_dl)
    monkeypatch.setattr(maya_lifecycle, "installer_variant", no_dl)

    freed = await strata_manager.cleanup_partial("ling-3.2-air-SQ-96")
    assert freed >= 0.0
    assert not ling_dir.exists()
    assert not install_env.exists()
