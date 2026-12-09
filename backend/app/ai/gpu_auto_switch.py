"""Automatic GPU hot-switching with KV-slot save/restore for precision slots.

When the primary chat employee runs on a fast resident model (e.g.
``qwen4-35b-a3b`` on Strata) while a designated precision slot (drawing VLM or
engineering verification) is assigned to a stronger local model — either
another downloaded Strata variant (e.g. ``ling-3.2-air-SQ-96``) or another
local GPU engine (GPU-Ollama, llama.cpp, vLLM) — this module:

1. Acquires an exclusive Redis lock (``gpu:auto_switch_lock``) with a
   background TTL heartbeat so concurrent precision calls serialize cleanly.
2. Waits for any in-flight Strata generation to finish.
3. Saves the resident engine's KV-cache slot to disk (``POST /slots/0?action=save``
   on Strata / llama-server, best-effort).
4. Switches GPU ownership / model to the target precision model WITHOUT
   mutating ``task_routing`` or UI slot assignments.
5. Yields control so the focused precision request runs against the stronger
   model.
6. In ``finally:``, unconditionally restores the previous engine and model,
   re-loads it into VRAM, restores its saved KV-cache slot from disk
   (``POST /slots/0?action=restore``) and deletes the temporary slot file.

Scope is intentionally restricted to ``PRECISION_AUTO_SWITCH_SLOTS`` and
``PRECISION_AUTO_SWITCH_TASKS``; ordinary ``gpu_runtime.check_call()`` callers
retain their fast-fail contract.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import time
import uuid
from collections.abc import AsyncIterator
from contextvars import ContextVar
from pathlib import Path
from typing import Any

import httpx
import structlog

from app.ai import gpu_lock, gpu_runtime
from app.ai.schemas import AITask, ProviderKind
from app.config import settings

logger = structlog.get_logger()

PRECISION_AUTO_SWITCH_SLOTS: frozenset[str] = frozenset(
    {
        "drawing_vlm",
        "cad_spec_read",
        "cad_text_ocr",
        "cad_spec_draft",
        "engineering_verify",
        "agent_auditor",
    }
)

PRECISION_AUTO_SWITCH_TASKS: frozenset[AITask] = frozenset(
    {
        AITask.DRAWING_ANALYSIS_VLM,
        AITask.DRAWING_ANALYSIS,
        AITask.CAD_SPEC_READ,
        AITask.CAD_TEXT_OCR,
        AITask.CAD_SPEC_DRAFT,
        AITask.CAD_DRAWING_GRAPH_READ,
        AITask.CAD_DRAWING_GRAPH_LAYOUT,
        AITask.CAD_DRAWING_GRAPH_FRAGMENT_READ,
        AITask.CAD_DRAWING_GRAPH_EVIDENCE_VERIFY,
        AITask.ENGINEERING_REASONING,
    }
)

AUTO_SWITCH_LOCK_KEY = "gpu:auto_switch_lock"
AUTO_SWITCH_LOCK_TTL_S = 600
_LOCK_WAIT_TIMEOUT_S = 300.0
_LOCK_HEARTBEAT_S = 30.0
_BUSY_WAIT_TIMEOUT_S = 90.0
_STRATA_READY_TIMEOUT_S = 180.0

_LOCAL_GPU_PROVIDERS = frozenset({"strata", "ollama", "llamacpp", "vllm"})

# Re-entrancy guard: avoids nested switch attempts within the same coroutine task.
_ACTIVE_SWITCH_TARGET: ContextVar[tuple[str, str | None] | None] = ContextVar(
    "gpu_auto_switch_active_target", default=None
)

_RELEASE_LOCK_LUA = """
if redis.call('get', KEYS[1]) == ARGV[1] then
    return redis.call('del', KEYS[1])
else
    return 0
end
"""


def _norm(value: str | None) -> str:
    return (value or "").strip().lower()


def strata_model_matches(
    requested: str | None,
    desired_id: str | None,
    served: str | None,
) -> bool:
    """True when ``requested`` refers to the model Strata is already configured/serving."""
    req = _norm(requested)
    if not req:
        return True
    srv = _norm(served)
    des = _norm(desired_id)
    if srv and (req == srv or srv.startswith(f"{req.rstrip('-')}-")):
        return True
    if des and (req == des or des.startswith(f"{req.rstrip('-')}-")):
        return True
    if desired_id:
        try:
            from app.ai.providers import strata_manager

            meta = strata_manager.QUANTS.get(desired_id) or {}
            fam = _norm(meta.get("family"))
            if fam and req == fam:
                return True
            if _norm(strata_manager.served_name(desired_id)) == req:
                return True
            if _norm(strata_manager.catalog_key(desired_id)) == req:
                return True
        except Exception:  # noqa: BLE001
            pass
    return False


def resolve_strata_installed_variant(provider_model: str | None) -> str | None:
    """Map a Strata family/catalog/variant identifier to an installed quant ID on disk."""
    req = _norm(provider_model)
    if not req:
        return None
    try:
        from app.ai.providers import strata_manager

        installed = list(strata_manager.installed_quants())
        quants = strata_manager.QUANTS
    except Exception as exc:  # noqa: BLE001
        logger.warning("gpu_auto_switch_strata_scan_failed", error=str(exc)[:200])
        return None

    for vid in installed:
        if _norm(vid) == req:
            return vid
    for vid in installed:
        try:
            if _norm(strata_manager.catalog_key(vid)) == req:
                return vid
        except Exception:  # noqa: BLE001
            pass
    for vid in installed:
        meta = quants.get(vid) or {}
        if _norm(meta.get("family")) == req:
            return vid
        try:
            if _norm(strata_manager.served_name(vid)) == req:
                return vid
        except Exception:  # noqa: BLE001
            pass
        if _norm(vid).startswith(f"{req.rstrip('-')}-"):
            return vid
    return None


def _strata_endpoint() -> tuple[str, dict[str, str]]:
    """Return ``(base_url_without_v1, headers)`` for Strata control endpoints."""
    base = (settings.strata_url or "http://strata:8080").rstrip("/").removesuffix("/v1")
    api_key = settings.strata_api_key or ""
    try:
        from app.ai.provider_registry import select_instance

        inst = select_instance(ProviderKind.STRATA)
        if inst.base_url:
            base = str(inst.base_url).rstrip("/").removesuffix("/v1")
        if inst.api_key:
            api_key = str(inst.api_key)
    except Exception:  # noqa: BLE001
        pass
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    return base, headers


def _llamacpp_base_url() -> str:
    return (settings.llamacpp_url or "http://llama-server:8080").rstrip("/").removesuffix("/v1")


def _vllm_base_url() -> str:
    return (
        (
            os.environ.get("VLLM_URL")
            or getattr(settings, "vllm_url", "")
            or "http://vllm-server:8000"
        )
        .rstrip("/")
        .removesuffix("/v1")
    )


def needs_switch(
    target_provider: str,
    target_model: str | None,
    base_url: str | None = None,
) -> bool:
    """Fast synchronous check: does calling ``(target_provider, target_model)`` require a GPU switch?"""
    prov = _norm(target_provider)
    if prov not in _LOCAL_GPU_PROVIDERS:
        return False
    if prov == "ollama" and not gpu_runtime.is_gpu_ollama(base_url):
        return False

    owner = gpu_runtime.current_owner()
    if owner is None:
        return False

    if prov == "strata":
        if owner != gpu_runtime.STRATA:
            return True
        desired_id = None
        try:
            from app.ai.providers import strata_manager

            desired = strata_manager.read_desired()
            if desired.get("known"):
                desired_id = desired.get("id")
        except Exception:  # noqa: BLE001
            pass
        return not strata_model_matches(target_model, desired_id, gpu_runtime.strata_model())

    if prov == "ollama":
        return owner != gpu_runtime.OLLAMA

    # llamacpp / vllm: if Strata owns the card, definitely needs switch;
    # otherwise check whether the target server is already serving target_model.
    if owner == gpu_runtime.STRATA:
        return True
    try:
        url = _llamacpp_base_url() if prov == "llamacpp" else _vllm_base_url()
        resp = httpx.get(f"{url}/v1/models", timeout=2.0)
        if resp.status_code == 200:
            names = {_norm(m.get("id")) for m in (resp.json().get("data") or [])}
            req = _norm(target_model)
            if not req or req in names or any(req in n for n in names if n):
                return False
    except Exception:  # noqa: BLE001
        pass
    return True


async def _find_service_container(service_name: str) -> dict[str, Any] | None:
    from app.utils.docker_http import docker_async_client, docker_socket_available

    if not docker_socket_available():
        return None
    filters = json.dumps({"label": [f"com.docker.compose.service={service_name}"]})
    try:
        async with docker_async_client(timeout=10.0) as client:
            r = await client.get("/containers/json", params={"all": "true", "filters": filters})
            if r.status_code != 200:
                return None
            items = r.json() or []
            return items[0] if items else None
    except Exception as exc:  # noqa: BLE001
        logger.debug(
            "gpu_auto_switch_container_lookup_failed", service=service_name, error=str(exc)[:120]
        )
        return None


async def _is_container_running(service_name: str) -> bool:
    c = await _find_service_container(service_name)
    return bool(c and c.get("State") == "running")


async def _stop_container_if_running(service_name: str, timeout_s: int = 10) -> bool:
    from app.utils.docker_http import docker_async_client

    c = await _find_service_container(service_name)
    if not c or c.get("State") != "running":
        return False
    try:
        async with docker_async_client(timeout=float(timeout_s + 15)) as client:
            r = await client.post(f"/containers/{c['Id']}/stop", params={"t": str(timeout_s)})
            return r.status_code in (200, 204, 304)
    except Exception as exc:  # noqa: BLE001
        logger.warning("gpu_auto_switch_stop_failed", service=service_name, error=str(exc)[:160])
        return False


async def _strata_slot_action(action: str, filename: str) -> bool:
    """Save or restore Strata's slot-0 KV-cache file (best-effort, non-fatal)."""
    base, headers = _strata_endpoint()
    try:
        async with httpx.AsyncClient(timeout=45.0) as client:
            resp = await client.post(
                f"{base}/slots/0",
                params={"action": action},
                headers=headers,
                json={"filename": filename},
            )
            if resp.status_code == 200:
                logger.info(
                    f"strata_slot_{action}d",
                    filename=filename,
                    details=resp.json() if resp.content else {},
                )
                ok = True
            else:
                logger.info(
                    "strata_slot_skipped",
                    action=action,
                    status=resp.status_code,
                    body=resp.text[:200],
                )
                ok = False
    except Exception as exc:  # noqa: BLE001
        logger.info("strata_slot_skipped", action=action, error=str(exc)[:160])
        ok = False

    if action == "restore":
        try:
            from app.ai.providers import strata_manager

            (strata_manager.data_dir() / "slot-cache" / filename).unlink(missing_ok=True)
        except Exception:  # noqa: BLE001
            pass
    return ok


async def _llamacpp_slot_action(action: str, filename: str) -> bool:
    """Save or restore llama-server's slot-0 KV-cache file (best-effort, non-fatal)."""
    base = _llamacpp_base_url()
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            resp = await client.post(
                f"{base}/slots/0",
                params={"action": action},
                json={"filename": filename},
            )
            ok = resp.status_code == 200
            logger.info(
                f"llamacpp_slot_{action}",
                ok=ok,
                status=resp.status_code,
                filename=filename,
            )
    except Exception as exc:  # noqa: BLE001
        logger.info("llamacpp_slot_skipped", action=action, error=str(exc)[:160])
        ok = False

    if action == "restore":
        try:
            (Path("/llamacpp-models/.slot-cache") / filename).unlink(missing_ok=True)
        except Exception:  # noqa: BLE001
            pass
    return ok


async def _wait_strata_ready_and_load(timeout_s: float = _STRATA_READY_TIMEOUT_S) -> None:
    """Wait for Strata /health to report ok, then warm-load the model via POST /load."""
    base, headers = _strata_endpoint()
    deadline = time.monotonic() + timeout_s
    async with httpx.AsyncClient(timeout=30.0) as client:
        while time.monotonic() < deadline:
            try:
                r = await client.get(f"{base}/health", timeout=5.0)
                if r.status_code == 200 and (r.json() or {}).get("status") == "ok":
                    break
            except Exception:  # noqa: BLE001
                pass
            await asyncio.sleep(1.0)
        else:
            raise RuntimeError(f"Strata did not become healthy within {timeout_s:.0f}s")

        # Pre-load the model into VRAM so /slots/0?action=restore and the next call are warm.
        try:
            remaining = max(15.0, deadline - time.monotonic())
            await client.post(f"{base}/load", headers=headers, json={}, timeout=remaining)
        except Exception as exc:  # noqa: BLE001
            logger.debug("strata_preload_skipped", error=str(exc)[:160])


def _strata_load_settings(
    vid: str,
    *,
    preferred_context: int | None = None,
    preferred_vision: bool | None = None,
) -> tuple[int, bool]:
    """Choose safe (context, vision) for activating a Strata variant.

    - When restoring the resident model (``preferred_context`` given), preserve
      its exact context (e.g. 262144 for ``qwen4-35b-a3b``).
    - When temporarily auto-switching to a precision CAD/OCR model (``preferred_context``
      is None), cap context to <= 32768 so vision engines like ``strata-ling32``
      never inherit a 256K chat context and run out of VRAM during ``cudaMalloc (picture rows)``.
    """
    from app.ai.providers import strata_manager

    desired = strata_manager.read_desired()
    installed = strata_manager.installed_settings(vid)
    choices = strata_manager.context_choices(vid)

    if preferred_context is not None and preferred_context in choices:
        ctx = int(preferred_context)
    elif installed["context"] in choices and int(installed["context"]) <= 32768:
        ctx = int(installed["context"])
    elif 32768 in choices:
        ctx = 32768
    elif choices:
        ctx = int(choices[0])
    else:
        ctx = min(int(desired["context"] or strata_manager.DEFAULT_CONTEXT), 32768)

    if preferred_vision is not None:
        vis = bool(preferred_vision)
    elif installed["vision"] is not None:
        vis = bool(installed["vision"])
    else:
        vis = bool(desired["vision"])
    return ctx, vis


async def _activate_strata_variant(
    vid: str,
    *,
    was_running: bool,
    preferred_context: int | None = None,
    preferred_vision: bool | None = None,
) -> None:
    """Write desired variant (without touching task_routing!) and start/restart Strata."""
    from app.ai.providers import strata_manager

    ctx, vis = _strata_load_settings(
        vid,
        preferred_context=preferred_context,
        preferred_vision=preferred_vision,
    )
    plan = strata_manager.ram_plan(vid, ctx)
    setup = strata_manager.ram_setup_needed(vid, plan)
    strata_manager.write_desired(model=vid, context=ctx, vision=vis, reinstall=setup, ram=plan)
    if was_running:
        restarted = await strata_manager.restart_if_running()
        if not restarted:
            await strata_manager.start_strata()
    else:
        await strata_manager.start_strata()
    await _wait_strata_ready_and_load()


def _acquire_redis_lock(token: str) -> bool:
    from app.utils.redis_client import get_sync_redis

    return bool(
        get_sync_redis().set(AUTO_SWITCH_LOCK_KEY, token, ex=AUTO_SWITCH_LOCK_TTL_S, nx=True)
    )


def _refresh_redis_lock(token: str) -> None:
    from app.utils.redis_client import get_sync_redis

    r = get_sync_redis()
    cur = r.get(AUTO_SWITCH_LOCK_KEY)
    cur_s = cur.decode() if isinstance(cur, bytes) else cur
    if cur_s == token:
        r.expire(AUTO_SWITCH_LOCK_KEY, AUTO_SWITCH_LOCK_TTL_S)


def _release_redis_lock(token: str) -> None:
    try:
        from app.utils.redis_client import get_sync_redis

        get_sync_redis().eval(_RELEASE_LOCK_LUA, 1, AUTO_SWITCH_LOCK_KEY, token)
    except Exception as exc:  # noqa: BLE001
        logger.warning("gpu_auto_switch_lock_release_failed", error=str(exc)[:160])


async def _wait_for_lock(token: str, timeout_s: float = _LOCK_WAIT_TIMEOUT_S) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if _acquire_redis_lock(token):
            return
        await asyncio.sleep(1.0)
    raise RuntimeError(
        "GPU занят другим автоматическим переключением модели — истекло время ожидания."
    )


async def wait_for_active_switch(timeout_s: float = 180.0) -> bool:
    """Wait until an in-flight precision GPU auto-switch releases its Redis lock.

    Returns True if a switch was active and cleared, False if no switch was
    active or Redis was unreadable / timed out.
    """
    try:
        from app.utils.redis_client import get_sync_redis

        r = get_sync_redis()
        if not r.get(AUTO_SWITCH_LOCK_KEY):
            return False
    except Exception:  # noqa: BLE001
        return False

    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        await asyncio.sleep(1.0)
        try:
            if not r.get(AUTO_SWITCH_LOCK_KEY):
                return True
        except Exception:  # noqa: BLE001
            return False
    logger.warning("gpu_auto_switch_wait_timed_out", timeout_s=timeout_s)
    return False


async def _heartbeat_loop(token: str) -> None:
    while True:
        await asyncio.sleep(_LOCK_HEARTBEAT_S)
        try:
            _refresh_redis_lock(token)
        except Exception:  # noqa: BLE001
            pass


@contextlib.asynccontextmanager
async def precision_gpu_session(
    target_provider: str,
    target_model: str | None,
    *,
    base_url: str | None = None,
    reason: str = "",
) -> AsyncIterator[bool]:
    """Ensure ``(target_provider, target_model)`` is loaded on GPU, then restore previous state.

    Yields ``True`` if a GPU switch actually occurred, ``False`` if it was a no-op.
    """
    prov = _norm(target_provider)
    active = _ACTIVE_SWITCH_TARGET.get()
    if active is not None and active == (prov, _norm(target_model) or None):
        yield False
        return

    if not needs_switch(prov, target_model, base_url):
        if prov == "strata":
            # Strata may already be the configured owner/model while its weights
            # were temporarily evicted by ComfyUI (e.g. Unlimited-SVG / SeedVR2),
            # or while the container itself exited after a crash/restart.
            try:
                base, _headers = _strata_endpoint()
                async with httpx.AsyncClient(timeout=5.0) as client:
                    hr = await client.get(f"{base}/health")
                    if hr.status_code == 200 and not (hr.json() or {}).get("loaded", True):
                        await _wait_strata_ready_and_load()
            except Exception as exc:  # noqa: BLE001
                logger.debug("gpu_auto_switch_strata_warm_check_skipped", error=str(exc)[:160])
                from app.ai.providers import strata_manager
                from app.utils.docker_http import docker_socket_available

                if (
                    docker_socket_available()
                    and not gpu_lock.is_locked()
                    and not await strata_manager.is_server_running()
                ):
                    lock_token = f"recover:{uuid.uuid4().hex}"
                    await _wait_for_lock(lock_token)
                    try:
                        if not await strata_manager.is_server_running():
                            logger.warning(
                                "gpu_auto_switch_strata_recovering_stopped_container",
                                target=target_model,
                            )
                            await strata_manager.start_strata()
                            await _wait_strata_ready_and_load()
                    finally:
                        _release_redis_lock(lock_token)
        cv_noop = _ACTIVE_SWITCH_TARGET.set((prov, _norm(target_model) or None))
        try:
            yield False
        finally:
            _ACTIVE_SWITCH_TARGET.reset(cv_noop)
        return

    if gpu_lock.is_locked():
        raise RuntimeError(gpu_lock.LOCK_MESSAGE)

    # Pre-flight validation BEFORE acquiring lock or touching the resident model.
    target_vid: str | None = None
    if prov == "strata":
        target_vid = resolve_strata_installed_variant(target_model)
        if target_vid is None:
            raise gpu_runtime.GpuRuntimeUnavailable(
                f"Модель Strata '{target_model}' не установлена на диске — "
                "скачайте её в «Модели → Провайдеры»."
            )

    lock_token = f"autoswitch:{uuid.uuid4().hex}"
    await _wait_for_lock(lock_token)
    hb_task = asyncio.create_task(_heartbeat_loop(lock_token))
    cv_token = None

    must_restore = False
    prev_owner = gpu_runtime.current_owner() or gpu_runtime.OLLAMA
    prev_desired: dict[str, Any] = {}
    prev_strata_running = False
    prev_llama_running = False
    prev_vllm_running = False
    strata_svc_name = os.environ.get("STRATA_SERVICE_NAME", "strata")
    slot_saved: tuple[str, str] | None = None

    llama_svc = os.environ.get("LLAMACPP_SERVICE_NAME", "llama-server")
    vllm_svc = os.environ.get("VLLM_SERVICE_NAME", "vllm-server")

    try:
        from app.ai.providers import strata_manager

        # Re-check after acquiring lock in case another call already aligned the GPU.
        if not needs_switch(prov, target_model, base_url):
            yield False
            return

        # Wait politely for any in-flight Strata inference to finish cleanly.
        if prev_owner == gpu_runtime.STRATA:
            busy_deadline = time.monotonic() + _BUSY_WAIT_TIMEOUT_S
            while time.monotonic() < busy_deadline:
                try:
                    if not await strata_manager.busy():
                        break
                except Exception:  # noqa: BLE001
                    break
                await asyncio.sleep(1.0)

        t_switch = time.monotonic()
        prev_owner = gpu_runtime.current_owner() or gpu_runtime.OLLAMA
        prev_desired = strata_manager.read_desired()
        strata_svc = getattr(strata_manager, "service_name", None)
        strata_svc_name = (
            strata_svc()
            if callable(strata_svc)
            else os.environ.get("STRATA_SERVICE_NAME", "strata")
        )
        prev_strata_running = await _is_container_running(strata_svc_name)
        prev_llama_running = await _is_container_running(llama_svc)
        prev_vllm_running = await _is_container_running(vllm_svc)

        # Save KV-cache slot of the outgoing primary model (best-effort).
        slot_fname = f"autoswitch_{uuid.uuid4().hex[:12]}.bin"
        if prev_owner == gpu_runtime.STRATA and prev_strata_running:
            if await _strata_slot_action("save", slot_fname):
                slot_saved = ("strata", slot_fname)
        elif prev_llama_running:
            if await _llamacpp_slot_action("save", slot_fname):
                slot_saved = ("llamacpp", slot_fname)

        # Mark restoration required BEFORE any container/desired/owner mutation so
        # a mid-activation timeout, exception, or CancelledError never strands
        # Strata on the temporary precision model.
        must_restore = True

        # Switch GPU to target engine/model.
        if prov == "strata":
            assert target_vid is not None
            await _stop_container_if_running(llama_svc)
            await _stop_container_if_running(vllm_svc)
            if prev_owner == gpu_runtime.OLLAMA:
                await asyncio.to_thread(gpu_lock.unload_ollama)
            await _activate_strata_variant(target_vid, was_running=prev_strata_running)
        elif prov == "ollama":
            if prev_strata_running:
                await strata_manager.stop_strata()
            await _stop_container_if_running(llama_svc)
            await _stop_container_if_running(vllm_svc)
            gpu_runtime.set_owner(gpu_runtime.OLLAMA)
        elif prov == "llamacpp":
            from app.ai.providers import llamacpp_manager

            if prev_strata_running:
                await strata_manager.stop_strata()
            await asyncio.to_thread(gpu_lock.unload_ollama)
            await _stop_container_if_running(vllm_svc)
            if target_model:
                await llamacpp_manager.activate_model({"filename": target_model})
            else:
                await llamacpp_manager.ensure_server_running()
        elif prov == "vllm":
            from app.ai.providers import vllm_manager

            if prev_strata_running:
                await strata_manager.stop_strata()
            await asyncio.to_thread(gpu_lock.unload_ollama)
            await _stop_container_if_running(llama_svc)
            if target_model:
                await vllm_manager.ensure_model_active(target_model)
            else:
                await vllm_manager.ensure_server_running()

        switch_ms = int((time.monotonic() - t_switch) * 1000)
        logger.info(
            "gpu_auto_switch_activated",
            from_owner=prev_owner,
            from_model=prev_desired.get("id") if prev_owner == gpu_runtime.STRATA else None,
            to_provider=prov,
            to_model=target_vid or target_model,
            reason=reason,
            slot_saved=bool(slot_saved),
            switch_ms=switch_ms,
        )
        cv_token = _ACTIVE_SWITCH_TARGET.set((prov, _norm(target_model) or None))
        yield True

    finally:
        if cv_token is not None:
            _ACTIVE_SWITCH_TARGET.reset(cv_token)

        async def _restore_previous_gpu_state() -> None:
            t_restore = time.monotonic()
            slot_restored = False
            try:
                from app.ai.providers import strata_manager

                if prev_owner == gpu_runtime.STRATA and prev_desired.get("id"):
                    if prov == "ollama":
                        await asyncio.to_thread(gpu_lock.unload_ollama)
                    elif prov == "llamacpp":
                        await _stop_container_if_running(llama_svc)
                    elif prov == "vllm":
                        await _stop_container_if_running(vllm_svc)

                    prev_id = str(prev_desired["id"])
                    if prev_strata_running:
                        strata_currently_running = await _is_container_running(strata_svc_name)
                        await _activate_strata_variant(
                            prev_id,
                            was_running=strata_currently_running,
                            preferred_context=prev_desired.get("context"),
                            preferred_vision=prev_desired.get("vision"),
                        )
                        if slot_saved and slot_saved[0] == "strata":
                            slot_restored = await _strata_slot_action("restore", slot_saved[1])
                    else:
                        if prov == "strata":
                            await strata_manager.stop_strata()
                        ctx, vis = _strata_load_settings(
                            prev_id,
                            preferred_context=prev_desired.get("context"),
                            preferred_vision=prev_desired.get("vision"),
                        )
                        plan = strata_manager.ram_plan(prev_id, ctx)
                        setup = strata_manager.ram_setup_needed(prev_id, plan)
                        strata_manager.write_desired(
                            model=prev_id, context=ctx, vision=vis, reinstall=setup, ram=plan
                        )
                        gpu_runtime.set_owner(gpu_runtime.STRATA)
                else:
                    if prov == "strata":
                        await strata_manager.stop_strata()
                    elif prov == "llamacpp" and not prev_llama_running:
                        await _stop_container_if_running(llama_svc)
                    elif prov == "vllm" and not prev_vllm_running:
                        await _stop_container_if_running(vllm_svc)

                    gpu_runtime.set_owner(gpu_runtime.OLLAMA)
                    if prev_llama_running:
                        from app.ai.providers import llamacpp_manager

                        await llamacpp_manager.ensure_server_running()
                        if slot_saved and slot_saved[0] == "llamacpp":
                            slot_restored = await _llamacpp_slot_action("restore", slot_saved[1])
                    if prev_vllm_running:
                        from app.ai.providers import vllm_manager

                        await vllm_manager.ensure_server_running()

                restore_ms = int((time.monotonic() - t_restore) * 1000)
                logger.info(
                    "gpu_auto_switch_restored",
                    restored_owner=prev_owner,
                    restored_model=prev_desired.get("id")
                    if prev_owner == gpu_runtime.STRATA
                    else None,
                    slot_restored=slot_restored,
                    restore_ms=restore_ms,
                )
            except Exception as exc:  # noqa: BLE001
                logger.error(
                    "gpu_auto_switch_restore_failed",
                    prev_owner=prev_owner,
                    prev_model=prev_desired.get("id"),
                    error=str(exc)[:300],
                )

        try:
            if must_restore:
                restore_task = asyncio.create_task(_restore_previous_gpu_state())
                try:
                    await asyncio.shield(restore_task)
                except asyncio.CancelledError:
                    with contextlib.suppress(BaseException):
                        await restore_task
                    raise
        finally:
            hb_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await hb_task
            _release_redis_lock(lock_token)


@contextlib.asynccontextmanager
async def precision_task_session(
    task: AITask,
    *,
    reason: str = "",
) -> AsyncIterator[bool]:
    """Hold a single GPU precision session across a multi-call pipeline stage.

    Resolves the primary model assigned to ``task`` and enters
    ``precision_gpu_session`` once so nested ``AIRouter.run`` calls reuse the
    active target via ``_ACTIVE_SWITCH_TARGET`` without thrashing the GPU.
    """
    from app.ai.model_registry import ModelRegistry
    from app.ai.provider_registry import select_instance
    from app.ai.task_routing import get_routing_for

    try:
        routing = get_routing_for(task)
        primary_key = routing.primary
    except Exception:  # noqa: BLE001
        primary_key = None

    if not primary_key:
        yield False
        return

    try:
        registry = ModelRegistry.from_yaml("backend/app/ai/config/model_registry.yaml")
        cap = registry.get_model(primary_key)
    except Exception:  # noqa: BLE001
        yield False
        return

    prov = _norm(cap.provider.value)
    if prov not in _LOCAL_GPU_PROVIDERS:
        yield False
        return

    base_url: str | None = None
    try:
        inst = select_instance(cap.provider)
        base_url = getattr(inst, "base_url", None)
    except Exception:  # noqa: BLE001
        base_url = None

    async with precision_gpu_session(
        prov,
        cap.provider_model,
        base_url=base_url,
        reason=reason or task.value,
    ) as switched:
        yield switched
