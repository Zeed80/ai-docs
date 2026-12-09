"""Package R2 tests for Reversible Rust PII Turn Vault (`app.ai.pii_vault`).

Verifies Russian INN mod-11 checksum validation, deterministic redaction of
commercial entities, arbitrary 1–3 char SSE chunk-boundary detokenization,
HKDF-encrypted checkpoint roundtrip, and end-to-end cloud `_call_provider_streaming`.
"""

from __future__ import annotations

import json

import aidocs_fastcore
import pytest

from app.ai import agent_loop, pii_vault
from app.ai.agent_config import BuiltinAgentConfig


def test_inn_checksum_validation_avoids_drawing_code_false_positives():
    assert aidocs_fastcore.is_valid_russian_inn("7707083893") is True
    assert aidocs_fastcore.is_valid_russian_inn("500100732259") is True
    assert aidocs_fastcore.is_valid_russian_inn("1234567890") is False
    assert aidocs_fastcore.is_valid_russian_inn("0000000000") is False


def test_pii_vault_roundtrip_and_encrypted_checkpoint():
    vault = pii_vault.PiiVaultSession(custom_terms=[("CONTRACT", "Договор №45-П/26")])
    src = (
        "Сверь счёт от ООО «ИНАТЕК-М» (ИНН 7707083893, КПП 770701001, "
        "р/с 40702810900000012345, sales@inatek.ru, +7 (495) 123-45-67) "
        "по Договор №45-П/26 для детали 1234567890. Повторно: ООО «ИНАТЕК-М»."
    )
    masked = vault.tokenize(src)
    assert "ИНАТЕК-М" not in masked
    assert "7707083893" not in masked
    assert "770701001" not in masked
    assert "40702810900000012345" not in masked
    assert "sales@inatek.ru" not in masked
    assert "Договор №45-П/26" not in masked
    # Non-INN 10-digit drawing code stays untouched.
    assert "1234567890" in masked
    # Same entity gets the same token twice.
    assert masked.count("[ORG_001]") == 2
    assert vault.detokenize(masked) == src

    # Encrypted checkpoint roundtrip via secret_box HKDF.
    blob = vault.export_encrypted()
    assert blob and "ИНАТЕК-М" not in blob
    restored_vault = pii_vault.PiiVaultSession.from_encrypted(blob)
    assert restored_vault.detokenize(masked) == src


@pytest.mark.parametrize("chunk_size", [1, 2, 3, 5])
def test_stream_detokenizer_survives_arbitrary_chunk_splits(chunk_size: int):
    vault = pii_vault.PiiVaultSession()
    src = "Оплатить ООО «МеталлСнаб» (ИНН 7707083893) по реквизитам 40702810900000012345."
    masked = vault.tokenize(src)

    detok = vault.new_stream_detokenizer()
    pieces = [masked[i : i + chunk_size] for i in range(0, len(masked), chunk_size)]
    emitted = "".join(detok.feed(p) for p in pieces) + detok.flush()
    assert emitted == src


@pytest.mark.asyncio
async def test_cloud_provider_streaming_hides_pii_outbound_and_restores_inbound(monkeypatch):
    seen_outbound: dict = {}

    async def fake_anthropic(
        messages,
        tools,
        system_prompt,
        config,
        on_token,
        **_kwargs,
    ):
        seen_outbound["messages"] = messages
        seen_outbound["system_prompt"] = system_prompt
        # Cloud model sees only placeholders and streams them back split across chunks.
        reply = "Проверил поставщика [ORG_001] с ИНН [INN_001]."
        for i in range(0, len(reply), 3):
            await on_token(reply[i : i + 3])
        return {
            "role": "assistant",
            "content": reply,
            "tool_calls": [
                {
                    "id": "tc-1",
                    "type": "function",
                    "function": {
                        "name": "invoices.search",
                        "arguments": json.dumps(
                            {"supplier": "[ORG_001]", "inn": "[INN_001]"},
                            ensure_ascii=False,
                        ),
                    },
                }
            ],
        }

    monkeypatch.setattr(agent_loop, "_call_anthropic_streaming", fake_anthropic)
    monkeypatch.setattr(agent_loop, "_oauth_node", lambda _p: None)

    streamed: list[str] = []

    async def on_token(delta: str) -> None:
        streamed.append(delta)

    cfg = BuiltinAgentConfig(
        provider="anthropic",
        worker_provider="anthropic",
        worker_model="claude-sonnet-4-5",
        cloud_pii_vault_enabled=True,
    )
    result = await agent_loop._call_provider_streaming(
        messages=[
            {
                "role": "user",
                "content": "Найди счета от ООО «ИНАТЕК-М» (ИНН 7707083893)",
            }
        ],
        tools=[],
        system_prompt="Ты помощник предприятия.",
        config=cfg,
        on_token=on_token,
        provider_override="anthropic",
    )

    outbound_str = json.dumps(seen_outbound["messages"], ensure_ascii=False)
    assert "ИНАТЕК-М" not in outbound_str
    assert "7707083893" not in outbound_str
    assert "[ORG_001]" in outbound_str
    assert "[INN_001]" in outbound_str

    # Caller receives 100% restored stream, content, and JSON tool arguments.
    assert "".join(streamed) == "Проверил поставщика ООО «ИНАТЕК-М» с ИНН 7707083893."
    assert result["content"] == "Проверил поставщика ООО «ИНАТЕК-М» с ИНН 7707083893."
    args = json.loads(result["tool_calls"][0]["function"]["arguments"])
    assert args == {"supplier": "ООО «ИНАТЕК-М»", "inn": "7707083893"}
