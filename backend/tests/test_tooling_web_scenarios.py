"""End-to-end tests for industrial tooling, surface selection, and web-search scenarios."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from app.api.capability_router import validate_capability_catalog, validate_gateway_grants
from app.domain.tool_selection import (
    SurfaceToolSelectRequest,
    build_selection_report,
    classify_iso_material,
    plan_operations_for_surface,
)


@pytest.mark.parametrize(
    ("material", "hrc", "expected_group"),
    [
        ("Сталь 45", None, "P"),
        ("40Х", None, "P"),
        ("12Х18Н10Т", None, "M"),
        ("AISI 316L", None, "M"),
        ("СЧ20", None, "K"),
        ("Д16Т", None, "N"),
        ("Латунь ЛС59-1", None, "N"),
        ("ВТ6 титан", None, "S"),
        ("Inconel 718", None, "S"),
        ("ШХ15", 60, "H"),
        ("Х12МФ закалённая", None, "H"),
    ],
)
def test_iso_513_material_classification(material, hrc, expected_group):
    profile = classify_iso_material(material, hrc)
    assert profile.group == expected_group


def test_scenario_1_deep_stainless_hole_h7_ra16():
    req = SurfaceToolSelectRequest(
        surface_type="blind_hole",
        workpiece_material="12Х18Н10Т",
        diameter_mm=18,
        depth_mm=95,
        roughness_ra=1.6,
        tolerance="H7",
    )
    iso, stages, warnings = plan_operations_for_surface(req)
    assert iso.group == "M"
    assert any("L/D" in w and "СОЖ" in w for w in warnings)
    assert [s.stage for s in stages] == ["roughing", "finishing"]
    assert stages[0].tool_type == "drill"
    assert stages[1].tool_type == "reamer"
    assert "H7" in stages[1].tool_label


def test_scenario_large_hole_uses_indexable_drill_and_boring_bar():
    req = SurfaceToolSelectRequest(
        surface_type="отверстие",
        workpiece_material="Сталь 45",
        diameter_mm=45,
        depth_mm=60,
        roughness_ra=1.6,
        tolerance="H7",
    )
    iso, stages, _ = plan_operations_for_surface(req)
    assert iso.group == "P"
    assert [s.tool_type for s in stages] == ["drill", "boring_bar"]


def test_scenario_ultra_fine_titanium_bore_advisories():
    req = SurfaceToolSelectRequest(
        surface_type="расточка",
        workpiece_material="ВТ6",
        diameter_mm=32,
        depth_mm=160,
        roughness_ra=0.4,
    )
    iso, stages, warnings = plan_operations_for_surface(req)
    assert iso.group == "S"
    assert any("шлифования" in w for w in warnings)
    assert any("антивибрационная" in w for w in warnings)
    assert len(stages) == 2


def test_scenario_aluminum_plane_and_internal_thread():
    plane_req = SurfaceToolSelectRequest(
        surface_type="плоскость",
        workpiece_material="Д16Т",
        diameter_mm=63,
        roughness_ra=0.8,
    )
    iso_n, plane_stages, _ = plan_operations_for_surface(plane_req)
    assert iso_n.group == "N"
    assert "DLC" in iso_n.coatings
    assert any("Wiper" in s.tool_label for s in plane_stages)

    thread_req = SurfaceToolSelectRequest(
        surface_type="внутренняя резьба",
        workpiece_material="Д16Т",
        diameter_mm=10,
        thread_spec="M10x1.5",
    )
    _, thread_stages, _ = plan_operations_for_surface(thread_req)
    assert [s.tool_type for s in thread_stages] == ["drill", "tap"]


def test_scenario_report_table_prefers_local_then_web():
    req = SurfaceToolSelectRequest(surface_type="pocket", width_mm=12, roughness_ra=1.6)
    iso, stages, _ = plan_operations_for_surface(req)
    stage_results = [
        {
            **stages[0].model_dump(),
            "catalog_matches": [
                {
                    "name": "Фреза Ø10 TiAlN",
                    "part_number": "EM-10-TIALN",
                    "warehouse_qty": 7,
                    "price": 3200,
                    "currency": "RUB",
                    "source_url": "https://supplier.example/em10",
                }
            ],
            "web_matches": [],
        },
        {
            **stages[1].model_dump(),
            "catalog_matches": [],
            "web_matches": [
                {"title": "Чистовая фреза ZCC Ø12", "url": "https://web.example/zcc12"}
            ],
        },
    ]
    report = build_selection_report(req, iso, stage_results)
    assert len(report["rows"]) == 2
    assert "EM-10-TIALN" in report["rows"][0]["catalog_match"]
    assert "Склад: 7 шт" in report["rows"][0]["stock"]
    assert report["rows"][1]["link"] == "https://web.example/zcc12"


@pytest.mark.asyncio
async def test_select_for_surface_api_with_web_fallback(client, monkeypatch):
    from app.api import web_search as ws

    async def fake_web_search(q):
        return SimpleNamespace(
            results=[
                SimpleNamespace(
                    title=f"Каталог: {q.query}",
                    url="https://tools.example/drill-18",
                    snippet="Твердосплавное сверло 5xD AlTiN",
                    source="searxng",
                )
            ]
        )

    monkeypatch.setattr(ws, "execute_web_search", fake_web_search)

    resp = await client.post(
        "/api/tool-catalog/select-for-surface",
        json={
            "surface_type": "blind_hole",
            "workpiece_material": "12Х18Н10Т",
            "diameter_mm": 18,
            "depth_mm": 95,
            "roughness_ra": 1.6,
            "tolerance": "H7",
            "web_fallback": True,
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["iso_material"]["group"] == "M"
    assert len(body["stages"]) == 2
    assert body["stages"][0]["web_matches"][0]["url"] == "https://tools.example/drill-18"
    assert len(body["report"]["rows"]) == 2


def test_tooling_scenarios_yaml_and_capability_integrity():
    assert validate_capability_catalog() == []
    assert validate_gateway_grants() == []
    yaml_path = (
        Path(__file__).resolve().parents[2] / "aiagent" / "scenarios" / "tooling-web-scenarios.yml"
    )
    doc = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
    assert len(doc["scenarios"]) == 7
    ids = [s["id"] for s in doc["scenarios"]]
    assert "tool-select-by-surface-ra-iso" in ids
    assert "tool-analog-import-substitution" in ids
    assert "urgent-tool-shortage-sourcing" in ids


def test_drawing_process_planner_builds_mk_ok_fixtures_and_grinding():
    from app.domain.drawing_process_planner import (
        DrawingVisionAnalysis,
        ExtractedSurface,
        _estimate_rpm,
        _recommend_equipment_and_fixtures,
        build_drawing_process_reports,
    )

    analysis = DrawingVisionAnalysis(
        part_name="Вал ступенчатый",
        designation="АБВГ.715111.001",
        material="40Х",
        hardness_hrc=42,
        part_class="rotational",
        overall_length_mm=220,
        overall_diameter_mm=45,
        surfaces=[
            ExtractedSurface(
                name="Шейка под подшипник Ø35 k6",
                surface_type="external_cylinder",
                diameter_mm=35,
                roughness_ra=0.8,
                tolerance="k6",
            ),
            ExtractedSurface(
                name="Резьба M20x1.5",
                surface_type="thread_external",
                diameter_mm=20,
                thread_spec="M20x1.5",
            ),
        ],
    )
    iso = classify_iso_material(analysis.material, analysis.hardness_hrc)
    route_card, fixtures, advisories = _recommend_equipment_and_fixtures(analysis, iso, [])
    op_names = [op["operation"] for op in route_card]
    assert "Заготовительная" in op_names
    assert "Токарная с ЧПУ" in op_names
    assert "Термическая" in op_names
    assert "Шлифовальная" in op_names
    assert "Контрольная (ОТК)" in op_names
    # Long shaft L/D = 220/45 >= 4 must recommend steady rest (люнет)
    turning = next(op for op in route_card if op["operation"] == "Токарная с ЧПУ")
    assert "люнет" in turning["fixtures"].lower()
    assert fixtures and advisories
    assert "об/мин" in _estimate_rpm("160–280 м/мин", 35)
    reports = build_drawing_process_reports(analysis, iso, route_card, [])
    assert reports["route_card_report"]["rows"] == route_card
