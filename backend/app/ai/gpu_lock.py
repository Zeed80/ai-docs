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
import urllib.request

import structlog

from app.config import settings

logger = structlog.get_logger()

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


def unload_ollama() -> int:
    """Politely evict all resident Ollama models from VRAM (keep_alive=0).
    Best-effort — the server stays up, only weights leave the GPU; they
    reload on the next inference request. Returns how many were unloaded.

    Used both before LoRA training AND before every ComfyUI diffusion run:
    Ollama and ComfyUI share the one card, and a resident 20GB LLM leaves no
    room for the diffusion model → OOM (confirmed live 2026-07-05)."""
    ollama = settings.ollama_url.rstrip("/")
    n = 0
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
            logger.info("gpu_unloaded_ollama_model", model=m["name"])
            n += 1
    except Exception as exc:  # noqa: BLE001
        logger.warning("gpu_ollama_unload_failed", error=str(exc)[:120])
    return n


def unload_strata() -> bool:
    """Ask a loaded Strata to unload now (its own POST /v1/unload).

    The container stays up and loads again on the next request, like an
    Ollama model with keep_alive=0. 409 = a request is running: it is left
    alone (cutting an answer off is worse than a slower diffusion run).
    Best-effort; False when nothing was unloaded.
    """
    if not settings.strata_url:
        return False
    base = settings.strata_url.rstrip("/").removesuffix("/v1")
    headers = {"Content-Type": "application/json"}
    if settings.strata_api_key:
        headers["Authorization"] = f"Bearer {settings.strata_api_key}"
    try:
        health = json.loads(urllib.request.urlopen(f"{base}/health", timeout=3).read())
        if not health.get("loaded"):
            return False
        req = urllib.request.Request(f"{base}/v1/unload", data=b"{}", headers=headers)
        urllib.request.urlopen(req, timeout=30).read()
        logger.info("gpu_unloaded_strata")
        return True
    except Exception as exc:  # noqa: BLE001 — not running, busy (409) or unreachable
        logger.info("gpu_strata_unload_skipped", reason=str(exc)[:120])
        return False


def unload_llm_servers() -> None:
    """Evict the LLM servers' weights (Ollama models, Strata) before a
    ComfyUI run: they reload on the next inference request."""
    unload_ollama()
    unload_strata()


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
