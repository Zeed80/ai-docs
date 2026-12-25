"""Unit tests for P2.1 multimodal ChatMessage serialization across providers."""

from __future__ import annotations

import asyncio

import httpx
import pytest

from app.ai.pii_vault import tokenize_ai_request
from app.ai.providers.anthropic_provider import AnthropicProvider
from app.ai.providers.ollama import OllamaProvider
from app.ai.providers.openai_compatible import OpenAICompatibleProvider
from app.ai.schemas import (
    AIRequest,
    AITask,
    ChatMessage,
    ImagePart,
    ProposedToolCall,
    ProviderConfig,
    ProviderKind,
    TextPart,
    ToolSpec,
)

IMG_A = "aW1hZ2VfYQ=="
IMG_B = "aW1hZ2VfYg=="
IMG_C = "aW1hZ2VfYw=="


def _capture_httpx(monkeypatch: pytest.MonkeyPatch, response_body: dict) -> dict:
    sent: dict = {}

    class _Resp:
        status_code = 200

        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict:
            return response_body

    async def _post(self, url, **kw):
        sent["url"] = url
        sent["json"] = kw.get("json") or {}
        return _Resp()

    monkeypatch.setattr(httpx.AsyncClient, "post", _post)
    return sent


def test_strata_keeps_images_in_tool_and_user_positions(monkeypatch: pytest.MonkeyPatch) -> None:
    sent = _capture_httpx(
        monkeypatch,
        {
            "choices": [
                {
                    "message": {
                        "content": None,
                        "tool_calls": [
                            {
                                "id": "call_2",
                                "type": "function",
                                "function": {"name": "finalize", "arguments": '{"summary":"ok"}'},
                            }
                        ],
                    }
                }
            ]
        },
    )
    prov = OpenAICompatibleProvider(
        ProviderConfig(kind=ProviderKind.STRATA, base_url="http://strata:8080/v1", is_local=True)
    )
    req = AIRequest(
        task=AITask.CAD_SPEC_READ,
        messages=[
            ChatMessage(role="system", content="Инженер"),
            ChatMessage(
                role="user",
                content=[TextPart(text="Лист 1"), ImagePart(b64=IMG_A)],
            ),
            ChatMessage(
                role="assistant",
                content="",
                tool_calls=[
                    ProposedToolCall(id="call_1", name="sheet_zoom", arguments={"scale": 2})
                ],
            ),
            ChatMessage(
                role="tool",
                tool_call_id="call_1",
                name="sheet.zoom",
                content=[TextPart(text="Вырез готов"), ImagePart(b64=IMG_B)],
            ),
            ChatMessage(
                role="user",
                content=[TextPart(text="Сравни"), ImagePart(b64=IMG_C)],
            ),
        ],
        tools=[ToolSpec(name="finalize", description="Done", input_schema={"type": "object"})],
    )
    resp = asyncio.run(prov.chat(req, "nemochonk-ultra"))
    assert len(resp.proposed_tool_calls) == 1
    assert resp.proposed_tool_calls[0].id == "call_2"
    assert resp.proposed_tool_calls[0].name == "finalize"

    msgs = sent["json"]["messages"]
    assert msgs[0] == {"role": "system", "content": "Инженер"}
    assert msgs[1]["role"] == "user"
    assert msgs[1]["content"][1]["image_url"]["url"] == f"data:image/png;base64,{IMG_A}"
    assert msgs[2]["role"] == "assistant"
    assert msgs[2]["tool_calls"][0]["id"] == "call_1"
    # Strata supports image_url directly inside role="tool"
    assert msgs[3]["role"] == "tool"
    assert msgs[3]["tool_call_id"] == "call_1"
    assert msgs[3]["content"][1]["image_url"]["url"] == f"data:image/png;base64,{IMG_B}"
    assert msgs[4]["role"] == "user"
    assert msgs[4]["content"][1]["image_url"]["url"] == f"data:image/png;base64,{IMG_C}"


def test_openrouter_relocates_tool_image_to_user_message(monkeypatch: pytest.MonkeyPatch) -> None:
    sent = _capture_httpx(monkeypatch, {"choices": [{"message": {"content": "ok"}}]})
    prov = OpenAICompatibleProvider(
        ProviderConfig(
            kind=ProviderKind.OPENROUTER, base_url="https://openrouter.ai/api/v1", is_local=False
        )
    )
    req = AIRequest(
        task=AITask.CAD_SPEC_READ,
        messages=[
            ChatMessage(
                role="tool",
                tool_call_id="call_1",
                name="sheet.zoom",
                content=[TextPart(text="Вырез"), ImagePart(b64=IMG_B)],
            )
        ],
    )
    asyncio.run(prov.chat(req, "vendor/model"))
    msgs = sent["json"]["messages"]
    assert len(msgs) == 2
    assert msgs[0] == {
        "role": "tool",
        "tool_call_id": "call_1",
        "name": "sheet.zoom",
        "content": "Вырез",
    }
    assert msgs[1]["role"] == "user"
    assert "sheet.zoom" in msgs[1]["content"][0]["text"]
    assert msgs[1]["content"][1]["image_url"]["url"] == f"data:image/png;base64,{IMG_B}"


def test_ollama_multimodal_user_and_relocated_tool_image(monkeypatch: pytest.MonkeyPatch) -> None:
    sent = _capture_httpx(
        monkeypatch,
        {
            "message": {
                "content": "",
                "tool_calls": [{"function": {"name": "sheet_overview", "arguments": {}}}],
            }
        },
    )
    prov = OllamaProvider(
        ProviderConfig(kind=ProviderKind.OLLAMA, base_url="http://ollama:11434", is_local=True)
    )
    req = AIRequest(
        task=AITask.CAD_SPEC_READ,
        messages=[
            ChatMessage(
                role="user",
                content=[
                    TextPart(text="Смотри лист"),
                    ImagePart(b64=f"data:image/png;base64,{IMG_A}"),
                ],
            ),
            ChatMessage(
                role="tool",
                tool_call_id="call_1",
                name="sheet.zoom",
                content=[TextPart(text="Фрагмент"), ImagePart(b64=IMG_B)],
            ),
        ],
        tools=[
            ToolSpec(name="sheet_overview", description="Overview", input_schema={"type": "object"})
        ],
    )
    resp = asyncio.run(prov.chat(req, "qwen3-vl:32b"))
    assert len(resp.proposed_tool_calls) == 1
    assert resp.proposed_tool_calls[0].name == "sheet_overview"

    msgs = sent["json"]["messages"]
    assert msgs[0] == {"role": "user", "content": "Смотри лист", "images": [IMG_A]}
    assert msgs[1] == {"role": "tool", "name": "sheet.zoom", "content": "Фрагмент"}
    assert msgs[2]["role"] == "user"
    assert msgs[2]["images"] == [IMG_B]
    assert "sheet.zoom" in msgs[2]["content"]


def test_anthropic_image_inside_tool_result_block(monkeypatch: pytest.MonkeyPatch) -> None:
    sent = _capture_httpx(
        monkeypatch,
        {
            "content": [
                {
                    "type": "tool_use",
                    "id": "toolu_2",
                    "name": "finalize",
                    "input": {"summary": "ok"},
                }
            ],
            "usage": {"input_tokens": 10, "output_tokens": 5},
        },
    )
    prov = AnthropicProvider(
        ProviderConfig(
            kind=ProviderKind.ANTHROPIC,
            base_url="https://api.anthropic.com/v1",
            api_key="sk-test",
            is_local=False,
        )
    )
    req = AIRequest(
        task=AITask.CAD_SPEC_READ,
        messages=[
            ChatMessage(role="system", content="Инженер"),
            ChatMessage(role="user", content=[TextPart(text="Начни"), ImagePart(b64=IMG_A)]),
            ChatMessage(
                role="assistant",
                content="",
                tool_calls=[
                    ProposedToolCall(id="toolu_1", name="sheet_zoom", arguments={"scale": 2})
                ],
            ),
            ChatMessage(
                role="tool",
                tool_call_id="toolu_1",
                name="sheet.zoom",
                content=[TextPart(text="Вырез"), ImagePart(b64=IMG_B)],
            ),
        ],
    )
    resp = asyncio.run(prov.chat(req, "claude-sonnet-4-6"))
    assert len(resp.proposed_tool_calls) == 1
    assert resp.proposed_tool_calls[0].id == "toolu_2"

    msgs = sent["json"]["messages"]
    assert msgs[0]["role"] == "user"
    assert msgs[0]["content"][1]["type"] == "image"
    assert msgs[0]["content"][1]["source"]["data"] == IMG_A
    assert msgs[1]["role"] == "assistant"
    assert msgs[1]["content"][0]["id"] == "toolu_1"
    # Tool result contains image block directly
    tool_res = msgs[2]["content"][0]
    assert tool_res["type"] == "tool_result"
    assert tool_res["tool_use_id"] == "toolu_1"
    assert tool_res["content"][0] == {"type": "text", "text": "Вырез"}
    assert tool_res["content"][1]["type"] == "image"
    assert tool_res["content"][1]["source"]["data"] == IMG_B


def test_pii_vault_handles_multimodal_content_parts_without_error() -> None:
    req = AIRequest(
        task=AITask.CAD_SPEC_READ,
        messages=[
            ChatMessage(
                role="user",
                content=[TextPart(text="Чертёж вала"), ImagePart(b64=IMG_A)],
            )
        ],
    )
    out_req, _vault = tokenize_ai_request(req)
    assert out_req.messages[0].has_images() is True
    assert out_req.messages[0].text_content() == "Чертёж вала"
