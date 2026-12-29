"""Guard tests for aiagent/cad_methods/ library (P5.2) and system prompt/pipeline (P5.3)."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from app.ai.cad_agent.methods import list_methods, read_method, resolve_methods_dir
from app.ai.cad_agent.pipeline import run_cad_agent_pipeline
from app.ai.cad_agent.prompts import (
    build_cad_agent_initial_user_message,
    build_cad_agent_system_prompt,
)
from app.ai.cad_agent.tools import build_default_2d_registry, build_default_core_registry
from app.ai.cad_agent.workspace import CadAgentWorkspace
from app.ai.schemas import AIResponse, AITask, ProposedToolCall

REPO_ROOT = Path(__file__).resolve().parents[3]
MANIFEST_PATH = REPO_ROOT / "cad-dataset-out" / "digitization-bench" / "manifest.json"

EXPECTED_METHODS: frozenset[str] = frozenset(
    {
        "reading-eskd-sheet",
        "dimension-chains",
        "rotation-bodies",
        "hollow-sleeves-and-bores",
        "shaft-features-from-sections",
        "plates-and-flanges",
        "prismatic-three-views",
        "split-housings",
        "cast-bodies",
        "sheet-metal",
        "weldments",
        "gears-splines-threads",
        "underdetermined-and-refusal",
        "photos-and-skewed-sheets",
        "engine-choice",
        "verification-loop",
        "redraw-eskd-2d",
        "schemes",
    }
)

# Sheet-specific corpus literals that MUST NEVER be hardcoded into method cards
FORBIDDEN_CORPUS_NUMBERS: tuple[str, ...] = (
    "470",
    "56.55",
    "56,55",
    "102",
    "560",
    "120H7",
    "268",
    "148",
)


def test_all_18_method_cards_exist_and_have_valid_frontmatter() -> None:
    methods = list_methods()
    names = {m.name for m in methods}
    missing = EXPECTED_METHODS - names
    assert not missing, f"Missing method cards: {sorted(missing)}"

    for meta in methods:
        assert meta.name == meta.path.stem, f"Frontmatter name mismatch in {meta.path.name}"
        assert len(meta.description) >= 15, f"Description too short in {meta.path.name}"
        assert len(meta.signals) >= 2, f"Need >=2 signals in {meta.path.name}"
        raw = read_method(meta.name)
        assert raw is not None
        line_count = len(raw.splitlines())
        assert line_count <= 120, f"{meta.path.name} exceeds 120 lines ({line_count})"


def test_method_cards_contain_no_corpus_filenames_or_sheet_literals() -> None:
    manifest_ids: list[str] = []
    manifest_stems: list[str] = []
    if MANIFEST_PATH.is_file():
        data = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
        for entry in data.get("entries") or []:
            eid = str(entry.get("id") or "").strip()
            if eid:
                manifest_ids.append(eid)
            epath = str(entry.get("path") or "").strip()
            if epath:
                stem = Path(epath).stem
                if len(stem) >= 6:
                    manifest_stems.append(stem)

    methods_dir = resolve_methods_dir()
    for path in sorted(methods_dir.glob("*.md")):
        raw = path.read_text(encoding="utf-8")
        low = raw.lower()
        for eid in manifest_ids:
            assert eid.lower() not in low, f"Corpus entry id {eid!r} leaked into {path.name}"
        for stem in manifest_stems:
            assert stem.lower() not in low, f"Corpus filename stem {stem!r} leaked into {path.name}"
        for num in FORBIDDEN_CORPUS_NUMBERS:
            pattern = rf"(?<![A-Za-zА-Яа-я0-9_.]){re.escape(num)}(?![A-Za-zА-Яа-я0-9_.])"
            assert not re.search(pattern, raw), (
                f"Forbidden corpus literal {num!r} found in {path.name}"
            )


def test_every_method_card_references_existing_tool() -> None:
    reg = build_default_core_registry()
    reg_2d = build_default_2d_registry()
    tool_names = {t.name for t in reg.list_tools()} | {t.name for t in reg_2d.list_tools()}
    for meta in list_methods():
        raw = read_method(meta.name) or ""
        mentioned = [t for t in tool_names if t in raw]
        assert mentioned, f"Method card {meta.name} does not mention any registered tool"


def test_system_prompt_is_compact_and_contains_methods_index() -> None:
    reg = build_default_core_registry()
    prompt = build_cad_agent_system_prompt(reg, tool_protocol="native", mode="3d")
    lines = prompt.splitlines()
    assert len(lines) <= 120, f"System prompt exceeds 120 lines ({len(lines)})"
    assert "split-housings" in prompt
    assert "rotation-bodies" in prompt
    assert "verify.reproject" in prompt
    assert "note.assumption" in prompt

    reg_2d = build_default_2d_registry()
    prompt_2d = build_cad_agent_system_prompt(reg_2d, tool_protocol="native", mode="2d")
    assert len(prompt_2d.splitlines()) <= 120, "2D system prompt exceeds 120 lines"
    assert "redraw-eskd-2d" in prompt_2d
    assert "verify.dimensions" in prompt_2d

    ws = CadAgentWorkspace(generation_id="g-init", digitization_type="detail")
    msg = build_cad_agent_initial_user_message(ws)
    assert "sheet.overview" in msg
    assert "detail" in msg


@pytest.mark.asyncio
async def test_run_cad_agent_pipeline_refusal_end_to_end() -> None:
    class _RefuseRouter:
        async def run(self, req: Any) -> AIResponse:
            return AIResponse(
                task=AITask.CAD_SPEC_READ,
                text="",
                model="mock-strata",
                provider="strata",
                proposed_tool_calls=[
                    ProposedToolCall(
                        id="tc1",
                        name="refuse",
                        arguments={"code": "SCHEME", "reason": "Буквенная схема без размеров"},
                    )
                ],
            )

    gray = np.full((200, 300), 255, dtype=np.uint8)
    out = await run_cad_agent_pipeline(
        gray,
        router=_RefuseRouter(),
        max_steps=5,
        budget_s=60.0,
        tool_protocol="native",
        thinking=False,
    )
    assert out.refused is True
    assert out.ok is False
    assert out.build_status == "refused"
    assert out.sheet_kind == "scheme"
    assert out.turns == 1


def test_r6_1_4_eskd_non_assumptions_documented_in_methods_and_prompt() -> None:
    """R6.1.4: ESKD non-assumption rules (GOST 2.307) are documented in methods, prompt, and tool schema."""
    u_txt = read_method("underdetermined-and-refusal") or ""
    d_txt = read_method("dimension-chains") or ""
    for txt in (u_txt, d_txt):
        assert "ГОСТ 2.307" in txt
        assert "сквозн" in txt.lower()
        assert "0°" in txt
        assert "справоч" in txt.lower()
        assert "ТТ" in txt

    reg = build_default_core_registry()
    na_tool = next(t for t in reg.list_tools() if t.name == "note.assumption")
    assert "ГОСТ 2.307" in na_tool.description
    prompt = build_cad_agent_system_prompt(reg, tool_protocol="native", mode="3d")
    assert "ГОТОВО К ЗАВЕРШЕНИЮ" in prompt
    assert "ГОСТ 2.307" in prompt
