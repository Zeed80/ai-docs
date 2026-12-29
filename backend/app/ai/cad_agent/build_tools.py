"""Native stateful FreeCAD build tools (P4.0, P4.1, P4.2) for the CAD digitization agent.

Supports both engines seamlessly:
- ``cad_native``: live stateful FreeCAD ``Part`` session in ``cad-freecad-runner``
  (under gVisor + AST allowlist), with named objects, atomic rollback, undo, and
  reproducible ``# STEP("...")`` assembled scripts;
- ``cad_api``: cumulative ``CadBuilder`` steps compiled via ``cad-kernel``.

Binary B-Rep/STEP/STL artifacts live strictly in transient ``ws.runtime_builds``
and are NEVER persisted inside ``params.cad_agent_state``.
"""

from __future__ import annotations

import base64
import io
from typing import Any, Literal

from PIL import Image
from pydantic import BaseModel, Field

from app.ai.cad_agent.tools import CadToolDef, CadToolRegistry, ToolEnvelope
from app.ai.cad_agent.workspace import BuildRecord, CadAgentWorkspace


def _assemble_steps_code(steps: list[dict[str, Any]], engine: str) -> str:
    parts: list[str] = []
    for idx, st in enumerate(steps, start=1):
        if st.get("engine") != engine:
            continue
        sname = st.get("step_name") or f"step_{idx}"
        code = str(st.get("code") or "").rstrip()
        if code:
            parts.append(f'# STEP("{sname}")\n{code}')
    return "\n\n".join(parts)


async def _compile_cad_api_code(code: str) -> tuple[bool, str, dict[str, Any]]:
    from app.ai.cad_api_constructor.builder import CadApiScriptError, execute_cad_api_script
    from app.ai.cad_api_constructor.inspection import summarize_kernel_brep
    from app.services import cad_kernel

    try:
        build_res = execute_cad_api_script(code)
    except CadApiScriptError as exc:
        return False, str(exc), {}
    if build_res.refused:
        return False, f"Скрипт вызвал cad.refuse: {build_res.refusal_reason}", {}
    if build_res.candidate is None:
        return False, "Скрипт не создал геометрию (candidate is None)", {}
    meta: dict[str, str | int | float | bool | None] = {
        k: v
        for k, v in (build_res.part_info or {}).items()
        if isinstance(v, (str, int, float, bool)) or v is None
    }
    meta.setdefault("source", "cad_agent")
    try:
        artifacts = await cad_kernel.compile_candidate(
            build_res.candidate, confirm_assumptions=True, metadata=meta
        )
    except Exception as exc:  # noqa: BLE001
        return False, f"Ошибка компиляции cad-kernel: {exc}", {}

    kr = artifacts.report or {}
    summary = summarize_kernel_brep(build_res.candidate, kr)
    return (
        True,
        "",
        {
            "candidate": build_res.candidate,
            "artifacts": artifacts,
            "kernel_report": kr,
            "brep_summary": summary,
            "measurements": {},
            "part_info": build_res.part_info,
            "pmi": build_res.pmi,
        },
    )


async def _compile_native_snapshot(
    run_res: Any,
    *,
    accepted_steps: list[dict[str, Any]] | None = None,
    step_records: list[Any] | None = None,
    full_code: str = "",
) -> tuple[bool, str, dict[str, Any]]:
    from app.ai.cad_ir.feature_tree import Feature3D, FeatureTreeCandidate
    from app.ai.cad_native.steps import (
        BrepStepRecord,
        make_brep_step_features,
        parse_native_script_steps,
    )
    from app.services import cad_kernel

    if not run_res.ok or not run_res.brep_zlib_b64:
        return False, str(run_res.error or "Не удалось получить B-Rep от cad-freecad-runner"), {}

    features: list[Feature3D] = [
        Feature3D(
            kind="brep",
            params={
                "brep_zlib_b64": run_res.brep_zlib_b64,
                "brep_ref": {"sha256": getattr(run_res, "brep_sha256", "") or ""},
                "measurements": dict(run_res.measurements or {}),
            },
        )
    ]
    if step_records:
        features.extend(make_brep_step_features(list(step_records), body_index=0))
    elif accepted_steps:
        native_steps = [
            s for s in accepted_steps if s.get("engine") == "cad_native" and s.get("code")
        ]
        recs = [
            BrepStepRecord(
                step_index=idx,
                step_name=str(s.get("step_name") or f"step_{idx + 1}"),
                code_fragment=str(s.get("code") or ""),
                volume_after_mm3=(
                    float(s["volume_after_mm3"])
                    if isinstance(s.get("volume_after_mm3"), (int, float))
                    else None
                ),
                volume_delta_mm3=(
                    float(s["volume_delta_mm3"])
                    if isinstance(s.get("volume_delta_mm3"), (int, float))
                    else None
                ),
            )
            for idx, s in enumerate(native_steps)
        ]
        features.extend(make_brep_step_features(recs, body_index=0))
    elif full_code.strip():
        parsed = parse_native_script_steps(full_code)
        total_vol = (run_res.measurements or {}).get("volume_mm3")
        total_vol_f = float(total_vol) if isinstance(total_vol, (int, float)) else None
        recs = [
            BrepStepRecord(
                step_index=idx,
                step_name=name,
                code_fragment=frag,
                volume_after_mm3=(total_vol_f if idx == len(parsed) - 1 else None),
                volume_delta_mm3=(total_vol_f if len(parsed) == 1 else None),
            )
            for idx, (name, frag) in enumerate(parsed)
        ]
        features.extend(make_brep_step_features(recs, body_index=0))

    cand = FeatureTreeCandidate(
        label=(run_res.part_meta or {}).get("name") or "Деталь (cad_native)",
        score=0.92,
        features=features,
    )
    meta: dict[str, str | int | float | bool | None] = {
        k: v
        for k, v in (run_res.part_meta or {}).items()
        if isinstance(v, (str, int, float, bool)) or v is None
    }
    meta.setdefault("source", "cad_agent")
    try:
        artifacts = await cad_kernel.compile_candidate(
            cand, confirm_assumptions=True, metadata=meta
        )
    except Exception as exc:  # noqa: BLE001
        return False, f"Ошибка компиляции B-Rep в cad-kernel: {exc}", {}

    kr = artifacts.report or {}
    meas = dict(run_res.measurements or {})
    bb = kr.get("bounds_mm") or meas.get("bbox") or {}
    summary = {
        "bounds_mm": [
            round(float(bb.get("x") or 0.0), 3),
            round(float(bb.get("y") or 0.0), 3),
            round(float(bb.get("z") or 0.0), 3),
        ],
        "volume_mm3": float(kr.get("volume_mm3") or meas.get("volume_mm3") or 0.0),
        "solid_count": int(kr.get("solid_count") or 1),
        "body_count": len(kr.get("bodies") or []) or 1,
        "diameters_mm": list(meas.get("cylinder_diameters_mm") or []),
        "inner_diameters_mm": list(meas.get("inner_cylinder_diameters_mm") or []),
        "planar_levels_mm": dict(meas.get("planar_levels_mm") or {}),
        "threads": list(kr.get("cosmetic_threads") or []),
        "has_bore": bool(meas.get("inner_cylinder_diameters_mm")),
    }
    return (
        True,
        "",
        {
            "candidate": cand,
            "artifacts": artifacts,
            "kernel_report": kr,
            "brep_summary": summary,
            "measurements": meas,
            "brep_bytes": run_res.brep_bytes,
            "part_info": run_res.part_meta or {},
            "pmi": run_res.pmi_meta or {},
        },
    )


async def ensure_runtime_build(
    ws: CadAgentWorkspace,
    build_id: str | None = None,
) -> tuple[BuildRecord | None, dict[str, Any] | None, str]:
    """Return ``(BuildRecord, runtime_payload, err)``, snapshotting live session or recompiling if cold."""
    bid = build_id or ws.current_build_id or (ws.best_so_far.build_id if ws.best_so_far else None)
    rec = ws.get_build(bid)
    if rec is None:
        return (
            None,
            None,
            "Сборка не найдена; сначала построй модель через build.exec или build.run.",
        )
    rt = ws.runtime_builds.get(rec.build_id)
    if rt is not None:
        return rec, rt, ""

    ok = False
    err = ""
    payload: dict[str, Any] = {}
    if rec.engine == "cad_native":
        from app.ai.cad_native.runner_client import (
            delete_freecad_session,
            execute_freecad_script,
            snapshot_freecad_session,
        )

        used_live_session = False
        if ws.native_session_id and rec.build_id == ws.current_build_id:
            snap_res, assembled = await snapshot_freecad_session(
                ws.native_session_id, target="result"
            )
            if snap_res.ok and snap_res.brep_zlib_b64:
                used_live_session = True
                full_code = (
                    assembled or rec.code or _assemble_steps_code(ws.accepted_steps, "cad_native")
                )
                if assembled and not rec.code.strip():
                    rec.code = assembled
                ok, err, payload = await _compile_native_snapshot(
                    snap_res,
                    accepted_steps=ws.accepted_steps,
                    full_code=full_code,
                )
            else:
                if "истекла" in str(snap_res.error or ""):
                    await delete_freecad_session(ws.native_session_id)
                    ws.native_session_id = None
                if not rec.code.strip():
                    err = str(snap_res.error or "Не удалось получить снимок сессии FreeCAD")
        if not used_live_session and not ok:
            if not rec.code.strip():
                err = err or f"У сборки {rec.build_id} отсутствует код для пересборки."
            else:
                run_res = await execute_freecad_script(rec.code)
                ok, err, payload = await _compile_native_snapshot(run_res, full_code=rec.code)
    else:
        if not rec.code.strip():
            return rec, None, f"У сборки {rec.build_id} отсутствует код для пересборки."
        ok, err, payload = await _compile_cad_api_code(rec.code)

    if not ok:
        rec.ok = False
        rec.error = err
        rec.kernel_summary["compile_error"] = err
        rec.kernel_summary["compiled"] = False
        # R3.3: Roll back uncompiled cad_native steps in both ws.accepted_steps and the live
        # FreeCAD session so session state and accepted_steps never diverge on compile failure.
        if rec.engine == "cad_native" and rec.build_id == ws.current_build_id:
            prev_compiled = next(
                (
                    b
                    for b in reversed(ws.builds)
                    if b.build_id != rec.build_id
                    and b.ok
                    and b.engine == "cad_native"
                    and b.kernel_summary.get("compiled") is True
                ),
                None,
            )
            target_step_count = (
                int(prev_compiled.kernel_summary.get("accepted_step_count") or 0)
                if prev_compiled is not None
                else 0
            )
            rollback_n = max(0, len(ws.accepted_steps) - target_step_count)
            if rollback_n > 0:
                if ws.native_session_id:
                    from app.ai.cad_native.runner_client import (
                        delete_freecad_session,
                        undo_freecad_session,
                    )

                    try:
                        undo_res = await undo_freecad_session(
                            ws.native_session_id, steps=rollback_n
                        )
                    except Exception:  # noqa: BLE001 — fall back to closing session for clean replay
                        undo_res = {"ok": False}
                    if not undo_res.get("ok"):
                        await delete_freecad_session(ws.native_session_id)
                        ws.native_session_id = None
                del ws.accepted_steps[target_step_count:]
            ws.current_build_id = prev_compiled.build_id if prev_compiled is not None else None
        if ws.best_build_id == rec.build_id:
            nxt = ws.best_so_far
            ws.best_build_id = nxt.build_id if nxt is not None else None
        return rec, None, f"Не удалось восстановить сборку {rec.build_id}: {err}"

    if isinstance(payload.get("brep_summary"), dict):
        rec.kernel_summary.update(payload["brep_summary"])
    rec.kernel_summary.pop("compile_error", None)
    rec.kernel_summary["compiled"] = True
    rec.kernel_summary["accepted_step_count"] = len(ws.accepted_steps)
    ws.runtime_builds[rec.build_id] = payload
    return rec, payload, ""


async def _ensure_native_session(ws: CadAgentWorkspace) -> str:
    from app.ai.cad_native.runner_client import create_freecad_session, exec_freecad_session

    if ws.native_session_id:
        return ws.native_session_id
    sid = await create_freecad_session()
    ws.native_session_id = sid
    # Replay prior accepted cad_native steps seamlessly if resuming after worker restart
    for st in ws.accepted_steps:
        if st.get("engine") == "cad_native" and st.get("code"):
            await exec_freecad_session(sid, str(st["code"]), step_name=st.get("step_name"))
    return sid


def _register_compiled_build(
    ws: CadAgentWorkspace,
    *,
    engine: Literal["cad_api", "cad_native"],
    mode: str,
    code: str,
    payload: dict[str, Any],
) -> BuildRecord:
    bid = f"b{len(ws.builds) + 1}"
    summary = dict(payload.get("brep_summary") or {})
    summary["compiled"] = True
    summary["accepted_step_count"] = len(ws.accepted_steps)
    rec = BuildRecord(
        build_id=bid,
        step_index=ws.completed_steps + 1,
        engine=engine,
        mode=mode,
        code=code,
        ok=True,
        kernel_summary=summary,
        deterministic_score=0.1 if int(summary.get("solid_count") or 1) == 1 else 0.0,
    )
    ws.runtime_builds[bid] = payload
    ws.register_build(rec)
    return rec


def _register_lazy_native_build(
    ws: CadAgentWorkspace,
    *,
    mode: str,
    code: str,
    measurements: dict[str, Any],
) -> BuildRecord:
    """Register a cad_native session build from live measurements without compiling B-Rep yet (R2.5)."""
    bid = f"b{len(ws.builds) + 1}"
    bb = measurements.get("bbox") or {}
    bounds_mm = [
        round(float(bb.get("x") or 0.0), 3),
        round(float(bb.get("y") or 0.0), 3),
        round(float(bb.get("z") or 0.0), 3),
    ]
    vol_f = float(measurements.get("volume_mm3") or 0.0)
    solid_cnt = int(measurements.get("solid_count") or 1)
    summary: dict[str, Any] = {
        "bounds_mm": bounds_mm,
        "volume_mm3": vol_f,
        "solid_count": solid_cnt,
        "body_count": solid_cnt,
        "diameters_mm": list(measurements.get("cylinder_diameters_mm") or []),
        "inner_diameters_mm": list(measurements.get("inner_cylinder_diameters_mm") or []),
        "planar_levels_mm": dict(measurements.get("planar_levels_mm") or {}),
        "threads": [],
        "has_bore": bool(measurements.get("inner_cylinder_diameters_mm")),
        "compiled": False,
        "accepted_step_count": len(ws.accepted_steps),
    }
    rec = BuildRecord(
        build_id=bid,
        step_index=ws.completed_steps + 1,
        engine="cad_native",
        mode=mode,
        code=code,
        ok=True,
        kernel_summary=summary,
        deterministic_score=0.1 if solid_cnt == 1 else 0.0,
    )
    ws.session_measurements[bid] = dict(measurements)
    ws.register_build(rec)
    return rec


# ---------------------------------------------------------------------------
# Tool Argument Schemas
# ---------------------------------------------------------------------------


class _ExecArgs(BaseModel):
    code: str = Field(..., description="Фрагмент Python-кода для выполнения в живой сессии")
    engine: Literal["cad_native", "cad_api"] = Field(
        default="cad_native",
        description="Движок построения (cad_native — живая сессия Part; cad_api — CadBuilder)",
    )
    step_name: str | None = Field(
        default=None, description="Короткое имя шага для маркера STEP(...) и отката"
    )


class _EmptyArgs(BaseModel):
    pass


class _BooleanArgs(BaseModel):
    operation: Literal["fuse", "cut", "common"] = Field(..., description="Булева операция")
    target_obj: str = Field(..., description="Имя целевого объекта в сессии (например, body)")
    tool_obj: str = Field(..., description="Имя инструментального объекта (например, bore_tool)")
    assign_to: str = Field(default="result", description="Имя переменной результата")
    step_name: str | None = Field(default=None, description="Имя шага")


class _UndoArgs(BaseModel):
    steps: int = Field(
        default=1, ge=1, le=20, description="Сколько последних принятых шагов откатить"
    )


class _RunArgs(BaseModel):
    script: str = Field(..., description="Полный скрипт или фрагмент для построения")
    engine: Literal["cad_api", "cad_native"] = Field(
        default="cad_api", description="Движок построения"
    )
    mode: Literal["replace", "append_step"] = Field(
        default="replace", description="replace — пересобрать с нуля; append_step — добавить шаг"
    )


class _RenderArgs(BaseModel):
    build_id: str | None = Field(default=None, description="ID сборки (по умолчанию текущая)")
    views: list[str] = Field(
        default_factory=lambda: ["front", "top", "side", "iso"],
        description="Набор проекций для визуальной проверки",
    )
    hidden: bool = Field(
        default=True, description="Показывать скрытые линии на ортогональных видах"
    )


class _InspectArgs(BaseModel):
    build_id: str | None = Field(default=None, description="ID сборки (по умолчанию текущая)")
    query: Literal["summary", "diameters", "faces_at", "planar_levels", "wall_thickness_at"] = (
        Field(default="summary", description="Тип геометрического запроса к B-Rep")
    )
    axis: Literal["x", "y", "z"] | None = Field(
        default=None, description="Ось для faces_at / wall_thickness_at"
    )
    coord_mm: float | None = Field(default=None, description="Координата вдоль оси (мм)")
    tol_mm: float = Field(default=1.0, gt=0.0, le=50.0, description="Допуск поиска граней (мм)")


class _ApiHelpArgs(BaseModel):
    topic: Literal["cad_api", "cad_native", "revolve", "csg", "holes_threads", "pmi"] = Field(
        default="cad_api", description="Раздел справки API"
    )


_API_HELP_TOPICS: dict[str, str] = {
    "cad_api": (
        "CadBuilder (`cad` уже создан, импортируй только `math`):\n"
        "- `cad.set_part(name, designation, material, scale, archetype, mass_kg)`\n"
        "- Тела вращения: `cad.revolve_steps(outer=[{'d':60,'l':20}, ...], bore=[...])`, `cad.revolve_profile(outer_rz, bore_rz)`\n"
        "- Универсальный CSG: `cad.box(size_x_mm, size_y_mm, size_z_mm, base=(x,y,z), op='add'|'cut'|'common')`, "
        "`cad.cylinder(diameter_mm, height_mm, base, direction, op=...)`, `cad.prism(points, span=(lo,hi), plane='XY'|'YZ'|'XZ', op=...)`"
    ),
    "cad_native": (
        "Живая сессия FreeCAD `Part` (разрешены только `FreeCAD`/`App`, `Part`, `math`; задавай `result`):\n"
        "- Примитивы: `Part.makeBox(dx, dy, dz, Vector(x,y,z))`, `Part.makeCylinder(r, h, pos, dir)`, `Part.makeCone(r1, r2, h)`\n"
        "- Эскиз/выдавливание: `Part.Face(Part.makePolygon([...])).extrude(Vector(0,0,h))`\n"
        "- Вращение: `face.revolve(Vector(0,0,0), Vector(0,0,1), 360)`\n"
        "- Булевы: `a.fuse(b)`, `a.cut(b)`, `a.common(b)`, `shape.removeSplitter()`\n"
        "- Метаданные: `PART = {'name': ..., 'material': ...}`, `PMI = {'tolerances': [...], 'threads': [...]}`"
    ),
    "revolve": (
        "Тела вращения: ось +Z от z=0 слева направо. Всегда разделяй `outer` и `bore` (`r_bore < r_outer`).\n"
        "Замыкающее звено считай формулой `l_closing = L_total - sum_known`. "
        "Локальные элементы: `cad.keyway(...)`, `cad.groove(...)`, `cad.cross_hole(...)`, `cad.bolt_circle(...)`, `cad.thread(...)`."
    ),
    "csg": (
        "CSG в глобальных мм: первый вызов `op='add'` создаёт тело; стыкуемые детали перекрывай на 0.5–2 мм для Solids=1.\n"
        "В `cad_api` после булева `op='add'` делай отверстия через `cad.cylinder(..., op='cut')` или `cad.prism(..., op='cut')`."
    ),
    "holes_threads": (
        "Отверстия и резьбы: глухие отверстия — `through=False, depth_mm=...`; резьба в `cad_api` — `cad.thread(spec, diameter_mm, length_mm, axial_start_mm, internal=...)`; "
        "в `cad_native` — номинальный цилиндр выреза + запись в `PMI['threads']`."
    ),
    "pmi": (
        "PMI (только реально указанное на листе): `cad.add_tolerance(...)`, `cad.add_roughness(...)`, "
        "`cad.add_datum(...)`, `cad.add_gdt(...)`, `cad.add_hardness(...)`, `cad.set_technical_requirements([...])`."
    ),
}


# ---------------------------------------------------------------------------
# Tool Registration
# ---------------------------------------------------------------------------


def register_build_tools(registry: CadToolRegistry) -> None:
    """Register P4.0–P4.2 stateful build, render, inspect, and api_help tools."""

    async def _build_exec(ws: CadAgentWorkspace, args: BaseModel) -> ToolEnvelope:
        assert isinstance(args, _ExecArgs)
        ws.active_engine = args.engine
        if args.engine == "cad_native":
            from app.ai.cad_native.runner_client import exec_freecad_session

            sid = await _ensure_native_session(ws)
            res = await exec_freecad_session(sid, args.code, step_name=args.step_name)
            if res.get("session_expired"):
                ws.native_session_id = None
                sid = await _ensure_native_session(ws)
                res = await exec_freecad_session(sid, args.code, step_name=args.step_name)

            if not res.get("ok"):
                if res.get("session_closed"):
                    ws.native_session_id = None
                return ToolEnvelope(
                    ok=False,
                    summary=f"Шаг cad_native отклонён (состояние сохранено): {str(res.get('error') or '')[:260]}",
                    data={"error": res.get("error"), "objects": res.get("objects") or []},
                    warnings=["exec_failed"],
                )

            from app.ai.cad_native.steps import extract_step_name

            prev_vol = 0.0
            for prev_st in reversed(ws.accepted_steps):
                if prev_st.get("engine") == "cad_native" and isinstance(
                    prev_st.get("volume_after_mm3"), (int, float)
                ):
                    prev_vol = float(prev_st["volume_after_mm3"])
                    break
            rmeas = res.get("result_measurements")
            vol_after: float | None = (
                round(float(rmeas["volume_mm3"]), 3)
                if isinstance(rmeas, dict) and isinstance(rmeas.get("volume_mm3"), (int, float))
                else None
            )
            vol_delta: float | None = (
                round(vol_after - prev_vol, 3) if vol_after is not None else None
            )
            resolved_name = extract_step_name(
                args.code, args.step_name or f"step_{len(ws.accepted_steps) + 1}"
            )
            ws.accepted_steps.append(
                {
                    "engine": "cad_native",
                    "step_name": resolved_name,
                    "code": args.code,
                    "volume_after_mm3": vol_after,
                    "volume_delta_mm3": vol_delta,
                }
            )
            objects = res.get("objects") or []
            build_info: dict[str, Any] = {}
            # R2.5: Register lazy build from live session measurements — defer B-Rep snapshot &
            # cad-kernel compilation until verify.*, build.render, or finalize.
            if isinstance(rmeas, dict) and rmeas:
                full_code = str(
                    res.get("assembled_script")
                    or _assemble_steps_code(ws.accepted_steps, "cad_native")
                )
                rec = _register_lazy_native_build(
                    ws,
                    mode="exec",
                    code=full_code,
                    measurements=rmeas,
                )
                build_info = {
                    "build_id": rec.build_id,
                    "bounds_mm": rec.kernel_summary.get("bounds_mm"),
                    "volume_mm3": rec.kernel_summary.get("volume_mm3"),
                    "solid_count": rec.kernel_summary.get("solid_count"),
                    "diameters_mm": rec.kernel_summary.get("diameters_mm") or [],
                    "inner_diameters_mm": rec.kernel_summary.get("inner_diameters_mm") or [],
                    "compiled": False,
                }

            return ToolEnvelope(
                ok=True,
                summary=(
                    f"Шаг cad_native #{len(ws.accepted_steps)} выполнен; объектов в сессии: {len(objects)}"
                    + (
                        f", сборка {build_info['build_id']} ({build_info.get('bounds_mm')} мм, объём {build_info.get('volume_mm3', 0):.0f} мм³)"
                        if build_info.get("build_id")
                        else "."
                    )
                ),
                data={
                    "engine": "cad_native",
                    "step_count": len(ws.accepted_steps),
                    "objects": objects,
                    **build_info,
                },
            )

        # Cumulative cad_api path
        prior_code = _assemble_steps_code(ws.accepted_steps, "cad_api")
        sname = args.step_name or f"step_{len(ws.accepted_steps) + 1}"
        candidate_code = (
            f'{prior_code}\n\n# STEP("{sname}")\n{args.code.rstrip()}'
            if prior_code
            else f'# STEP("{sname}")\n{args.code.rstrip()}'
        )
        ok_c, err_c, payload = await _compile_cad_api_code(candidate_code)
        if not ok_c:
            return ToolEnvelope(
                ok=False,
                summary=f"Шаг cad_api отклонён (предыдущее состояние сохранено): {err_c[:260]}",
                data={"error": err_c},
                warnings=["compile_failed"],
            )
        ws.accepted_steps.append({"engine": "cad_api", "step_name": sname, "code": args.code})
        rec = _register_compiled_build(
            ws, engine="cad_api", mode="exec", code=candidate_code, payload=payload
        )
        return ToolEnvelope(
            ok=True,
            summary=f"Шаг cad_api #{len(ws.accepted_steps)} выполнен → сборка {rec.build_id} (габариты {rec.kernel_summary.get('bounds_mm')}).",
            data={
                "engine": "cad_api",
                "build_id": rec.build_id,
                "step_count": len(ws.accepted_steps),
                "bounds_mm": rec.kernel_summary.get("bounds_mm"),
                "volume_mm3": rec.kernel_summary.get("volume_mm3"),
                "solid_count": rec.kernel_summary.get("solid_count"),
            },
        )

    async def _build_objects(ws: CadAgentWorkspace, _args: BaseModel) -> ToolEnvelope:
        if ws.active_engine == "cad_native" and ws.native_session_id:
            from app.ai.cad_native.runner_client import get_freecad_session_objects

            res = await get_freecad_session_objects(ws.native_session_id)
            if res.get("ok"):
                objs = res.get("objects") or []
                return ToolEnvelope(
                    ok=True,
                    summary=f"В сессии cad_native {len(objs)} объектов, принято шагов: {res.get('step_count', 0)}.",
                    data={
                        "engine": "cad_native",
                        "objects": objs,
                        "step_count": res.get("step_count", 0),
                    },
                )
        rec = ws.get_build(ws.current_build_id)
        return ToolEnvelope(
            ok=True,
            summary=f"Движок {ws.active_engine}, принято шагов: {len(ws.accepted_steps)}, текущая сборка: {ws.current_build_id or 'нет'}.",
            data={
                "engine": ws.active_engine,
                "step_count": len(ws.accepted_steps),
                "steps": [s.get("step_name") for s in ws.accepted_steps],
                "current_build_id": ws.current_build_id,
                "kernel_summary": rec.kernel_summary if rec else {},
            },
        )

    async def _build_boolean(ws: CadAgentWorkspace, args: BaseModel) -> ToolEnvelope:
        assert isinstance(args, _BooleanArgs)
        code = f"{args.assign_to} = {args.target_obj}.{args.operation}({args.tool_obj})"
        return await _build_exec(
            ws,
            _ExecArgs(
                code=code,
                engine="cad_native",
                step_name=args.step_name or f"{args.operation}_{args.target_obj}_{args.tool_obj}",
            ),
        )

    async def _build_undo(ws: CadAgentWorkspace, args: BaseModel) -> ToolEnvelope:
        assert isinstance(args, _UndoArgs)
        if not ws.accepted_steps:
            return ToolEnvelope(
                ok=False, summary="Нет принятых шагов для отката.", warnings=["empty_steps"]
            )
        pop_n = min(args.steps, len(ws.accepted_steps))
        if ws.active_engine == "cad_native" and ws.native_session_id:
            from app.ai.cad_native.runner_client import undo_freecad_session

            res = await undo_freecad_session(ws.native_session_id, steps=pop_n)
            if not res.get("ok"):
                if res.get("session_closed"):
                    ws.native_session_id = None
                return ToolEnvelope(
                    ok=False,
                    summary=f"Ошибка отката сессии: {res.get('error')}",
                    warnings=["undo_failed"],
                )
            del ws.accepted_steps[-pop_n:]
            undo_data: dict[str, Any] = {
                "objects": res.get("objects") or [],
                "step_count": len(ws.accepted_steps),
            }
            if ws.accepted_steps:
                umeas = res.get("result_measurements")
                if not isinstance(umeas, dict):
                    objs = res.get("objects") or []
                    if isinstance(objs, list):
                        res_obj = next(
                            (o for o in objs if isinstance(o, dict) and o.get("name") == "result"),
                            None,
                        )
                        if res_obj is not None:
                            umeas = {
                                "volume_mm3": res_obj.get("volume_mm3") or 0.0,
                                "bbox": res_obj.get("bbox") or {},
                                "solid_count": res_obj.get("solids") or 1,
                            }
                if isinstance(umeas, dict) and umeas:
                    rec = _register_lazy_native_build(
                        ws,
                        mode="undo",
                        code=str(
                            res.get("assembled_script")
                            or _assemble_steps_code(ws.accepted_steps, "cad_native")
                        ),
                        measurements=umeas,
                    )
                    undo_data["build_id"] = rec.build_id
                    undo_data["bounds_mm"] = rec.kernel_summary.get("bounds_mm")
            else:
                ws.current_build_id = None
            return ToolEnvelope(
                ok=True,
                summary=f"Откачено шагов cad_native: {pop_n}. Осталось шагов: {len(ws.accepted_steps)}.",
                data=undo_data,
            )

        del ws.accepted_steps[-pop_n:]
        remaining_code = _assemble_steps_code(ws.accepted_steps, "cad_api")
        if remaining_code:
            ok_c, _err_c, payload = await _compile_cad_api_code(remaining_code)
            if ok_c:
                rec = _register_compiled_build(
                    ws, engine="cad_api", mode="undo", code=remaining_code, payload=payload
                )
                return ToolEnvelope(
                    ok=True,
                    summary=f"Откачено шагов cad_api: {pop_n} → сборка {rec.build_id}.",
                    data={"build_id": rec.build_id, "step_count": len(ws.accepted_steps)},
                )
        return ToolEnvelope(
            ok=True,
            summary=f"Откачено шагов: {pop_n}. Осталось шагов: {len(ws.accepted_steps)}.",
            data={"step_count": len(ws.accepted_steps)},
        )

    async def _build_run(ws: CadAgentWorkspace, args: BaseModel) -> ToolEnvelope:
        assert isinstance(args, _RunArgs)
        if args.mode == "append_step":
            return await _build_exec(ws, _ExecArgs(code=args.script, engine=args.engine))

        ws.active_engine = args.engine
        if ws.native_session_id:
            from app.ai.cad_native.runner_client import delete_freecad_session

            await delete_freecad_session(ws.native_session_id)
            ws.native_session_id = None
        ws.accepted_steps = [
            {"engine": args.engine, "step_name": "full_script", "code": args.script}
        ]

        if args.engine == "cad_native":
            from app.ai.cad_native.runner_client import execute_freecad_script
            from app.ai.cad_native.steps import (
                execute_native_steps_in_session,
                parse_native_script_steps,
            )

            parsed_steps = parse_native_script_steps(args.script)
            if len(parsed_steps) > 1:
                steps_res = await execute_native_steps_in_session(parsed_steps)
                if steps_res.ok and steps_res.run_res is not None:
                    ws.accepted_steps = [
                        {
                            "engine": "cad_native",
                            "step_name": sr.step_name,
                            "code": sr.code_fragment,
                            "volume_after_mm3": sr.volume_after_mm3,
                            "volume_delta_mm3": sr.volume_delta_mm3,
                        }
                        for sr in steps_res.steps
                    ]
                    ok_c, err_c, payload = await _compile_native_snapshot(
                        steps_res.run_res,
                        step_records=steps_res.steps,
                        full_code=args.script,
                    )
                else:
                    ok_c, err_c, payload = False, steps_res.error, {}
            else:
                run_res = await execute_freecad_script(args.script)
                ok_c, err_c, payload = await _compile_native_snapshot(
                    run_res, full_code=args.script
                )
        else:
            ok_c, err_c, payload = await _compile_cad_api_code(args.script)

        if not ok_c:
            ws.accepted_steps.clear()
            return ToolEnvelope(
                ok=False,
                summary=f"Сборка {args.engine} не удалась: {err_c[:280]}",
                data={"error": err_c},
                warnings=["build_failed"],
            )

        rec = _register_compiled_build(
            ws, engine=args.engine, mode="replace", code=args.script, payload=payload
        )
        ks = rec.kernel_summary
        return ToolEnvelope(
            ok=True,
            summary=(
                f"Сборка {rec.build_id} ({args.engine}) успешна: габариты {ks.get('bounds_mm')} мм, "
                f"объём {ks.get('volume_mm3', 0):.0f} мм³, тел={ks.get('solid_count', 1)}."
            ),
            data={
                "build_id": rec.build_id,
                "engine": args.engine,
                "bounds_mm": ks.get("bounds_mm"),
                "volume_mm3": ks.get("volume_mm3"),
                "solid_count": ks.get("solid_count"),
                "diameters_mm": ks.get("diameters_mm") or [],
                "threads": ks.get("threads") or [],
            },
        )

    async def _build_render(ws: CadAgentWorkspace, args: BaseModel) -> ToolEnvelope:
        from app.ai.cad_api_constructor.inspection import (
            is_z_rotational_part,
            render_model_inspection_panel,
        )
        from app.services import cad_kernel

        assert isinstance(args, _RenderArgs)
        rec, rt, err = await ensure_runtime_build(ws, args.build_id)
        if rec is None or rt is None:
            return ToolEnvelope(ok=False, summary=err, warnings=["missing_build"])

        cand = rt["candidate"]
        artifacts = rt["artifacts"]
        brep_summary = rt["brep_summary"]

        proj = await cad_kernel.project_candidate(
            cand, views=("ortho_xz", "ortho_xy", "ortho_yz", "front", "top", "side")
        )
        if not proj:
            return ToolEnvelope(
                ok=False,
                summary="cad-kernel не вернул проекции модели.",
                warnings=["project_empty"],
            )

        panel_png = render_model_inspection_panel(
            proj,
            brep_summary,
            stl_bytes=artifacts.stl,
            is_z_rotational=is_z_rotational_part(cand, brep_summary, rt.get("part_info")),
        )
        img = Image.open(io.BytesIO(panel_png)).convert("RGB")
        if max(img.size) > 1024:
            img.thumbnail((1024, 1024), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        img.save(buf, format="PNG", optimize=True)
        b64 = base64.b64encode(buf.getvalue()).decode("ascii")
        return ToolEnvelope(
            ok=True,
            summary=f"Рендер 6-панельной проверки сборки {rec.build_id} (ISO 1/2/3 + FRONT/TOP/SIDE) готов.",
            data={
                "build_id": rec.build_id,
                "views": args.views,
                "bounds_mm": brep_summary.get("bounds_mm"),
            },
            image_b64=b64,
        )

    async def _build_inspect(ws: CadAgentWorkspace, args: BaseModel) -> ToolEnvelope:
        assert isinstance(args, _InspectArgs)
        bid = (
            args.build_id
            or ws.current_build_id
            or (ws.best_so_far.build_id if ws.best_so_far else None)
        )
        rec = ws.get_build(bid)
        if (
            rec is not None
            and rec.build_id not in ws.runtime_builds
            and rec.build_id in ws.session_measurements
        ):
            kr: dict[str, Any] = {}
            meas = ws.session_measurements[rec.build_id] or {}
            summary = rec.kernel_summary or {}
        else:
            rec, rt, err = await ensure_runtime_build(ws, args.build_id)
            if rec is None or rt is None:
                return ToolEnvelope(ok=False, summary=err, warnings=["missing_build"])
            kr = rt["kernel_report"] or {}
            meas = rt["measurements"] or {}
            summary = rt["brep_summary"] or {}

        if args.query == "summary":
            return ToolEnvelope(
                ok=True,
                summary=f"Инспекция {rec.build_id}: габариты {summary.get('bounds_mm')}, тел={summary.get('solid_count')}.",
                data={"build_id": rec.build_id, "summary": summary},
            )
        if args.query == "diameters":
            cyls = sorted(
                {
                    round(float(f["cylinder_diameter_mm"]), 2)
                    for f in (kr.get("faces") or [])
                    if isinstance(f, dict)
                    and isinstance(f.get("cylinder_diameter_mm"), (int, float))
                }
                | {float(d) for d in (meas.get("cylinder_diameters_mm") or [])}
            )
            inner = sorted({float(d) for d in (meas.get("inner_cylinder_diameters_mm") or [])})
            return ToolEnvelope(
                ok=True,
                summary=f"Диаметры {rec.build_id}: все {cyls}, внутренние {inner}.",
                data={
                    "build_id": rec.build_id,
                    "diameters_mm": cyls,
                    "inner_diameters_mm": inner,
                    "threads": kr.get("cosmetic_threads") or [],
                },
            )
        if args.query == "planar_levels":
            levels = meas.get("planar_levels_mm") or {}
            return ToolEnvelope(
                ok=True,
                summary=f"Плоские уровни {rec.build_id}: X={len(levels.get('x', []))}, Y={len(levels.get('y', []))}, Z={len(levels.get('z', []))}.",
                data={
                    "build_id": rec.build_id,
                    "planar_levels_mm": levels,
                    "bounds_mm": summary.get("bounds_mm"),
                },
            )
        if args.query == "faces_at":
            ax_idx = {"x": 0, "y": 1, "z": 2}.get(args.axis or "z", 2)
            target = float(args.coord_mm or 0.0)
            hits = []
            for f in meas.get("faces_detail") or []:
                bb = f.get("bbox") or []
                if len(bb) == 6 and (bb[ax_idx] - args.tol_mm) <= target <= (
                    bb[ax_idx + 3] + args.tol_mm
                ):
                    hits.append(f)
            return ToolEnvelope(
                ok=True,
                summary=f"Граней вблизи {args.axis or 'z'}={target}±{args.tol_mm} мм: {len(hits)}.",
                data={"build_id": rec.build_id, "faces": hits[:25]},
            )
        # wall_thickness_at
        cyls_outer = sorted(float(d) for d in (meas.get("cylinder_diameters_mm") or []))
        cyls_inner = sorted(float(d) for d in (meas.get("inner_cylinder_diameters_mm") or []))
        radial_walls = [
            round(0.5 * (do - di), 3) for do in cyls_outer for di in cyls_inner if do > di + 0.2
        ]
        levels = (meas.get("planar_levels_mm") or {}).get(args.axis or "z") or []
        slab_gaps = [round(b - a, 3) for a, b in zip(levels, levels[1:]) if (b - a) > 0.2]
        return ToolEnvelope(
            ok=True,
            summary=f"Толщины стенок {rec.build_id}: радиальные {radial_walls[:8]}, плоские {slab_gaps[:8]}.",
            data={
                "build_id": rec.build_id,
                "radial_wall_thicknesses_mm": sorted(set(radial_walls))[:12],
                "planar_slab_thicknesses_mm": sorted(set(slab_gaps))[:12],
            },
        )

    async def _build_api_help(_ws: CadAgentWorkspace, args: BaseModel) -> ToolEnvelope:
        assert isinstance(args, _ApiHelpArgs)
        return ToolEnvelope(
            ok=True,
            summary=f"Справка API по разделу '{args.topic}'.",
            data={"topic": args.topic, "help": _API_HELP_TOPICS[args.topic]},
        )

    for tdef in (
        CadToolDef(
            name="build.exec",
            description=(
                "Выполнить шаг построения в живой сессии FreeCAD (cad_native) или накопительном CadBuilder (cad_api). "
                "В cad_native доступны FreeCAD/App, Part, Vector (не Part.Vector!), math; newDocument/activeDocument "
                "запрещены песочницей — итоговую Part.Shape присваивай в result, паспорт в PART."
            ),
            args_model=_ExecArgs,
            handler=_build_exec,
            cost_class="kernel",
        ),
        CadToolDef(
            name="build.objects",
            description="Показать список именованных 3D-объектов в активной сессии со свойствами (габариты, объём, валидность).",
            args_model=_EmptyArgs,
            handler=_build_objects,
            cost_class="cheap",
        ),
        CadToolDef(
            name="build.boolean",
            description="Выполнить булеву операцию fuse/cut/common над двумя объектами живой сессии FreeCAD.",
            args_model=_BooleanArgs,
            handler=_build_boolean,
            cost_class="kernel",
        ),
        CadToolDef(
            name="build.undo",
            description="Откатить последние N принятых шагов построения в живой сессии.",
            args_model=_UndoArgs,
            handler=_build_undo,
            cost_class="cheap",
        ),
        CadToolDef(
            name="build.run",
            description="Собрать 3D-модель целиком (replace) или добавить шаг (append_step) в cad_api или cad_native.",
            args_model=_RunArgs,
            handler=_build_run,
            cost_class="kernel",
        ),
        CadToolDef(
            name="build.render",
            description="Отрендерить 6-панельную проверку (3 изометрии + FRONT/TOP/SIDE со скрытыми линиями) выбранной сборки.",
            args_model=_RenderArgs,
            handler=_build_render,
            cost_class="kernel",
        ),
        CadToolDef(
            name="build.inspect",
            description="Запросить числовые свойства B-Rep (диаметры, грани у координаты, плоские уровни, толщины стенок).",
            args_model=_InspectArgs,
            handler=_build_inspect,
            cost_class="cheap",
        ),
        CadToolDef(
            name="build.api_help",
            description="Получить краткую шпаргалку по API cad_api, cad_native, revolve, csg, holes_threads или pmi.",
            args_model=_ApiHelpArgs,
            handler=_build_api_help,
            cost_class="cheap",
        ),
    ):
        registry.register(tdef)
