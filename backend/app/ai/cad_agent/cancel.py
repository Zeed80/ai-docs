"""Redis cancel flag and single-flight GPU coordination for long-running CAD agent jobs."""

from __future__ import annotations

import uuid
from typing import Any

import structlog

logger = structlog.get_logger(__name__)

_CANCEL_KEY_PREFIX = "cad_agent:cancel:"
_CLAIM_KEY_PREFIX = "cad_agent:claim:"
_GPU_LOCK_KEY = "cad_agent:gpu_lock"
_DEFAULT_TTL_S = 86400


def _redis_client() -> Any:
    import redis

    from app.config import settings

    return redis.Redis.from_url(settings.redis_url, decode_responses=True, socket_timeout=2.0)


def request_cad_agent_cancel(generation_id: str, *, ttl_s: int = _DEFAULT_TTL_S) -> bool:
    """Set the operator cancel flag in Redis for a running/pending CAD agent job."""
    try:
        r = _redis_client()
        r.set(f"{_CANCEL_KEY_PREFIX}{generation_id}", "1", ex=max(60, int(ttl_s)))
        return True
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "cad_agent_cancel_set_failed", generation_id=generation_id, error=str(exc)[:160]
        )
        return False


def is_cad_agent_cancelled(generation_id: str) -> bool:
    """Check whether the operator requested cancellation for ``generation_id``."""
    try:
        r = _redis_client()
        return bool(r.get(f"{_CANCEL_KEY_PREFIX}{generation_id}"))
    except Exception:  # noqa: BLE001
        return False


def clear_cad_agent_cancel(generation_id: str) -> None:
    try:
        r = _redis_client()
        r.delete(f"{_CANCEL_KEY_PREFIX}{generation_id}")
    except Exception as exc:  # noqa: BLE001
        logger.warning("cad_agent_redis_op_failed", op="clear_cancel", error=str(exc)[:160])


def acquire_cad_agent_claim(generation_id: str, *, ttl_s: int = 600) -> str | None:
    """Acquire an exclusive per-generation claim token so duplicate deliveries don't collide."""
    token = uuid.uuid4().hex
    try:
        r = _redis_client()
        ok = r.set(f"{_CLAIM_KEY_PREFIX}{generation_id}", token, nx=True, ex=max(120, int(ttl_s)))
        return token if ok else None
    except Exception:  # noqa: BLE001
        return token


def is_cad_agent_claimed(generation_id: str) -> bool:
    """Return True if an active worker holds the per-generation claim key in Redis.

    Fails safe (returns True) on transient Redis errors so the stalled-run
    watchdog never triggers a duplicate enqueue during a Redis hiccup.
    """
    try:
        r = _redis_client()
        return bool(r.exists(f"{_CLAIM_KEY_PREFIX}{generation_id}"))
    except Exception:  # noqa: BLE001
        return True


def refresh_cad_agent_claim(generation_id: str, token: str, *, ttl_s: int = 600) -> None:
    try:
        r = _redis_client()
        key = f"{_CLAIM_KEY_PREFIX}{generation_id}"
        if r.get(key) == token:
            r.expire(key, max(120, int(ttl_s)))
    except Exception as exc:  # noqa: BLE001
        logger.warning("cad_agent_redis_op_failed", op="refresh_claim", error=str(exc)[:160])


def release_cad_agent_claim(generation_id: str, token: str) -> None:
    try:
        r = _redis_client()
        key = f"{_CLAIM_KEY_PREFIX}{generation_id}"
        if r.get(key) == token:
            r.delete(key)
    except Exception as exc:  # noqa: BLE001
        logger.warning("cad_agent_redis_op_failed", op="release_claim", error=str(exc)[:160])


def acquire_cad_agent_gpu_lock(*, ttl_s: int = 600) -> str | None:
    """Acquire single-flight GPU lock for CAD agent runs on multi-slot ``celery`` workers."""
    token = uuid.uuid4().hex
    try:
        r = _redis_client()
        ok = r.set(_GPU_LOCK_KEY, token, nx=True, ex=max(120, int(ttl_s)))
        return token if ok else None
    except Exception:  # noqa: BLE001
        return token


def refresh_cad_agent_gpu_lock(token: str, *, ttl_s: int = 600) -> None:
    try:
        r = _redis_client()
        if r.get(_GPU_LOCK_KEY) == token:
            r.expire(_GPU_LOCK_KEY, max(120, int(ttl_s)))
    except Exception as exc:  # noqa: BLE001
        logger.warning("cad_agent_redis_op_failed", op="refresh_gpu_lock", error=str(exc)[:160])


def release_cad_agent_gpu_lock(token: str) -> None:
    try:
        r = _redis_client()
        if r.get(_GPU_LOCK_KEY) == token:
            r.delete(_GPU_LOCK_KEY)
    except Exception as exc:  # noqa: BLE001
        logger.warning("cad_agent_redis_op_failed", op="release_gpu_lock", error=str(exc)[:160])
