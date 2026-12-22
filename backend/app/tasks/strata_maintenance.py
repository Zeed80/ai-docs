"""Background maintenance tasks for Strata & Project Maya:
- Periodic catalog refresh & release monitoring (notifications via in-app + ntfy).
- Safe nightly orphan backup cleanup & optional unattended engine/model-file updates.
- Sequential bulk model-file update queue runner.
"""

from __future__ import annotations

import asyncio
import json

import structlog
from sqlalchemy import select

from app.tasks.async_runner import run_async
from app.tasks.celery_app import celery_app

logger = structlog.get_logger()

_NOTIFY_DEDUP_PREFIX = "strata:notified_release:"
_NOTIFY_DEDUP_TTL_S = 14 * 86400
_FILE_UPDATE_SUMMARY_KEY = "strata:file_update_summary"


def _run_async(coro):
    return run_async(coro)


async def _notify_engine_release(engine: str, current_ver: str | None, latest_ver: str) -> None:
    """Send a one-time notification for a newly discovered Strata/Project Maya release."""
    from app.db.models import DeviceRegistration, Notification
    from app.db.session import _get_session_factory
    from app.services.notifications import create_notification
    from app.services.push import push_to_user
    from app.utils.redis_client import get_sync_redis

    r = get_sync_redis()
    dedup_key = f"{_NOTIFY_DEDUP_PREFIX}{engine}"
    raw_prev = r.get(dedup_key)
    prev = raw_prev.decode() if isinstance(raw_prev, bytes) else raw_prev
    if prev == latest_ver:
        return

    engine_label = (
        "Project Maya" if engine == "maya" else "Seppia" if engine == "seppia" else "Strata"
    )
    title = f"Доступно обновление {engine_label}: {latest_ver}"
    body = (
        f"Текущая версия: {current_ver or 'неизвестна'} → новая: {latest_ver}. "
        "Обновить можно в разделе «Модели → Провайдеры → Движки»."
    )
    notified = 0
    try:
        async with _get_session_factory()() as db:
            subs = list(
                (await db.execute(select(DeviceRegistration.user_sub).distinct())).scalars().all()
            )
            if not subs:
                # Fallback to distinct recent notification recipients if no push devices exist.
                subs = list(
                    (await db.execute(select(Notification.user_sub).distinct().limit(5)))
                    .scalars()
                    .all()
                )
            for sub in subs:
                try:
                    await create_notification(
                        db,
                        user_sub=sub,
                        type="system_update",
                        title=title,
                        body=body,
                        action_url="/settings/models?tab=overview",
                    )
                    await push_to_user(
                        db,
                        sub,
                        title,
                        body,
                        action_url="/settings/models?tab=overview",
                        notification_type="system_update",
                    )
                    notified += 1
                except Exception as exc:  # noqa: BLE001
                    logger.warning("strata_release_notify_user_failed", error=str(exc)[:150])
            await db.commit()
    except Exception as exc:  # noqa: BLE001
        logger.warning("strata_release_notify_failed", engine=engine, error=str(exc)[:200])
        return

    r.set(dedup_key, latest_ver, ex=_NOTIFY_DEDUP_TTL_S)
    logger.info(
        "strata_release_notified",
        engine=engine,
        current=current_ver,
        latest=latest_ver,
        recipients=notified,
    )


async def _sync_catalog_and_releases_async() -> dict:
    from app.ai.providers import (
        maya_lifecycle,
        seppia_lifecycle,
        strata_catalog_source,
        strata_lifecycle,
        strata_manager,
    )
    from app.utils.redis_client import get_sync_redis

    rt = strata_manager.read_runtime()
    summary: dict = {"catalog_refreshed": False, "releases": {}, "file_updates": {}}

    if rt.get("auto_refresh_catalog", True):
        try:
            await strata_catalog_source.refresh_catalog_best_effort()
            summary["catalog_refreshed"] = True
        except Exception as exc:  # noqa: BLE001
            logger.warning("strata_periodic_catalog_refresh_failed", error=str(exc)[:200])

    s_ver_info: dict = {}
    m_ver_info: dict = {}
    for eng, lc in (
        ("strata", strata_lifecycle),
        ("maya", maya_lifecycle),
        ("seppia", seppia_lifecycle),
    ):
        try:
            sv = await lc.server_version()
            if eng == "strata":
                s_ver_info = sv or {}
            elif eng == "maya":
                m_ver_info = sv or {}
            latest = await lc.latest_release(force=True)
            cur_v = (sv or {}).get("version") or ((sv or {}).get("current") or {}).get("version")
            lat_v = (latest or {}).get("image_version") or (latest or {}).get("version")
            if (
                cur_v
                and lat_v
                and strata_lifecycle.version_tuple(str(lat_v))
                > strata_lifecycle.version_tuple(str(cur_v))
            ):
                summary["releases"][eng] = {"current": cur_v, "latest": lat_v}
                await _notify_engine_release(eng, cur_v, str(lat_v))
        except Exception as exc:  # noqa: BLE001
            logger.warning("strata_release_check_failed", engine=eng, error=str(exc)[:200])

    try:
        updates = strata_manager.inspect_installed_file_updates(
            strata_ver=s_ver_info.get("version"),
            maya_ver=m_ver_info.get("version"),
            strata_image_ts=strata_manager._parse_iso_ts(s_ver_info.get("created")),
            maya_image_ts=strata_manager._parse_iso_ts(m_ver_info.get("created")),
        )
        summary["file_updates"] = {k: v for k, v in updates.items() if v.get("update_available")}
        get_sync_redis().set(_FILE_UPDATE_SUMMARY_KEY, json.dumps(summary), ex=86400)
    except Exception as exc:  # noqa: BLE001
        logger.warning("strata_file_update_scan_failed", error=str(exc)[:200])
    return summary


@celery_app.task(name="strata.sync_catalog_and_releases", soft_time_limit=180, time_limit=240)
def sync_catalog_and_releases() -> dict:
    """Periodic task: refresh Strata/Maya catalog, check engine releases, and scan file updates."""
    return _run_async(_sync_catalog_and_releases_async())


async def _nightly_maintenance_async() -> dict:
    from app.ai.providers import maya_lifecycle, seppia_lifecycle, strata_lifecycle, strata_manager

    result: dict = {"stale_backups_removed": 0, "action": "none"}
    try:
        result["stale_backups_removed"] = strata_manager.cleanup_stale_orphan_backups()
    except Exception as exc:  # noqa: BLE001
        logger.warning("strata_nightly_backup_cleanup_failed", error=str(exc)[:200])

    rt = strata_manager.read_runtime()
    if not rt.get("auto_update_engines") and not rt.get("auto_update_model_files"):
        return result

    try:
        if (
            (await strata_lifecycle.installer_variant())
            or (await maya_lifecycle.installer_variant())
            or (await seppia_lifecycle.installer_variant())
        ):
            result["action"] = "skipped_installer_busy"
            return result
        infos: dict[str, dict] = {}
        for eng, lc in (
            ("strata", strata_lifecycle),
            ("maya", maya_lifecycle),
            ("seppia", seppia_lifecycle),
        ):
            await lc.latest_release(force=True)
            info = await lc.update_info()
            infos[eng] = info or {}
            job = infos[eng].get("job")
            if isinstance(job, dict) and job.get("stage") in (
                "pulling",
                "building",
                "built",
                "applying",
            ):
                result["action"] = "skipped_engine_update_busy"
                return result
        # Skip unattended engine restart while Strata/Maya/Seppia is actively running a server.
        s_state = await strata_manager._find_container()
        m_state = await maya_lifecycle.find_container()
        sp_state = await seppia_lifecycle.find_container()
        any_running = (
            (s_state and s_state.get("State") == "running")
            or (m_state and m_state.get("State") == "running")
            or (sp_state and sp_state.get("State") == "running")
        )
        if rt.get("auto_update_engines") and not any_running:
            for eng, lc in (
                ("strata", strata_lifecycle),
                ("maya", maya_lifecycle),
                ("seppia", seppia_lifecycle),
            ):
                info = infos.get(eng) or {}
                if info.get("update_available") and not info.get("dismissed"):
                    await lc.start_update()
                    result["action"] = f"started_engine_update:{eng}"
                    logger.info("strata_nightly_engine_update_started", engine=eng)
                    return result
        if rt.get("auto_update_model_files"):
            try:
                state = await strata_manager.start_update_all_models(only_outdated=True)
                result["action"] = f"started_model_files_update:{state['total']}"
            except strata_manager.StrataError:
                result["action"] = "no_outdated_model_files"
    except Exception as exc:  # noqa: BLE001
        logger.warning("strata_nightly_maintenance_failed", error=str(exc)[:200])
        result["action"] = "error"
    return result


@celery_app.task(name="strata.nightly_maintenance", soft_time_limit=300, time_limit=360)
def nightly_maintenance() -> dict:
    """Daily maintenance: clean stale orphan backups and run opted-in idle updates."""
    return _run_async(_nightly_maintenance_async())


async def _run_update_all_queue_async() -> dict:
    from app.ai.providers import maya_lifecycle, seppia_lifecycle, strata_lifecycle, strata_manager
    from app.utils.redis_client import get_sync_redis

    r = get_sync_redis()
    state = strata_manager.bulk_update_status() or {
        "running": True,
        "current": None,
        "total": 0,
        "completed": [],
        "failed": [],
        "remaining": [],
    }
    raw_items = r.lrange(strata_manager._UPDATE_ALL_QUEUE_KEY, 0, -1) or []
    queue = [x.decode() if isinstance(x, bytes) else str(x) for x in raw_items]
    state["running"] = True
    state["total"] = max(int(state.get("total") or 0), len(queue))
    state["remaining"] = list(queue)
    strata_manager._save_bulk_update_state(state)

    try:
        while queue:
            if r.get(strata_manager._UPDATE_ALL_CANCEL_KEY):
                break
            vid = queue.pop(0)
            r.lpop(strata_manager._UPDATE_ALL_QUEUE_KEY)
            state["current"] = vid
            state["remaining"] = list(queue)
            strata_manager._save_bulk_update_state(state)

            try:
                await strata_manager.update_installed_strata(vid)
                # Poll until sidecar installer finishes (up to 45 min per model).
                eng = strata_manager.variant_engine(vid)
                lc = (
                    maya_lifecycle
                    if eng == "maya"
                    else seppia_lifecycle
                    if eng == "seppia"
                    else strata_lifecycle
                )
                cancelled = False
                timed_out = True
                for _ in range(540):
                    if r.get(strata_manager._UPDATE_ALL_CANCEL_KEY):
                        cancelled = True
                        break
                    await asyncio.sleep(5)
                    if r.get(strata_manager._UPDATE_ALL_CANCEL_KEY):
                        cancelled = True
                        break
                    inst = await lc.installer_status()
                    if inst is None or inst.get("variant") != vid:
                        timed_out = False
                        break
                    if inst.get("stage") == "failed":
                        exit_code = inst.get("exit_code")
                        try:
                            await lc.stop_installer()
                        except Exception:  # noqa: BLE001
                            pass
                        raise RuntimeError(f"Installer failed (exit {exit_code})")
                if cancelled or r.get(strata_manager._UPDATE_ALL_CANCEL_KEY):
                    break
                if timed_out:
                    try:
                        await lc.stop_installer()
                    except Exception:  # noqa: BLE001
                        pass
                    raise TimeoutError(f"Installer timed out for {vid}")
                sv = await strata_lifecycle.server_version()
                mv = await maya_lifecycle.server_version()
                rev = strata_manager.current_engine_revision(
                    vid,
                    strata_ver=(sv or {}).get("version"),
                    maya_ver=(mv or {}).get("version"),
                )
                strata_manager.mark_model_files_refreshed(vid, rev)
                state["completed"].append(vid)
            except Exception as exc:  # noqa: BLE001
                logger.warning("strata_bulk_update_item_failed", model=vid, error=str(exc)[:200])
                state["failed"].append({"id": vid, "error": str(exc)[:200]})
            strata_manager._save_bulk_update_state(state)
    finally:
        state["running"] = False
        state["current"] = None
        state["remaining"] = []
        strata_manager._save_bulk_update_state(state)
        strata_manager.invalidate_status_cache()
    return state


@celery_app.task(name="strata.run_update_all_queue", soft_time_limit=14400, time_limit=14700)
def run_update_all_queue() -> dict:
    """Process the Redis bulk model-file refresh queue sequentially."""
    return _run_async(_run_update_all_queue_async())
