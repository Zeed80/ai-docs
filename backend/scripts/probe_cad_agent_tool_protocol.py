#!/usr/bin/env python3
"""Live Strata probes for P2.1 (3-image multi-turn) and P2.2 (50-step tool-calling reliability)."""

from __future__ import annotations

import asyncio
import base64
import io
import json
import sys
import time
from pathlib import Path
from typing import Any, Literal

from PIL import Image
from pydantic import BaseModel, Field, ValidationError

REPO_ROOT = Path(__file__).resolve().parents[2]
BACKEND_DIR = REPO_ROOT / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.ai.cad_agent.loop import _extract_json_tool_call  # noqa: E402
from app.ai.cad_agent.tools import CadToolDef, CadToolRegistry, ToolEnvelope  # noqa: E402
from app.ai.router import ai_router  # noqa: E402
from app.ai.schemas import (  # noqa: E402
    AIRequest,
    AITask,
    ChatMessage,
    ImagePart,
    ProposedToolCall,
    TextPart,
)


def _mk_color_png_b64(rgb: tuple[int, int, int]) -> str:
    im = Image.new("RGB", (64, 64), rgb)
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return base64.b64encode(buf.getvalue()).decode("ascii")


class _EmptyArgs(BaseModel):
    pass


class _ZoomArgs(BaseModel):
    bbox: list[int] = Field(..., min_length=4, max_length=4)
    scale: int = Field(..., ge=1, le=4)
    rotate: Literal[0, 90, 180, 270] = 0


class _ReadMethodArgs(BaseModel):
    name: str


class _AssumptionArgs(BaseModel):
    parameter: str
    value: float
    reason: str


class _BuildRunArgs(BaseModel):
    engine: Literal["cad_api", "cad_native"]
    script: str


class _FinalizeArgs(BaseModel):
    build_id: str
    summary: str


class _RefuseArgs(BaseModel):
    code: Literal["UNDERDETERMINED_SINGLE_VIEW", "SCHEME", "ASSEMBLY", "UNREADABLE"]
    reason: str


def _build_probe_registry() -> CadToolRegistry:
    reg = CadToolRegistry()

    async def _noop(_ws: Any, _args: BaseModel) -> ToolEnvelope:
        return ToolEnvelope(ok=True, summary="ok")

    for name, desc, model in (
        ("sheet.overview", "Get full sheet overview image", _EmptyArgs),
        ("sheet.zoom", "Zoom crop [x0,y0,x1,y1] with scale 1..4 and optional rotate", _ZoomArgs),
        ("methods.read", "Read CAD digitization method card by slug", _ReadMethodArgs),
        ("note.assumption", "Record a guessed dimension parameter", _AssumptionArgs),
        ("build.run", "Run FreeCAD script in cad_api or cad_native", _BuildRunArgs),
        ("finalize", "Finalize selected build_id with summary", _FinalizeArgs),
        ("refuse", "Refuse build with code and reason", _RefuseArgs),
    ):
        reg.register(CadToolDef(name=name, description=desc, args_model=model, handler=_noop))
    return reg


def _make_50_prompts() -> list[tuple[str, str]]:
    """50 diverse synthetic CAD-agent step prompts paired with expected canonical tool name."""
    templates: list[tuple[str, str]] = [
        ("Получи обзорный снимок чертежа.", "sheet.overview"),
        ("Увеличь фрагмент [100, 120, 420, 380] с масштабом 2 без поворота.", "sheet.zoom"),
        ("Увеличь штамп [900, 700, 1400, 980] с масштабом 3, поворот 0.", "sheet.zoom"),
        ("Увеличь вертикальный размер [50, 200, 180, 600], масштаб 2, поворот 90.", "sheet.zoom"),
        ("Прочитай методику split-housings.", "methods.read"),
        ("Прочитай методику rotation-bodies.", "methods.read"),
        (
            "Зафиксируй допущение: параметр thickness_mm=12.5, причина 'толщина не указана'.",
            "note.assumption",
        ),
        ("Зафиксируй допущение: параметр fillet_r=3.0, причина 'радиус по ТТ'.", "note.assumption"),
        ("Собери цилиндр в cad_api со скриптом `cad.cylinder(40, 20)`.", "build.run"),
        ("Собери куб в cad_native со скриптом `result = Part.makeBox(50, 30, 10)`.", "build.run"),
        ("Заверши работу со сборкой build_id='b2' и итогом 'Вал построен'.", "finalize"),
        ("Откажись от построения: код ASSEMBLY, причина 'сборочный чертёж с позициями'.", "refuse"),
        ("Откажись от построения: код SCHEME, причина 'принципиальная 2D-схема'.", "refuse"),
    ]
    out: list[tuple[str, str]] = []
    for i in range(50):
        prompt, expected = templates[i % len(templates)]
        out.append((f"[Шаг {i + 1}] {prompt}", expected))
    return out


async def _run_p2_1_live_3_image_check() -> dict[str, Any]:
    r_b64 = _mk_color_png_b64((240, 20, 20))
    g_b64 = _mk_color_png_b64((20, 220, 20))
    b_b64 = _mk_color_png_b64((20, 40, 240))
    req = AIRequest(
        task=AITask.CAD_SPEC_READ,
        messages=[
            ChatMessage(role="user", content=[TextPart(text="Image 1:"), ImagePart(b64=r_b64)]),
            ChatMessage(
                role="assistant",
                content="",
                tool_calls=[ProposedToolCall(id="c1", name="sheet_zoom", arguments={"scale": 2})],
            ),
            ChatMessage(
                role="tool",
                tool_call_id="c1",
                name="sheet.zoom",
                content=[TextPart(text="Image 2:"), ImagePart(b64=g_b64)],
            ),
            ChatMessage(
                role="assistant",
                content="",
                tool_calls=[ProposedToolCall(id="c2", name="sheet_zoom", arguments={"scale": 3})],
            ),
            ChatMessage(
                role="tool",
                tool_call_id="c2",
                name="sheet.zoom",
                content=[TextPart(text="Image 3:"), ImagePart(b64=b_b64)],
            ),
            ChatMessage(
                role="user",
                content="List the 3 solid colors of Image 1, Image 2, and Image 3 in order (in English).",
            ),
        ],
        confidential=True,
        allow_cloud=False,
        thinking=False,
        max_output_tokens=128,
        inference_params={"temperature": 0.0},
    )
    t0 = time.monotonic()
    resp = await ai_router.run(req)
    elapsed = round(time.monotonic() - t0, 2)
    text = (resp.text or "").strip()
    low = text.lower()
    recognized = ("red" in low) and ("green" in low) and ("blue" in low)
    return {
        "ok": True,
        "model": resp.model,
        "provider": resp.provider.value,
        "elapsed_s": elapsed,
        "text": text[:300],
        "recognized_all_3_colors": recognized,
    }


async def _run_50_step_probe(
    reg: CadToolRegistry,
    protocol: Literal["native", "json"],
) -> dict[str, Any]:
    prompts = _make_50_prompts()
    specs = reg.to_tool_specs() if protocol == "native" else []
    sys_msg = (
        "Ты — CAD-агент. На каждый запрос вызови ровно один подходящий инструмент с валидными аргументами."
        if protocol == "native"
        else (
            "Ты — CAD-агент. На каждый запрос верни ТОЛЬКО один блок ```json\n"
            '{"tool": "<имя>", "arguments": {...}}\n```.\nИнструменты:\n'
            + "\n".join(
                f"- {t.name}: {json.dumps(t.to_tool_spec().input_schema, ensure_ascii=False)}"
                for t in reg.list_tools()
            )
        )
    )
    valid = 0
    exact_tool = 0
    failures: list[dict[str, Any]] = []
    t0 = time.monotonic()

    for idx, (prompt, expected_tool) in enumerate(prompts, start=1):
        msgs = [
            ChatMessage(role="system", content=sys_msg),
            ChatMessage(role="user", content=prompt),
        ]
        ok_step = False
        matched_expected = False
        last_err = ""
        max_tries = 1 if protocol == "native" else 3
        for attempt in range(max_tries):
            req = AIRequest(
                task=AITask.CAD_SPEC_READ,
                messages=msgs,
                tools=specs,
                confidential=True,
                allow_cloud=False,
                thinking=False,
                max_output_tokens=384,
                inference_params={"temperature": 0.0},
            )
            resp = await ai_router.run(req)
            t_name: str | None = None
            t_args: dict[str, Any] | None = None
            if protocol == "native" and resp.proposed_tool_calls:
                t_name = resp.proposed_tool_calls[0].name
                t_args = dict(resp.proposed_tool_calls[0].arguments or {})
            elif protocol == "json":
                t_name, t_args, p_err = _extract_json_tool_call(resp.text or "")
                if p_err:
                    last_err = p_err
            else:
                last_err = f"no native tool_call (text={str(resp.text or '')[:80]})"

            if t_name is not None and t_args is not None:
                tool_def = reg.resolve(t_name)
                if tool_def is None:
                    last_err = f"unknown tool {t_name!r}"
                else:
                    try:
                        tool_def.args_model.model_validate(t_args)
                        ok_step = True
                        matched_expected = tool_def.name == expected_tool
                        break
                    except ValidationError as exc:
                        last_err = f"schema error for {tool_def.name}: {exc.errors()[0].get('msg')}"
            if protocol == "json" and attempt < max_tries - 1:
                msgs.append(ChatMessage(role="assistant", content=resp.text or ""))
                msgs.append(
                    ChatMessage(
                        role="user",
                        content=f"Ошибка ({last_err}). Верни ровно один валидный ```json``` блок.",
                    )
                )

        if ok_step:
            valid += 1
        if matched_expected:
            exact_tool += 1
        if not ok_step or not matched_expected:
            failures.append(
                {"step": idx, "expected": expected_tool, "ok_schema": ok_step, "error": last_err}
            )

    elapsed = round(time.monotonic() - t0, 2)
    return {
        "protocol": protocol,
        "total": len(prompts),
        "valid_schema_count": valid,
        "valid_schema_rate": round(valid / len(prompts), 4),
        "exact_tool_count": exact_tool,
        "exact_tool_rate": round(exact_tool / len(prompts), 4),
        "elapsed_s": elapsed,
        "failures": failures[:10],
    }


async def _main() -> int:
    print("[P2.1] Running live 3-image multi-turn Strata check...", flush=True)
    p2_1 = await _run_p2_1_live_3_image_check()
    print("[P2.1]", json.dumps(p2_1, ensure_ascii=False), flush=True)

    reg = _build_probe_registry()
    print("[P2.2] Running 50-step native tool_calls probe on Strata...", flush=True)
    native_res = await _run_50_step_probe(reg, "native")
    print("[P2.2 native]", json.dumps(native_res, ensure_ascii=False), flush=True)

    json_res: dict[str, Any] | None = None
    recommended = "native"
    if native_res["valid_schema_rate"] < 0.95 or native_res["exact_tool_rate"] < 0.95:
        print("[P2.2] Native < 95% — running 50-step JSON-block protocol probe...", flush=True)
        json_res = await _run_50_step_probe(reg, "json")
        print("[P2.2 json]", json.dumps(json_res, ensure_ascii=False), flush=True)
        if json_res["valid_schema_rate"] > native_res["valid_schema_rate"]:
            recommended = "json"

    out_path = REPO_ROOT / "data" / "cad-bench" / "p2_tool_protocol_probe.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    report = {
        "p2_1_live_3_images": p2_1,
        "p2_2_native": native_res,
        "p2_2_json": json_res,
        "recommended_protocol": recommended,
    }
    out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"[DONE] Saved {out_path} (recommended={recommended})", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(_main()))
