"""Live checks for the CAD kernel — the one part of this system unit tests cannot reach.

``infra/cad-kernel/server.py`` runs inside its own container with FreeCAD and
OpenCascade; nothing in the test suite executes a line of it. Every guarantee it
makes is therefore only as good as the last time somebody ran a real part
through it, and OCC fails in ways no mock reproduces: a fillet it refuses, a
projection strategy that segfaults the process, a scale it silently ignores.

Run it against a running kernel (from inside the compose network):

    docker exec infra-backend-1 python /app/scripts/cad_kernel_smoke.py

Each check prints PASS/FAIL and the numbers it judged on, so a failure says what
the kernel actually did rather than only that it did not agree.
"""

from __future__ import annotations

import base64
import json
import math
import os
import sys
import time
import urllib.error
import urllib.request
from copy import deepcopy
from pathlib import Path

# An absolute script path makes Python expose ``scripts/`` rather than the
# backend root on sys.path.  Keep the live command documented above runnable in
# both the checkout (``backend/scripts``) and the production image (``/app``).
BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

KERNEL = os.environ.get("CAD_KERNEL_URL", "http://cad-kernel:8092")

# A stepped shaft: Ø80x150 then Ø102x200 then Ø60x120 — the shape every check
# below cuts into, so a failure is about the feature and not about the base.
_SHAFT_PROFILE = [
    {"r": 40.0, "z": 0.0},
    {"r": 40.0, "z": 150.0},
    {"r": 51.0, "z": 150.0},
    {"r": 51.0, "z": 350.0},
    {"r": 30.0, "z": 350.0},
    {"r": 30.0, "z": 470.0},
]


def _feature(kind: str, **params: object) -> dict:
    return {"kind": kind, "params": params, "confidence": 0.9}


def _candidate(*features: dict, label: str = "smoke") -> dict:
    return {
        "features": list(features),
        "score": 0.9,
        "label": label,
        "missing_data": [],
        "correspondences": [],
    }


def _base() -> dict:
    return _feature("revolve", profile_points=_SHAFT_PROFILE)


def _post(path: str, payload: dict, timeout: int = 300) -> tuple[int, object]:
    request = urllib.request.Request(
        f"{KERNEL}{path}",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = response.read()
            if response.headers.get("Content-Type", "").startswith("application/json"):
                return response.status, json.loads(body)
            return response.status, body
    except urllib.error.HTTPError as error:
        raw = error.read().decode("utf-8", "replace")
        try:
            return error.code, json.loads(raw)
        except ValueError:
            return error.code, raw


def _report_from_zip(payload: bytes) -> dict:
    import io
    import zipfile

    with zipfile.ZipFile(io.BytesIO(payload)) as archive:
        return json.loads(archive.read("report.json"))


def _step_from_zip(payload: bytes) -> bytes:
    import io
    import zipfile

    with zipfile.ZipFile(io.BytesIO(payload)) as archive:
        return archive.read("model.step")


def _compile(candidate: dict, *, confirm: bool = True) -> tuple[int, object]:
    return _post(
        "/compile", {"candidate": candidate, "confirm_assumptions": confirm, "metadata": {}}
    )


_results: list[tuple[bool, str, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    _results.append((ok, name, detail))
    print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f"  — {detail}" if detail else ""))


def _localized(report: dict, kind: str) -> bool:
    return any(
        item.get("kind") == kind
        and item.get("status") == "built"
        and item.get("localization_ok") is True
        for item in report.get("feature_results", [])
    )


def _check_incremental_body_cache() -> None:
    """Only an unchanged independent body may bypass OCC boolean rebuild."""
    nonce = f"incremental-smoke:{os.getpid()}:{time.time_ns()}"
    body0 = _feature("extrude", width_mm=10.0, height_mm=8.0, depth_mm=6.0)
    body0.update({"body_index": 0, "source_entity_ids": [f"{nonce}:0"]})
    body1 = _feature("extrude", width_mm=7.0, height_mm=5.0, depth_mm=4.0)
    body1.update({"body_index": 1, "source_entity_ids": [f"{nonce}:1"]})
    first_candidate = _candidate(body0, body1, label="incremental cache smoke")
    first_status, first_payload = _compile(first_candidate)
    if first_status != 200 or not isinstance(first_payload, bytes):
        check("independent-body incremental rebuild", False, f"first HTTP {first_status}")
        return
    first = _report_from_zip(first_payload)

    second_candidate = deepcopy(first_candidate)
    second_candidate["features"][1]["params"]["width_mm"] = 9.0
    second_status, second_payload = _compile(second_candidate)
    if second_status != 200 or not isinstance(second_payload, bytes):
        check("independent-body incremental rebuild", False, f"second HTTP {second_status}")
        return
    second = _report_from_zip(second_payload)
    initial = first.get("incremental_build") or {}
    incremental = second.get("incremental_build") or {}
    ok = (
        initial.get("cache_hit_body_indices") == []
        and initial.get("cache_miss_body_indices") == [0, 1]
        and incremental.get("cache_hit_body_indices") == [0]
        and incremental.get("cache_miss_body_indices") == [1]
        and incremental.get("reused_feature_indices") == [0]
        and incremental.get("rebuilt_feature_indices") == [1]
        and incremental.get("full_rebuild") is False
        and second.get("valid") is True
        and (second.get("reopen") or {}).get("valid") is True
    )
    check(
        "independent-body incremental rebuild",
        ok,
        "first "
        f"hit={initial.get('cache_hit_body_indices')} rebuilt={initial.get('rebuilt_feature_indices')}; "
        "second "
        f"hit={incremental.get('cache_hit_body_indices')} reused={incremental.get('reused_feature_indices')} "
        f"rebuilt={incremental.get('rebuilt_feature_indices')}",
    )


def _check_operation_checkpoints() -> None:
    """Reuse only the longest reopened and topology-matched operation prefix."""
    nonce = f"operation-checkpoint-smoke:{os.getpid()}:{time.time_ns()}"
    base = _feature("extrude", width_mm=40.0, height_mm=30.0, depth_mm=10.0)
    base["source_entity_ids"] = [f"{nonce}:base"]
    boss = _feature(
        "boss",
        profile="circle",
        center_x_mm=20.0,
        center_y_mm=15.0,
        diameter_mm=10.0,
        depth_mm=5.0,
    )
    hole = _feature(
        "hole",
        center_x_mm=20.0,
        center_y_mm=15.0,
        diameter_mm=4.0,
        through=True,
    )
    first_candidate = _candidate(base, boss, hole, label="operation checkpoint smoke")
    first_status, first_payload = _compile(first_candidate)
    if first_status != 200 or not isinstance(first_payload, bytes):
        check("operation-level checkpoint rebuild", False, f"first HTTP {first_status}")
        return
    first = _report_from_zip(first_payload)

    second_candidate = deepcopy(first_candidate)
    second_candidate["features"][2]["params"]["diameter_mm"] = 5.0
    second_status, second_payload = _compile(second_candidate)
    if second_status != 200 or not isinstance(second_payload, bytes):
        check("operation-level checkpoint rebuild", False, f"second HTTP {second_status}")
        return
    second = _report_from_zip(second_payload)
    first_incremental = first.get("incremental_build") or {}
    second_incremental = second.get("incremental_build") or {}
    first_body = (first_incremental.get("operation_checkpoints") or [{}])[0]
    second_body = (second_incremental.get("operation_checkpoints") or [{}])[0]
    first_boss = next(
        (
            item
            for item in first_body.get("checkpoints") or []
            if item.get("checkpoint_id") == "profile_operations:0:1"
        ),
        {},
    )
    second_hit = next(
        (
            item
            for item in second_body.get("checkpoints") or []
            if item.get("source") == "cache_hit"
        ),
        {},
    )

    reordered_candidate = deepcopy(second_candidate)
    reordered_candidate["features"] = [base, reordered_candidate["features"][2], boss]
    third_status, third_payload = _compile(reordered_candidate)
    if third_status != 200 or not isinstance(third_payload, bytes):
        check("operation-level checkpoint rebuild", False, f"reordered HTTP {third_status}")
        return
    third = _report_from_zip(third_payload)
    third_incremental = third.get("incremental_build") or {}
    third_body = (third_incremental.get("operation_checkpoints") or [{}])[0]
    ok = (
        first_incremental.get("reused_feature_indices") == []
        and first_incremental.get("rebuilt_feature_indices") == [0, 1, 2]
        and second_incremental.get("reused_feature_indices") == [0, 1]
        and second_incremental.get("rebuilt_feature_indices") == [2]
        and second_incremental.get("full_rebuild") is False
        and second_body.get("checkpoint_hit_id") == "profile_operations:0:1"
        and first_boss.get("topology_signature") == second_hit.get("topology_signature")
        and second_hit.get("brep_valid") is True
        and second_hit.get("manifold") is True
        # Global feature indices are audit addresses. Reordering invalidates
        # the old boss/hole prefix even though the stage vocabulary is equal.
        and third_incremental.get("reused_feature_indices") == [0]
        and third_incremental.get("rebuilt_feature_indices") == [1, 2]
        and third_body.get("checkpoint_hit_id") == "base:0:0"
        and second.get("valid") is True
        and third.get("valid") is True
    )
    check(
        "operation-level checkpoint rebuild",
        ok,
        f"first rebuilt={first_incremental.get('rebuilt_feature_indices')}; "
        f"second hit={second_body.get('checkpoint_hit_id')} "
        f"reused={second_incremental.get('reused_feature_indices')} "
        f"rebuilt={second_incremental.get('rebuilt_feature_indices')}; "
        f"reorder hit={third_body.get('checkpoint_hit_id')} "
        f"reused={third_incremental.get('reused_feature_indices')} "
        f"rebuilt={third_incremental.get('rebuilt_feature_indices')}",
    )


def _check_full_application_pipeline() -> None:
    """Exercise the application boundary around the real kernel end to end.

    The lower-level checks above deliberately speak the kernel protocol
    directly.  This one starts at the normalized reader output and finishes by
    independently reopening the DXF, so a green run also proves that the
    application adapters between those stages still agree with each other.
    """
    import asyncio

    from app.ai.cad_ir.dxf_render import render_ir_to_dxf, verify_dxf_roundtrip
    from app.ai.cad_ir.sheet_from_solid import build_sheet_from_solid
    from app.ai.cad_solid import feature_tree_from_spec, solid_build_gate
    from app.services.cad_kernel import compile_candidate

    spec = {
        "part": "Контрольный полый вал",
        "main_view": {
            "type": "тело вращения",
            "outer": [
                {"diameter_mm": 80.0, "length_mm": 40.0},
                {"diameter_mm": 60.0, "length_mm": 60.0},
            ],
            "bore": [{"diameter_mm": 30.0, "length_mm": 100.0}],
        },
        "views": [{"kind": "section", "label": "А-А"}],
        "dimensions": [
            {"value": "Ø80g6"},
            {"value": "Ø60"},
            {"value": "Ø30"},
            {"value": "40"},
            {"value": "100"},
        ],
        "annotations": [
            {"kind": "roughness", "text": "Ra 1,6", "value": "1,6"},
            {"kind": "datum", "text": "Д", "symbol": "Д"},
            {
                "kind": "tolerance",
                "text": "↗ 0,008 Д",
                "symbol": "runout",
                "value": "0,008",
                "datum_refs": ["Д"],
            },
        ],
    }
    candidate = feature_tree_from_spec(spec)
    if candidate is None:
        check("normalized spec reaches a reopened semantic DXF", False, "no feature tree")
        return
    gate = solid_build_gate(spec, candidate)
    if not gate["allowed"]:
        check(
            "normalized spec reaches a reopened semantic DXF",
            False,
            f"build gate: {gate['blockers']}",
        )
        return

    try:
        artifacts = asyncio.run(
            compile_candidate(
                candidate,
                confirm_assumptions=False,
                metadata={"source": "cad_kernel_smoke", "geometry_only": True},
            )
        )
        sheet = asyncio.run(
            build_sheet_from_solid(
                candidate,
                spec,
                artifacts.report,
                geometry_only=True,
            )
        )
    except Exception as exc:  # noqa: BLE001 - a live smoke must report the boundary failure
        check(
            "normalized spec reaches a reopened semantic DXF",
            False,
            f"{type(exc).__name__}: {exc}",
        )
        return
    if sheet is None:
        check("normalized spec reaches a reopened semantic DXF", False, "no sheet")
        return

    dxf = render_ir_to_dxf(sheet.ir)
    roundtrip = verify_dxf_roundtrip(sheet.ir)
    entity_types = {entity.type for entity in sheet.ir.entities}
    visible_views = sheet.verification.get("view_coverage", {}).get("visible_views", [])
    dimension_texts = [entity.text for entity in sheet.ir.entities if entity.type == "dimension"]
    expected_dimensions = {"40", "100", "Ø80g6", "Ø60", "Ø30"}
    annotation_texts = {entity.text for entity in sheet.ir.entities if entity.type == "annotation"}
    expected_annotations = {"Ra 1,6", "Д", "↗ 0,008 Д"}
    ok = (
        bool(artifacts.report.get("brep_valid"))
        and bool(artifacts.report.get("manifold"))
        and sheet.plan.geometry_only
        and sheet.ir.sheet is not None
        and sheet.ir.sheet.frame is False
        and "section" in visible_views
        and "hatch" in entity_types
        and "dimension" in entity_types
        and set(dimension_texts) == expected_dimensions
        and len(dimension_texts) == len(expected_dimensions)
        and annotation_texts == expected_annotations
        and bool(roundtrip.get("ok"))
        and len(dxf) > 0
    )
    check(
        "normalized spec reaches a reopened semantic DXF",
        ok,
        (
            f"views={visible_views}, entities={len(sheet.ir.entities)}, "
            f"dimensions={dimension_texts}, annotations={sorted(annotation_texts)}, "
            f"roundtrip={roundtrip.get('ok')}"
        ),
    )


def _lug_flange_sketch(pcd_r: float, lug_r: float) -> tuple[list[dict], tuple[float, float], list]:
    """Three lugs on a circle joined by outer tangents, as a boss sketch."""
    import math

    centres = [
        (pcd_r * math.cos(math.radians(90 + 120 * k)), pcd_r * math.sin(math.radians(90 + 120 * k)))
        for k in range(3)
    ]
    tangents = []
    for k in range(3):
        (x1, y1), (x2, y2) = centres[k], centres[(k + 1) % 3]
        length = math.hypot(x2 - x1, y2 - y1)
        nx, ny = (y2 - y1) / length, -(x2 - x1) / length
        if nx * (x1 + x2) + ny * (y1 + y2) < 0:
            nx, ny = -nx, -ny
        tangents.append(((x1 + lug_r * nx, y1 + lug_r * ny), (x2 + lug_r * nx, y2 + lug_r * ny)))
    ox, oy = tangents[-1][1]
    sketch = []
    for k, (start, end) in enumerate(tangents):
        cx, cy = centres[k]
        sketch.append(
            {
                "kind": "arc",
                "to": [start[0] - ox, start[1] - oy],
                "center": [cx - ox, cy - oy],
                "clockwise": False,
            }
        )
        sketch.append({"kind": "line", "to": [end[0] - ox, end[1] - oy]})
    return sketch, (ox, oy), centres


def _check_work_plane_features() -> None:
    """X2 (корпуса): бобышка, карман и отверстие на боковой грани основания.

    До этого бобышка и карман строились только от верхней грани (+Z), и корпус
    с приливом на стенке выразить было нечем. Объём проверяется формулой:
    коробка + цилиндр прилива − карман на другой стенке.
    """
    import math

    width, height, depth = 60.0, 40.0, 30.0
    boss_d, boss_h = 12.0, 8.0
    pocket_w, pocket_h, pocket_d = 20.0, 10.0, 5.0
    box = _feature("extrude", width_mm=width, height_mm=height, depth_mm=depth)
    boss = _feature(
        "boss",
        profile="circle",
        diameter_mm=boss_d,
        depth_mm=boss_h,
        center_x_mm=width / 2,
        center_y_mm=depth / 2,
        on_plane="front",
    )
    pocket = _feature(
        "pocket",
        profile="rectangle",
        width_mm=pocket_w,
        height_mm=pocket_h,
        depth_mm=pocket_d,
        center_x_mm=depth / 2,
        center_y_mm=height / 2,
        on_plane="left",
    )
    status, body = _compile(_candidate(box, boss, pocket, label="work-plane"))
    check("work plane: боковые элементы собираются", status == 200, str(body)[:160])
    if status != 200:
        return
    report = _report_from_zip(body)
    expected = (
        width * height * depth
        + math.pi * (boss_d / 2) ** 2 * boss_h
        - pocket_w * pocket_h * pocket_d
    )
    volume = float(report["volume_mm3"])
    check(
        "work plane: объём = коробка + прилив на стенке − карман на стенке",
        abs(volume - expected) <= 0.5,
        f"{volume:.2f} против {expected:.2f}",
    )
    bounds = report["bounds_mm"]
    # Прилив выходит наружу грани Y=0, карман идёт внутрь — габарит по Y растёт.
    check(
        "work plane: прилив вышел наружу той грани, на которой стоит",
        abs(float(bounds["y"]) - (height + boss_h)) <= 0.01,
        str(bounds),
    )
    check(
        "work plane: B-Rep валиден и одно тело",
        bool(report.get("brep_valid")) and report.get("solid_count") == 1,
        f"valid={report.get('brep_valid')} solids={report.get('solid_count')}",
    )
    reopen = report.get("reopen") or {}
    check(
        "work plane: STEP переоткрывается тем же объёмом",
        bool(reopen.get("valid")) and abs(float(reopen.get("volume_mm3") or 0) - volume) <= 0.5,
        str(reopen)[:160],
    )
    deep = _feature(
        "pocket",
        profile="circle",
        diameter_mm=10.0,
        depth_mm=depth + 5.0,
        center_x_mm=depth / 2,
        center_y_mm=height / 2,
        on_plane="left",
    )
    status, body = _compile(_candidate(box, deep, label="work-plane-deep"))
    check(
        "work plane: карман глубже материала под гранью отвергнут",
        status == 422,
        str(body)[:160],
    )
    status, body = _compile(
        _candidate(
            _feature("revolve", profile_points=[{"r": 5.0, "z": 0.0}, {"r": 5.0, "z": 20.0}]),
            _feature(
                "boss",
                profile="circle",
                diameter_mm=4.0,
                depth_mm=2.0,
                center_x_mm=0.0,
                center_y_mm=0.0,
                on_plane="left",
            ),
            label="work-plane-revolve",
        )
    )
    check(
        "work plane: на теле вращения рабочая плоскость отвергнута",
        status == 422,
        str(body)[:160],
    )


def _check_body_placement() -> None:
    """X3 (сварные узлы, сборки): тело ставится туда, где его показывает лист.

    Раньше несколько тел раскладывались условным сдвигом с предупреждением
    «взаимное расположение не прочитано». С прочитанным размещением — стойка
    100×10×10, поставленная на плиту 100×60×10, даёт габарит плиты с высотой
    плиты + стойки, одним составом, без предупреждения о раскладке.
    """
    plate = _feature("extrude", width_mm=100.0, height_mm=60.0, depth_mm=10.0)
    post = _feature(
        "extrude",
        width_mm=100.0,
        height_mm=10.0,
        depth_mm=10.0,
        placement={"position_mm": [0.0, 25.0, 10.0], "axis": [0.0, 0.0, 1.0], "angle_deg": 0.0},
    )
    post["body_index"] = 1
    status, body = _compile(_candidate(plate, post, label="placement"))
    check("placement: два тела с размещением собираются", status == 200, str(body)[:160])
    if status != 200:
        return
    report = _report_from_zip(body)
    bounds = report["bounds_mm"]
    check(
        "placement: стойка стоит на плите (высота 20, ширина 100, глубина 60)",
        abs(float(bounds["z"]) - 20.0) <= 0.01
        and abs(float(bounds["x"]) - 100.0) <= 0.01
        and abs(float(bounds["y"]) - 60.0) <= 0.01,
        str(bounds),
    )
    warnings = " ".join(report.get("warnings") or [])
    check(
        "placement: предупреждения о раскладке нет",
        "не прочитано" not in warnings,
        warnings[:160],
    )
    turned = dict(post)
    turned["params"] = {
        **post["params"],
        "placement": {"position_mm": [60.0, 0.0, 10.0], "axis": [0.0, 0.0, 1.0], "angle_deg": 90.0},
    }
    status, body = _compile(_candidate(plate, turned, label="placement-turned"))
    bounds = _report_from_zip(body)["bounds_mm"] if status == 200 else {}
    check(
        "placement: поворот на 90° кладёт стойку поперёк",
        status == 200 and abs(float(bounds.get("y", 0)) - 100.0) <= 0.01,
        str(bounds),
    )

    # Boolean operands without explicit placement must NOT receive artificial Y layout offset.
    box_a = _feature("extrude", width_mm=100.0, height_mm=50.0, depth_mm=10.0)
    box_b = _feature("extrude", width_mm=20.0, height_mm=20.0, depth_mm=40.0)
    box_b["body_index"] = 1
    fuse_ab = _feature("boolean", operation="fuse", target_body_index=0, tool_body_index=1)
    status, body = _compile(_candidate(box_a, box_b, fuse_ab, label="boolean-no-layout-offset"))
    if status == 200:
        rep = _report_from_zip(body)
        b_ab = rep["bounds_mm"]
        v_ab = float(rep.get("volume_mm3") or 0.0)
        check(
            "boolean fuse без placement не сдвигает операнд по Y (100×50×40, V=62000)",
            abs(float(b_ab["x"]) - 100.0) <= 0.01
            and abs(float(b_ab["y"]) - 50.0) <= 0.01
            and abs(float(b_ab["z"]) - 40.0) <= 0.01
            and abs(v_ab - 62000.0) < 1.0,
            f"bounds={b_ab}, vol={v_ab}",
        )
    else:
        check(
            "boolean fuse без placement не сдвигает операнд по Y (100×50×40, V=62000)",
            False,
            str(body)[:160],
        )

    # Frame-style {origin, axis} placement on a base body must actually translate/orient it.
    shifted_plate = _feature("extrude", width_mm=40.0, height_mm=30.0, depth_mm=10.0)
    shifted_top = _feature(
        "extrude",
        width_mm=20.0,
        height_mm=20.0,
        depth_mm=15.0,
        placement={"origin": [0.0, 0.0, 10.0], "axis": [0.0, 0.0, 1.0]},
    )
    shifted_top["body_index"] = 1
    fuse_shifted = _feature("boolean", operation="fuse", target_body_index=0, tool_body_index=1)
    status, body = _compile(
        _candidate(shifted_plate, shifted_top, fuse_shifted, label="placement-origin-frame")
    )
    if status == 200:
        rep = _report_from_zip(body)
        b_sh = rep["bounds_mm"]
        check(
            "placement {origin, axis} на базовом теле сдвигает его по Z на 10 мм (Z=25)",
            abs(float(b_sh["z"]) - 25.0) <= 0.01,
            str(b_sh),
        )
    else:
        check(
            "placement {origin, axis} на базовом теле сдвигает его по Z на 10 мм (Z=25)",
            False,
            str(body)[:160],
        )


def _check_flange_on_axial_station() -> None:
    """A sleeve with a three-lug flange midway along its axis (test-drawings
    part_03): the boss starts at an axial station, reaches past the turned
    radius, and adds only the ring outside the body — a solid footprint would
    fill the bore (probe 2026-09-16: 157 mm3 inside a Ø11 bore)."""
    import math

    profile = [
        {"r": 7.5, "z": 0.0},
        {"r": 7.5, "z": 4.0},
        {"r": 6.5, "z": 4.0},
        {"r": 6.5, "z": 18.0},
        {"r": 7.5, "z": 18.0},
        {"r": 7.5, "z": 24.0},
    ]
    sleeve = _feature(
        "revolve", profile_points=profile, bore_points=[{"r": 5.5, "z": 0.0}, {"r": 5.5, "z": 24.0}]
    )
    pcd_r, lug_r, station, thickness = 12.5, 4.0, 10.0, 2.0
    sketch, (ox, oy), centres = _lug_flange_sketch(pcd_r, lug_r)
    flange = _feature(
        "boss",
        profile="sketch",
        sketch_profile=sketch,
        center_x_mm=ox,
        center_y_mm=oy,
        depth_mm=thickness,
        axial_start_mm=station,
    )
    holes = [
        _feature(
            "pocket",
            profile="circle",
            diameter_mm=2.5,
            center_x_mm=cx,
            center_y_mm=cy,
            depth_mm=thickness,
            axial_start_mm=station,
        )
        for cx, cy in centres
    ]
    status, payload = _compile(_candidate(sleeve, flange, *holes, label="sleeve+flange"))
    if status != 200:
        check("flange on an axial station builds", False, f"HTTP {status}: {str(payload)[:300]}")
        return
    report = _report_from_zip(payload)
    body = math.pi * (7.5**2 * 10 + 6.5**2 * 14 - 5.5**2 * 24)
    side = pcd_r * math.sqrt(3)
    footprint = math.sqrt(3) / 4 * side**2 + 3 * side * lug_r + math.pi * lug_r**2
    ring = (footprint - math.pi * 6.5**2) * thickness
    expected = body + ring - 3 * math.pi * 1.25**2 * thickness
    volume = float(report["volume_mm3"])
    check(
        "flange on an axial station builds as a ring, bore clear, holes cut",
        report["brep_valid"]
        and report["solid_count"] == 1
        and abs(volume - expected) < 1.0
        and abs(float(report["bounds_mm"]["z"]) - 24.0) < 1e-6,
        f"V={volume:.2f} expected {expected:.2f}",
    )
    status, payload = _compile(
        _candidate(
            _feature("extrude", width_mm=40.0, height_mm=40.0, depth_mm=5.0),
            _feature(
                "boss",
                profile="circle",
                diameter_mm=5.0,
                center_x_mm=10.0,
                center_y_mm=10.0,
                depth_mm=2.0,
                axial_start_mm=1.0,
            ),
        )
    )
    check("axial station on a box base is refused", status == 422, f"HTTP {status}")
    status, payload = _compile(
        _candidate(
            sleeve,
            _feature(
                "boss",
                profile="sketch",
                sketch_profile=sketch,
                center_x_mm=ox,
                center_y_mm=oy,
                depth_mm=2.0,
                axial_start_mm=23.0,
            ),
        )
    )
    check("axial station past the part length is refused", status == 422, f"HTTP {status}")


def _check_face_groove() -> None:
    """Кольцевая выточка на торце колеса (test-drawings part_06): обод Ø46 × 6,
    ступица Ø14 × 9, расточка Ø7, выточка Ø16…Ø38 глубиной 2 с левого торца."""
    import math

    gear = _feature(
        "revolve",
        profile_points=[
            {"r": 23.0, "z": 0.0},
            {"r": 23.0, "z": 6.0},
            {"r": 7.0, "z": 6.0},
            {"r": 7.0, "z": 15.0},
        ],
        bore_points=[{"r": 3.5, "z": 0.0}, {"r": 3.5, "z": 15.0}],
    )
    groove = _feature(
        "pocket",
        profile="circle",
        diameter_mm=38.0,
        inner_diameter_mm=16.0,
        center_x_mm=0.0,
        center_y_mm=0.0,
        depth_mm=2.0,
        axial_start_mm=0.0,
    )
    status, payload = _compile(_candidate(gear, groove, label="gear+face groove"))
    if status != 200:
        check("face groove builds", False, f"HTTP {status}: {str(payload)[:300]}")
        return
    report = _report_from_zip(payload)
    body = math.pi * (23.0**2 * 6 + 7.0**2 * 9 - 3.5**2 * 15)
    expected = body - math.pi * (19.0**2 - 8.0**2) * 2
    volume = float(report["volume_mm3"])
    check(
        "face groove cuts a ring from the end face",
        report["brep_valid"] and report["solid_count"] == 1 and abs(volume - expected) < 1.0,
        f"V={volume:.2f} expected {expected:.2f}",
    )


def _check_axial_cross_section() -> None:
    """X1b: вынесенное сечение Б-Б через паз — поперёк оси, из самого тела.
    Вал Ø30, паз 8 × 4 (закрытый) на 20…45: сечение на 30 — круг с вырезом."""
    import math

    shaft = _feature("revolve", profile_points=[{"r": 15.0, "z": 0.0}, {"r": 15.0, "z": 60.0}])
    keyway = _feature(
        "keyway",
        axial_start_mm=20.0,
        length_mm=25.0,
        width_mm=8.0,
        depth_mm=4.0,
        angle_deg=0.0,
        end_type="closed",
    )
    status, payload = _post(
        "/drawing",
        {
            "candidate": _candidate(shaft, keyway, label="keyed shaft"),
            "confirm_assumptions": True,
            "views": [
                {"kind": "front"},
                {
                    "kind": "section",
                    "section_normal": "axis",
                    "section_station_mm": 30.0,
                    "label": "Б-Б",
                },
            ],
            "scale": 1.0,
        },
    )
    if status != 200:
        check("axial cross-section builds", False, f"HTTP {status}: {str(payload)[:300]}")
        return
    section = payload["views"][1]
    (outline,) = section["hatch"]
    area = 0.5 * abs(
        sum(a[0] * b[1] - b[0] * a[1] for a, b in zip(outline, outline[1:] + outline[:1]))
    )
    # Сегмент круга над дном паза ниже хорды: площадь выреза ≈ b × t (± сегмент).
    circle = math.pi * 15.0**2
    notch = area - circle
    bounds = section["bounds_mm"]
    check(
        "axial cross-section is a disk with the keyway notch",
        section["kind"] == "removed_section"
        # Паз срезает контур с одной стороны — полный Ø остаётся по другой оси.
        and abs(max(bounds["u_max"] - bounds["u_min"], bounds["v_max"] - bounds["v_min"]) - 30.0)
        < 0.2
        and -8.0 * 4.0 * 1.2 < notch < -8.0 * 4.0 * 0.8,
        f"area={area:.1f}, circle={circle:.1f}, notch={notch:.1f}",
    )


def _check_housing_section_hatch() -> None:
    """Ф5: разрез корпуса (ось вида +X) — со штриховкой. Контур сечения
    переводился в координаты вида по осям вала и выбрасывался проверкой рамки:
    разрез А-А корпуса выходил без штриховки."""
    box = _feature("extrude", width_mm=100.0, height_mm=60.0, depth_mm=40.0)
    cavity = _feature(
        "pocket",
        profile="rectangle",
        width_mm=80.0,
        height_mm=40.0,
        depth_mm=30.0,
        center_x_mm=50.0,
        center_y_mm=30.0,
    )
    status, payload = _post(
        "/drawing",
        {
            "candidate": _candidate(box, cavity, label="housing"),
            "confirm_assumptions": True,
            "views": [
                {"kind": "front", "x_direction": [1.0, 0.0, 0.0]},
                {"kind": "section", "label": "А-А", "x_direction": [1.0, 0.0, 0.0]},
            ],
            "scale": 1.0,
        },
    )
    if status != 200:
        check("housing section builds", False, f"HTTP {status}: {str(payload)[:300]}")
        return
    section = payload["views"][1]
    check(
        "housing section is hatched",
        len(section.get("hatch") or []) >= 1,
        f"hatch={len(section.get('hatch') or [])}",
    )


def _check_plan_view() -> None:
    """X3: вид сверху (`plan`, наблюдатель на +Z). `side` смотрит снизу: ребро,
    стоящее на основании, в нём скрыто, и план сварного узла был пуст."""
    base = _feature("extrude", width_mm=120.0, height_mm=80.0, depth_mm=10.0)
    rib = {
        **_feature("extrude", width_mm=120.0, height_mm=40.0, depth_mm=6.0),
        "body_index": 1,
    }
    rib["params"]["placement"] = {
        "position_mm": [0.0, 80.0, 10.0],
        "axis": [1.0, 0.0, 0.0],
        "angle_deg": 90.0,
    }
    status, payload = _post(
        "/drawing",
        {
            "candidate": _candidate(base, rib, label="welded bracket"),
            "confirm_assumptions": True,
            "views": [{"kind": "front"}, {"kind": "plan", "x_direction": [-1.0, 0.0, 0.0]}],
            "scale": 1.0,
        },
    )
    if status != 200:
        check("plan view builds", False, f"HTTP {status}: {str(payload)[:300]}")
        return
    plan = payload["views"][1]
    levels = sorted(
        {
            round(abs(item["points"][0][1]), 1)
            for item in plan.get("visible") or []
            if item.get("type") == "line"
            and abs(item["points"][0][1] - item["points"][1][1]) < 1e-6
        }
    )
    # Ребро y 74…80 при основании 0…80: сверху видна его кромка на 74 (|v| = 34).
    check("plan view sees the rib from above", 34.0 in levels, f"levels={levels}")


def _check_true_orientation() -> None:
    """Вид как его видит наблюдатель (``true_orientation``).

    TechDraw отдаёт геометрию с перевёрнутой осью Y: без поправки у вида
    спереди прилив на верхней грани оказывался внизу. Брусок 60 × 40 × 30,
    прилив Ø10 × 5 на верхней грани (+Z): на виде спереди (наблюдатель −Y,
    ширина вправо) его торец — выше тела, v > 0."""
    base = _feature("extrude", width_mm=60.0, height_mm=40.0, depth_mm=30.0)
    boss = {
        "kind": "boss",
        "params": {
            "placement": {"origin": [20.0, 20.0, 30.0], "axis": [0.0, 0.0, 1.0]},
            "profile": "circle",
            "diameter_mm": 10.0,
            "depth_mm": 5.0,
        },
        "confidence": 0.9,
    }
    levels = {}
    for flag in (False, True):
        status, payload = _post(
            "/drawing",
            {
                "candidate": _candidate(base, boss, label="box with a boss"),
                "confirm_assumptions": True,
                "views": [{"kind": "front", "x_direction": [1.0, 0.0, 0.0]}],
                "scale": 1.0,
                **({"true_orientation": True} if flag else {}),
            },
        )
        if status != 200:
            check("true orientation builds", False, f"HTTP {status}: {str(payload)[:300]}")
            return
        # Торец прилива — горизонталь длиной в его Ø (10).
        levels[flag] = sorted(
            round(item["points"][0][1], 1)
            for item in payload["views"][0].get("visible") or []
            if item.get("type") == "line"
            and abs(item["points"][0][1] - item["points"][1][1]) < 1e-6
            and abs(abs(item["points"][0][0] - item["points"][1][0]) - 10.0) < 0.1
        )
    true_levels, legacy = levels[True], levels[False]
    check(
        "true orientation puts the top boss above the body",
        bool(true_levels) and max(true_levels) > 0 and legacy == sorted(-v for v in true_levels),
        f"levels={levels}",
    )


def _check_view_intersect() -> None:
    """Метод views: призматическая деталь — брусок ∩ контуры видов насквозь."""
    base = _feature(
        "extrude",
        sketch_profile=[
            {"kind": "line", "to": [60, 0]},
            {"kind": "line", "to": [60, 40]},
            {"kind": "line", "to": [0, 40]},
            {"kind": "line", "to": [0, 0]},
        ],
        depth_mm=30,
    )
    front = _feature(
        "intersect",
        normal="y",
        polygon_mm=[[0, 0], [60, 0], [60, 10], [10, 10], [10, 30], [0, 30]],
    )
    status, payload = _compile(_candidate(base, front, label="уголок по видам"))
    volume = _report_from_zip(payload).get("volume_mm3") if status == 200 else None
    check(
        "intersect cuts the block to the front-view outline",
        status == 200 and volume is not None and abs(volume - 32000.0) < 1.0,
        f"status={status} volume={volume}",
    )
    status, _payload = _compile(
        _candidate(base, _feature("intersect", normal="q", polygon_mm=[[0, 0], [1, 0], [0, 1]]))
    )
    check("intersect rejects an unknown view axis", status == 422, f"status={status}")
    pocket = _feature(
        "cut_prism",
        normal="z",
        polygon_mm=[[20, 10], [50, 10], [50, 30], [20, 30]],
        range_mm=[20, 40],
    )
    status, payload = _compile(_candidate(base, pocket, label="полость по разрезу"))
    volume = _report_from_zip(payload).get("volume_mm3") if status == 200 else None
    check(
        "cut_prism removes the pocket only within its range",
        status == 200 and volume is not None and abs(volume - (60 * 40 * 30 - 30 * 20 * 10)) < 1.0,
        f"status={status} volume={volume}",
    )


def _check_placed_features() -> None:
    """Дорожка У (У4): элемент по 3D-размещению — один путь для любой детали.

    Тот же элемент старым путём и через ``placement`` даёт тот же объём;
    лыска на валу — прямоугольный карман на цилиндре, объём по формуле
    сегмента; наклонное отверстие собирается валидным телом.
    """
    import math

    def volume(*features: dict, label: str) -> float | None:
        status, body = _compile(_candidate(*features, label=label))
        if status != 200:
            check(f"placement: {label} собирается", False, str(body)[:200])
            return None
        report = _report_from_zip(body)
        if not (report.get("brep_valid") and report.get("solid_count") == 1):
            check(f"placement: {label} — валидное одно тело", False, str(report.get("solid_count")))
            return None
        return float(report["volume_mm3"])

    plate = _feature("extrude", width_mm=60.0, height_mm=40.0, depth_mm=10.0)
    old = volume(
        plate,
        _feature("hole", diameter_mm=8.0, center_x_mm=20.0, center_y_mm=15.0, through=True),
        label="plate-hole-old",
    )
    new = volume(
        plate,
        _feature(
            "hole",
            diameter_mm=8.0,
            through=True,
            placement={"origin": [20.0, 15.0, 10.0], "axis": [0.0, 0.0, -1.0]},
        ),
        label="plate-hole-placed",
    )
    if old and new:
        check(
            "placement: отверстие пластины = старый путь",
            abs(old - new) <= 0.01,
            f"{new:.3f} против {old:.3f}",
        )

    c, s_ = math.cos(math.radians(45.0)), math.sin(math.radians(45.0))
    old = volume(
        _base(),
        _feature(
            "hole",
            axis="radial",
            diameter_mm=10.0,
            axial_position_mm=75.0,
            angle_deg=45.0,
            through=True,
            center_x_mm=0.0,
            center_y_mm=0.0,
        ),
        label="radial-old",
    )
    new = volume(
        _base(),
        _feature(
            "hole",
            diameter_mm=10.0,
            through=True,
            placement={
                "origin": [40.0 * c, 40.0 * s_, 75.0],
                "axis": [-c, -s_, 0.0],
                "ref": [0.0, 0.0, 1.0],
            },
        ),
        label="radial-placed",
    )
    if old and new:
        check(
            "placement: радиальное отверстие под 45° = старый путь",
            # Точность объёма OpenCascade на пересечении двух цилиндров —
            # около 0,5 мм³ на 2,7 млн (замерено), положение то же.
            abs(old - new) <= 1.0,
            f"{new:.2f} против {old:.2f}",
        )

    base_volume = volume(_base(), label="shaft")
    flat = volume(
        _base(),
        _feature(
            "pocket",
            profile="rectangle",
            width_mm=30.0,
            height_mm=82.0,
            depth_mm=5.0,
            placement={
                "origin": [40.0, 0.0, 75.0],
                "axis": [-1.0, 0.0, 0.0],
                "ref": [0.0, 0.0, 1.0],
            },
        ),
        label="flat",
    )
    if base_volume and flat:
        r, h = 40.0, 5.0
        segment = r * r * math.acos((r - h) / r) - (r - h) * math.sqrt(2 * r * h - h * h)
        expected = base_volume - segment * 30.0
        check(
            "placement: лыска на валу — объём по формуле сегмента",
            abs(flat - expected) <= 0.5,
            f"{flat:.2f} против {expected:.2f}",
        )

    slot = volume(
        plate,
        _feature(
            "pocket",
            profile="slot",
            width_mm=20.0,
            height_mm=6.0,
            depth_mm=10.0,
            placement={
                "origin": [30.0, 20.0, 10.0],
                "axis": [0.0, 0.0, -1.0],
                "ref": [1.0, 0.0, 0.0],
            },
        ),
        label="slot",
    )
    if slot:
        area = (20.0 - 6.0) * 6.0 + math.pi * 9.0
        check(
            "placement: прорезь-капсула — объём по формуле",
            abs(60 * 40 * 10 - area * 10 - slot) <= 0.5,
            f"{slot:.2f}",
        )

    inclined = volume(
        plate,
        _feature(
            "hole",
            diameter_mm=5.0,
            through=True,
            placement={"origin": [30.0, 20.0, 10.0], "axis": [0.0, 0.5, -math.sqrt(0.75)]},
        ),
        label="inclined",
    )
    check(
        "placement: наклонное отверстие собирается",
        bool(inclined) and inclined < 60 * 40 * 10,
        str(inclined),
    )

    status, body = _compile(
        _candidate(
            plate,
            _feature(
                "hole",
                diameter_mm=5.0,
                through=True,
                placement={"origin": [500.0, 0.0, 10.0], "axis": [0.0, 0.0, -1.0]},
            ),
            label="nowhere",
        )
    )
    check("placement: отверстие мимо материала отвергнуто (422)", status == 422, str(body)[:120])


def main() -> int:
    status, health = _post("/health", {}) if False else (200, None)
    with urllib.request.urlopen(f"{KERNEL}/health", timeout=30) as response:
        health = json.load(response)
    check("kernel is up", bool(health.get("ok")), str(health.get("freecad_version")))

    # Baseline: the plain shaft, so every volume below has something to compare to.
    status, payload = _compile(_candidate(_base()))
    if status != 200:
        check("plain shaft builds", False, f"HTTP {status}: {payload}")
        return 1
    base_report = _report_from_zip(payload)
    base_volume = float(base_report["volume_mm3"])
    check(
        "plain shaft builds",
        base_report["brep_valid"]
        and base_report["manifold"]
        and base_report["solid_count"] == 1
        and all(
            base_report.get(key, 0) > 0
            for key in ("shell_count", "face_count", "edge_count", "vertex_count")
        )
        # The base itself is also localized as the full initial B-Rep.
        and _localized(base_report, "revolve"),
        (
            f"V={base_volume:.0f} mm3, topology="
            f"{base_report.get('solid_count')}/{base_report.get('shell_count')}/"
            f"{base_report.get('face_count')}/{base_report.get('edge_count')}/"
            f"{base_report.get('vertex_count')}"
        ),
    )
    single_incremental = base_report.get("incremental_build") or {}
    single_body = (single_incremental.get("operation_checkpoints") or [{}])[0]
    single_checkpoint = (single_body.get("checkpoints") or [{}])[0]
    check(
        "single-body operation checkpoint contract",
        single_incremental.get("strategy") == "operation_checkpoints"
        and single_incremental.get("cache_enabled") is True
        and single_incremental.get("body_cache_enabled") is False
        and single_checkpoint.get("brep_valid") is True
        and single_checkpoint.get("manifold") is True
        and bool(single_checkpoint.get("topology_signature")),
        f"strategy={single_incremental.get('strategy')}, "
        f"hit={single_body.get('checkpoint_hit_id')}, "
        f"reused={single_incremental.get('reused_feature_indices')}, "
        f"rebuilt={single_incremental.get('rebuilt_feature_indices')}",
    )
    _check_operation_checkpoints()
    _check_incremental_body_cache()
    _check_placed_features()
    _check_view_intersect()

    # A rounded plate is a different base B-Rep, not a square box whose read R
    # disappeared before OpenCascade. Its volume is the rounded-rectangle area
    # times depth.
    status, payload = _compile(
        _candidate(
            _feature(
                "extrude",
                width_mm=100.0,
                height_mm=60.0,
                depth_mm=10.0,
                corner_radius_mm=8.0,
            )
        )
    )
    if status == 200:
        rounded = _report_from_zip(payload)
        expected = (100.0 * 60.0 - (4.0 - math.pi) * 8.0**2) * 10.0
        actual = float(rounded["volume_mm3"])
        check(
            "rounded plate preserves its stated corner radius",
            rounded["brep_valid"]
            and rounded["manifold"]
            and _localized(rounded, "extrude")
            and abs(actual - expected) / expected < 0.001,
            f"V={actual:.1f} mm3, expected={expected:.1f}",
        )
    else:
        check(
            "rounded plate preserves its stated corner radius",
            False,
            f"HTTP {status}: {payload}",
        )

    # 1. An annular groove removes a ring of material and nothing else.
    status, payload = _compile(
        _candidate(
            _base(),
            _feature("groove", axial_position_mm=250.0, width_mm=6.0, depth_mm=3.0),
        )
    )
    if status == 200:
        report = _report_from_zip(payload)
        removed = base_volume - float(report["volume_mm3"])
        # Ring: pi * (R^2 - (R-d)^2) * w, R=51, d=3, w=6
        expected = math.pi * (51.0**2 - 48.0**2) * 6.0
        check(
            "groove cuts the right ring",
            report["brep_valid"] and abs(removed - expected) / expected < 0.02,
            f"removed {removed:.0f} mm3, expected {expected:.0f}",
        )
        localized = next(
            (item for item in report.get("feature_results", []) if item.get("kind") == "groove"),
            {},
        )
        bounds = localized.get("changed_bounds_mm") or {}
        expected_bounds = localized.get("expected_bounds_mm") or {}
        check(
            "groove is localized on the final B-Rep",
            localized.get("status") == "built"
            and localized.get("localization_ok") is True
            and abs(float(localized.get("changed_volume_mm3") or 0.0) - expected) / expected < 0.02
            and 246.9 <= float(bounds.get("z_min", -1.0)) <= 247.1
            and 252.9 <= float(bounds.get("z_max", -1.0)) <= 253.1
            and bounds == expected_bounds,
            f"changed={localized.get('changed_volume_mm3')}, bounds={bounds}",
        )
    else:
        check("groove cuts the right ring", False, f"HTTP {status}: {payload}")

    # 2. A keyway, at three angular positions — the rotation must not break it.
    for angle in (0.0, 90.0, 180.0):
        status, payload = _compile(
            _candidate(
                _base(),
                _feature(
                    "keyway",
                    axial_start_mm=40.0,
                    length_mm=85.0,
                    width_mm=12.0,
                    depth_mm=5.0,
                    angle_deg=angle,
                    end_type="closed",
                ),
            )
        )
        if status == 200:
            report = _report_from_zip(payload)
            removed = base_volume - float(report["volume_mm3"])
            check(
                f"keyway at {angle:g}deg",
                report["brep_valid"]
                and report["solid_count"] == 1
                and removed > 0
                and _localized(report, "keyway"),
                f"removed {removed:.0f} mm3",
            )
        else:
            check(f"keyway at {angle:g}deg", False, f"HTTP {status}: {payload}")

    # 3. A cross-drilling through the shaft.
    status, payload = _compile(
        _candidate(
            _base(),
            _feature(
                "hole",
                axis="radial",
                diameter_mm=14.0,
                axial_position_mm=250.0,
                center_x_mm=0.0,
                center_y_mm=0.0,
                through=True,
            ),
        )
    )
    if status == 200:
        report = _report_from_zip(payload)
        removed = base_volume - float(report["volume_mm3"])
        check(
            "cross hole goes through",
            report["brep_valid"] and removed > 0 and _localized(report, "hole"),
            f"removed {removed:.0f} mm3",
        )
    else:
        check("cross hole goes through", False, f"HTTP {status}: {payload}")

    # Cosmetic threads do not alter volume, but both external and internal
    # localization must survive into report.json for TechDraw and audit UI.
    status, payload = _compile(
        _candidate(
            _base(),
            _feature(
                "thread",
                spec="M75x1,5",
                diameter_mm=75.0,
                pitch_mm=1.5,
                axial_start_mm=377.0,
                length_mm=18.0,
                internal=False,
            ),
            _feature(
                "thread",
                spec="M54,5x2",
                diameter_mm=54.5,
                pitch_mm=2.0,
                axial_start_mm=445.0,
                length_mm=25.0,
                internal=True,
            ),
        )
    )
    if status == 200:
        report = _report_from_zip(payload)
        check(
            "external and internal threads keep exact localization",
            report.get("cosmetic_threads")
            == [
                {
                    "spec": "M75x1,5",
                    "diameter_mm": 75.0,
                    "pitch_mm": 1.5,
                    "axial_start_mm": 377.0,
                    "length_mm": 18.0,
                    "internal": False,
                },
                {
                    "spec": "M54,5x2",
                    "diameter_mm": 54.5,
                    "pitch_mm": 2.0,
                    "axial_start_mm": 445.0,
                    "length_mm": 25.0,
                    "internal": True,
                },
            ],
            f"threads={report.get('cosmetic_threads')}",
        )
    else:
        check(
            "external and internal threads keep exact localization",
            False,
            f"HTTP {status}: {payload}",
        )

    # End-face threaded patterns carry per-hole XY localization. The pilot is
    # real cut geometry; the thread stays cosmetic but must retain the same
    # centre and source face in report.json.
    axial_features = [_base()]
    for center_y in (20.0, -20.0):
        axial_features.extend(
            [
                _feature(
                    "hole",
                    axis="z",
                    diameter_mm=6.8,
                    center_x_mm=0.0,
                    center_y_mm=center_y,
                    through=False,
                    depth_mm=12.0,
                    from_face="zmax",
                ),
                _feature(
                    "thread",
                    spec="M8",
                    diameter_mm=8.0,
                    pitch_mm=1.25,
                    center_x_mm=0.0,
                    center_y_mm=center_y,
                    from_face="zmax",
                    length_mm=12.0,
                    internal=True,
                ),
            ]
        )
    status, payload = _compile(_candidate(*axial_features))
    if status == 200:
        report = _report_from_zip(payload)
        holes = [item for item in report.get("feature_results", []) if item.get("kind") == "hole"]
        expected_threads = [
            {
                "spec": "M8",
                "diameter_mm": 8.0,
                "pitch_mm": 1.25,
                "length_mm": 12.0,
                "center_x_mm": 0.0,
                "center_y_mm": center_y,
                "from_face": "zmax",
                "internal": True,
            }
            for center_y in (20.0, -20.0)
        ]
        check(
            "axial M8 pattern keeps pilot cuts and per-hole thread localization",
            report["brep_valid"]
            and len(holes) == 2
            and all(
                item.get("status") == "built" and item.get("localization_ok") is True
                for item in holes
            )
            and report.get("cosmetic_threads") == expected_threads,
            f"holes={len(holes)}, threads={report.get('cosmetic_threads')}",
        )
    else:
        check(
            "axial M8 pattern keeps pilot cuts and per-hole thread localization",
            False,
            f"HTTP {status}: {payload}",
        )

    # 4. A chamfer picked by WHAT IT IS, not by a hash nobody can know in advance.
    status, payload = _compile(
        _candidate(
            _base(),
            _feature(
                "chamfer",
                size_mm=1.0,
                edge_selector={"curve": "Circle", "at_z_mm": 0.0, "diameter_mm": 80.0},
            ),
        )
    )
    if status == 200:
        report = _report_from_zip(payload)
        removed = base_volume - float(report["volume_mm3"])
        check(
            "chamfer resolved by selector",
            report["brep_valid"]
            and 0 < removed < base_volume * 0.01
            and _localized(report, "chamfer"),
            f"removed {removed:.1f} mm3",
        )
    else:
        check("chamfer resolved by selector", False, f"HTTP {status}: {payload}")

    # 5. An ambiguous selector must NAME the candidates instead of guessing.
    status, payload = _compile(
        _candidate(_base(), _feature("chamfer", size_mm=1.0, edge_selector={"curve": "Circle"}))
    )
    if status == 200:
        report = _report_from_zip(payload)
        failed = [
            item
            for item in report.get("feature_results", [])
            if item.get("kind") == "chamfer" and item.get("status") == "failed"
        ]
        detail = " | ".join(report.get("warnings", []))[:240]
        check(
            "ambiguous selector is refused with candidates",
            abs(float(report["volume_mm3"]) - base_volume) < 1.0
            and bool(failed)
            and "matches" in detail,
            f"HTTP 200, kept body, failed={len(failed)}: {detail}",
        )
    else:
        detail = (
            json.dumps(payload, ensure_ascii=False)[:240]
            if isinstance(payload, dict)
            else str(payload)[:240]
        )
        check(
            "ambiguous selector is refused with candidates",
            status == 422 and "matches" in detail,
            f"HTTP {status}: {detail}",
        )

    # 6. A chamfer OpenCascade refuses must not cost the part (warning, not 422).
    # It refuses in two different ways, and both were measured on this build:
    # 60 mm returns a shape that is not valid, 120 mm raises StdFail_NotDone.
    for size, how in ((60.0, "invalid geometry"), (120.0, "raised")):
        status, payload = _compile(
            _candidate(
                _base(),
                _feature(
                    "chamfer",
                    size_mm=size,
                    edge_selector={"curve": "Circle", "at_z_mm": 0.0, "diameter_mm": 80.0},
                ),
            )
        )
        if status == 200:
            report = _report_from_zip(payload)
            kept = abs(float(report["volume_mm3"]) - base_volume) < 1.0
            check(
                f"a refused chamfer keeps the part ({how})",
                report["brep_valid"]
                and kept
                and any("chamfer" in w for w in report.get("warnings", [])),
                f"V={float(report['volume_mm3']):.0f}, warnings={report.get('warnings')}",
            )
        else:
            check(f"a refused chamfer keeps the part ({how})", False, f"HTTP {status}: {payload}")

    # 7. The flange path still works — hole after the phase reorder.
    flange = _candidate(
        _feature(
            "revolve",
            profile_points=[
                {"r": 280.0, "z": 0.0},
                {"r": 280.0, "z": 20.0},
            ],
        ),
        _feature("hole", diameter_mm=80.0, center_x_mm=0.0, center_y_mm=0.0, through=True),
        _feature("hole", diameter_mm=14.0, center_x_mm=140.0, center_y_mm=0.0, through=True),
        label="flange",
    )
    status, payload = _compile(flange)
    if status == 200:
        report = _report_from_zip(payload)
        check(
            "flange with bolt holes still builds",
            report["brep_valid"] and report["solid_count"] == 1,
            f"V={float(report['volume_mm3']):.0f} mm3",
        )
    else:
        check("flange with bolt holes still builds", False, f"HTTP {status}: {payload}")

    # 8. A sheet view carries the edge handles a dimension needs.
    status, payload = _post(
        "/drawing",
        {
            "candidate": _candidate(_base()),
            "confirm_assumptions": True,
            "views": [{"kind": "front"}],
            "scale": 0.5,
            "hidden_lines": True,
            "curve_samples": 16,
            "dimensions": [],
        },
    )
    if status == 200 and isinstance(payload, dict):
        visible = (payload.get("views") or [{}])[0].get("visible") or []
        indexed = [item for item in visible if "edge_index" in item]
        check(
            "view edges are addressable",
            bool(indexed) and len(indexed) == len(visible),
            f"{len(indexed)} of {len(visible)} edges numbered",
        )
        # 9. And a dimension can actually be placed on one of them.
        if indexed:
            horizontal = [
                item
                for item in indexed
                if item.get("type") == "line" and len(item.get("points") or []) == 2
            ]
            target = (horizontal or indexed)[0]
            status, dimensioned = _post(
                "/drawing",
                {
                    "candidate": _candidate(_base()),
                    "confirm_assumptions": True,
                    "views": [{"kind": "front"}],
                    "scale": 0.5,
                    "hidden_lines": True,
                    "curve_samples": 16,
                    "dimensions": [
                        {
                            "view_index": 0,
                            "edge_index": int(target["edge_index"]),
                            "kind": "Distance",
                            "label": "",
                        }
                    ],
                },
            )
            dims = dimensioned.get("dimensions") if isinstance(dimensioned, dict) else None
            check(
                "a dimension lands on the edge it names",
                status == 200 and bool(dims) and bool(dims[0].get("anchors_mm")),
                f"HTTP {status}, dims={dims if dims else dimensioned}",
            )
    else:
        check("view edges are addressable", False, f"HTTP {status}: {payload}")

    # 10. A removed section is constructed as a real B-Rep section but keeps
    # its presentation identity for coverage/layout on the generated sheet.
    status, removed = _post(
        "/drawing",
        {
            "candidate": _candidate(_base()),
            "confirm_assumptions": True,
            "views": [
                {"kind": "front"},
                {
                    "kind": "section",
                    "presentation_kind": "removed_section",
                    "label": "В-В",
                    "section_symbol": "В",
                },
            ],
            "scale": 0.5,
            "hidden_lines": True,
            "dimensions": [],
        },
    )
    removed_views = removed.get("views") if isinstance(removed, dict) else None
    removed_view = removed_views[1] if removed_views and len(removed_views) > 1 else {}
    check(
        "removed section keeps its presentation kind",
        status == 200
        and removed_view.get("kind") == "removed_section"
        and removed_view.get("label") == "В-В"
        and bool(removed_view.get("hatch")),
        f"HTTP {status}, kind={removed_view.get('kind')}, hatch={len(removed_view.get('hatch') or [])}",
    )

    # 11. A local detail is a native crop of the parent projection, with a
    # separate paper scale. It must be smaller in model coverage but larger on
    # paper than the same region in the base view.
    status, detailed = _post(
        "/drawing",
        {
            "candidate": _candidate(_base()),
            "confirm_assumptions": True,
            "views": [
                {"kind": "front"},
                {
                    "kind": "detail",
                    "label": "А",
                    "detail_center_mm": [150.0, 0.0],
                    "detail_radius_mm": 30.0,
                    "detail_scale_factor": 4.0,
                },
            ],
            "scale": 0.5,
            "hidden_lines": True,
            "dimensions": [],
        },
    )
    detail_views = detailed.get("views") if isinstance(detailed, dict) else None
    detail_view = detail_views[1] if detail_views and len(detail_views) > 1 else {}
    detail_bounds = detail_view.get("bounds_mm") or {}
    detail_width = float(detail_bounds.get("u_max", 0.0)) - float(detail_bounds.get("u_min", 0.0))
    check(
        "detail view crops and magnifies its parent projection",
        status == 200
        and detail_view.get("kind") == "detail"
        and detail_view.get("label") == "А"
        and detail_view.get("detail_radius_mm") == 30.0
        and detail_view.get("detail_scale_factor") == 4.0
        and detail_width > 0.0
        and detail_width <= 125.0,
        f"HTTP {status}, width={detail_width:.1f}, edges={len(detail_view.get('visible') or [])}",
    )

    # 12. The application-level chain, not only isolated kernel endpoints:
    # normalized reading -> feature tree -> B-Rep -> sectioned sheet -> CadIR
    # -> geometry-only DXF -> independent semantic reopen.
    _check_full_application_pipeline()
    _check_flange_on_axial_station()
    _check_face_groove()
    _check_axial_cross_section()
    _check_plan_view()
    _check_true_orientation()
    _check_housing_section_hatch()
    _check_work_plane_features()
    _check_body_placement()
    _check_brep_base()
    _check_step_iou()
    _check_many_boolean_housing()

    failed = [name for ok, name, _detail in _results if not ok]
    print(f"\n{len(_results) - len(failed)}/{len(_results)} passed")
    if failed:
        print("failed: " + ", ".join(failed))
    return 1 if failed else 0


def _check_many_boolean_housing() -> None:
    """Verify a >64-primitive CSG housing compiles quickly (<20s) into 1 valid solid."""
    import time

    feats: list[dict] = [
        {
            "kind": "extrude",
            "body_index": 0,
            "source_entity_ids": [],
            "params": {
                "width_mm": 220.0,
                "height_mm": 140.0,
                "depth_mm": 20.0,
                "placement": {
                    "position_mm": [0.0, 0.0, 0.0],
                    "axis": [0.0, 0.0, 1.0],
                    "angle_deg": 0.0,
                },
            },
            "confidence": 0.95,
        },
        {
            "kind": "extrude",
            "body_index": 32,
            "source_entity_ids": [],
            "params": {
                "width_mm": 180.0,
                "height_mm": 100.0,
                "depth_mm": 60.0,
                "placement": {
                    "position_mm": [20.0, 20.0, 18.0],
                    "axis": [0.0, 0.0, 1.0],
                    "angle_deg": 0.0,
                },
            },
            "confidence": 0.95,
        },
        {
            "kind": "boolean",
            "body_index": 0,
            "source_entity_ids": [],
            "params": {"operation": "fuse", "target_body_index": 0, "tool_body_index": 32},
            "confidence": 0.95,
        },
        {
            "kind": "extrude",
            "body_index": 33,
            "source_entity_ids": [],
            "params": {
                "width_mm": 140.0,
                "height_mm": 60.0,
                "depth_mm": 65.0,
                "placement": {
                    "position_mm": [40.0, 40.0, 20.0],
                    "axis": [0.0, 0.0, 1.0],
                    "angle_deg": 0.0,
                },
            },
            "confidence": 0.95,
        },
        {
            "kind": "boolean",
            "body_index": 0,
            "source_entity_ids": [],
            "params": {"operation": "cut", "target_body_index": 0, "tool_body_index": 33},
            "confidence": 0.95,
        },
    ]
    next_body = 34
    for ix in range(8):
        for iy in range(8):
            cx = 15.0 + ix * 27.0
            cy = 10.0 + iy * 17.0
            if 35.0 <= cx <= 185.0 and 35.0 <= cy <= 105.0:
                continue
            feats.append(
                {
                    "kind": "revolve",
                    "body_index": next_body,
                    "source_entity_ids": [],
                    "params": {
                        "profile_points": [{"r": 3.0, "z": 0.0}, {"r": 3.0, "z": 24.0}],
                        "placement": {
                            "position_mm": [cx, cy, -2.0],
                            "axis": [0.0, 0.0, 1.0],
                            "angle_deg": 0.0,
                        },
                    },
                    "confidence": 0.95,
                }
            )
            feats.append(
                {
                    "kind": "boolean",
                    "body_index": 0,
                    "source_entity_ids": [],
                    "params": {
                        "operation": "cut",
                        "target_body_index": 0,
                        "tool_body_index": next_body,
                    },
                    "confidence": 0.95,
                }
            )
            next_body += 1

    t0 = time.perf_counter()
    status, compiled = _post(
        "/compile",
        {
            "candidate": _candidate(*feats),
            "confirm_assumptions": True,
            "metadata": {"source": "smoke_many_boolean"},
        },
    )
    dt = time.perf_counter() - t0
    report = _report_from_zip(compiled) if status == 200 and isinstance(compiled, bytes) else {}
    ok = (
        status == 200
        and report.get("valid") is True
        and int(report.get("solid_count") or 0) == 1
        and dt < 20.0
    )
    check(
        f"many-boolean CSG housing ({next_body - 32} ops) compiles fast (<20s)",
        ok,
        f"status={status} solids={report.get('solid_count')} dt={dt:.2f}s",
    )


def _check_brep_base() -> None:
    """Verify `brep` base feature end-to-end: runner -> /compile -> /project -> /drawing."""
    import os
    import urllib.request

    runner_url = os.environ.get("CAD_FREECAD_RUNNER_URL", "http://cad-freecad-runner:8095").rstrip(
        "/"
    )
    script = (
        "import Part\n"
        "outer = Part.makeCylinder(30.0, 50.0)\n"
        "hole = Part.makeCylinder(10.0, 60.0, Vector(0, 0, -5))\n"
        "result = outer.cut(hole)\n"
    )
    try:
        req = urllib.request.Request(
            f"{runner_url}/execute",
            data=json.dumps({"code": script, "timeout_s": 30.0}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=45) as resp:
            run_data = json.loads(resp.read().decode("utf-8"))
    except Exception as exc:  # noqa: BLE001
        check("brep base via cad-freecad-runner -> kernel", False, f"runner failed: {exc}")
        return

    if not run_data.get("ok") or not (run_data.get("result") or {}).get("brep_zlib_b64"):
        check(
            "brep base via cad-freecad-runner -> kernel",
            False,
            f"runner returned error: {run_data.get('error')}",
        )
        return

    res = run_data["result"]
    cand = _candidate(
        {
            "kind": "brep",
            "body_index": 0,
            "source_entity_ids": [],
            "params": {
                "brep_zlib_b64": res["brep_zlib_b64"],
                "brep_ref": {"sha256": res["brep_sha256"]},
            },
            "confidence": 0.95,
        }
    )
    status_c, compiled = _post(
        "/compile",
        {"candidate": cand, "confirm_assumptions": True, "metadata": {"source": "smoke"}},
    )
    report = _report_from_zip(compiled) if status_c == 200 and isinstance(compiled, bytes) else {}
    status_p, projected = _post(
        "/project",
        {"candidate": cand, "views": ["front", "top", "side"], "confirm_assumptions": True},
    )
    status_d, drawn = _post(
        "/drawing",
        {
            "candidate": cand,
            "confirm_assumptions": True,
            "views": [{"kind": "front"}, {"kind": "top"}],
            "scale": 1.0,
            "hidden_lines": True,
            "dimensions": [],
        },
    )
    ok = (
        status_c == 200
        and report.get("valid") is True
        and int(report.get("solid_count") or 0) == 1
        and status_p == 200
        and isinstance(projected, dict)
        and bool(projected.get("views"))
        and status_d == 200
        and isinstance(drawn, dict)
        and len(drawn.get("views") or []) >= 2
    )
    check(
        "brep base via cad-freecad-runner -> kernel (/compile, /project, /drawing)",
        ok,
        f"compile={status_c} valid={report.get('valid')} project={status_p} drawing={status_d}",
    )

    # Verify post-operations (hole, pocket, boss, fillet, chamfer) on top of a `brep` base.
    box_script = "import Part\nresult = Part.makeBox(80.0, 60.0, 20.0)\n"
    try:
        box_req = urllib.request.Request(
            f"{runner_url}/execute",
            data=json.dumps({"code": box_script, "timeout_s": 30.0}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(box_req, timeout=45) as resp:
            box_data = json.loads(resp.read().decode("utf-8"))
    except Exception as exc:  # noqa: BLE001
        check(
            "brep post-features (hole/pocket/boss/fillet/chamfer)", False, f"runner failed: {exc}"
        )
        return
    box_res = box_data.get("result") or {}
    if not box_data.get("ok") or not box_res.get("brep_zlib_b64"):
        check(
            "brep post-features (hole/pocket/boss/fillet/chamfer)",
            False,
            f"runner returned error: {box_data.get('error')}",
        )
        return
    brep_base_feat = {
        "kind": "brep",
        "body_index": 0,
        "source_entity_ids": [],
        "params": {
            "brep_zlib_b64": box_res["brep_zlib_b64"],
            "brep_ref": {"sha256": box_res["brep_sha256"]},
        },
        "confidence": 0.95,
    }
    post_cand = _candidate(
        brep_base_feat,
        _feature(
            "hole",
            diameter_mm=10.0,
            center_x_mm=15.0,
            center_y_mm=15.0,
            through=True,
        ),
        _feature(
            "pocket",
            profile="rectangle",
            width_mm=20.0,
            height_mm=16.0,
            depth_mm=5.0,
            center_x_mm=40.0,
            center_y_mm=30.0,
        ),
        _feature(
            "boss",
            profile="circle",
            diameter_mm=14.0,
            depth_mm=8.0,
            center_x_mm=65.0,
            center_y_mm=45.0,
        ),
        _feature("fillet", radius_mm=1.0),
        _feature("chamfer", size_mm=1.0),
    )
    status_post, compiled_post = _post(
        "/compile",
        {"candidate": post_cand, "confirm_assumptions": True, "metadata": {"source": "smoke"}},
    )
    post_rep = (
        _report_from_zip(compiled_post)
        if status_post == 200 and isinstance(compiled_post, bytes)
        else {}
    )
    built_kinds = [
        item.get("kind")
        for item in (post_rep.get("feature_results") or [])
        if item.get("status") == "built"
    ]
    post_ok = (
        status_post == 200
        and post_rep.get("valid") is True
        and int(post_rep.get("solid_count") or 0) == 1
        and all(k in built_kinds for k in ("brep", "hole", "pocket", "boss"))
    )
    check(
        "brep post-features (hole/pocket/boss/fillet/chamfer)",
        post_ok,
        f"compile={status_post} valid={post_rep.get('valid')} built={built_kinds}",
    )

    step_cand = _candidate(
        brep_base_feat,
        _feature(
            "brep_step",
            step_index=0,
            step_name="base_box",
            code_fragment="result = Part.makeBox(80, 60, 20)",
            volume_after_mm3=96000.0,
            volume_delta_mm3=96000.0,
        ),
        _feature(
            "brep_step",
            step_index=1,
            step_name="cut_hole",
            code_fragment="result = result.cut(Part.makeCylinder(5, 20, Vector(40, 30, 0)))",
            volume_after_mm3=94429.2,
            volume_delta_mm3=-1570.8,
        ),
    )
    status_step, compiled_step = _post(
        "/compile",
        {"candidate": step_cand, "confirm_assumptions": True, "metadata": {"source": "smoke"}},
    )
    step_rep = (
        _report_from_zip(compiled_step)
        if status_step == 200 and isinstance(compiled_step, bytes)
        else {}
    )
    step_ops = [
        item.get("localization_kind")
        for item in (step_rep.get("feature_results") or [])
        if item.get("kind") == "brep_step" and item.get("status") == "built"
    ]
    step_ok = (
        status_step == 200
        and step_rep.get("valid") is True
        and step_ops == ["brep_step_trace", "brep_step_trace"]
    )
    check(
        "brep + brep_step trace nodes (P7.1)",
        step_ok,
        f"compile={status_step} valid={step_rep.get('valid')} ops={step_ops}",
    )


def _check_step_iou() -> None:
    """Verify exact 3D STEP volumetric IoU endpoint on identical, rotated, and scaled boxes."""
    boxes = {
        "a": _candidate(_feature("extrude", width_mm=40.0, height_mm=30.0, depth_mm=20.0)),
        "rot": _candidate(_feature("extrude", width_mm=30.0, height_mm=20.0, depth_mm=40.0)),
        "half": _candidate(_feature("extrude", width_mm=20.0, height_mm=15.0, depth_mm=10.0)),
    }
    steps: dict[str, bytes] = {}
    for key, cand in boxes.items():
        status, payload = _compile(cand)
        if status != 200 or not isinstance(payload, bytes):
            check("compare-step-iou compile fixtures", False, f"{key} HTTP {status}")
            return
        steps[key] = _step_from_zip(payload)

    a_b64 = base64.b64encode(steps["a"]).decode("ascii")
    rot_b64 = base64.b64encode(steps["rot"]).decode("ascii")
    half_b64 = base64.b64encode(steps["half"]).decode("ascii")

    st_same, res_same = _post(
        "/compare-step-iou", {"truth_step_b64": a_b64, "pred_step_b64": a_b64}
    )
    iou_same = float(res_same.get("iou") or 0.0) if isinstance(res_same, dict) else 0.0
    assert st_same == 200 and iou_same >= 0.999, f"same box IoU mismatch: {st_same} {res_same}"
    check(
        "compare-step-iou identical box",
        st_same == 200 and iou_same >= 0.999,
        f"HTTP {st_same}, iou={iou_same}",
    )

    st_rot, res_rot = _post(
        "/compare-step-iou", {"truth_step_b64": a_b64, "pred_step_b64": rot_b64}
    )
    iou_rot = float(res_rot.get("iou") or 0.0) if isinstance(res_rot, dict) else 0.0
    assert st_rot == 200 and iou_rot >= 0.999, f"rotated box IoU mismatch: {st_rot} {res_rot}"
    check(
        "compare-step-iou 90-deg rotated box",
        st_rot == 200 and iou_rot >= 0.999,
        f"HTTP {st_rot}, iou={iou_rot}",
    )

    st_half, res_half = _post(
        "/compare-step-iou", {"truth_step_b64": a_b64, "pred_step_b64": half_b64}
    )
    iou_half = float(res_half.get("iou") or 0.0) if isinstance(res_half, dict) else 0.0
    assert st_half == 200 and abs(iou_half - 0.125) <= 0.005, (
        f"half box IoU mismatch: {st_half} {res_half}"
    )
    check(
        "compare-step-iou half-size box",
        st_half == 200 and abs(iou_half - 0.125) <= 0.005,
        f"HTTP {st_half}, iou={iou_half}",
    )

    # R1.1: /step-to-brep + 6-face ortho/sec projections
    st_s2b, res_s2b = _post("/step-to-brep", {"step_b64": a_b64, "scale_xyz": [1.05, 1.0, 1.0]})
    s2b_ok = (
        st_s2b == 200
        and isinstance(res_s2b, dict)
        and bool(res_s2b.get("brep_zlib_b64"))
        and abs(float((res_s2b.get("bounds_mm") or {}).get("x") or 0.0) - 42.0) <= 0.1
        and bool(res_s2b.get("faces"))
        and "bbox_mm" in (res_s2b["faces"][0] if res_s2b.get("faces") else {})
    )
    check("step-to-brep scaled + face bbox_mm", s2b_ok, f"HTTP {st_s2b}")

    st_proj, res_proj = _post(
        "/project",
        {
            "candidate": boxes["a"],
            "views": ["ortho_xz", "ortho_neg_xz", "sec_xz", "sec_yz"],
            "confirm_assumptions": True,
        },
    )
    proj_views = (res_proj or {}).get("views") if isinstance(res_proj, dict) else {}
    proj_ok = st_proj == 200 and all(
        isinstance(proj_views.get(k), dict) and bool(proj_views[k].get("visible"))
        for k in ("ortho_xz", "ortho_neg_xz", "sec_xz", "sec_yz")
    )
    check("project 6-face ortho + central section views", proj_ok, f"HTTP {st_proj}")


if __name__ == "__main__":
    sys.exit(main())
