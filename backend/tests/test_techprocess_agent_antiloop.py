"""Regression tests for the techprocess agent anti-loop & history-retention fixes.

Covers the 5 interlocking defects found on live stuck run c1016c05-d1a3-4059-bca5-922bbdb26b06:
1. _trim_history() slicing away _turn_user_message / splitting assistant+tool pairs /
   pruning active-turn tool results after 6 calls.
2. ContextCompressor.compress() destructively returning pruned messages when
   summarisation fails or returns empty, or slicing tail onto an orphan tool message.
3. make_vault_envelope / _trim_tool_result hard-cutting 50k-char non-list structured
   payloads (analyze_drawing_document, process_plan_get) into invalid JSON.
4. fruitless_reads ignoring HTTP 422 write failures and resetting streak on `todo`.
5. capability_router running _validate_capability_contract before flatten_capability_body
   and rejecting plan_id / process_plan_id aliases for tech path params.
6. ManualPlanCreateRequest string custom_operations coercion, draft operation_add
   upsert by (plan_id, sequence_no), and _build_process_plan_checks CAPP time norms.
"""

from __future__ import annotations

import json
import uuid
from unittest.mock import AsyncMock

import pytest

from app.ai.agent_config import BuiltinAgentConfig
from app.ai.agent_loop import AgentSession, _trim_tool_result, fruitless_reads
from app.ai.context_compressor import _PRUNED, ContextCompressor, _align_slice_start
from app.ai.turn_vault import make_vault_envelope
from app.api import capability_router
from app.api.technology import _build_process_plan_checks
from app.api.technology_capp import ManualPlanCreateRequest
from app.db.models import ManufacturingOperation, ManufacturingProcessPlan


def _make_session(max_history_messages: int = 12) -> AgentSession:
    async def _noop(_evt: dict) -> None:
        return None

    session = AgentSession(_noop)
    session._config = BuiltinAgentConfig(max_history_messages=max_history_messages)
    return session


def test_trim_history_preserves_current_turn_user_message_and_tool_pairs():
    session = _make_session(max_history_messages=10)
    # Previous turn (6 messages)
    session.messages = [
        {"role": "user", "content": "old question"},
        {"role": "assistant", "content": "old answer"},
        {"role": "user", "content": "older q2"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [{"id": "old_c1", "function": {"name": "tech", "arguments": "{}"}}],
        },
        {"role": "tool", "tool_call_id": "old_c1", "content": '{"old": true}'},
        {"role": "assistant", "content": "older a2"},
    ]
    turn_user = {"role": "user", "content": "Напиши техпроцесс (document_id=abc)"}
    session._turn_user_message = turn_user
    session.messages.append(turn_user)

    # Active turn exceeds max_history_messages=10 with 12 tool calls
    for idx in range(12):
        cid = f"c_{idx}"
        session.messages.append(
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [{"id": cid, "function": {"name": "tech", "arguments": "{}"}}],
            }
        )
        payload = (
            '{"status": "ok", "generated_files": [{"download_url": "/api/documents/1/download"}]}'
            if idx == 1
            else f'{{"step": {idx}}}'
        )
        session.messages.append({"role": "tool", "tool_call_id": cid, "content": payload})

    session._trim_history()

    # Current turn's user message MUST still be present!
    assert any(m is turn_user for m in session.messages)
    # First message MUST NOT be an orphaned tool message!
    assert session.messages[0]["role"] != "tool"
    # Active-turn tool outputs (first analysis + generated_files + recent calls) stay intact
    tool_msgs = [m for m in session.messages if m.get("role") == "tool"]
    assert len(tool_msgs) == 12
    assert tool_msgs[0]["content"] == '{"step": 0}'
    assert "download_url" in tool_msgs[1]["content"]
    assert all(m["content"] != _PRUNED for m in tool_msgs)


@pytest.mark.asyncio
async def test_context_compressor_preserves_messages_on_failure_and_aligns_tail():
    compressor = ContextCompressor(model="mock", protect_first_n=2, protect_last_n=3)
    messages = [
        {"role": "user", "content": "start"},
        {"role": "assistant", "content": "ok"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [{"id": "c1", "function": {"name": "tech", "arguments": "{}"}}],
        },
        {"role": "tool", "tool_call_id": "c1", "content": '{"important": 1}'},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {"id": "c2", "function": {"name": "tech", "arguments": "{}"}},
                {"id": "c3", "function": {"name": "tech", "arguments": "{}"}},
            ],
        },
        {"role": "tool", "tool_call_id": "c2", "content": '{"important": 2}'},
        {"role": "tool", "tool_call_id": "c3", "content": '{"important": 3}'},
    ]

    async def failing_provider(_msgs, _model, _tools):
        raise RuntimeError("LLM unavailable")
        yield ""  # pragma: no cover

    out_fail = await compressor.compress(messages, failing_provider)
    # Must return original unpruned messages on failure
    assert out_fail == messages
    assert out_fail[3]["content"] == '{"important": 1}'

    # When slicing tail at index 5 (a tool message), _align_slice_start moves back to index 4 (assistant)
    assert _align_slice_start(messages, 5) == 4
    assert _align_slice_start(messages, 6) == 4


def test_structured_non_list_payloads_compact_to_valid_json_preserving_key_fields():
    huge_analyze_result = {
        "version": 1,
        "status": "succeeded",
        "data": {
            "document_id": "6b9cd913-61f9-46cf-821f-7d043fff620e",
            "file_name": "drawing.png",
            "needs_clarification": False,
            "missing_fields": [],
            "inferred_blank_type": "пруток Ø20",
            "route_card": [
                {
                    "op": f"{i * 5:03d}",
                    "operation": f"Операция {i}",
                    "operation_type": "turning",
                    "machine_resource_id": "602e924d-8431-4092-951f-5542601c0445",
                    "content": "Длинное описание перехода " * 15,
                }
                for i in range(1, 7)
            ],
            "ready_custom_operations": [
                {
                    "name": f"Операция {i}",
                    "operation_type": "turning",
                    "machine_resource_id": "602e924d-8431-4092-951f-5542601c0445",
                    "transition_text": "Выполнить обработку",
                    "to_minutes": 5.0,
                }
                for i in range(1, 7)
            ],
            "drawing": {
                "part_name": "Опора пружин",
                "designation": "ПТС 170.10.03.008",
                "material": "Полиоксиметилен ПОМ-С",
                "surfaces": [
                    {"name": f"Поверхность {i}", "raw_text": "x" * 1200, "diameter_mm": 12.8}
                    for i in range(30)
                ],
            },
            "operation_card": [{"transition": f"T{i}", "details": "y" * 500} for i in range(25)],
            "route_card_report": {"columns": ["a", "b"], "rows": [["z" * 400] for _ in range(30)]},
            "operation_card_report": {"columns": ["a"], "rows": [["w" * 400] for _ in range(30)]},
        },
    }
    raw_len = len(json.dumps(huge_analyze_result, ensure_ascii=False))
    assert raw_len > 40_000

    envelope = make_vault_envelope(huge_analyze_result, "vault:v2:" + "a" * 32)
    trimmed = _trim_tool_result(json.dumps(envelope, ensure_ascii=False))
    assert len(trimmed) <= 5300
    parsed = json.loads(trimmed)  # Must be valid JSON (no mid-string hard cut!)
    data = parsed["data"]
    assert data["needs_clarification"] is False
    assert data["vault_ref"] == "vault:v2:" + "a" * 32
    assert len(data["route_card"]) == 6
    assert len(data["ready_custom_operations"]) == 6
    assert "route_card_report" not in data

    # Also verify process_plan_get nested operations payload stays valid JSON
    huge_plan_get = {
        "version": 1,
        "status": "succeeded",
        "data": {
            "process_plan": {
                "id": "393c66e0-4333-4926-ae20-22b09eefb004",
                "product_name": "Опора пружин",
                "operations": [
                    {
                        "sequence_no": i * 5,
                        "operation_code": f"{i * 5:03d}",
                        "name": f"Операция {i}",
                        "transition_text": "Подробный переход " * 60,
                    }
                    for i in range(1, 10)
                ],
            }
        },
    }
    trimmed_plan = _trim_tool_result(json.dumps(huge_plan_get, ensure_ascii=False))
    assert len(trimmed_plan) <= 5300
    parsed_plan = json.loads(trimmed_plan)
    assert parsed_plan["data"]["process_plan"]["id"] == "393c66e0-4333-4926-ae20-22b09eefb004"
    assert len(parsed_plan["data"]["process_plan"]["operations"]) >= 8


def test_fruitless_reads_catches_422_write_failures_duplicate_writes_and_todo_masking():
    seen: set[str] = set()
    err_422 = {
        "status": "HTTP 422",
        "error_code": "missing_args",
        "message": "Missing required path parameters: ['entity_id']",
    }
    todo_ok = {"status": "ok", "items": [{"id": "1", "title": "TP", "status": "in_progress"}]}

    # Failed 422 write is fruitless even when paired with todo.write
    assert (
        fruitless_reads(
            [
                ("todo", {"action": "write", "items": []}, todo_ok),
                ("tech", {"action": "operation_add", "body": {"sequence_no": 5}}, err_422),
            ],
            seen,
        )
        is True
    )

    # First successful write is progress; identical duplicate write with identical result is fruitless
    op_args = {"action": "operation_add", "entity_id": "p1", "body": {"sequence_no": 5}}
    op_ok = {"id": "op1", "sequence_no": 5}
    assert fruitless_reads([("tech", op_args, op_ok)], seen) is False
    assert fruitless_reads([("tech", op_args, op_ok)], seen) is True

    # Different write arguments returning similar ok dict are still progress
    op_args_2 = {"action": "operation_add", "entity_id": "p1", "body": {"sequence_no": 10}}
    assert fruitless_reads([("tech", op_args_2, {"status": "ok"})], seen) is False


@pytest.mark.asyncio
async def test_capability_router_flattens_before_path_validation_and_resolves_tech_aliases(
    monkeypatch,
):
    captured: list[tuple[str, str, list[str], dict]] = []

    async def fake_proxy(method, path_tpl, path_params, body, base_url, **kwargs):
        captured.append((method, path_tpl, list(path_params), dict(body)))
        return {"status": "ok"}

    monkeypatch.setattr(capability_router, "_proxy", fake_proxy)
    monkeypatch.setattr(capability_router, "_enforce_capability_policy", lambda *a, **k: None)
    monkeypatch.setattr(capability_router, "_audit_tool_call", AsyncMock())

    class _FakeReq:
        def __init__(self, payload: dict):
            self._payload = payload
            self.headers = {}
            self.state = type("S", (), {"execution_user": None})()

        async def json(self):
            return dict(self._payload)

    plan_uuid = str(uuid.uuid4())
    # Case 1: entity_id nested inside body
    resp1 = await capability_router.dispatch_capability(
        "tech",
        _FakeReq(
            {
                "action": "export_gost_forms",
                "body": {"entity_id": plan_uuid, "forms": ["МК"], "format": "pdf"},
            }
        ),
    )
    assert resp1.status_code == 200
    assert captured[-1][3]["entity_id"] == plan_uuid

    # Case 2: process_plan_id alias nested inside body for operation_add
    resp2 = await capability_router.dispatch_capability(
        "tech",
        _FakeReq(
            {
                "action": "operation_add",
                "body": {"process_plan_id": plan_uuid, "sequence_no": 5, "name": "Заготовка"},
            }
        ),
    )
    assert resp2.status_code == 200
    assert captured[-1][3]["entity_id"] == plan_uuid
    assert "process_plan_id" not in captured[-1][3]


def test_manual_tp_accepts_string_custom_operations_and_checks_recognize_capp_norms():
    req = ManualPlanCreateRequest(
        product_name="Опора пружин",
        custom_operations=[
            "005 Заготовка: отрезать пруток ПОМ-С Ø16",
            {"name": "Токарная", "operation_type": "turning", "to_minutes": 4.0},
        ],
    )
    assert len(req.custom_operations or []) == 2

    plan = ManufacturingProcessPlan(
        product_name="Опора пружин",
        material="ПОМ-С",
        standard_system="ЕСТД",
    )
    op = ManufacturingOperation(
        process_plan_id=plan.id,
        sequence_no=10,
        operation_code="010",
        name="Токарная",
        operation_type="turning",
        to_minutes=5.0,
        tsht_minutes=7.0,
    )
    plan.operations = [op]
    plan.norm_estimates = []
    codes = {c["check_code"] for c in _build_process_plan_checks(plan)}
    assert "missing_norm" not in codes
    assert "missing_machine" in codes
