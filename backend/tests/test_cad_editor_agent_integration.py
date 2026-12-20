"""Contract & unit tests for Sveta integration into 2D and 3D CAD editors."""

from __future__ import annotations

import re
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.ai.agent_loop import _load_capabilities
from app.ai.capability_manifest import load_capability_manifest
from app.ai.human_tool_labels import describe_call, describe_tool_call, describe_tool_result
from app.ai.orchestrator import AgentOrchestrator
from app.api.capability_router import (
    _DISPATCH,
    _proxy,
    capability_action_map,
    validate_capability_catalog,
    validate_gateway_grants,
)
from app.api.image_generation import BlankPartRequest, _build_blank_part_artifacts
from app.api_routes import api_routes


def test_cad_editor_catalog_and_grants_consistent():
    assert validate_capability_catalog() == []
    assert validate_gateway_grants() == []

    tools, _ = _load_capabilities()
    by_name = {t["function"]["name"]: t for t in tools}
    assert "cad_editor" in by_name
    enum = by_name["cad_editor"]["function"]["parameters"]["properties"]["action"]["enum"]
    assert set(enum) == set(capability_action_map()["cad_editor"])
    assert {
        "get_model_graph",
        "add_feature",
        "update_feature",
        "delete_feature",
        "pattern_feature",
        "restore_revision",
        "create_blank_part",
        "create_blank_sheet",
        "build_3d_from_ir",
        "patch_ir",
        "revert_ir",
        "solve_constraints",
    } <= set(enum)

    manifest = load_capability_manifest()
    assert "delete_feature" in manifest.by_name["cad_editor"].gate_actions


def test_cad_editor_actions_and_params_match_live_api_routes():
    shape = lambda p: re.sub(r"\{[^}]+\}", "{}", p or "")  # noqa: E731
    live = api_routes()
    route_methods = {
        (m, shape(path)): route
        for path, route in live
        for m in (getattr(route, "methods", None) or [])
    }

    accepted_all: set[str] = set()
    for action, (method, path_tpl, _path_params) in _DISPATCH["cad_editor"].items():
        key = (method, shape(path_tpl))
        assert key in route_methods, f"cad_editor.{action} -> {method} {path_tpl} missing"
        route = route_methods[key]
        accepted_all |= set(getattr(route, "param_convertors", {}) or {})
        dep = getattr(route, "dependant", None)
        if dep is not None:
            for p in list(dep.query_params) + list(dep.path_params):
                accepted_all.add(p.name)
            for p in dep.body_params:
                model = getattr(getattr(p, "field_info", None), "annotation", None) or getattr(
                    p, "type_", None
                )
                if hasattr(model, "model_fields"):
                    accepted_all |= set(model.model_fields)
                else:
                    accepted_all.add(p.name)

    manifest = load_capability_manifest()
    declared = set(
        (manifest.by_name["cad_editor"].parameters or {}).get("properties", {}).keys()
    ) - {"action", "reason", "idempotency_key"}
    assert declared - accepted_all == set()


def test_orchestrator_formats_active_cad_context_hint():
    orch = AgentOrchestrator.__new__(AgentOrchestrator)
    orch._workspace_context = {
        "active_cad_context": {
            "generation_id": "11111111-1111-4111-8111-111111111111",
            "mode": "3d",
            "title": "Фланец 120",
            "revision": 3,
            "selected_operation_id": "operation:1",
            "selected_operation_kind": "hole",
            "selected_face_key": "F4",
            "blocker_count": 1,
        }
    }
    hint = orch._format_active_cad_hint()
    assert "11111111-1111-4111-8111-111111111111" in hint
    assert "operation:1 (hole)" in hint
    assert "F4" in hint
    assert "cad_editor" in hint

    orch._workspace_context = {}
    assert orch._format_active_cad_hint() == ""


@pytest.mark.asyncio
async def test_capability_router_delete_forwards_json_body():
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.json.return_value = {"generation_id": "g1", "rebuild_task_id": "t1"}

    mock_client = AsyncMock()
    mock_client.request = AsyncMock(return_value=mock_resp)
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=False)

    with patch("httpx.AsyncClient", return_value=mock_client):
        res = await _proxy(
            "DELETE",
            "/api/image-gen/{generation_id}/model-graph/features/{operation_id}",
            ["generation_id", "operation_id"],
            {
                "generation_id": "g1",
                "operation_id": "operation:1",
                "note": "Убрано Светой",
            },
            "http://backend:8000",
        )
    assert res["rebuild_task_id"] == "t1"
    mock_client.request.assert_awaited_once()
    call_args = mock_client.request.call_args
    assert call_args.args[0] == "DELETE"
    assert call_args.kwargs["json"] == {"note": "Убрано Светой"}


def test_blank_part_artifacts_extrude_and_revolve():
    spec_box, cand_box, label_box = _build_blank_part_artifacts(
        BlankPartRequest(title="Плита", base_kind="extrude", width_mm=80, height_mm=50, depth_mm=15)
    )
    assert label_box == "Плита"
    assert cand_box.features[0].kind == "extrude"
    assert cand_box.features[0].params == {"width_mm": 80.0, "height_mm": 50.0, "depth_mm": 15.0}
    assert spec_box["main_view"]["type"] == "plate"

    spec_shaft, cand_shaft, label_shaft = _build_blank_part_artifacts(
        BlankPartRequest(title="Вал", base_kind="revolve", diameter_mm=30, length_mm=90)
    )
    assert label_shaft == "Вал"
    assert cand_shaft.features[0].kind == "revolve"
    assert cand_shaft.features[0].params["profile_points"] == [
        {"r": 15.0, "z": 0.0},
        {"r": 15.0, "z": 90.0},
    ]
    assert spec_shaft["main_view"]["type"] == "shaft"

    from app.ai.cad_solid import solid_build_gate, verify_solid_against_spec

    assert solid_build_gate(spec_box, cand_box, require_source_evidence=True)["allowed"] is True
    assert solid_build_gate(spec_shaft, cand_shaft, require_source_evidence=True)["allowed"] is True
    assert (
        verify_solid_against_spec(
            {
                "brep_valid": True,
                "manifold": True,
                "solid_count": 1,
                "volume_mm3": 60000.0,
                "bounds_mm": {"x": 80.0, "y": 50.0, "z": 15.0},
            },
            spec_box,
            cand_box,
        ).ok
        is True
    )
    assert (
        verify_solid_against_spec(
            {
                "brep_valid": True,
                "manifold": True,
                "solid_count": 1,
                "volume_mm3": 63617.25,
                "bounds_mm": {"x": 30.0, "y": 30.0, "z": 90.0},
            },
            spec_shaft,
            cand_shaft,
        ).ok
        is True
    )


def test_cad_editor_human_tool_labels():
    assert "3D-модель" in describe_call("cad_editor", {"action": "add_feature"})
    assert "2D-чертеж" in describe_tool_call("cad_editor", {"action": "patch_ir"})
    assert "массив" in describe_tool_result(
        "cad_editor", {"action": "pattern_feature"}, {"ok": True}
    )


def test_emg_repeated_feature_removals_do_not_contradict():
    from app.ai.cad_emg_compat import (
        feature_tree_revision_patch,
        spec_feature_tree_as_graph,
    )
    from app.ai.cad_ir.feature_tree import Feature3D, ParamProvenance
    from app.services.engineering_model_graph import (
        apply_graph_patch,
        evaluate_build_admission,
        verify_graph,
    )

    spec, cand0, _ = _build_blank_part_artifacts(
        BlankPartRequest(
            title="Плита", base_kind="extrude", width_mm=120, height_mm=80, depth_mm=12
        )
    )
    g = spec_feature_tree_as_graph(spec, cand0, graph_id="image-generation:test:design")
    prov = {"profile": ParamProvenance(origin="human", detail="test")}

    cand1 = cand0.model_copy(deep=True)
    cand1.features.append(
        Feature3D(
            kind="pocket",
            params={
                "profile": "rectangle",
                "center_x_mm": 20.0,
                "center_y_mm": 65.0,
                "width_mm": 12.0,
                "height_mm": 10.0,
                "depth_mm": 4.0,
            },
            param_provenance=prov,
        )
    )
    g = apply_graph_patch(
        g,
        feature_tree_revision_patch(
            g, spec=spec, candidate=cand1, producer="human", pass_id="add-1", idempotency_key="k1"
        ),
    )
    # First removal / shrink
    g = apply_graph_patch(
        g,
        feature_tree_revision_patch(
            g, spec=spec, candidate=cand0, producer="human", pass_id="del-1", idempotency_key="k2"
        ),
    )
    # Add again and remove a second time
    g = apply_graph_patch(
        g,
        feature_tree_revision_patch(
            g, spec=spec, candidate=cand1, producer="human", pass_id="add-2", idempotency_key="k3"
        ),
    )
    g = apply_graph_patch(
        g,
        feature_tree_revision_patch(
            g, spec=spec, candidate=cand0, producer="human", pass_id="del-2", idempotency_key="k4"
        ),
    )

    state, issues = verify_graph(g)
    assert all(i.get("code") != "contradictory_validated_values" for i in issues), state
    admission = evaluate_build_admission(g, "preview", "mechanical_brep")
    assert admission.allowed is True, admission.blockers
    assert admission.blockers == []
