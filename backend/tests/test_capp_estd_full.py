"""Comprehensive tests for CAPP / ГОСТ ЕСТД, /equipment, /tooling, assemblies, costing, PDF/XLSX, and shop-floor QR."""

from __future__ import annotations

import pytest
from httpx import AsyncClient

from app.domain.allowance_calculator import (
    calculate_blank_and_kim,
    calculate_operational_dimensions,
)
from app.domain.assembly_process_planner import estimate_fastener_torque_nm
from app.domain.tooling_registry import (
    ValidateAssemblyRequest,
    calculate_tool_batch_consumption,
    validate_tool_assembly_geometry,
)


def test_allowance_chain_with_heat_treatment_and_grinding():
    res = calculate_operational_dimensions(
        surface_type="external_cylinder",
        nominal_mm=40.0,
        tolerance="h6",
        roughness_ra=0.4,
        heat_treated=True,
    )
    assert res["total_allowance_mm"] > 3.0
    assert res["recommended_blank_dim_mm"] > 43.0
    stages = [s["stage"] for s in res["stages"]]
    assert any("Черновое" in s for s in stages)
    assert any("Термическая" in s for s in stages)
    assert any("Чистовое шлифование" in s for s in stages)
    # Turning before grinding must keep allowance above 40.0 mm
    finish_turn = next(s for s in res["stages"] if "Чистовое точение" in s["stage"])
    assert finish_turn["operational_dim_mm"] > 40.3


def test_blank_and_kim_for_rotational_and_sheet():
    rot = calculate_blank_and_kim(
        part_class="rotational",
        material="Сталь 40Х",
        overall_d_mm=48.0,
        overall_l_mm=120.0,
    )
    assert rot["blank_type"] == "прокат (круг)"
    assert 0.3 < rot["utilization_factor"] < 0.95
    assert rot["mass_blank_kg"] > rot["mass_part_kg"]

    sheet = calculate_blank_and_kim(
        part_class="sheet",
        material="Сталь 09Г2С",
        overall_l_mm=200.0,
        overall_w_mm=100.0,
        sheet_thickness_mm=3.0,
        bend_count=2,
    )
    assert sheet["blank_type"] == "лист"
    assert sheet["bend_v_die_mm"] == 24.0
    assert sheet["dimensions"]["a_mm"] > 210.0


def test_tooling_assembly_validation_and_batch_consumption():
    ok = validate_tool_assembly_geometry(
        ValidateAssemblyRequest(
            machine_interface="BT40",
            overhang_mm=60.0,
            cutting_diameter_mm=12.0,
            components=[{"role": "holder", "shank_or_taper": "BT40"}, {"role": "cutter"}],
        )
    )
    assert ok["valid"] is True
    assert ok["l_d_ratio"] == 5.0
    assert len(ok["warnings"]) >= 1

    bad = validate_tool_assembly_geometry(
        ValidateAssemblyRequest(
            machine_interface="HSK-A63",
            overhang_mm=40.0,
            cutting_diameter_mm=12.0,
            components=[{"role": "holder", "shank_or_taper": "BT40"}, {"role": "cutter"}],
        )
    )
    assert bad["valid"] is False
    assert len(bad["errors"]) == 1

    qty = calculate_tool_batch_consumption(
        cutting_minutes_per_part=10.0,
        batch_size=50,
        tool_life_minutes=25.0,
        cutting_edges_count=4,
    )
    assert qty >= 6
    assert estimate_fastener_torque_nm("Болт M12×40 кл.пр. 8.8 ГОСТ 7798") == 83.0
    assert estimate_fastener_torque_nm("Болт M12×40 кл.пр. 10.9") > 100.0


@pytest.mark.asyncio
async def test_equipment_and_tooling_endpoints_flow(client: AsyncClient):
    # 1. Seed equipment presets & verify KPI + workpiece match + metrology alerts
    r_seed = await client.post("/api/equipment/seed-presets")
    assert r_seed.status_code == 200
    assert r_seed.json()["created_resources"] >= 10

    r_list = await client.get("/api/equipment/resources")
    assert r_list.status_code == 200
    body = r_list.json()
    assert body["summary"]["machines_active"] >= 5

    r_match = await client.post(
        "/api/equipment/match-workpiece",
        json={
            "operation_type": "milling",
            "max_l_mm": 400,
            "width_mm": 250,
            "required_taper": "BT40",
        },
    )
    assert r_match.status_code == 200
    assert r_match.json()["compatible_count"] >= 1

    r_alerts = await client.get("/api/equipment/metrology-alerts")
    assert r_alerts.status_code == 200
    assert r_alerts.json()["total"] >= 1

    # 2. Seed tooling presets (both in_stock and catalog_orderable) + create deficit purchase request
    r_tseed = await client.post("/api/tooling/seed-presets")
    assert r_tseed.status_code == 200
    assert r_tseed.json()["created_items"] >= 8

    r_tlist = await client.get("/api/tooling/items?availability_source=orderable")
    assert r_tlist.status_code == 200
    orderable = r_tlist.json()["items"]
    assert len(orderable) >= 3

    r_pr = await client.post(
        "/api/tooling/create-deficit-purchase-request",
        json={"tooling_item_ids": [orderable[0]["id"]], "batch_size": 20},
    )
    assert r_pr.status_code == 201
    assert r_pr.json()["items_count"] == 1


@pytest.mark.asyncio
async def test_assembly_tp_from_bom_cost_pdf_xlsx_and_shop_floor(client: AsyncClient, monkeypatch):
    # Ensure presets exist for costing
    await client.post("/api/equipment/seed-presets")

    # 1. Create BOM for a welded & bolted assembly
    r_bom = await client.post(
        "/api/boms",
        json={
            "product_name": "Рама редуктора сварная в сборе",
            "product_code": "АБВГ.301111.001СБ",
            "version": "1.0",
            "lines": [
                {
                    "line_number": 1,
                    "position": "1",
                    "description": "Основание рамы (корпус)",
                    "quantity": 1,
                    "unit": "шт.",
                },
                {
                    "line_number": 2,
                    "position": "2",
                    "description": "Кронштейн боковой",
                    "quantity": 2,
                    "unit": "шт.",
                },
                {
                    "line_number": 3,
                    "position": "3",
                    "description": "Подшипник 6205-2RS",
                    "quantity": 2,
                    "unit": "шт.",
                },
                {
                    "line_number": 4,
                    "position": "4",
                    "description": "Болт M10×30 кл.пр. 8.8 ГОСТ 7798",
                    "quantity": 8,
                    "unit": "шт.",
                },
            ],
        },
    )
    assert r_bom.status_code == 201
    bom_id = r_bom.json()["id"]

    # 2. Auto-generate Assembly TP from BOM
    r_gen = await client.post(
        "/api/technology/process-plans/generate-from-bom",
        json={
            "bom_id": bom_id,
            "is_welded": True,
            "batch_size": 10,
            "generate_child_part_plans": True,
        },
    )
    assert r_gen.status_code == 201
    gen = r_gen.json()
    plan_id = gen["process_plan_id"]
    assert gen["plan_scope"] == "welded_assembly"
    assert gen["operations_created"] >= 6
    assert gen["bom_coverage"]["is_complete"] is True
    assert gen["bom_coverage"]["coverage_pct"] == 100.0
    assert gen["cost_summary"]["planned_unit_cost_rub"] > 0

    # 3. Studio hydrated read + extended checks
    r_studio = await client.get(f"/api/technology/process-plans/{plan_id}/studio")
    assert r_studio.status_code == 200
    studio = r_studio.json()
    assert len(studio["operations"]) >= 6
    assert len(studio["bom_allocations"]) == 4

    # 4. Export full ГОСТ ЕСТД PDF (ГОСТ 3.1103) and XLSX (Cyrillic & Latin form codes)
    import fitz

    r_pdf = await client.get(
        f"/api/technology/process-plans/{plan_id}/export-estd?format=pdf&forms=ТЛ,МК,ОК,КК,ВО,ВМ,МСЛ"
    )
    assert r_pdf.status_code == 200
    assert r_pdf.content.startswith(b"%PDF-1.")
    assert "filename*=UTF-8''" in r_pdf.headers.get("content-disposition", "")
    with fitz.open(stream=r_pdf.content, filetype="pdf") as pdf_cyr:
        cyr_pages = pdf_cyr.page_count
    assert cyr_pages >= 7

    r_pdf_latin = await client.get(
        f"/api/technology/process-plans/{plan_id}/export-estd?format=pdf&forms=TL,MK,OK,KK,VO,VM,MSL"
    )
    assert r_pdf_latin.status_code == 200
    assert r_pdf_latin.content.startswith(b"%PDF-1.")
    assert "filename*=UTF-8''" in r_pdf_latin.headers.get("content-disposition", "")
    with fitz.open(stream=r_pdf_latin.content, filetype="pdf") as pdf_lat:
        assert pdf_lat.page_count == cyr_pages
        assert pdf_lat.page_count >= 7

    # Contract test: POST with JSON list (as capability_router sends) & repeated query params
    monkeypatch.setattr("app.storage.upload_file", lambda *a, **kw: None)
    r_post_json = await client.post(
        f"/api/technology/process-plans/{plan_id}/export-estd",
        json={
            "forms": ["TL", "MK", "OK", "KK", "VO", "VM", "MSL"],
            "format": "pdf",
            "save_document": True,
        },
    )
    assert r_post_json.status_code == 200
    pj = r_post_json.json()
    assert pj["forms"] == ["ТЛ", "МК", "ОК", "КК", "ВО", "ВМ", "МСЛ"]
    assert pj["page_count"] == cyr_pages
    assert pj["page_count"] >= 7

    r_post_rep = await client.post(
        f"/api/technology/process-plans/{plan_id}/export-estd?forms=ТЛ&forms=МК&forms=ОК&forms=МСЛ",
        json={"save_document": True},
    )
    assert r_post_rep.status_code == 200
    pr = r_post_rep.json()
    assert pr["forms"] == ["ТЛ", "МК", "ОК", "МСЛ"]
    assert pr["page_count"] >= 4

    r_xlsx = await client.get(
        f"/api/technology/process-plans/{plan_id}/export-estd?format=xlsx&forms=ТЛ,МК,ОК,КК,ВО,ВМ"
    )
    assert r_xlsx.status_code == 200
    assert r_xlsx.content.startswith(b"PK")

    # 5. Release shop-floor batch (МСЛ с QR) and report first step
    r_batch = await client.post(
        f"/api/technology/process-plans/{plan_id}/batches",
        json={"batch_qty": 10, "order_code": "ЗАК-2026-01"},
    )
    assert r_batch.status_code == 201
    qr_token = r_batch.json()["qr_token"]

    r_sf = await client.get(f"/api/technology/shop-floor/{qr_token}")
    assert r_sf.status_code == 200
    first_step_id = r_sf.json()["steps"][0]["id"]

    r_rep = await client.post(
        f"/api/technology/shop-floor/{qr_token}/steps/{first_step_id}/report",
        json={
            "action": "complete",
            "good_qty": 9,
            "scrap_qty": 1,
            "operator_name": "Иванов И.И.",
            "defect_reason": "Забоина",
        },
    )
    assert r_rep.status_code == 200
    assert r_rep.json()["good_qty_current"] == 9
    assert r_rep.json()["scrap_qty_total"] == 1


@pytest.mark.asyncio
async def test_bidirectional_equipment_tooling_links_auto_equip_and_registry(client: AsyncClient):
    # 1. Seed equipment and tooling presets
    assert (await client.post("/api/equipment/seed-presets")).status_code == 200
    assert (await client.post("/api/tooling/seed-presets")).status_code == 200

    # 2. Create manual TP with custom operations + auto_equip
    r_create = await client.post(
        "/api/technology/process-plans/create-manual",
        json={
            "product_name": "Втулка фланцевая Ø80",
            "product_code": "АБВГ.711142.009",
            "plan_scope": "part",
            "material": "Сталь 40Х",
            "blank_type": "Круг Ø90 ГОСТ 2590",
            "batch_size_default": 20,
            "auto_equip": True,
            "custom_operations": [
                {
                    "name": "Токарная с ЧПУ",
                    "operation_type": "turning",
                    "gost_operation_code": "4110",
                    "department_code": "Ц02",
                    "to_minutes": 8.0,
                    "tv_minutes": 2.0,
                    "tpz_minutes": 20.0,
                    "transition_text": "Проточить наружный диаметр Ø80 h7",
                    "operational_dimension_text": "Ø80 -0,030; Ra 1,6",
                },
                {
                    "name": "Контрольная (ОТК)",
                    "operation_type": "quality_control",
                    "gost_operation_code": "0900",
                    "department_code": "ОТК",
                    "to_minutes": 3.0,
                    "tv_minutes": 1.0,
                    "tpz_minutes": 5.0,
                },
            ],
        },
    )
    assert r_create.status_code == 201
    plan_id = r_create.json()["id"]

    # 3. Studio read verifies auto-equip bound machine, fixture, cutting tool & KIP + readiness
    r_st = await client.get(f"/api/technology/process-plans/{plan_id}/studio")
    assert r_st.status_code == 200
    st = r_st.json()
    assert st["readiness"]["pct"] >= 50
    op0 = st["operations"][0]
    assert op0["machine_resource_id"] is not None
    assert op0["machine_name"] is not None
    assert op0["fixture_resource_id"] is not None
    assert len(st["tooling_links"]) >= 2

    # 4. Patch transition inline
    tr0 = st["transitions"][0]
    r_tr = await client.patch(
        f"/api/technology/transitions/{tr0['id']}",
        json={
            "operational_dimension_text": "Ø80,00 h7; Ra 0,8",
            "cutting_or_process_modes": {"vc": 180, "n": 716, "f": 0.15, "ap": 1.5},
        },
    )
    assert r_tr.status_code == 200

    # 5. Direct assign from /equipment and /tooling + verify Where-Used (used_in_plans)
    eq_list = (await client.get("/api/equipment/resources")).json()["items"]
    machine = next(e for e in eq_list if e["resource_type"] == "machine")
    r_eq_assign = await client.post(
        f"/api/equipment/resources/{machine['id']}/assign-to-operation",
        json={"operation_id": op0["id"]},
    )
    assert r_eq_assign.status_code == 200

    eq_after = (await client.get("/api/equipment/resources")).json()["items"]
    m_after = next(e for e in eq_after if e["id"] == machine["id"])
    assert m_after["usage_count"] >= 1
    assert any(u["plan_id"] == plan_id for u in m_after["used_in_plans"])

    tl_list = (await client.get("/api/tooling/items")).json()["items"]
    tool = tl_list[0]
    r_tl_assign = await client.post(
        f"/api/tooling/items/{tool['id']}/assign-to-operation",
        json={"operation_id": op0["id"], "transition_id": tr0["id"]},
    )
    assert r_tl_assign.status_code == 200

    tl_after = (await client.get("/api/tooling/items")).json()["items"]
    t_after = next(t for t in tl_after if t["id"] == tool["id"])
    assert t_after["usage_count"] >= 1
    assert any(u["plan_id"] == plan_id for u in t_after["used_in_plans"])

    # 6. Enriched Registry returns readiness_pct & linked equipment preview
    r_reg = await client.get("/api/technology/process-plans/registry")
    assert r_reg.status_code == 200
    reg_item = next(p for p in r_reg.json()["items"] if p["id"] == plan_id)
    assert reg_item["machines_bound_count"] >= 1
    assert reg_item["fixtures_bound_count"] >= 1
    assert reg_item["readiness_pct"] >= 50

    # 7. Auto-generate CNC programs (Fanuc & Siemens), analyze backplot, download .nc, patch & delete
    r_cnc = await client.post(
        f"/api/technology/process-plans/{plan_id}/cnc-programs/generate-all",
        json={"dialect": "fanuc", "overwrite": True},
    )
    assert r_cnc.status_code == 201
    cnc_data = r_cnc.json()
    assert cnc_data["generated_count"] >= 1
    prog_id = cnc_data["programs"][0]["id"]

    r_list_cnc = await client.get("/api/technology/cnc-programs")
    assert r_list_cnc.status_code == 200
    assert any(p["id"] == prog_id for p in r_list_cnc.json()["items"])

    r_dl = await client.get(f"/api/technology/cnc-programs/{prog_id}/download")
    assert r_dl.status_code == 200
    assert "G00" in r_dl.text or "G01" in r_dl.text

    r_ana = await client.post(
        "/api/technology/cnc-programs/analyze",
        json={"gcode": r_dl.text, "is_lathe": True},
    )
    assert r_ana.status_code == 200
    assert len(r_ana.json()["segments"]) >= 3
    assert r_ana.json()["estimated_cycle_minutes"] > 0

    r_patch_cnc = await client.patch(
        f"/api/technology/cnc-programs/{prog_id}",
        json={"status": "verified"},
    )
    assert r_patch_cnc.status_code == 200

    # Delete CNC program
    assert (await client.delete(f"/api/technology/cnc-programs/{prog_id}")).status_code == 200

    # 8. Safe cascade deletion of Process Plan & Bulk Delete
    assert (await client.delete(f"/api/technology/process-plans/{plan_id}")).status_code == 200
    assert (await client.get(f"/api/technology/process-plans/{plan_id}/studio")).status_code == 404
