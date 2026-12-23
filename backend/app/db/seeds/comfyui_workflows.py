"""Seed the builtin ComfyUI workflow library from JSON templates on startup.

Templates live in ``aiagent/config/comfyui_workflows/*.json`` (data, not code) so
they can be tuned without touching Python. Builtins are kept in sync on every
startup (insert if missing, refresh the builtin row otherwise). Users never edit
a builtin in place — they duplicate it (``is_builtin=False``), and those user
rows are left untouched here.
"""

from __future__ import annotations

import json
from pathlib import Path

import structlog

logger = structlog.get_logger()

_REL = "aiagent/config/comfyui_workflows"


def _workflow_dir() -> Path:
    """Locate the templates dir robustly, regardless of the process cwd.

    Runtime cwd is the repo root (like other config paths), but tests run from
    ``backend/``. Resolve from this module's location first
    (backend/app/db/seeds/… → repo root), then fall back to cwd-relative.
    """
    here = Path(__file__).resolve()
    # parents: seeds → db → app → backend → repo root
    candidates = [here.parents[4] / _REL, Path(_REL)]
    for cand in candidates:
        if cand.is_dir():
            return cand
    return candidates[0]


_FIELDS = (
    "title",
    "description",
    "category",
    "operation",
    "graph",
    "inject_map",
    "params_schema",
    "base_family",
)


def _load_templates() -> list[dict]:
    templates: list[dict] = []
    wf_dir = _workflow_dir()
    if not wf_dir.is_dir():
        return templates
    for path in sorted(wf_dir.glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if data.get("key"):
                templates.append(data)
        except Exception as exc:  # noqa: BLE001
            logger.warning("comfyui_workflow_template_bad", file=str(path), error=str(exc))
    return templates


async def seed_builtin_workflows(db) -> None:
    """Insert/refresh builtin workflows. Safe to call on every startup."""
    from sqlalchemy import select

    from app.db.models import ComfyWorkflow

    templates = _load_templates()
    shipped_keys = {t["key"] for t in templates}

    # Prune builtin rows whose template was removed/renamed (keep user copies).
    stale = (
        (await db.execute(select(ComfyWorkflow).where(ComfyWorkflow.is_builtin.is_(True))))
        .scalars()
        .all()
    )
    changed = False
    for row in stale:
        if row.key not in shipped_keys:
            await db.delete(row)
            changed = True

    for tpl in templates:
        existing = (
            await db.execute(
                select(ComfyWorkflow).where(
                    ComfyWorkflow.key == tpl["key"],
                    ComfyWorkflow.is_builtin.is_(True),
                )
            )
        ).scalar_one_or_none()
        if existing is None:
            db.add(
                ComfyWorkflow(
                    key=tpl["key"],
                    is_builtin=True,
                    enabled=True,
                    owner_sub=None,
                    title=tpl.get("title", tpl["key"]),
                    description=tpl.get("description"),
                    category=tpl.get("category", "edit"),
                    operation=tpl.get("operation", "edit"),
                    graph=tpl.get("graph", {}),
                    inject_map=tpl.get("inject_map", {}),
                    params_schema=tpl.get("params_schema", {}),
                    base_family=tpl.get("base_family", "qwen"),
                )
            )
            changed = True
        else:
            # Keep the builtin in sync with the shipped template.
            for field in _FIELDS:
                if field in tpl and getattr(existing, field) != tpl[field]:
                    setattr(existing, field, tpl[field])
                    changed = True

    if changed:
        await db.commit()
        logger.info("comfyui_workflows_seeded")
    await repair_stored_workflow_inject_maps(db)


async def repair_stored_workflow_inject_maps(db) -> int:
    """Repair custom workflows whose stored inject_map targets wired graph links
    and backfill empty params_schema + newly supported standard keys."""
    from sqlalchemy import select

    from app.ai.comfyui_client import (
        ComfyUIClient,
        autodetect_inject_map,
        discover_workflow_parameters,
        sanitize_inject_map,
    )
    from app.db.models import ComfyWorkflow

    rows = (
        (await db.execute(select(ComfyWorkflow).where(ComfyWorkflow.is_builtin.is_(False))))
        .scalars()
        .all()
    )
    if not rows:
        return 0

    object_info = None
    try:
        object_info = await ComfyUIClient.from_registry().object_info()
    except Exception:  # noqa: BLE001 — startup must stay non-blocking if ComfyUI offline
        object_info = None

    repaired = 0
    for wf in rows:
        graph = wf.graph or {}
        if not graph:
            continue
        old_map = wf.inject_map or {}
        old_schema = wf.params_schema or {}

        new_graph = graph
        graph_changed = False
        new_map = sanitize_inject_map(new_graph, old_map)
        detected = autodetect_inject_map(new_graph)
        # Fill in newly supported standard parameter keys if not already mapped.
        for std_key in (
            "steps",
            "lora_strength",
            "guidance",
            "sampler_name",
            "scheduler",
            "megapixels",
        ):
            if std_key not in new_map and std_key in detected:
                new_map[std_key] = detected[std_key]

        new_schema = dict(old_schema)
        if not old_schema:
            discovery = discover_workflow_parameters(
                new_graph,
                inject_map=new_map,
                object_info=object_info,
                operation=wf.operation,
            )
            new_schema = discovery["recommended_params_schema"]
            for k, tgt in discovery["recommended_inject_map"].items():
                new_map.setdefault(k, tgt)

        # Upgrade Ideogram 4.6 custom workflows (32px-aligned scaling, exact
        # Ideogram4Scheduler size, Magic Prompt off by default, clean JSON) and
        # remove contradictory "Remove all dimensions..." clauses from custom
        # cleanup/edit workflows that also ask to preserve text/frames.
        from app.ai.ideogram_prompt import (
            is_ideogram4_graph,
            strip_contradictory_cleanup_clause,
            upgrade_ideogram46_workflow_dict,
        )

        if is_ideogram4_graph(new_graph):
            new_graph, new_map, new_schema, ideogram_changed = upgrade_ideogram46_workflow_dict(
                new_graph, new_map, new_schema, operation=wf.operation
            )
            if ideogram_changed:
                graph_changed = True
                if wf.base_family != "ideogram4":
                    wf.base_family = "ideogram4"
        elif wf.operation in ("cleanup", "edit"):
            import copy as _copy

            candidate_graph = _copy.deepcopy(new_graph)
            stripped_any = False
            for node in candidate_graph.values():
                if not isinstance(node, dict):
                    continue
                inputs = node.get("inputs")
                if not isinstance(inputs, dict):
                    continue
                for key in ("text", "prompt", "value", "string"):
                    val = inputs.get(key)
                    if isinstance(val, str):
                        cleaned, did_strip = strip_contradictory_cleanup_clause(val)
                        if did_strip:
                            inputs[key] = cleaned
                            stripped_any = True
            if stripped_any:
                new_graph = candidate_graph
                graph_changed = True

        if graph_changed or new_map != old_map or new_schema != old_schema:
            if graph_changed:
                wf.graph = new_graph
            wf.inject_map = new_map
            wf.params_schema = new_schema
            repaired += 1
            logger.info(
                "comfyui_workflow_inject_map_repaired",
                workflow_id=str(wf.id),
                key=wf.key,
                graph_changed=graph_changed,
                params_count=len(wf.params_schema or {}),
            )
    if repaired:
        await db.commit()
    return repaired
