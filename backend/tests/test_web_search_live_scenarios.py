"""Live end-to-end web search scenario tests (opt-in via LIVE_WEB=1).

Run inside the deployed backend container against real SearXNG + Chrome sidecar:
    docker exec -e LIVE_WEB=1 infra-backend-1 python3 -m pytest tests/test_web_search_live_scenarios.py -v
"""

from __future__ import annotations

import os

import pytest

from app.api import web_search as ws

pytestmark = pytest.mark.skipif(
    os.getenv("LIVE_WEB") != "1",
    reason="Set LIVE_WEB=1 to run live internet search scenarios against SearXNG + web-browser.",
)


@pytest.mark.asyncio
async def test_live_health_searxng_and_browser():
    health = await ws.web_search_health()
    assert health["searxng"]["ok"] is True
    assert health["browser"]["ok"] is True


@pytest.mark.asyncio
async def test_live_scenario_1_surface_tool_search_and_read():
    resp = await ws.execute_web_search(
        ws.WebSearchRequest(
            query="сверло твердосплавное 18 мм 5xD AlTiN нержавейка характеристики",
            limit=5,
            fresh=True,
        )
    )
    assert len(resp.results) >= 2
    page = await ws.fetch_page(
        ws.WebFetchRequest(url=resp.results[0].url, max_chars=20000, include_links=True, fresh=True)
    )
    assert page.read_status == "ok"
    assert page.text_chars > 300
    # Privacy/policy PDFs must not be promoted to the very top priority links.
    if page.links:
        assert "policy.pdf" not in page.links[0].url.lower()


@pytest.mark.asyncio
async def test_live_scenario_2_criteria_multi_angle_quick_research():
    resp = await ws.execute_web_research(
        ws.WebResearchRequest(
            query="фреза концевая твердосплавная D12 TiAlN сталь 40Х",
            queries=["фреза концевая D12 TiAlN режимы резания каталог"],
            max_sources=4,
            fresh=True,
        )
    )
    readable = [s for s in resp.sources if s.read_status == "ok"]
    assert len(readable) >= 1
    assert any(s.passages for s in readable)


@pytest.mark.asyncio
async def test_live_scenario_3_supplier_analysis_site_and_catalog_links():
    resp = await ws.execute_web_search(
        ws.WebSearchRequest(
            query="Мир Станочника режущий инструмент официальный сайт каталог",
            limit=5,
            fresh=True,
        )
    )
    assert any("mirstan.ru" in r.url.lower() for r in resp.results)
    page = await ws.fetch_page(
        ws.WebFetchRequest(
            url="https://mirstan.ru/", max_chars=20000, include_links=True, fresh=True
        )
    )
    assert page.read_status == "ok"
    assert any(
        "catalog" in link.url.lower() or "каталог" in link.text.lower() for link in page.links[:10]
    )


@pytest.mark.asyncio
async def test_live_scenario_4_pdf_catalog_discovery_and_extraction():
    resp = await ws.execute_web_search(
        ws.WebSearchRequest(
            query="ZCC-CT каталог фрезы сверла",
            filetype="pdf",
            limit=5,
            fresh=True,
        )
    )
    pdf_urls = [r.url for r in resp.results if ".pdf" in r.url.lower()]
    assert pdf_urls, f"Expected PDF results, got: {[r.url for r in resp.results]}"
    page = await ws.fetch_page(
        ws.WebFetchRequest(url=pdf_urls[0], max_chars=20000, include_links=False, fresh=True)
    )
    assert page.read_status == "ok"
    assert any("pdf" in d for d in page.diagnostics)
    assert page.text_chars > 500


@pytest.mark.asyncio
async def test_live_scenario_5_iso_analog_import_substitution():
    resp = await ws.execute_web_search(
        ws.WebSearchRequest(
            query="аналог Sandvik CNMG 120408 PM 4325 ZCC-CT Korloy",
            limit=5,
            fresh=True,
        )
    )
    assert len(resp.results) >= 2
    assert any(
        any(
            k in (r.title + " " + (r.snippet or "")).lower()
            for k in ("сплав", "аналог", "sandvik", "cnmg", "пластин")
        )
        for r in resp.results
    )
