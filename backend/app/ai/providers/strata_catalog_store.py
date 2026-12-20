"""Durable snapshots and hot cache for the official Strata model catalog."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import time
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

import structlog
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.model_runtime_store import (
    hydrate_runtime_cache,
    persist_catalog_entry,
)
from app.db.models import ModelCatalogRuntimeEntry, StrataCatalogSnapshot

logger = structlog.get_logger()

CATALOG_CACHE_KEY = "strata:catalog:v1"
CATALOG_META_KEY = "strata:catalog:meta:v1"
CATALOG_LOCK_KEY = "strata:catalog:refresh-lock:v1"

_MEMORY_CATALOG: dict[str, Any] | None = None
_REFRESH_LOCK = asyncio.Lock()

# Hot process-local cache to avoid re-reading 46 KB from Redis and re-running
# full Pydantic validation on every QUANTS/FAMILIES lookup (40k+ calls/req).
_REDIS_RAW_TTL_S = 0.5
_REDIS_RAW_LAST_CHECK: float = 0.0
_REDIS_RAW_VALUE: str | bytes | None = None
_PARSED_CATALOG_FINGERPRINT: tuple[Any, ...] | None = None
_PARSED_CATALOG_PAYLOAD: dict[str, Any] | None = None
_PARSED_CATALOG_OBJ: Any | None = None


class StrataCatalogRefreshInProgress(RuntimeError):
    pass


def _now() -> datetime:
    return datetime.now(UTC)


def _redis_get_json_impl(key: str) -> Any | None:
    try:
        from app.utils.redis_client import get_sync_redis

        raw = get_sync_redis().get(key)
        return json.loads(raw) if raw else None
    except Exception:
        return None


_redis_get_json = _redis_get_json_impl


def _redis_set_json(key: str, value: Any) -> None:
    global _REDIS_RAW_LAST_CHECK, _REDIS_RAW_VALUE
    try:
        from app.utils.redis_client import get_sync_redis

        encoded = json.dumps(value, ensure_ascii=False)
        get_sync_redis().set(key, encoded)
        if key == CATALOG_CACHE_KEY:
            _REDIS_RAW_VALUE = encoded
            _REDIS_RAW_LAST_CHECK = time.monotonic()
    except Exception as exc:  # noqa: BLE001
        logger.warning("strata_catalog_cache_write_failed", key=key, error=str(exc))


def _payload(catalog: Any) -> dict[str, Any]:
    return catalog.model_dump(mode="json", exclude_none=True)


def _digest(payload: dict[str, Any]) -> str:
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _payload_fingerprint(payload: dict[str, Any]) -> tuple[Any, ...]:
    return (
        payload.get("schema_version"),
        payload.get("source"),
        payload.get("source_revision"),
        payload.get("feed_revision"),
        payload.get("fetched_at"),
        len(payload.get("families") or ()),
        len(payload.get("variants") or ()),
    )


def _content_digest(payload: dict[str, Any]) -> str:
    content = {k: v for k, v in payload.items() if k != "fetched_at"}
    return _digest(content)


def _cache_catalog(catalog: Any) -> None:
    global \
        _MEMORY_CATALOG, \
        _REDIS_RAW_LAST_CHECK, \
        _REDIS_RAW_VALUE, \
        _PARSED_CATALOG_FINGERPRINT, \
        _PARSED_CATALOG_PAYLOAD, \
        _PARSED_CATALOG_OBJ
    payload = _payload(catalog)
    raw = json.dumps(payload, ensure_ascii=False)
    _MEMORY_CATALOG = payload
    _REDIS_RAW_VALUE = raw
    _REDIS_RAW_LAST_CHECK = time.monotonic()
    _PARSED_CATALOG_FINGERPRINT = _payload_fingerprint(payload)
    _PARSED_CATALOG_PAYLOAD = payload
    _PARSED_CATALOG_OBJ = catalog
    _redis_set_json(CATALOG_CACHE_KEY, payload)


def _read_catalog_raw_throttled() -> tuple[str | bytes | None, bool]:
    """Return ``(raw_redis_value, unchanged)`` with 0.5s Redis poll throttle."""
    global _REDIS_RAW_LAST_CHECK, _REDIS_RAW_VALUE
    now = time.monotonic()
    if _REDIS_RAW_LAST_CHECK and (now - _REDIS_RAW_LAST_CHECK) < _REDIS_RAW_TTL_S:
        return _REDIS_RAW_VALUE, True
    try:
        from app.utils.redis_client import get_sync_redis

        raw = get_sync_redis().get(CATALOG_CACHE_KEY)
    except Exception:
        raw = None
    unchanged = raw is not None and raw == _REDIS_RAW_VALUE
    _REDIS_RAW_VALUE = raw
    _REDIS_RAW_LAST_CHECK = now
    return raw, unchanged


def current_catalog():
    """Return the last valid catalog; Redis is never the durable source of truth."""
    global _PARSED_CATALOG_FINGERPRINT, _PARSED_CATALOG_PAYLOAD, _PARSED_CATALOG_OBJ
    from app.ai.providers.strata_catalog import StrataCatalogV1, load_bundled_catalog

    # Fast production path when _redis_get_json is not monkeypatched by a test.
    if _redis_get_json is _redis_get_json_impl:
        raw, unchanged = _read_catalog_raw_throttled()
        if unchanged and _PARSED_CATALOG_OBJ is not None:
            return _PARSED_CATALOG_OBJ
        if raw:
            try:
                payload = json.loads(raw)
            except Exception as exc:  # noqa: BLE001
                logger.warning("strata_catalog_cache_invalid", error=str(exc))
                payload = None
        else:
            payload = _MEMORY_CATALOG
    else:
        payload = _redis_get_json(CATALOG_CACHE_KEY)
        if payload is None:
            payload = _MEMORY_CATALOG

    if payload is not None:
        fp = _payload_fingerprint(payload)
        if (
            _PARSED_CATALOG_OBJ is not None
            and fp == _PARSED_CATALOG_FINGERPRINT
            and payload == _PARSED_CATALOG_PAYLOAD
        ):
            return _PARSED_CATALOG_OBJ
        try:
            validated = StrataCatalogV1.model_validate(payload)
            _PARSED_CATALOG_FINGERPRINT = fp
            _PARSED_CATALOG_PAYLOAD = payload
            _PARSED_CATALOG_OBJ = validated
            return validated
        except Exception as exc:  # noqa: BLE001
            logger.warning("strata_catalog_cache_invalid", error=str(exc))
    return load_bundled_catalog()


def catalog_status() -> dict[str, Any]:
    catalog = current_catalog()
    meta = _redis_get_json(CATALOG_META_KEY) or {}
    return {
        "schema_version": catalog.schema_version,
        "source": catalog.source,
        "source_revision": catalog.source_revision,
        "feed_revision": catalog.feed_revision,
        "fetched_at": catalog.fetched_at,
        "last_attempt_at": meta.get("last_attempt_at"),
        "last_error": meta.get("last_error"),
        "warnings": meta.get("warnings") or [],
        "refreshing": _REFRESH_LOCK.locked(),
    }


def _record_meta(**updates: Any) -> None:
    meta = _redis_get_json(CATALOG_META_KEY) or {}
    meta.update(updates)
    _redis_set_json(CATALOG_META_KEY, meta)


async def _latest_snapshot(db: AsyncSession) -> StrataCatalogSnapshot | None:
    return await db.scalar(
        select(StrataCatalogSnapshot)
        .order_by(StrataCatalogSnapshot.fetched_at.desc(), StrataCatalogSnapshot.created_at.desc())
        .limit(1)
    )


async def _publish_families(db: AsyncSession, catalog: Any) -> None:
    from app.ai.providers.strata_catalog import catalog_capability

    promoted_discovered_keys: list[str] = []
    for family in catalog.families:
        capability = catalog_capability(family)
        await persist_catalog_entry(
            db,
            model_key=family.catalog_key,
            provider="strata",
            provider_model=family.served_name,
            capability=capability.model_dump(mode="json", exclude={"name"}),
            source="strata_official",
            verification_status=capability.capability_source,
        )
        if family.runtime_profile != "unknown":
            old_discovered = f"strata_discovered_{family.id}"
            if old_discovered != family.catalog_key:
                promoted_discovered_keys.append(old_discovered)
    if promoted_discovered_keys:
        await db.execute(
            delete(ModelCatalogRuntimeEntry).where(
                ModelCatalogRuntimeEntry.model_key.in_(promoted_discovered_keys),
                ModelCatalogRuntimeEntry.provider == "strata",
                ModelCatalogRuntimeEntry.source == "strata_official",
            )
        )


def _new_snapshot(catalog: Any) -> StrataCatalogSnapshot:
    payload = _payload(catalog)
    return StrataCatalogSnapshot(
        schema_version=catalog.schema_version,
        source=catalog.source,
        source_revision=catalog.source_revision,
        feed_revision=catalog.feed_revision,
        payload=payload,
        sha256=_digest(payload),
        fetched_at=catalog.fetched_at,
    )


async def ensure_strata_catalog(db: AsyncSession):
    """Hydrate the hot cache, seeding the legacy catalog only on an empty store."""
    from app.ai.providers.strata_catalog import StrataCatalogV1, load_bundled_catalog

    snapshot = await _latest_snapshot(db)
    if snapshot is None:
        catalog = load_bundled_catalog()
        db.add(_new_snapshot(catalog))
        await _publish_families(db, catalog)
        await db.commit()
        await hydrate_runtime_cache(db)
    else:
        from app.ai.providers.strata_catalog import merge_curated_bundled

        catalog = StrataCatalogV1.model_validate(snapshot.payload)
        upgraded, counts = merge_curated_bundled(catalog)
        if counts["changed"]:
            db.add(_new_snapshot(upgraded))
            await _publish_families(db, upgraded)
            await db.commit()
            await hydrate_runtime_cache(db)
            catalog = upgraded
    _cache_catalog(catalog)
    return catalog


async def store_refreshed_catalog(db: AsyncSession, incoming: Any):
    """Merge, persist and publish one validated source result atomically."""
    from app.ai.providers.strata_catalog import StrataCatalogV1, merge_catalogs

    snapshot = await _latest_snapshot(db)
    previous = (
        StrataCatalogV1.model_validate(snapshot.payload)
        if snapshot is not None
        else current_catalog()
    )
    merged, counts = merge_catalogs(previous, incoming)
    merged_payload = _payload(merged)
    if snapshot is not None and _content_digest(merged_payload) == _content_digest(
        snapshot.payload
    ):
        await _publish_families(db, merged)
        await db.commit()
        _cache_catalog(merged)
        await hydrate_runtime_cache(db)
        return merged, {**counts, "changed": False}
    db.add(_new_snapshot(merged))
    await _publish_families(db, merged)
    await db.commit()
    _cache_catalog(merged)
    await hydrate_runtime_cache(db)
    return merged, {**counts, "changed": True}


def _acquire_distributed_lock(token: str) -> bool | None:
    """None means Redis is unavailable and the process-local lock is the only guard."""
    try:
        from app.utils.redis_client import get_sync_redis

        return bool(get_sync_redis().set(CATALOG_LOCK_KEY, token, nx=True, ex=600))
    except Exception as exc:  # noqa: BLE001
        logger.warning("strata_catalog_lock_unavailable", error=str(exc))
        return None


def _release_distributed_lock(token: str) -> None:
    try:
        from app.utils.redis_client import get_sync_redis

        client = get_sync_redis()
        current = client.get(CATALOG_LOCK_KEY)
        if isinstance(current, bytes):
            current = current.decode()
        if current == token:
            client.delete(CATALOG_LOCK_KEY)
    except Exception:
        pass


async def refresh_strata_catalog(
    db: AsyncSession,
    loader: Callable[[], Awaitable[Any]],
):
    """Run a source refresh without ever replacing last-known-good on failure."""
    if _REFRESH_LOCK.locked():
        raise StrataCatalogRefreshInProgress("Обновление каталога уже выполняется")
    async with _REFRESH_LOCK:
        token = f"{os.getpid()}:{uuid.uuid4()}"
        distributed = _acquire_distributed_lock(token)
        if distributed is False:
            raise StrataCatalogRefreshInProgress("Обновление каталога уже выполняется")
        try:
            _record_meta(last_attempt_at=_now().isoformat(), last_error=None)
            try:
                loaded = await loader()
                warnings = getattr(loaded, "warnings", [])
                incoming = getattr(loaded, "catalog", loaded)
                result = await store_refreshed_catalog(db, incoming)
            except Exception as exc:
                await db.rollback()
                _record_meta(last_error=str(exc)[:1000])
                raise
            _record_meta(last_error=None, last_success_at=_now().isoformat(), warnings=warnings)
            return result
        finally:
            if distributed is not None:
                _release_distributed_lock(token)
