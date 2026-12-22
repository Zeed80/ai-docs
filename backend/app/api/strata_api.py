"""Strata provider: status, GPU switch Ollama ⇄ Strata, quantization.

  GET    /api/local-models/strata/status     — container, server, quants, owner, update
  GET    /api/local-models/strata/slot-plan  — what a switch to Strata moves
  POST   /api/local-models/strata/switch     — {target: strata|ollama, ...}
  PUT    /api/local-models/strata/config     — {id|family+model, context, vision}
  GET    /api/local-models/strata/load-plan  — what loading another model moves
  POST   /api/local-models/strata/load       — {id}: another downloaded model into Strata
  POST   /api/local-models/strata/install    — {id, context, vision}: download beside the server
  DELETE /api/local-models/strata/install    — stop that download
  PUT    /api/local-models/strata/runtime    — idle unload, parallel, cache, RAM reserve
  GET    /api/local-models/strata/update     — version, newest release, build job
  POST   /api/local-models/strata/update     — build the newest release and switch to it
  POST   /api/local-models/strata/server     — install Strata (image + container)
  DELETE /api/local-models/strata/server     — uninstall (?wipe_models=true: models too)
  GET    /api/local-models/strata/logs       — container log tail

The switch is the operator's explicit decision, so it may reassign slots:
slots now served by GPU-Ollama move to Strata (one revision, rollback-able
like any other), and switching back restores exactly the slots that still
point at Strata. Nothing is moved silently — the plan is shown first.
"""

from __future__ import annotations

from typing import Literal

import structlog
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai import gpu_runtime, model_runtime_store
from app.ai.providers import (
    maya_lifecycle,
    seppia_lifecycle,
    strata_catalog_source,
    strata_catalog_store,
    strata_lifecycle,
    strata_manager,
)
from app.ai.schemas import ProviderKind
from app.auth.jwt import get_current_user, require_role
from app.auth.models import UserInfo, UserRole
from app.db.session import get_db

router = APIRouter()
logger = structlog.get_logger()
_admin = [Depends(require_role(UserRole.admin))]

# Slots point at the catalog entry of the model family Strata holds now
# (strata_manager.FAMILIES[*]["catalog_key"]); this one is the original's.
STRATA_MODEL_KEY = "strata_qwen3_8_flash_next"


def _served_key() -> str:
    return strata_manager.catalog_key(strata_manager.read_desired()["id"])


def _is_strata_key(key: str | None) -> bool:
    return bool(key) and key in strata_manager.catalog_keys()


# Slots whose job Strata can do. Embedding/rerank need a vector model and
# stay where they are (normally the CPU Ollama node, untouched by the switch).
_MOVABLE_MODALITIES = {"text", "tool_calling", "vision"}


class SlotPlanItem(BaseModel):
    slot: str
    label: str
    current_model: str | None
    move: bool
    reason: str


class SwitchIn(BaseModel):
    target: Literal["strata", "ollama"]
    # target=strata: slots to move onto Strata (None → every movable GPU-Ollama slot).
    move_slots: list[str] | None = None
    # target=ollama: restore the slots the last switch moved (if still on Strata).
    restore_slots: bool = True


class ConfigIn(BaseModel):
    model: str
    # None: "model" is a variant id ("IQ3_S", "qwen36-UD-Q4_K_XL") or a size of the original.
    family: str | None = None
    context: int = strata_manager.DEFAULT_CONTEXT
    vision: bool = True
    loop: bool | None = None
    # Per-model generation, thinking, GPU vision, and engine parameters (no setup pass needed).
    reset_recommended: bool = False
    temperature: float | None = None
    top_p: float | None = None
    top_k: int | None = None
    min_p: float | None = None
    thinking_enabled: bool | None = None
    thinking_level: str | None = None
    thinking_budget: int | None = None
    vision_device: str | None = None
    vram_reserve_gb: float | None = None
    kv_type: str | None = None
    drafting: str | None = None
    parallel: int | None = None


class LoadIn(BaseModel):
    id: str


class InstallIn(BaseModel):
    id: str | None = None
    context: int | None = None
    vision: bool | None = None
    loop: bool | None = None
    storage: Literal["primary", "extra"] = "primary"


class MoveDiskIn(BaseModel):
    target_disk: Literal["primary", "extra"]


class UpdateModelIn(BaseModel):
    id: str


def _on_gpu_ollama(cap) -> bool:
    from app.ai.provider_registry import select_instance

    if cap.provider != ProviderKind.OLLAMA:
        return False
    try:
        node = select_instance(cap.provider, cap.provider_model, cap.preferred_instance)
    except Exception:  # noqa: BLE001 — not on any node: it would load on the default (GPU) one
        return True
    return gpu_runtime.is_gpu_ollama(node.base_url)


def _capability_blocker(key: str, modality: str | None, *, vision: bool) -> str | None:
    """Never transfer a slot onto an unverified family capability."""
    from app.api import providers_api as pa

    cap = pa._registry().models.get(key)
    if cap is None or cap.capabilities_unknown:
        return f"возможности {key} ещё не подтверждены — автоматический перенос запрещён"
    if modality == "vision":
        if "vision" not in cap.modalities:
            return "загружаемая семья не подтвердила работу с картинками"
        if not vision:
            return (
                "модель установлена без работы с картинками — "
                "включите «Картинки» в настройках модели или нажмите «Обновить файлы»"
            )
    if modality == "tool_calling" and cap.supports_tool_calling is not True:
        return "загружаемая семья не подтвердила вызов инструментов"
    if modality == "text" and "text" not in cap.modalities:
        return "загружаемая семья не подтвердила текстовую работу"
    return None


def _slot_plan(vision: bool) -> list[SlotPlanItem]:
    from app.api import providers_api as pa

    registry = pa._registry()
    plan: list[SlotPlanItem] = []
    for slot, _group, label, _hint, _local in pa._SLOTS:
        key = pa._slot_current_model(slot, registry)
        cap = registry.models.get(key) if key else None
        modality = pa._SLOT_MODALITY.get(slot)
        if cap is None:
            plan.append(
                SlotPlanItem(
                    slot=slot, label=label, current_model=key, move=False, reason="не назначен"
                )
            )
            continue
        if cap.provider == ProviderKind.STRATA:
            plan.append(
                SlotPlanItem(
                    slot=slot, label=label, current_model=key, move=False, reason="уже на Strata"
                )
            )
            continue
        if not _on_gpu_ollama(cap):
            plan.append(
                SlotPlanItem(
                    slot=slot,
                    label=label,
                    current_model=key,
                    move=False,
                    reason="не на GPU-Ollama — переключение его не касается",
                )
            )
            continue
        if modality not in _MOVABLE_MODALITIES:
            plan.append(
                SlotPlanItem(
                    slot=slot,
                    label=label,
                    current_model=key,
                    move=False,
                    reason="Strata не умеет эту работу (нужна векторная модель) — слот перестанет работать",
                )
            )
            continue
        if modality == "vision" and not vision:
            plan.append(
                SlotPlanItem(
                    slot=slot,
                    label=label,
                    current_model=key,
                    move=False,
                    reason="нужны картинки, а Strata установлена без них — слот перестанет работать",
                )
            )
            continue
        blocker = _capability_blocker(_served_key(), modality, vision=vision)
        if blocker:
            plan.append(
                SlotPlanItem(slot=slot, label=label, current_model=key, move=False, reason=blocker)
            )
            continue
        plan.append(
            SlotPlanItem(
                slot=slot, label=label, current_model=key, move=True, reason="GPU-Ollama → Strata"
            )
        )
    return plan


# Tasks with no slot on the assignment screen still have a model: the
# work-order verifier reads engineering_reasoning, the whole-sheet graph
# pipeline its cad_drawing_graph_* tasks. Left on GPU-Ollama they are refused
# while Strata holds the card — live, the verifier was. They are offered in the
# same plan as "task:<name>" items and their chains are kept for the restore.
TASK_PREFIX = "task:"
_VISION_TASKS = {
    "invoice_ocr",
    "drawing_analysis_vlm",
    "cad_spec_read",
    "cad_text_ocr",
    "cad_drawing_graph_read",
    "cad_drawing_graph_layout",
    "cad_drawing_graph_fragment_read",
    "cad_drawing_graph_evidence_verify",
}
_VECTOR_TASKS = {"embedding", "reranking"}


def _slot_covered_tasks() -> set[str]:
    from app.api import providers_api as pa

    covered = {"invoice_ocr"}
    for slot, *_ in pa._SLOTS:
        covered.update(i for i in pa._slot_affected(slot) if "." not in i and " " not in i)
    return covered


def _task_plan(vision: bool) -> list[SlotPlanItem]:
    from app.ai.task_routing import get_task_routing
    from app.api import providers_api as pa

    registry = pa._registry()
    covered = _slot_covered_tasks()
    plan: list[SlotPlanItem] = []
    for task, routing in sorted(get_task_routing().items(), key=lambda kv: kv[0].value):
        name = task.value
        if name in covered or name in _VECTOR_TASKS:
            continue
        key = routing.primary
        cap = registry.models.get(key) if key else None
        # Only what the switch actually affects is listed.
        if cap is None or not _on_gpu_ollama(cap):
            continue
        label = f"Служебная задача {name}"
        if name in _VISION_TASKS and not vision:
            plan.append(
                SlotPlanItem(
                    slot=TASK_PREFIX + name,
                    label=label,
                    current_model=key,
                    move=False,
                    reason="нужны картинки, а Strata установлена без них — задача перестанет работать",
                )
            )
            continue
        blocker = _capability_blocker(
            _served_key(), "vision" if name in _VISION_TASKS else "text", vision=vision
        )
        if blocker:
            plan.append(
                SlotPlanItem(
                    slot=TASK_PREFIX + name,
                    label=label,
                    current_model=key,
                    move=False,
                    reason=blocker,
                )
            )
            continue
        plan.append(
            SlotPlanItem(
                slot=TASK_PREFIX + name,
                label=label,
                current_model=key,
                move=True,
                reason="без слота на экране назначений: GPU-Ollama → Strata",
            )
        )
    return plan


async def _set_task_chains(db: AsyncSession, chains: dict[str, list[str]]) -> None:
    from app.ai.schemas import AITask
    from app.ai.task_routing import get_routing_for, save_task_routing

    for name, models in chains.items():
        task = AITask(name)
        save_task_routing(task, get_routing_for(task).model_copy(update={"models": models}))
        await model_runtime_store.persist_task_routing(
            db, task=name, routing=get_routing_for(task).model_dump(mode="json")
        )
    await db.commit()
    await model_runtime_store.hydrate_runtime_cache(db)


async def _move_tasks(
    db: AsyncSession, names: list[str], key: str | None = None
) -> dict[str, list[str]]:
    """Put Strata at the head of each task's chain; returns the original chains."""
    from app.ai.schemas import AITask
    from app.ai.task_routing import get_routing_for

    key = key or _served_key()
    saved = {name: list(get_routing_for(AITask(name)).models) for name in names}
    await _set_task_chains(
        db,
        {
            name: [key, *[m for m in models if not _is_strata_key(m)]]
            for name, models in saved.items()
        },
    )
    return saved


async def _restore_tasks(db: AsyncSession) -> list[str]:
    from app.ai.schemas import AITask
    from app.ai.task_routing import get_routing_for

    saved = strata_manager.get_switch_tasks()
    target = {
        name: models
        for name, models in saved.items()
        # Re-assigned since the switch: the operator's decision now.
        if _is_strata_key((get_routing_for(AITask(name)).models or [None])[0])
    }
    if target:
        await _set_task_chains(db, target)
    strata_manager.set_switch_tasks({})
    return sorted(TASK_PREFIX + n for n in target)


async def _apply_slots(
    db: AsyncSession, user: UserInfo, target: dict[str, str | None]
) -> str | None:
    """Assign ``target`` through the same path as the assignment screen; returns the revision id."""
    from app.api import providers_api as pa

    if not target:
        return None
    registry = pa._registry()
    loaded = await pa._loaded_index()
    diff, warnings, errors = await pa._validate_assignment_draft(registry, target, loaded)
    if errors:
        raise HTTPException(400, {"errors": [e.model_dump() for e in errors]})
    if not diff:
        return None
    before = pa._assignment_snapshot(registry)
    await pa._apply_draft_atomic(db, diff, before, registry)
    after = pa._assignment_snapshot(pa._registry())
    revision = await model_runtime_store.create_assignment_revision(
        db,
        created_by=user.sub,
        before_snapshot=before,
        after_snapshot=after,
        diff=[d.model_dump() for d in diff],
        warnings=[w.model_dump() for w in warnings],
    )
    await db.commit()
    await model_runtime_store.hydrate_runtime_cache(db)
    return str(revision.id)


@router.get("/status", dependencies=_admin)
async def strata_status() -> dict:
    return await strata_manager.status()


@router.post("/catalog/refresh", dependencies=_admin)
async def strata_refresh_catalog(db: AsyncSession = Depends(get_db)) -> dict:
    """Re-read the installed image and upstream catalog; never installs a release."""
    prev_family_ids = {f.id for f in strata_catalog_store.current_catalog().families}
    for probe in (
        strata_lifecycle.latest_release,
        maya_lifecycle.latest_release,
        seppia_lifecycle.latest_release,
    ):
        try:
            await probe(force=True)
        except Exception:  # noqa: BLE001 — offline or rate-limited; local catalog still refreshes
            pass
    try:
        _catalog, counts = await strata_catalog_store.refresh_strata_catalog(
            db, strata_catalog_source.load_official_catalog
        )
    except strata_catalog_store.StrataCatalogRefreshInProgress as exc:
        raise HTTPException(409, str(exc)) from exc
    except strata_catalog_source.StrataCatalogSourceError as exc:
        raise HTTPException(502, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    strata_manager.invalidate_status_cache()
    added_families = [f.id for f in _catalog.families if f.id not in prev_family_ids]
    return {
        **counts,
        "added_families": added_families,
        "total_families": len(_catalog.families),
        "total_variants": len(_catalog.variants),
        "status": strata_catalog_store.catalog_status(),
    }


@router.get("/slot-plan", response_model=list[SlotPlanItem], dependencies=_admin)
async def strata_slot_plan() -> list[SlotPlanItem]:
    vision = strata_manager.read_desired()["vision"]
    return _slot_plan(vision) + _task_plan(vision)


@router.post("/switch", dependencies=_admin)
async def strata_switch(
    body: SwitchIn,
    db: AsyncSession = Depends(get_db),
    user: UserInfo = Depends(get_current_user),
) -> dict:
    moved: list[str] = []
    restored: list[str] = []
    unloaded: list[str] = []
    try:
        if body.target == "strata":
            desired = strata_manager.read_desired()
            vision = desired["vision"]
            plan = _slot_plan(vision) + _task_plan(vision)
            movable = {p.slot for p in plan if p.move}
            wanted = movable if body.move_slots is None else set(body.move_slots) & movable
            slots = sorted(w for w in wanted if not w.startswith(TASK_PREFIX))
            tasks = sorted(w.removeprefix(TASK_PREFIX) for w in wanted if w.startswith(TASK_PREFIX))
            rec = strata_manager.apply_recommended_runtime_for_variant(desired["id"])
            strata_manager.apply_runtime_keys()
            unloaded = await strata_manager.start_strata()
            key = _served_key()
            revision = await _apply_slots(db, user, {slot: key for slot in slots})
            if revision:
                strata_manager.set_switch_revision(revision)
                moved += slots
            if tasks:
                strata_manager.set_switch_tasks(
                    {**strata_manager.get_switch_tasks(), **await _move_tasks(db, tasks, key)}
                )
                moved += [TASK_PREFIX + t for t in tasks]
            await _sync_recommended_agent_and_routing(db, desired["id"], rec)
        else:
            await strata_manager.stop_strata()
            if body.restore_slots:
                restored = await _restore_slots(db, user) + await _restore_tasks(db)
    except strata_manager.StrataError as exc:
        raise HTTPException(409, str(exc)) from exc
    logger.info(
        "gpu_runtime_switched", target=body.target, moved=moved, restored=restored, by=user.sub
    )
    return {
        "ok": True,
        "moved": moved,
        "restored": restored,
        "ollama_unloaded": unloaded,
        "status": await strata_manager.status(),
    }


async def _restore_slots(db: AsyncSession, user: UserInfo) -> list[str]:
    """Undo the last switch for the slots that still point at Strata."""
    from app.api import providers_api as pa

    revision_id = strata_manager._get_switch_revision()
    if not revision_id:
        return []
    revision = await model_runtime_store.get_assignment_revision(db, revision_id)
    if revision is None:
        strata_manager.set_switch_revision(None)
        return []
    old = {
        item.get("slot"): item.get("old_model") for item in revision.diff or [] if item.get("slot")
    }
    restored: set[str] = set()
    # Two passes, because slots can share storage: "ocr_large" is the second
    # element of the invoice_ocr chain whose head is "ocr_fast", so putting
    # ocr_fast back re-exposes Strata in ocr_large. Live, a one-pass restore
    # left ocr_large on Strata after the GPU had gone back to Ollama.
    for _ in range(2):
        registry = pa._registry()
        # A slot the operator re-assigned since the switch is their decision now.
        target = {
            slot: model
            for slot, model in old.items()
            if _is_strata_key(pa._slot_current_model(slot, registry))
        }
        if not target:
            break
        await _apply_slots(db, user, target)
        restored.update(target)
    strata_manager.set_switch_revision(None)
    return sorted(restored)


@router.delete("/quants/{model}", dependencies=_admin)
async def strata_delete_quant(model: str) -> dict:
    try:
        freed = await strata_manager.delete_quant(model)
    except strata_manager.StrataError as exc:
        logger.warning("strata_delete_rejected", model=model, error=str(exc))
        raise HTTPException(409, str(exc)) from exc
    return {"ok": True, "freed_gb": freed, "status": await strata_manager.status()}


@router.delete("/quants/{model}/partial", dependencies=_admin)
async def strata_cleanup_partial(model: str) -> dict:
    try:
        freed = await strata_manager.cleanup_partial(model)
    except strata_manager.StrataError as exc:
        logger.warning("strata_partial_cleanup_rejected", model=model, error=str(exc))
        raise HTTPException(409, str(exc)) from exc
    return {"ok": True, "freed_gb": freed, "status": await strata_manager.status()}


def _vision_slots_on(key: str) -> list[str]:
    from app.api import providers_api as pa

    registry = pa._registry()
    return [
        label
        for slot, _g, label, _h, _l in pa._SLOTS
        if pa._SLOT_MODALITY.get(slot) == "vision" and pa._slot_current_model(slot, registry) == key
    ]


def _follow_plan(new_key: str) -> tuple[dict[str, str], list[str], list[SlotPlanItem]]:
    """Slots and slot-less tasks on another Strata family that must follow to ``new_key``.

    Strata holds one model: a slot left on the family it no longer holds is
    refused by gpu_runtime, so loading another family moves them along.
    """
    from app.ai.agent_config import get_builtin_agent_config
    from app.ai.gpu_auto_switch import (
        PRECISION_AUTO_SWITCH_SLOTS,
        resolve_strata_installed_variant,
    )
    from app.ai.task_routing import get_task_routing
    from app.api import providers_api as pa

    registry = pa._registry()
    cfg = get_builtin_agent_config()
    followers = set(cfg.main_model_slots) if cfg.main_model_slots is not None else None
    slots: dict[str, str] = {}
    items: list[SlotPlanItem] = []
    for slot, _g, label, _h, _l in pa._SLOTS:
        key = pa._slot_current_model(slot, registry)
        if _is_strata_key(key) and key != new_key:
            # Pinned precision auto-switch slots keep their chosen installed Strata model
            # instead of being overwritten when the main Strata model changes.
            if (
                slot in PRECISION_AUTO_SWITCH_SLOTS
                and followers is not None
                and slot not in followers
                and resolve_strata_installed_variant(key) is not None
            ):
                continue
            slots[slot] = new_key
            items.append(
                SlotPlanItem(
                    slot=slot, label=label, current_model=key, move=True, reason=f"→ {new_key}"
                )
            )
    tasks = [
        task.value
        for task, routing in get_task_routing().items()
        if task.value not in _slot_covered_tasks()
        and _is_strata_key(routing.primary)
        and routing.primary != new_key
    ]
    items += [
        SlotPlanItem(
            slot=TASK_PREFIX + t,
            label=f"Служебная задача {t}",
            current_model=None,
            move=True,
            reason=f"→ {new_key}",
        )
        for t in sorted(tasks)
    ]
    return slots, sorted(tasks), items


async def _follow(db: AsyncSession, user: UserInfo, new_key: str) -> list[str]:
    from app.ai.schemas import AITask
    from app.ai.task_routing import get_routing_for

    slots, tasks, _items = _follow_plan(new_key)
    moved: list[str] = []
    if slots:
        await _apply_slots(db, user, slots)
        moved += sorted(slots)
    if tasks:
        await _set_task_chains(
            db,
            {
                t: [
                    new_key,
                    *[m for m in get_routing_for(AITask(t)).models if not _is_strata_key(m)],
                ]
                for t in tasks
            },
        )
        moved += [TASK_PREFIX + t for t in tasks]
    return moved


def _follow_blockers(new_key: str, vision: bool) -> list[str]:
    from app.ai.task_routing import get_task_routing
    from app.api import providers_api as pa

    registry = pa._registry()
    blockers = []
    for slot, _group, label, _hint, _local in pa._SLOTS:
        key = pa._slot_current_model(slot, registry)
        if _is_strata_key(key) and key != new_key:
            reason = _capability_blocker(new_key, pa._SLOT_MODALITY.get(slot), vision=vision)
            if reason:
                blockers.append(f"«{label}»: {reason}")
    covered = _slot_covered_tasks()
    for task, routing in get_task_routing().items():
        name = task.value
        if name in covered or not _is_strata_key(routing.primary) or routing.primary == new_key:
            continue
        modality = "vision" if name in _VISION_TASKS else "text"
        reason = _capability_blocker(new_key, modality, vision=vision)
        if reason:
            blockers.append(f"«Служебная задача {name}»: {reason}")
    return blockers


def _load_settings(vid: str) -> tuple[int, bool, bool]:
    """Context, images, and Loop for loading an installed variant.

    Uses the variant's own installed settings when present, otherwise falls back
    to the variant's recommended settings (never another model's desired state).
    """
    rec = strata_manager.recommended_variant_settings(vid)
    installed = strata_manager.installed_settings(vid)
    choices = strata_manager.context_choices(vid)
    context = installed["context"] if installed["context"] in choices else int(rec["context"])
    vision = bool(rec["vision"]) if installed["vision"] is None else bool(installed["vision"])
    fam_id = strata_manager.QUANTS[vid]["family"]
    if strata_manager.family_supports_loop(fam_id):
        loop = bool(rec["loop"]) if installed.get("loop") is None else bool(installed["loop"])
    else:
        loop = False
    return context, vision, loop


async def _sync_recommended_agent_and_routing(db: AsyncSession, vid: str, rec: dict) -> None:
    """Align agent config and Strata task-routing thinking levels with the loaded variant."""
    from app.ai.agent_config import (
        get_builtin_agent_config,
        save_builtin_agent_config,
        with_thinking_enabled_for,
    )
    from app.ai.task_routing import get_task_routing, save_task_routing

    valid_levels = set(rec.get("thinking_levels") or ())
    rec_level = rec.get("thinking_level")
    if rec_level and valid_levels and rec_level not in valid_levels:
        rec_level = None
    rec_thinking_enabled = bool(rec.get("thinking_enabled", True))
    sampling = rec.get("sampling") or {}
    rec_temp_raw = sampling.get("temperature")

    changed = False
    try:
        cfg = get_builtin_agent_config()
        agent_uses_strata = any(
            (getattr(cfg, attr, None) or "").strip().lower() == "strata"
            for attr in ("provider", "orchestrator_provider", "worker_provider", "auditor_provider")
        )
        if agent_uses_strata:
            updated = cfg
            for role in ("orchestrator", "worker", "auditor"):
                updated = with_thinking_enabled_for(updated, role, None)
            patch: dict = {
                "orchestrator_thinking_level": None,
                "worker_thinking_level": None,
                "auditor_thinking_level": None,
                "disable_thinking": not rec_thinking_enabled,
                "thinking_level": rec_level if rec_thinking_enabled else None,
            }
            if isinstance(rec_temp_raw, (int, float)) and not isinstance(rec_temp_raw, bool):
                patch["temperature"] = max(0.0, min(2.0, float(rec_temp_raw)))
            updated = save_builtin_agent_config(updated.model_copy(update=patch))
            await model_runtime_store.persist_agent_config(
                db, config=updated.model_dump(mode="json")
            )
            changed = True
    except Exception as exc:  # noqa: BLE001
        logger.warning("strata_recommended_agent_sync_failed", model=vid, error=str(exc)[:200])

    try:
        for task, routing in get_task_routing().items():
            if not _is_strata_key(routing.primary):
                continue
            if routing.thinking_level and (
                not valid_levels or routing.thinking_level not in valid_levels
            ):
                new_routing = routing.model_copy(update={"thinking_level": None})
                save_task_routing(task, new_routing)
                await model_runtime_store.persist_task_routing(
                    db, task=task.value, routing=new_routing.model_dump(mode="json")
                )
                changed = True
    except Exception as exc:  # noqa: BLE001
        logger.warning("strata_recommended_routing_sync_failed", model=vid, error=str(exc)[:200])

    if changed:
        try:
            await db.commit()
            await model_runtime_store.hydrate_runtime_cache(db)
        except Exception as exc:  # noqa: BLE001
            logger.warning("strata_recommended_commit_failed", model=vid, error=str(exc)[:200])


async def _apply_recommended_model_params(
    db: AsyncSession, vid: str, *, loop: bool | None = None
) -> dict:
    """Apply recommended runtime flags, agent config defaults, and routing levels for ``vid``."""
    rec = strata_manager.apply_recommended_runtime_for_variant(vid, loop_override=loop)
    sync_cfg = (
        strata_manager.effective_variant_settings(vid) if vid in strata_manager.QUANTS else rec
    )
    await _sync_recommended_agent_and_routing(db, vid, sync_cfg)
    return rec


@router.get("/load-plan", dependencies=_admin)
async def strata_load_plan(id: str) -> dict:
    """What loading another downloaded model into Strata does: slots that follow, a setup pass."""
    if id not in strata_manager.QUANTS:
        raise HTTPException(404, f"Неизвестная модель Strata: {id}")
    new_key = strata_manager.catalog_key(id)
    context, vision, loop = _load_settings(id)
    plan = strata_manager.ram_plan(id, context)
    _slots, _tasks, items = _follow_plan(new_key)
    warnings = []
    blockers = _follow_blockers(new_key, vision)
    if not vision and strata_manager.read_desired()["known"]:
        warnings += [
            f"«{label}» читает картинки, а {id} установлена без них — слот перестанет работать"
            for label in _vision_slots_on(_served_key())
        ]
    if not plan["fits"]:
        warnings.append(f"{id} не помещается в оставленную Strata память ({plan['limit_gb']} ГБ)")
    return {
        "id": id,
        "catalog_key": new_key,
        "context": context,
        "vision": vision,
        "loop": loop,
        "setup_pass": strata_manager.ram_setup_needed(id, plan),
        "ram_plan": plan,
        "follow": [i.model_dump() for i in items],
        "blockers": blockers,
        "warnings": warnings,
    }


@router.post("/load", dependencies=_admin)
async def strata_load(
    body: LoadIn,
    db: AsyncSession = Depends(get_db),
    user: UserInfo = Depends(get_current_user),
) -> dict:
    """Another downloaded model into Strata: unload the current one, load this one.

    Its own context and images (recorded at its setup) are kept, so no setup
    pass runs unless the RAM reserve wants another expert placement. The
    slots on the previous family follow (one revision, shown in load-plan).
    """
    vid = body.id
    try:
        if vid not in strata_manager.QUANTS:
            raise strata_manager.StrataError(f"Неизвестная локальная конфигурация: {vid}")
        if vid not in strata_manager.installed_quants():
            raise strata_manager.StrataError(f"{vid} не скачана — сначала скачайте её")
        desired = strata_manager.read_desired()
        target_eng = strata_manager.variant_engine(vid)
        target_c = (
            await maya_lifecycle.find_container()
            if target_eng == "maya"
            else await seppia_lifecycle.find_container()
            if target_eng == "seppia"
            else await strata_manager._find_container()
        )
        target_running = bool(target_c and target_c.get("State") == "running")
        gpu_owned = gpu_runtime.current_owner() == gpu_runtime.STRATA
        if vid == desired["id"] and (target_running or not gpu_owned):
            raise strata_manager.StrataError(f"{vid} уже выбрана")
        if target_eng == "maya":
            if target_c is None:
                raise strata_manager.StrataError(maya_lifecycle.NOT_INSTALLED)
        elif target_eng == "seppia":
            if target_c is None:
                raise strata_manager.StrataError(seppia_lifecycle.NOT_INSTALLED)
        else:
            current = await strata_lifecycle.server_version()
            strata_manager.check_version(vid, (current or {}).get("version"))
        context, vision, loop = _load_settings(vid)
        blockers = _follow_blockers(strata_manager.catalog_key(vid), vision)
        if blockers:
            raise strata_manager.StrataError(
                "Перенос назначений заблокирован: " + "; ".join(blockers)
            )
        plan = strata_manager.ram_plan(vid, context)
        setup_pass = strata_manager.ram_setup_needed(vid, plan)
        if strata_manager.family_supports_loop(strata_manager.QUANTS[vid]["family"]):
            strata_manager.write_runtime(qwen4_loop=loop)
        strata_manager.write_desired(
            model=vid, context=context, vision=vision, loop=loop, reinstall=setup_pass, ram=plan
        )
        rec = await _apply_recommended_model_params(db, vid, loop=loop)
        strata_manager.apply_runtime_keys()
        moved = await _follow(db, user, strata_manager.catalog_key(vid))
        restarted = await strata_manager.restart_if_running()
    except strata_manager.StrataError as exc:
        raise HTTPException(409, str(exc)) from exc
    logger.info("strata_model_loaded", model=vid, moved=moved, restarted=restarted, by=user.sub)
    return {
        "ok": True,
        "moved": moved,
        "restarted": restarted,
        "setup_pass": setup_pass,
        "recommended_applied": rec,
        "status": await strata_manager.status(),
    }


@router.post("/install", dependencies=_admin)
async def strata_install(body: InstallIn | None = None) -> dict:
    """Download a model beside the running server (no downtime, the GPU stays where it is)."""
    body = body or InstallIn()
    try:
        vid = await strata_manager.install_strata(
            body.id,
            context=body.context,
            vision=body.vision,
            loop=body.loop,
            storage=body.storage,
        )
    except strata_manager.StrataError as exc:
        logger.warning(
            "strata_install_rejected",
            requested_model=body.id,
            context=body.context,
            vision=body.vision,
            storage=body.storage,
            error=str(exc),
        )
        raise HTTPException(409, str(exc)) from exc
    rec = strata_manager.recommended_variant_settings(vid)
    if body.context is not None:
        rec["context"] = body.context
    if body.vision is not None:
        rec["vision"] = body.vision
    if body.loop is not None:
        rec["loop"] = body.loop
    return {
        "ok": True,
        "id": vid,
        "recommended_applied": rec,
        "status": await strata_manager.status(),
    }


@router.post("/update-model", dependencies=_admin)
async def strata_update_model(body: UpdateModelIn) -> dict:
    """Refresh model and MTP draft-layer files for an installed Strata or Maya model."""
    try:
        vid = await strata_manager.update_installed_strata(body.id)
    except strata_manager.StrataError as exc:
        raise HTTPException(409, str(exc)) from exc
    return {"ok": True, "id": vid, "status": await strata_manager.status()}


class UpdateAllModelsIn(BaseModel):
    only_outdated: bool = False


@router.post("/update-all-models", dependencies=_admin)
async def strata_update_all_models(body: UpdateAllModelsIn | None = None) -> dict:
    """Enqueue installed Strata/Maya models for sequential background file refresh."""
    try:
        state = await strata_manager.start_update_all_models(
            only_outdated=bool(body.only_outdated) if body else False
        )
    except strata_manager.StrataError as exc:
        raise HTTPException(409, str(exc)) from exc
    return {"ok": True, "bulk_update": state, "status": await strata_manager.status()}


@router.delete("/update-all-models", dependencies=_admin)
async def strata_cancel_update_all_models() -> dict:
    """Cancel the running bulk model-file update queue."""
    state = await strata_manager.cancel_update_all_models()
    return {"ok": True, "bulk_update": state, "status": await strata_manager.status()}


@router.post("/quants/{model}/move-disk", dependencies=_admin)
async def strata_move_quant_disk(model: str, body: MoveDiskIn) -> dict:
    """Move an installed Strata or Project Maya model between primary and extra disks."""
    try:
        res = await strata_manager.move_quant_disk(model, body.target_disk)
    except strata_manager.StrataError as exc:
        raise HTTPException(409, str(exc)) from exc
    return {"ok": True, **res, "status": await strata_manager.status()}


@router.delete("/install", dependencies=_admin)
async def strata_install_stop() -> dict:
    try:
        await strata_lifecycle.stop_installer()
        await maya_lifecycle.stop_installer()
        await seppia_lifecycle.stop_installer()
    except strata_manager.StrataError as exc:
        raise HTTPException(409, str(exc)) from exc
    strata_manager.invalidate_status_cache()
    return {"ok": True, "status": await strata_manager.status()}


@router.put("/config", dependencies=_admin)
async def strata_config(
    body: ConfigIn,
    db: AsyncSession = Depends(get_db),
    user: UserInfo = Depends(get_current_user),
) -> dict:
    desired = strata_manager.read_desired()
    moved: list[str] = []
    try:
        vid = strata_manager.resolve_variant(body.family, body.model)
        strata_manager.check_quant_fits_disk(vid)
        # Context, images and Loop are recorded in a quant's run config at setup:
        # an installed quant needs a setup pass (no new download) to change them.
        installed = vid in strata_manager.installed_quants()
        recorded = strata_manager.installed_settings(vid) if installed else {}
        fam_id = strata_manager.QUANTS[vid]["family"]
        supports_loop = strata_manager.family_supports_loop(fam_id)
        want_loop = (
            bool(body.loop if body.loop is not None else desired.get("loop", False))
            if supports_loop
            else False
        )
        rec_loop = (
            desired.get("loop", False) if recorded.get("loop") is None else bool(recorded["loop"])
        )
        recorded_vision = (
            desired["vision"] if recorded.get("vision") is None else recorded["vision"]
        )
        context_changed = body.context != (recorded.get("context") or desired["context"])
        vision_changed = body.vision != recorded_vision
        loop_changed = supports_loop and want_loop != rec_loop
        eng_vid = strata_manager.variant_engine(vid)
        is_maya = eng_vid == "maya"
        is_seppia = eng_vid == "seppia"
        # All Maya engines except maya_hy4 accept --max-context directly in args without a setup pass.
        # Seppia applies context/vision/KV/drafter/sampling flags directly on restart without setup.
        maya_needs_setup = vision_changed or (fam_id == "maya_hy4" and context_changed)
        settings_changed = (
            False
            if is_seppia
            else (
                maya_needs_setup if is_maya else (context_changed or vision_changed or loop_changed)
            )
        )
        plan = strata_manager.ram_plan(vid, body.context)
        new_key = strata_manager.catalog_key(vid)
        blockers = _follow_blockers(new_key, body.vision)
        if blockers:
            raise strata_manager.StrataError(
                "Перенос назначений заблокирован: " + "; ".join(blockers)
            )
        if supports_loop:
            strata_manager.write_runtime(qwen4_loop=want_loop)
            try:
                from sqlalchemy import select

                from app.ai.model_registry import set_capability_override
                from app.db.models import ModelRuntimeOverride

                set_capability_override(new_key, loop_supported=True, loop_enabled=want_loop)
                existing_row = await db.scalar(
                    select(ModelRuntimeOverride).where(ModelRuntimeOverride.model_key == new_key)
                )
                caps_blob = dict((existing_row.capabilities or {}) if existing_row else {})
                caps_blob["loop_supported"] = True
                caps_blob["loop_enabled"] = want_loop
                await model_runtime_store.persist_model_override(
                    db,
                    model_key=new_key,
                    capabilities=caps_blob,
                )
                await db.commit()
                await model_runtime_store.hydrate_runtime_cache(db)
            except Exception as exc:  # noqa: BLE001
                logger.warning("strata_config_loop_sync_failed", error=str(exc)[:200])
        has_override_fields = body.reset_recommended or any(
            v is not None
            for v in (
                body.temperature,
                body.top_p,
                body.top_k,
                body.min_p,
                body.thinking_enabled,
                body.thinking_level,
                body.thinking_budget,
                body.vision_device,
                body.vram_reserve_gb,
                body.kv_type,
                body.drafting,
                body.parallel,
            )
        )
        if body.parallel is not None:
            want_par = 1 if (supports_loop and want_loop) else int(body.parallel)
            pmax = strata_manager.parallel_max(vid)
            if pmax <= 1 and want_par != 1:
                raise strata_manager.StrataError(
                    "Этот движок поддерживает только 1 параллельный запрос"
                )
            if not (1 <= want_par <= pmax):
                raise strata_manager.StrataError(
                    f"Количество параллельных агентов для этой модели должно быть от 1 до {pmax}"
                )
            strata_manager.check_vram_fit(vid, body.context, vision=body.vision, parallel=want_par)
        if has_override_fields:
            strata_manager.write_variant_override(
                vid,
                reset=body.reset_recommended,
                temperature=body.temperature,
                top_p=body.top_p,
                top_k=body.top_k,
                min_p=body.min_p,
                thinking_enabled=body.thinking_enabled,
                thinking_level=body.thinking_level,
                thinking_budget=body.thinking_budget,
                vision_device=body.vision_device,
                vram_reserve_gb=body.vram_reserve_gb,
                kv_type=body.kv_type,
                drafting=body.drafting,
                parallel=body.parallel,
            )
        reinstall_for_dmtp5 = (
            strata_manager._runtime_profile(vid) == "nemochonk_shape"
            and body.drafting == "mtp"
            and strata_manager._nemochonk_dmtp5_container_path(vid) is None
        )
        strata_manager.write_desired(
            model=vid,
            context=body.context,
            vision=body.vision,
            loop=want_loop,
            reinstall=installed
            and (
                settings_changed
                or strata_manager.ram_setup_needed(vid, plan)
                or reinstall_for_dmtp5
            )
            or (desired["reinstall_pending"] and vid == desired["id"]),
            ram=plan,
        )
        if vid != desired["id"]:
            await _apply_recommended_model_params(db, vid, loop=want_loop)
        elif has_override_fields:
            await _sync_recommended_agent_and_routing(
                db, vid, strata_manager.effective_variant_settings(vid)
            )
        strata_manager.apply_runtime_keys()
        old_key = strata_manager.catalog_key(desired["id"]) if desired["known"] else None
        if new_key != old_key:
            moved = await _follow(db, user, new_key)
        restarted = await strata_manager.restart_if_running()
    except strata_manager.StrataError as exc:
        raise HTTPException(409, str(exc)) from exc
    return {
        "ok": True,
        "restarted": restarted,
        "moved": moved,
        "status": await strata_manager.status(),
    }


class RuntimeIn(BaseModel):
    idle_unload_s: int | None = None
    free_comfyui: bool | None = None
    parallel: int | None = None
    conversation_cache_mib: int | None = None
    ram_reserve_gb: int | None = None
    prompt_cache_spread: bool | None = None
    agent_cache_optimize: bool | None = None
    qwen4_effort: str | None = None
    qwen4_mtp_mode: str | None = None
    qwen4_loop: bool | None = None
    ling32_mtp_mode: str | None = None
    ling32_turbo_ssd: bool | None = None
    ling32_vision_device: str | None = None
    ling32_vision_max_pixels: int | None = None
    ling32_thinking: str | None = None
    auto_refresh_catalog: bool | None = None
    auto_update_engines: bool | None = None
    auto_update_model_files: bool | None = None


@router.put("/runtime", dependencies=_admin)
async def strata_runtime(body: RuntimeIn) -> dict:
    """Idle unload, ComfyUI hand-off, parallel slots, conversation cache, RAM reserve, agent caching, Qwen4 options.

    Applied by a restart: Strata reads them at start. A new RAM reserve also
    changes the container's memory limit (the container is recreated) and,
    when the expert placement must change, runs a setup pass (no download).
    """
    try:
        before = strata_manager.read_runtime()["ram_reserve_gb"]
        strata_manager.write_runtime(
            idle_unload_s=body.idle_unload_s,
            free_comfyui=body.free_comfyui,
            parallel=body.parallel,
            conversation_cache_mib=body.conversation_cache_mib,
            ram_reserve_gb=body.ram_reserve_gb,
            prompt_cache_spread=body.prompt_cache_spread,
            agent_cache_optimize=body.agent_cache_optimize,
            qwen4_effort=body.qwen4_effort,
            qwen4_mtp_mode=body.qwen4_mtp_mode,
            qwen4_loop=body.qwen4_loop,
            ling32_mtp_mode=body.ling32_mtp_mode,
            ling32_turbo_ssd=body.ling32_turbo_ssd,
            ling32_vision_device=body.ling32_vision_device,
            ling32_vision_max_pixels=body.ling32_vision_max_pixels,
            ling32_thinking=body.ling32_thinking,
            auto_refresh_catalog=body.auto_refresh_catalog,
            auto_update_engines=body.auto_update_engines,
            auto_update_model_files=body.auto_update_model_files,
        )
        strata_manager.apply_runtime_keys()
        recreated = False
        setup_pass = False
        if body.ram_reserve_gb is not None and body.ram_reserve_gb != before:
            desired = strata_manager.read_desired()
            vid = desired["id"]
            plan = strata_manager.ram_plan(vid, desired["context"])
            setup_pass = (
                vid in strata_manager.installed_quants()
                and strata_manager.ram_setup_needed(vid, plan)
            )
            strata_manager.write_desired(
                model=vid,
                context=desired["context"],
                vision=desired["vision"],
                reinstall=setup_pass or desired["reinstall_pending"],
                ram=plan,
            )
            recreated = await strata_lifecycle.apply_memory_limit()
        restarted = recreated or await strata_manager.restart_if_running()
    except strata_manager.StrataError as exc:
        raise HTTPException(409, str(exc)) from exc
    return {
        "ok": True,
        "restarted": restarted,
        "setup_pass": setup_pass,
        "status": await strata_manager.status(),
    }


# ── Version, update, install, uninstall ─────────────────────────────────────


class StrataServerIn(BaseModel):
    from_source: bool = False
    prefer_prebuilt: bool = False
    archs: str | None = None


@router.get("/update", dependencies=_admin)
async def strata_update_info(refresh: bool = False) -> dict:
    if refresh:
        await strata_lifecycle.latest_release(force=True)
    return await strata_lifecycle.update_info()


@router.post("/update", dependencies=_admin)
async def strata_update(body: StrataServerIn | None = None) -> dict:
    """Build or pull the newest Strata release and recreate the server on it (models stay)."""
    body = body or StrataServerIn()
    try:
        result = await strata_lifecycle.start_update(
            from_source=body.from_source,
            prefer_prebuilt=body.prefer_prebuilt,
            archs=body.archs,
        )
    except strata_manager.StrataError as exc:
        raise HTTPException(409, str(exc)) from exc
    strata_manager.invalidate_status_cache()
    return {"ok": True, **result, "status": await strata_manager.status()}


@router.post("/update/retry", dependencies=_admin)
async def strata_update_retry() -> dict:
    """Apply a finished build again after its apply step failed."""
    await strata_lifecycle.retry_apply()
    strata_manager.invalidate_status_cache()
    return {"ok": True, "status": await strata_manager.status()}


@router.delete("/update/job", dependencies=_admin)
async def strata_update_dismiss() -> dict:
    """Stop a build / forget a failed one."""
    await strata_lifecycle.dismiss_job()
    strata_manager.invalidate_status_cache()
    return {"ok": True, "status": await strata_manager.status()}


@router.post("/server", dependencies=_admin)
async def strata_server_install(body: StrataServerIn | None = None) -> dict:
    """Install Strata: the image (pulled, feed-built, or source-compiled) and its container."""
    body = body or StrataServerIn()
    try:
        result = await strata_lifecycle.install_server(
            from_source=body.from_source, archs=body.archs
        )
    except strata_manager.StrataError as exc:
        raise HTTPException(409, str(exc)) from exc
    strata_manager.invalidate_status_cache()
    return {"ok": True, **result, "status": await strata_manager.status()}


@router.delete("/server", dependencies=_admin)
async def strata_server_uninstall(
    wipe_models: bool = False,
    db: AsyncSession = Depends(get_db),
    user: UserInfo = Depends(get_current_user),
) -> dict:
    """Uninstall Strata. The GPU and the moved slots go back to Ollama first."""
    restored: list[str] = []
    try:
        if gpu_runtime.current_owner() == gpu_runtime.STRATA:
            await strata_manager.stop_strata()
            restored = await _restore_slots(db, user) + await _restore_tasks(db)
        result = await strata_lifecycle.uninstall(wipe_models=wipe_models)
    except strata_manager.StrataError as exc:
        raise HTTPException(409, str(exc)) from exc
    strata_manager.invalidate_status_cache()
    logger.info("strata_uninstall", wipe_models=wipe_models, restored=restored, by=user.sub)
    return {"ok": True, "restored": restored, **result, "status": await strata_manager.status()}


@router.get("/access", dependencies=_admin)
async def strata_access() -> dict:
    """What another machine on the LAN needs: the published address and the key."""
    from app.config import settings

    base = (settings.strata_public_url or "").rstrip("/")
    return {
        "url": base or None,
        "openai_base_url": f"{base}/v1" if base else None,
        "api_key": settings.strata_api_key or None,
    }


@router.get("/logs", dependencies=_admin)
async def strata_logs(lines: int = 200) -> dict:
    try:
        return {"lines": await strata_manager.log_tail(max(10, min(lines, 2000)))}
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(502, str(exc)[:300]) from exc


# ── Project Maya (mw00/project-maya) lifecycle ──────────────────────────────


class MayaInstallIn(BaseModel):
    archs: str | None = None
    force: bool = False


@router.get("/maya/update", dependencies=_admin)
async def maya_update_info(refresh: bool = False) -> dict:
    if refresh:
        await maya_lifecycle.latest_release(force=True)
    return await maya_lifecycle.update_info()


@router.post("/maya/update", dependencies=_admin)
async def maya_update(body: MayaInstallIn | None = None) -> dict:
    try:
        result = await maya_lifecycle.start_update(
            archs=body.archs if body else None,
            force=bool(body.force) if body else False,
        )
    except strata_manager.StrataError as exc:
        raise HTTPException(409, str(exc)) from exc
    strata_manager.invalidate_status_cache()
    return {"ok": True, **result, "status": await strata_manager.status()}


@router.post("/maya/update/retry", dependencies=_admin)
async def maya_update_retry() -> dict:
    await maya_lifecycle.retry_apply()
    strata_manager.invalidate_status_cache()
    return {"ok": True, "status": await strata_manager.status()}


@router.delete("/maya/update/job", dependencies=_admin)
async def maya_update_dismiss() -> dict:
    await maya_lifecycle.dismiss_job()
    strata_manager.invalidate_status_cache()
    return {"ok": True, "status": await strata_manager.status()}


@router.post("/maya/server", dependencies=_admin)
async def maya_server_install(body: MayaInstallIn | None = None) -> dict:
    try:
        result = await maya_lifecycle.install_server(archs=body.archs if body else None)
    except strata_manager.StrataError as exc:
        raise HTTPException(409, str(exc)) from exc
    strata_manager.invalidate_status_cache()
    return {"ok": True, **result, "status": await strata_manager.status()}


@router.delete("/maya/server", dependencies=_admin)
async def maya_server_uninstall(
    wipe_models: bool = False,
    db: AsyncSession = Depends(get_db),
    user: UserInfo = Depends(get_current_user),
) -> dict:
    restored: list[str] = []
    try:
        if (
            gpu_runtime.current_owner() == gpu_runtime.STRATA
            and gpu_runtime.strata_engine() == "maya"
        ):
            await strata_manager.stop_strata()
            restored = await _restore_slots(db, user) + await _restore_tasks(db)
        result = await maya_lifecycle.uninstall(wipe_models=wipe_models)
    except strata_manager.StrataError as exc:
        raise HTTPException(409, str(exc)) from exc
    strata_manager.invalidate_status_cache()
    logger.info("maya_uninstall", wipe_models=wipe_models, restored=restored, by=user.sub)
    return {"ok": True, "restored": restored, **result, "status": await strata_manager.status()}


# ── Seppia (sfumato-ai/seppia) lifecycle ────────────────────────────────────


class SeppiaInstallIn(BaseModel):
    from_source: bool = False
    archs: str | None = None
    force: bool = False


@router.get("/seppia/update", dependencies=_admin)
async def seppia_update_info(refresh: bool = False) -> dict:
    if refresh:
        await seppia_lifecycle.latest_release(force=True)
    return await seppia_lifecycle.update_info()


@router.post("/seppia/update", dependencies=_admin)
async def seppia_update(body: SeppiaInstallIn | None = None) -> dict:
    try:
        result = await seppia_lifecycle.start_update(
            from_source=bool(body.from_source) if body else False,
            archs=body.archs if body else None,
            force=bool(body.force) if body else False,
        )
    except strata_manager.StrataError as exc:
        raise HTTPException(409, str(exc)) from exc
    strata_manager.invalidate_status_cache()
    return {"ok": True, **result, "status": await strata_manager.status()}


@router.post("/seppia/update/retry", dependencies=_admin)
async def seppia_update_retry() -> dict:
    await seppia_lifecycle.retry_apply()
    strata_manager.invalidate_status_cache()
    return {"ok": True, "status": await strata_manager.status()}


@router.delete("/seppia/update/job", dependencies=_admin)
async def seppia_update_dismiss() -> dict:
    await seppia_lifecycle.dismiss_job()
    strata_manager.invalidate_status_cache()
    return {"ok": True, "status": await strata_manager.status()}


@router.post("/seppia/server", dependencies=_admin)
async def seppia_server_install(body: SeppiaInstallIn | None = None) -> dict:
    try:
        result = await seppia_lifecycle.install_server(
            from_source=bool(body.from_source) if body else False,
            archs=body.archs if body else None,
        )
    except strata_manager.StrataError as exc:
        raise HTTPException(409, str(exc)) from exc
    strata_manager.invalidate_status_cache()
    return {"ok": True, **result, "status": await strata_manager.status()}


@router.delete("/seppia/server", dependencies=_admin)
async def seppia_server_uninstall(
    wipe_models: bool = False,
    db: AsyncSession = Depends(get_db),
    user: UserInfo = Depends(get_current_user),
) -> dict:
    restored: list[str] = []
    try:
        if (
            gpu_runtime.current_owner() == gpu_runtime.STRATA
            and gpu_runtime.strata_engine() == "seppia"
        ):
            await strata_manager.stop_strata()
            restored = await _restore_slots(db, user) + await _restore_tasks(db)
        result = await seppia_lifecycle.uninstall(wipe_models=wipe_models)
    except strata_manager.StrataError as exc:
        raise HTTPException(409, str(exc)) from exc
    strata_manager.invalidate_status_cache()
    logger.info("seppia_uninstall", wipe_models=wipe_models, restored=restored, by=user.sub)
    return {"ok": True, "restored": restored, **result, "status": await strata_manager.status()}
