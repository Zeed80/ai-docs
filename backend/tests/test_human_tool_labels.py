"""Tests for human-readable Russian tool labels and batch plan compaction."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from app.ai.agent_loop import AgentSession
from app.ai.approval_preview import describe_call
from app.ai.human_tool_labels import (
    compact_plan_steps,
    describe_approval_title,
    describe_tool_call,
    describe_tool_result,
    parse_tool_call_name_and_args,
)


def test_parse_tool_call_handles_dict_arguments_without_wiping():
    """Ollama and local providers emit arguments as dict, not JSON str."""
    name, args = parse_tool_call_name_and_args(
        "tech",
        {"action": "operation_add", "body": {"sequence_no": 15, "name": "Фрезерная"}},
    )
    assert name == "tech"
    assert args["action"] == "operation_add"
    assert args["body"]["name"] == "Фрезерная"


def test_parse_tool_call_handles_json_string_and_invalid_json():
    name, args = parse_tool_call_name_and_args(
        "tech",
        '{"action": "generate_cnc_programs", "entity_id": "123e4567-e89b-12d3-a456-426614174000"}',
    )
    assert name == "tech"
    assert args["action"] == "generate_cnc_programs"

    name_bad, args_bad = parse_tool_call_name_and_args("tech", "{not valid json")
    assert name_bad == "tech"
    assert args_bad == {}


def test_parse_tool_call_unwraps_deferred_tools_call():
    name, args = parse_tool_call_name_and_args(
        "tools",
        {
            "action": "call",
            "capability": "tech",
            "arguments": {"action": "operation_add", "body": {"operation_type": "milling"}},
        },
    )
    assert name == "tech"
    assert args == {"action": "operation_add", "body": {"operation_type": "milling"}}


def test_describe_call_backward_compatibility_and_no_raw_codes():
    assert describe_call("email", {"action": "send"}) == "отправлю письмо в почте"
    assert describe_call("invoices", {"action": "list"}) == "посмотрю список по счетам"

    # Empty args must never yield "tech: tech"
    empty_tech = describe_call("tech", {})
    assert "tech: tech" not in empty_tech
    assert "Техпроцессы" in empty_tech

    # Unknown snake_case action must still produce Russian text
    unknown = describe_call("tech", {"action": "custom_check_tolerance"})
    assert "custom_check_tolerance" not in unknown
    assert "проверю" in unknown


def test_tech_and_search_human_labels_in_all_forms():
    op_args = {
        "action": "operation_add",
        "entity_id": "123e4567-e89b-12d3-a456-426614174000",
        "body": {"sequence_no": 15, "name": "Фрезерная с ЧПУ"},
    }
    assert describe_call("tech", op_args) == "добавлю операцию 015 «Фрезерная с ЧПУ»"
    assert describe_tool_call("tech", op_args) == "Добавляю операцию 015 «Фрезерная с ЧПУ»"
    assert describe_tool_result("tech", op_args, {"status": "ok"}) == (
        "Добавлена операция 015 «Фрезерная с ЧПУ»"
    )
    assert "123e4567" not in describe_tool_result("tech", op_args)

    milling_args = {"action": "operation_add", "body": {"operation_type": "milling"}}
    assert describe_tool_result("tech", milling_args) == "Добавлена операция фрезерования"

    cnc_args = {"action": "generate_cnc_programs"}
    assert "УП" in describe_tool_call("tech", cnc_args)
    assert describe_tool_result("tech", cnc_args) == "Написана управляющая программа (УП)"

    search_args = {"action": "web", "query": "режимы резания 40Х"}
    assert describe_call("search", search_args) == "поищу в интернете: «режимы резания 40Х»"
    assert describe_tool_call("search", search_args) == "Ищу в интернете: «режимы резания 40Х»"

    assert describe_approval_title("tech", {"action": "process_plan_approve"}) == (
        "Утвердить техпроцесс"
    )


def test_describe_tool_result_handles_error_and_waiting_envelopes():
    args = {"action": "operation_add", "body": {"name": "Токарная"}}
    assert describe_tool_result(
        "tech", args, {"version": "tool_result.v1", "status": "error", "error": "boom"}
    ).startswith("Не удалось выполнить:")
    assert describe_tool_result(
        "tech", args, {"version": "tool_result.v1", "status": "waiting_approval"}
    ).startswith("Ожидает подтверждения:")


def test_compact_plan_steps_collapses_13_operations_and_preserves_irreversible():
    raw_steps = [
        {
            "tool": "tech",
            "capability": "tech",
            "action": "operation_add",
            "text": f"добавлю операцию {i * 5:03d} «Операция {i}»",
            "hint": f"{i * 5:03d} «Операция {i}»",
            "irreversible": False,
        }
        for i in range(1, 14)
    ]
    compacted = compact_plan_steps(raw_steps)
    assert len(compacted) == 1
    assert compacted[0]["text"].startswith("добавлю 13 операций в техпроцесс (")
    assert "и ещё 10)" in compacted[0]["text"]
    assert compacted[0]["irreversible"] is False

    # Two distinct named operations stay separate
    two_distinct = compact_plan_steps(raw_steps[:2])
    assert len(two_distinct) == 2

    # Two identical texts collapse
    two_same = compact_plan_steps(
        [
            {
                "tool": "search",
                "capability": "search",
                "action": "web",
                "text": "поищу в интернете",
                "hint": None,
                "irreversible": False,
            },
            {
                "tool": "search",
                "capability": "search",
                "action": "web",
                "text": "поищу в интернете",
                "hint": None,
                "irreversible": False,
            },
        ]
    )
    assert len(two_same) == 1
    assert "2" in two_same[0]["text"]

    # Irreversible flag is preserved
    irrev = compact_plan_steps(
        [
            {
                "tool": "documents",
                "capability": "documents",
                "action": "delete",
                "text": "удалю по документам",
                "hint": f"«Док {i}»",
                "irreversible": True,
            }
            for i in range(3)
        ]
    )
    assert len(irrev) == 1
    assert irrev[0]["irreversible"] is True


@pytest.mark.asyncio
async def test_announce_plan_compacts_13_dict_arg_operations_and_skips_todo():
    session = AgentSession.__new__(AgentSession)
    session._send = AsyncMock()
    session._skill_map = {}

    tool_calls = [
        {
            "id": "todo-1",
            "function": {"name": "todo", "arguments": {"action": "write", "items": []}},
        }
    ] + [
        {
            "id": f"tc-{i}",
            "function": {
                "name": "tech",
                "arguments": {
                    "action": "operation_add",
                    "entity_id": "123e4567-e89b-12d3-a456-426614174000",
                    "body": {"sequence_no": i * 5, "name": f"Операция {i}"},
                },
            },
        }
        for i in range(1, 14)
    ]

    await session._announce_plan(tool_calls, iteration=1)

    session._send.assert_awaited_once()
    payload = session._send.await_args.args[0]
    assert payload["type"] == "plan"
    assert len(payload["steps"]) == 1
    step_text = payload["steps"][0]["text"]
    assert "tech: tech" not in step_text
    assert "добавлю 13 операций в техпроцесс" in step_text
    assert "и ещё 10" in step_text
