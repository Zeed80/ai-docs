"""Contract tests for W8-W10 web search, research, vault, and citation upgrades."""

from __future__ import annotations

from app.ai import turn_vault, web_citations, web_providers, web_research
from app.ai import web_search_config as wsc
from app.api import web_search as ws


def test_query_with_domains_parenthesizes_multiple_sites():
    assert web_providers.query_with_domains("насос", ["a.ru"]) == "насос site:a.ru"
    assert (
        web_providers.query_with_domains("насос", ["a.ru", "b.ru"])
        == "насос (site:a.ru OR site:b.ru)"
    )


def test_yandex_l10n_omits_unsupported_languages():
    class _Q:
        query = "Grundfos CR 10"
        limit = 5
        recency_days = None
        domains = None
        intent = "research"
        language = "de"
        filetype = None
        category = None
        page = 1

    spec = wsc.SearchProvider(id="ya", kind="yandex", api_key="k", folder_id="f", region="ru")
    _, _, _, body, _ = web_providers.build_request(spec, _Q())
    assert "l10n" not in body


def test_query_leaks_allows_industrial_sku_but_blocks_inn():
    assert web_research.query_leaks("Grundfos 9651181501 datasheet") == []
    assert "inn" in web_research.query_leaks("ООО Ромашка ИНН 7701234567")


def test_numbers_does_not_glue_adjacent_numbers():
    assert web_research._numbers("10 20") == [10.0, 20.0]
    assert web_research._numbers("125 000 руб") == [125000.0]


def test_same_value_normalizes_compatible_units_and_separates_incompatible():
    assert web_research._same_value("1.5", "1500", "кВт", "Вт") is True
    assert web_research._same_value("10", "10", "бар", "м") is False
    assert web_research._same_value("1", "10", "МПа", "бар") is True


def test_turn_vault_unwraps_computer_use_observe_preserving_challenge():
    payload = {
        "version": 1,
        "status": "ok",
        "data": {
            "action_id": "act-1",
            "result": {
                "url": "https://example.com",
                "challenge": {"kind": "cloudflare", "wall": True},
                "elements": [{"ref": f"1:{i}", "tag": "a"} for i in range(100)],
                "text": "x" * 10000,
            },
        },
    }
    env = turn_vault.make_vault_envelope(payload, "vault:v2:" + "a" * 32)
    inner = env["data"]["result"]
    assert inner["challenge"] == {"kind": "cloudflare", "wall": True}
    assert len(inner["elements"]) == 15
    assert inner["total"] == 100
    assert len(inner["text"]) < 2000


def test_web_citations_inner_unwraps_tool_v1_and_computer_use():
    reg = web_citations.SourceRegister()
    wrapped = {
        "version": 1,
        "status": "ok",
        "data": {
            "action_id": "act-2",
            "result": {"url": "https://pump.example/p", "title": "Pump", "text": "Мощность 15 кВт"},
        },
    }
    web_citations.number_sources(reg, "computer_use", {"action": "desktop_observe"}, wrapped)
    assert len(reg.entries) == 1
    assert reg.entries[0]["url"] == "https://pump.example/p"
    assert wrapped["data"]["result"]["cite_as"] == "[1]"


def test_query_terms_keeps_short_industrial_tokens():
    terms = ws._query_terms("Клапан DN50 DN PN 16 IP65 ТУ")
    assert "dn" in terms
    assert "pn" in terms
    assert "ту" in terms


def test_browser_profile_fields_supports_proxy_rotation():
    cfg = wsc.WebSearchConfig(
        proxies=[
            wsc.BrowserProxy(id="p1", server="http://127.0.0.1:8081"),
            wsc.BrowserProxy(id="p2", server="http://127.0.0.1:8082"),
        ]
    )
    f0 = ws.browser_profile_fields("u1", cfg=cfg, proxy_offset=0)
    f1 = ws.browser_profile_fields("u1", cfg=cfg, proxy_offset=1)
    assert f0["proxy"]["id"] != f1["proxy"]["id"]


def test_durable_event_compaction_prevents_oversized_tool_crash():
    import json

    from app.tasks.durable_chat import _serialize_durable_event

    huge = {
        "type": "tool_result",
        "tool": "search__research",
        "result": {
            "screenshot_b64": "A" * 1_500_000,
            "sources": [
                {"n": i, "url": f"https://s{i}.example", "text": "Я" * 50_000} for i in range(15)
            ],
        },
    }
    raw = _serialize_durable_event(huge)
    assert len(raw.encode()) <= 950_000
    parsed = json.loads(raw)
    assert parsed["_event_compacted"] is True
    assert parsed["result"]["screenshot_b64"].startswith("[omitted:")
    assert parsed["result"]["sources"][0]["url"] == "https://s0.example"
