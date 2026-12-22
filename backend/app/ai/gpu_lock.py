"""Soft GPU lock for long exclusive GPU jobs (LoRA training).

Design (user decision, 2026-07-03): no service stops. Before training we ask
Ollama/ComfyUI to unload their models via their own APIs, then set a Redis
flag that the AI router honours — local GPU inference requests fail fast
with a clear Russian message instead of OOM-ing the training job. Cloud
routes keep working. The flag carries a TTL and the training task refreshes
it, so a crashed trainer can never wedge the whole AI stack.

The lock is EXCLUSIVE (SET NX): two approved runs must never both believe
they own the card — a second trainer container OOMs the first (confirmed
live before the redelivery guard existed). ``refresh``/``release`` verify
ownership so a finishing run cannot drop or extend a lock that a different
run now holds.
"""

from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
from typing import Any

import structlog

from app.config import settings

logger = structlog.get_logger()

_LAST_LLM_UNLOAD_MONO: float = 0.0
_LLM_UNLOAD_DEBOUNCE_S: float = 2.5

GPU_LOCK_KEY = "gpu:training_lock"
GPU_LOCK_TTL_S = 15 * 60  # refreshed by the training task every few minutes

LOCK_MESSAGE = (
    "Локальный GPU занят обучением LoRA (см. Студия → Обучение LoRA). "
    "Локальные модели временно недоступны; облачные маршруты работают."
)


def _redis():
    import redis

    return redis.Redis.from_url(settings.redis_url)


def _value(run_id: str) -> bytes:
    return json.dumps({"run_id": run_id}).encode()


def _lock_key(device_id: int = 0) -> str:
    if device_id < 0:
        raise ValueError(f"Invalid GPU device_id: {device_id}")
    return GPU_LOCK_KEY if device_id == 0 else f"{GPU_LOCK_KEY}:gpu{device_id}"


def acquire(run_id: str, device_id: int = 0) -> bool:
    """Try to take the lock. True = we own it (idempotent for the same
    run_id: re-acquiring our own lock refreshes it and succeeds)."""
    r = _redis()
    key = _lock_key(device_id)
    if r.set(key, _value(run_id), ex=GPU_LOCK_TTL_S, nx=True):
        logger.info("gpu_lock_acquired", run_id=run_id, device_id=device_id)
        return True
    holder_ = holder() if device_id == 0 else holder(device_id=device_id)
    if holder_ and holder_.get("run_id") == run_id:
        if device_id == 0:
            refresh(run_id)
        else:
            refresh(run_id, device_id=device_id)
        return True
    logger.info("gpu_lock_busy", run_id=run_id, device_id=device_id, holder=holder_)
    return False


def refresh(run_id: str, device_id: int = 0) -> bool:
    """Extend the TTL — only if this run still holds the lock. GET+compare
    (not atomic, but the race window is harmless: a competing holder can only
    exist after a full TTL lapse, and the serialized lora queue means there
    is normally only one writer)."""
    key = _lock_key(device_id)
    try:
        cur = holder() if device_id == 0 else holder(device_id=device_id)
        if (cur or {}).get("run_id") == run_id:
            _redis().expire(key, GPU_LOCK_TTL_S)
            return True
    except Exception:  # noqa: BLE001 — Redis hiccup; next refresh retries
        pass
    return False


def release(run_id: str, device_id: int = 0) -> None:
    """Drop the lock — only if this run holds it (a stale finisher must not
    release the lock a newer run now owns)."""
    key = _lock_key(device_id)
    released = False
    try:
        cur = holder() if device_id == 0 else holder(device_id=device_id)
        if (cur or {}).get("run_id") == run_id:
            _redis().delete(key)
            released = True
    except Exception:  # noqa: BLE001
        pass
    logger.info("gpu_lock_released", run_id=run_id, device_id=device_id, released=released)


def holder(device_id: int = 0) -> dict | None:
    raw = _redis().get(_lock_key(device_id))
    if not raw:
        return None
    try:
        return json.loads(raw)
    except Exception:  # noqa: BLE001
        return {"run_id": "unknown"}


def is_locked(device_id: int = 0) -> bool:
    cur = holder() if device_id == 0 else holder(device_id=device_id)
    return cur is not None


def run_heartbeat_key(run_id: str) -> str:
    """Supervisor liveness for a training run (see tasks/lora_training.py)."""
    return f"lora:run_heartbeat:{run_id}"


def dataset_heartbeat_key(dataset_id: str) -> str:
    """Liveness of a dataset-preparation task (same watchdog idea)."""
    return f"lora:ds_heartbeat:{dataset_id}"


def stop_key(run_id: str) -> str:
    """Redis flag asking the training supervisor to stop the container.

    The DB ``stopping`` status is only noticed while trainer logs flow; this
    flag is polled by the supervisor's refresher thread (fires every 60s
    regardless of log activity), so a stop lands within a minute even during
    silent phases like model quantization."""
    return f"lora:stop:{run_id}"


def request_stop(run_id: str) -> None:
    _redis().set(stop_key(run_id), "1", ex=48 * 3600)


def stop_requested(run_id: str) -> bool:
    try:
        return _redis().get(stop_key(run_id)) is not None
    except Exception:  # noqa: BLE001
        return False


def clear_stop(run_id: str) -> None:
    try:
        _redis().delete(stop_key(run_id))
    except Exception:  # noqa: BLE001
        pass


def _gpu_ollama_urls() -> list[str]:
    """Return deduplicated GPU Ollama base URLs (default + GPU-bound registry nodes)."""
    urls: list[str] = []
    seen: set[str] = set()

    def _add(raw: str | None) -> None:
        cleaned = (raw or "").strip().rstrip("/")
        if cleaned and cleaned.lower() not in seen:
            seen.add(cleaned.lower())
            urls.append(cleaned)

    _add(settings.ollama_url)
    try:
        from app.ai import gpu_runtime, provider_registry
        from app.ai.schemas import ProviderKind

        for inst in provider_registry.list_instances(ProviderKind.OLLAMA):
            if not getattr(inst, "enabled", True):
                continue
            extra = getattr(inst, "extra", None) or {}
            if "gpu_device" in extra:
                if getattr(inst, "gpu_device_id", None) is not None:
                    _add(inst.base_url)
            elif gpu_runtime.is_gpu_ollama(inst.base_url):
                _add(inst.base_url)
    except Exception:  # noqa: BLE001 — fallback to settings.ollama_url only
        pass
    return urls


def unload_ollama() -> int:
    """Politely evict all resident GPU Ollama models from VRAM (keep_alive=0).
    Best-effort — the server stays up, only weights leave the GPU; they
    reload on the next inference request. Returns how many were unloaded.

    Used both before LoRA training AND before every ComfyUI diffusion run:
    Ollama and ComfyUI share the one card, and a resident 20GB LLM leaves no
    room for the diffusion model → OOM (confirmed live 2026-07-05)."""
    n = 0
    for ollama in _gpu_ollama_urls():
        try:
            loaded = json.loads(urllib.request.urlopen(f"{ollama}/api/ps", timeout=15).read()).get(
                "models", []
            )
            for m in loaded:
                body = json.dumps({"model": m["name"], "keep_alive": 0}).encode()
                req = urllib.request.Request(
                    f"{ollama}/api/generate",
                    data=body,
                    headers={"Content-Type": "application/json"},
                )
                urllib.request.urlopen(req, timeout=60).read()
                logger.info("gpu_unloaded_ollama_model", model=m["name"], url=ollama)
                n += 1
        except Exception as exc:  # noqa: BLE001
            logger.warning("gpu_ollama_unload_failed", url=ollama, error=str(exc)[:120])
    return n


def _strata_api_key() -> str:
    key = (settings.strata_api_key or "").strip()
    if key:
        return key
    try:
        from app.ai import provider_registry
        from app.ai.schemas import ProviderKind

        inst = provider_registry.select_instance(ProviderKind.STRATA)
        return str(getattr(inst, "api_key", "") or "").strip()
    except Exception:  # noqa: BLE001
        return ""


def unload_strata(*, wait_busy_s: float = 15.0) -> bool:
    """Ask a loaded Strata to unload now (its own POST /v1/unload).

    The container stays up and loads again on the next request, like an
    Ollama model with keep_alive=0. On HTTP 409 (a request is currently
    finishing), polls briefly up to ``wait_busy_s`` before giving up.
    Best-effort; False when nothing was unloaded.
    """
    if not settings.strata_url:
        return False
    base = settings.strata_url.rstrip("/").removesuffix("/v1")
    headers = {"Content-Type": "application/json"}
    api_key = _strata_api_key()
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    try:
        health = json.loads(urllib.request.urlopen(f"{base}/health", timeout=3).read())
        if not health.get("loaded"):
            return False
    except Exception as exc:  # noqa: BLE001 — not running or unreachable
        logger.info("gpu_strata_unload_skipped", reason=str(exc)[:120])
        return False

    deadline = time.monotonic() + max(0.0, float(wait_busy_s))
    while True:
        try:
            req = urllib.request.Request(f"{base}/v1/unload", data=b"{}", headers=headers)
            urllib.request.urlopen(req, timeout=30).read()
            logger.info("gpu_unloaded_strata")
            return True
        except urllib.error.HTTPError as exc:
            if exc.code == 409 and time.monotonic() + 1.0 <= deadline:
                time.sleep(1.0)
                try:
                    health = json.loads(urllib.request.urlopen(f"{base}/health", timeout=3).read())
                    if not health.get("loaded"):
                        logger.info("gpu_unloaded_strata")
                        return True
                except Exception:  # noqa: BLE001
                    pass
                continue
            logger.info("gpu_strata_unload_skipped", reason=f"HTTP {exc.code}")
            return False
        except Exception as exc:  # noqa: BLE001
            logger.info("gpu_strata_unload_skipped", reason=str(exc)[:120])
            return False


def unload_maya(*, wait_busy_s: float = 15.0) -> bool:
    """Ask a loaded Project Maya server to unload weights (POST /models/unload).

    The container stays up and reloads on the next inference request. On HTTP 409
    (a request is currently running), polls briefly up to ``wait_busy_s``.
    """
    maya_url = (getattr(settings, "maya_url", "") or "").strip()
    if not maya_url:
        return False
    base = maya_url.rstrip("/").removesuffix("/v1")
    headers = {"Content-Type": "application/json"}
    api_key = _strata_api_key()
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    try:
        health = json.loads(urllib.request.urlopen(f"{base}/health", timeout=2).read())
        if health.get("unloaded") is True:
            return False
    except Exception as exc:  # noqa: BLE001 — not running or unreachable
        logger.debug("gpu_maya_unload_skipped", reason=str(exc)[:120])
        return False

    deadline = time.monotonic() + max(0.0, float(wait_busy_s))
    while True:
        try:
            req = urllib.request.Request(f"{base}/models/unload", data=b"{}", headers=headers)
            urllib.request.urlopen(req, timeout=30).read()
            logger.info("gpu_unloaded_maya")
            return True
        except urllib.error.HTTPError as exc:
            if exc.code == 409 and time.monotonic() + 1.0 <= deadline:
                time.sleep(1.0)
                try:
                    health = json.loads(urllib.request.urlopen(f"{base}/health", timeout=2).read())
                    if health.get("unloaded") is True:
                        logger.info("gpu_unloaded_maya")
                        return True
                except Exception:  # noqa: BLE001
                    pass
                continue
            logger.info("gpu_maya_unload_skipped", reason=f"HTTP {exc.code}")
            return False
        except Exception as exc:  # noqa: BLE001
            logger.info("gpu_maya_unload_skipped", reason=str(exc)[:120])
            return False


def unload_seppia(*, wait_busy_s: float = 15.0) -> bool:
    """Ask a loaded Seppia server to unload weights (POST /admin/models/unload).

    The container stays up and automatically reloads on the next inference request
    via ModelRouter::acquire. On HTTP 409 (request in flight), polls up to
    ``wait_busy_s``. Best-effort; returns False when nothing was unloaded.
    """
    seppia_url = (getattr(settings, "seppia_url", "") or "").strip()
    if not seppia_url:
        return False
    base = seppia_url.rstrip("/").removesuffix("/v1")
    headers = {"Content-Type": "application/json"}
    api_key = _strata_api_key()
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
        headers["X-Admin-Key"] = api_key
    try:
        health = json.loads(urllib.request.urlopen(f"{base}/health", timeout=2).read())
        if health.get("ready") is False:
            return False
    except Exception as exc:  # noqa: BLE001 — not running or unreachable
        logger.debug("gpu_seppia_unload_skipped", reason=str(exc)[:120])
        return False

    deadline = time.monotonic() + max(0.0, float(wait_busy_s))
    while True:
        try:
            req = urllib.request.Request(f"{base}/admin/models/unload", data=b"{}", headers=headers)
            urllib.request.urlopen(req, timeout=30).read()
            logger.info("gpu_unloaded_seppia")
            return True
        except urllib.error.HTTPError as exc:
            if exc.code == 409 and time.monotonic() + 1.0 <= deadline:
                time.sleep(1.0)
                try:
                    health = json.loads(urllib.request.urlopen(f"{base}/health", timeout=2).read())
                    if health.get("ready") is False:
                        logger.info("gpu_unloaded_seppia")
                        return True
                except Exception:  # noqa: BLE001
                    pass
                continue
            logger.info("gpu_seppia_unload_skipped", reason=f"HTTP {exc.code}")
            return False
        except Exception as exc:  # noqa: BLE001
            logger.info("gpu_seppia_unload_skipped", reason=str(exc)[:120])
            return False


def _docker_uds_path() -> str | None:
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return None
    return "/var/run/docker.sock"


def unload_container_llm_servers() -> list[str]:
    """Stop running container-pinned LLM servers (llama-server, vllm-server) to free VRAM.

    AIRouter automatically starts them on demand via ``server_lifecycle.ensure_running``
    on the next LLM call. Best-effort; returns the list of stopped compose services.
    """
    uds = _docker_uds_path()
    if not uds:
        return []
    try:
        from app.utils.docker_http import docker_socket_available, docker_sync_client

        if not docker_socket_available(uds):
            return []
        services = (
            os.environ.get("LLAMACPP_SERVICE_NAME", "llama-server"),
            os.environ.get("VLLM_SERVICE_NAME", "vllm-server"),
        )
        stopped: list[str] = []
        with docker_sync_client(timeout=15.0, default_sock=uds) as client:
            for svc in services:
                filters = json.dumps(
                    {"label": [f"com.docker.compose.service={svc}"], "status": ["running"]}
                )
                r = client.get("/containers/json", params={"filters": filters})
                if r.status_code != 200:
                    continue
                for container in r.json() or []:
                    cid = container.get("Id")
                    if not cid:
                        continue
                    sr = client.post(f"/containers/{cid}/stop", params={"t": "10"})
                    if sr.status_code in (204, 304):
                        stopped.append(svc)
                        logger.info("gpu_stopped_llm_container", service=svc)
        return stopped
    except Exception as exc:  # noqa: BLE001
        logger.debug("gpu_container_llm_unload_skipped", reason=str(exc)[:120])
        return []


def unload_llm_servers(*, force_check: bool = False) -> dict[str, Any]:
    """Evict resident weights from all local GPU LLM servers (GPU-Ollama, Strata,
    Project Maya, llama.cpp, vLLM) before a ComfyUI run so VRAM is freed immediately."""
    global _LAST_LLM_UNLOAD_MONO
    now = time.monotonic()
    if (
        not force_check
        and not os.environ.get("PYTEST_CURRENT_TEST")
        and _LAST_LLM_UNLOAD_MONO > 0.0
        and (now - _LAST_LLM_UNLOAD_MONO) < _LLM_UNLOAD_DEBOUNCE_S
    ):
        return {
            "ollama_unloaded": 0,
            "strata_unloaded": False,
            "maya_unloaded": False,
            "seppia_unloaded": False,
            "containers_stopped": [],
            "debounced": True,
        }
    ollama_n = unload_ollama()
    strata_ok = unload_strata()
    maya_ok = unload_maya()
    seppia_ok = unload_seppia()
    stopped = unload_container_llm_servers()
    _LAST_LLM_UNLOAD_MONO = time.monotonic()
    return {
        "ollama_unloaded": ollama_n,
        "strata_unloaded": strata_ok,
        "maya_unloaded": maya_ok,
        "seppia_unloaded": seppia_ok,
        "containers_stopped": stopped,
    }


def unload_comfyui() -> None:
    """Ask ComfyUI to free its model memory (/free). Used before LoRA
    training; NOT before a ComfyUI run (we are about to use it)."""
    try:
        comfy = settings.comfyui_url.rstrip("/")
        req = urllib.request.Request(
            f"{comfy}/free",
            data=json.dumps({"unload_models": True, "free_memory": True}).encode(),
            headers={"Content-Type": "application/json"},
        )
        urllib.request.urlopen(req, timeout=30).read()
        logger.info("gpu_comfyui_freed")
    except Exception as exc:  # noqa: BLE001
        logger.warning("gpu_comfyui_free_failed", error=str(exc)[:120])


def unload_gpu_consumers() -> None:
    """Evict Ollama, Strata and ComfyUI weights from VRAM (before LoRA
    training, which needs the whole card)."""
    unload_llm_servers()
    unload_comfyui()
