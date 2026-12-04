"""Process-local and optional Redis-backed daily UTC cloud spend guardrails."""

from __future__ import annotations

import os
from datetime import UTC, datetime

import structlog

logger = structlog.get_logger()

_local_daily_spend: dict[str, float] = {}


class AICloudBudgetExceededError(RuntimeError):
    """Raised when accumulated daily cloud AI spend reaches the configured cap."""

    code = "daily_cloud_spend_exceeded"


def _utc_day() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%d")


def _redis_spend_key(day: str) -> str:
    return f"ai:cloud_spend:{day}"


def _sync_redis_if_live():
    """Return a short-timeout Redis client only outside pytest runs."""
    if os.environ.get("PYTEST_CURRENT_TEST") is not None:
        return None
    try:
        import redis

        from app.config import settings

        redis_url = str(getattr(settings, "redis_url", "") or "").strip()
        if not redis_url:
            return None
        return redis.Redis.from_url(
            redis_url,
            decode_responses=True,
            socket_timeout=0.5,
            socket_connect_timeout=0.5,
        )
    except Exception as exc:
        logger.debug("cloud_spend_redis_init_failed", error=str(exc))
        return None


def reset_cloud_spend_for_tests() -> None:
    """Clear process-local daily spend counters between tests."""
    _local_daily_spend.clear()


def record_cloud_spend_usd(amount_usd: float) -> float:
    """Add positive USD spend to today's UTC counter and return the updated total."""
    amount = float(amount_usd)
    if amount <= 0.0:
        return get_today_cloud_spend_usd()
    day = _utc_day()
    updated = _local_daily_spend.get(day, 0.0) + amount
    _local_daily_spend[day] = updated

    client = _sync_redis_if_live()
    if client is not None:
        try:
            key = _redis_spend_key(day)
            redis_total = float(client.incrbyfloat(key, amount))
            client.expire(key, 172800)
            updated = max(updated, redis_total)
            _local_daily_spend[day] = updated
        except Exception as exc:
            logger.debug("cloud_spend_redis_incr_failed", error=str(exc))
        finally:
            try:
                client.close()
            except Exception as exc:
                logger.debug("cloud_spend_redis_close_failed", error=str(exc))
    return updated


def get_today_cloud_spend_usd() -> float:
    """Return today's accumulated UTC cloud spend in USD."""
    day = _utc_day()
    local_total = float(_local_daily_spend.get(day, 0.0))

    client = _sync_redis_if_live()
    if client is not None:
        try:
            raw = client.get(_redis_spend_key(day))
            if raw is not None:
                redis_total = float(raw)
                return max(local_total, redis_total)
        except Exception as exc:
            logger.debug("cloud_spend_redis_get_failed", error=str(exc))
        finally:
            try:
                client.close()
            except Exception as exc:
                logger.debug("cloud_spend_redis_close_failed", error=str(exc))
    return local_total


def enforce_daily_cloud_spend_limit(max_daily_cost_usd: float | None = None) -> None:
    """Raise ``AICloudBudgetExceededError`` when today's cloud spend hits the limit."""
    limit = max_daily_cost_usd
    if limit is None:
        from app.ai.agent_config import get_builtin_agent_config

        limit = get_builtin_agent_config().max_daily_cloud_cost_usd
    if limit is None:
        return
    spent = get_today_cloud_spend_usd()
    if spent >= float(limit):
        raise AICloudBudgetExceededError(
            f"Daily cloud AI spend limit reached (${spent:.4f} >= ${float(limit):.4f})"
        )


def _lookup_model_pricing(model_key_or_name: str):
    if not model_key_or_name:
        return None
    try:
        from app.ai.model_registry import ModelRegistry

        registry = ModelRegistry.from_yaml("backend/app/ai/config/model_registry.yaml")
        if model_key_or_name in registry.models:
            return registry.models[model_key_or_name]
        for cap in registry.models.values():
            if cap.provider_model == model_key_or_name:
                return cap
    except Exception as exc:
        logger.debug("cloud_spend_model_lookup_failed", model=model_key_or_name, error=str(exc))
    return None


def estimate_and_record_cloud_call_cost(
    model_key_or_name: str,
    input_tokens: int | None,
    output_tokens: int | None,
    cache_read_tokens: int | None = None,
    cache_creation_tokens: int | None = None,
) -> float:
    """Estimate call USD cost from ``ModelRegistry`` pricing and record positive spend."""
    cap = _lookup_model_pricing(model_key_or_name)
    if cap is None or (cap.cost_per_1k_input is None and cap.cost_per_1k_output is None):
        return 0.0
    cost_in = float(cap.cost_per_1k_input or 0.0)
    cost_out = float(cap.cost_per_1k_output or 0.0)
    in_tok = max(0, int(input_tokens or 0))
    out_tok = max(0, int(output_tokens or 0))
    cr_tok = max(0, int(cache_read_tokens or 0))
    cw_tok = max(0, int(cache_creation_tokens or 0))
    uncached_in = max(0, in_tok - cr_tok - cw_tok)
    usd = (
        (uncached_in / 1000.0) * cost_in
        + (cr_tok / 1000.0) * cost_in * 0.1
        + (cw_tok / 1000.0) * cost_in * 1.25
        + (out_tok / 1000.0) * cost_out
    )
    if usd > 0.0:
        record_cloud_spend_usd(usd)
    return usd
