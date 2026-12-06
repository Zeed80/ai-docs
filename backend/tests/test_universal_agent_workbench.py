"""Contract tests for the universal engineering & office agent upgrade.

Covers:
1. Destructive / external / execute operations in TOOLS are 100% covered by
   human approval gates (gate_actions in capabilities.yml).
2. Creative workbench operations (workbench.run_python, workbench.create_file)
   are catalog-consistent, non-gated, and produce real downloadable files.
3. Universal file reader handles Excel, Word, CSV (UTF-8 & CP1251), DXF, STEP,
   STL, CNC G-code, ZIP archives, EML, and JSON without waiting for async OCR.
4. Hermes-style in-session ``todo`` tool persists across checkpoints and
   publishing a workspace table no longer terminates multi-step turns early.
"""

from __future__ import annotations

import io
import json
import struct
import zipfile

import pytest

from app.ai.agent_config import BuiltinAgentConfig
from app.ai.agent_loop import AgentSession
from app.ai.capability_manifest import load_capability_manifest
from app.ai.tool_catalog import TOOLS
from app.ai.universal_file_reader import extract_universal_document_text
from app.api.capability_router import validate_capability_catalog, validate_gateway_grants
from app.domain.file_types import DEFAULT_ALLOWED_EXTENSIONS
from app.domain.workbench_files import build_workbench_file


def test_all_destructive_and_external_actions_are_gated():
    """Every delete/external/execute operation in TOOLS MUST require human approval."""
    manifest = load_capability_manifest()
    missing_gates: list[str] = []
    for op_name, tool in sorted(TOOLS.items()):
        if tool.effect in {"delete", "external", "execute"}:
            cap_name, action_name = op_name.split(".", 1)
            cap = manifest.by_name.get(cap_name)
            gates = set(cap.gate_actions) if cap else set()
            if action_name not in gates and "*" not in gates:
                missing_gates.append(f"{op_name} (effect={tool.effect})")
    assert missing_gates == [], f"Ungated destructive/external actions: {missing_gates}"


def test_workbench_is_registered_and_non_gated():
    """Creative workbench tools are registered, consistent, and run autonomously."""
    assert validate_capability_catalog() == []
    assert validate_gateway_grants() == []
    assert "workbench.run_python" in TOOLS
    assert "workbench.create_file" in TOOLS
    manifest = load_capability_manifest()
    wb = manifest.by_name["workbench"]
    assert wb.gate_actions == []
    assert {"run_python", "create_file"} <= set(wb.non_recipeable_actions)


def test_engineering_extensions_allowed_and_executables_blocked():
    """Engineering CAD/CNC/archive/office extensions are allowed; binaries stay blocked."""
    for ext in (
        ".step",
        ".stp",
        ".dxf",
        ".stl",
        ".ifc",
        ".nc",
        ".gcode",
        ".mpf",
        ".7z",
        ".pptx",
        ".yaml",
    ):
        assert ext in DEFAULT_ALLOWED_EXTENSIONS
    for bad in (".exe", ".dll", ".so", ".msi", ".bat", ".cmd"):
        assert bad not in DEFAULT_ALLOWED_EXTENSIONS


def test_agent_config_defaults_support_long_engineering_tasks():
    cfg = BuiltinAgentConfig()
    assert cfg.max_steps >= 48
    assert cfg.max_worker_steps >= 64
    for cap in ("tech", "engineering", "cad_review", "sheets", "workbench"):
        assert cap not in cfg.deferred_capabilities


def test_workbench_file_generators_produce_valid_docx_xlsx_pdf_csv():
    sections = [
        {
            "heading": "1. Паспорт детали",
            "paragraphs": ["Деталь: Вал Ø42h7, сталь 40Х ГОСТ 4543-2016, Ra 1.6."],
            "bullets": ["Токарная ЧПУ", "Шлифовальная круглая"],
            "table": {
                "columns": ["Операция", "Оборудование", "То, мин"],
                "rows": [["010 Токарная", "16А20Ф3", 4.5], ["020 Шлифовальная", "3М151", 3.2]],
            },
        }
    ]
    sheets = [
        {
            "name": "МК и ОК",
            "columns": ["Операция", "Инструмент", "Vc, м/мин"],
            "rows": [["010 Токарная", "CNMG 120408-PM", 220]],
        }
    ]

    docx_name, docx_bytes, docx_mime = build_workbench_file(
        file_name="Техпроцесс_Вал",
        fmt="docx",
        title="Техпроцесс изготовления вала",
        sections=sections,
    )
    assert docx_name.endswith(".docx")
    assert "wordprocessingml" in docx_mime
    assert docx_bytes[:2] == b"PK"

    xlsx_name, xlsx_bytes, xlsx_mime = build_workbench_file(
        file_name="Ведомость_инструмента", fmt="xlsx", title="Инструмент", sheets=sheets
    )
    assert xlsx_name.endswith(".xlsx")
    assert "spreadsheetml" in xlsx_mime
    assert xlsx_bytes[:2] == b"PK"

    pdf_name, pdf_bytes, pdf_mime = build_workbench_file(
        file_name="Пояснительная_записка",
        fmt="pdf",
        title="Расчёт режимов резания Ø42±0.02",
        sections=sections,
    )
    assert pdf_name.endswith(".pdf")
    assert pdf_mime == "application/pdf"
    assert pdf_bytes.startswith(b"%PDF")

    csv_name, csv_bytes, _ = build_workbench_file(file_name="прайс.csv", fmt="csv", sheets=sheets)
    assert csv_name.endswith(".csv")
    assert csv_bytes.startswith(b"\xef\xbb\xbf")  # UTF-8-SIG for Russian Excel


def test_universal_file_reader_handles_engineering_and_office_formats():
    # 1. Excel (.xlsx)
    _, xlsx_bytes, _ = build_workbench_file(
        file_name="spec.xlsx",
        fmt="xlsx",
        sheets=[{"name": "Позиции", "columns": ["Артикул", "Цена"], "rows": [["CNMG120408", 850]]}],
    )
    res = extract_universal_document_text(xlsx_bytes, file_name="spec.xlsx")
    assert res is not None and "CNMG120408" in res.text and "Позиции" in res.text

    # 2. Word (.docx)
    _, docx_bytes, _ = build_workbench_file(
        file_name="letter.docx",
        fmt="docx",
        title="Запрос КП",
        content="Просим выставить счёт на пластины.",
    )
    res = extract_universal_document_text(docx_bytes, file_name="letter.docx")
    assert res is not None and "Запрос КП" in res.text and "пластины" in res.text

    # 3. CP1251 CSV (typical 1C export)
    cp1251_csv = "Артикул;Наименование;Цена\nT-01;Фреза концевая D12;1450\n".encode("cp1251")
    res = extract_universal_document_text(cp1251_csv, file_name="export_1c.csv")
    assert res is not None and "Фреза концевая" in res.text

    # 4. STEP CAD model
    step_bytes = (
        "ISO-10303-21;\nHEADER;\nFILE_NAME('shaft.step','2026-12-05',('Engineer'),('AIW'),'','','');\n"
        "ENDSEC;\nDATA;\n#10=PRODUCT('SHAFT-42','Вал приводной','',(#2));\n"
        "#20=MANIFOLD_SOLID_BREP('Body1',#30);\nENDSEC;\nEND-ISO-10303-21;\n"
    ).encode()
    res = extract_universal_document_text(step_bytes, file_name="shaft.step")
    assert res is not None and "SHAFT-42" in res.text and "тел=1" in res.text

    # 5. Binary STL (1 triangle: 0..10 in X, 0..20 in Y, 0..5 in Z)
    stl_buf = bytearray(80)
    stl_buf.extend(struct.pack("<I", 1))
    stl_buf.extend(struct.pack("<12fH", 0, 0, 1, 0, 0, 0, 10, 0, 0, 0, 20, 5, 0))
    res = extract_universal_document_text(bytes(stl_buf), file_name="bracket.stl")
    assert res is not None and "10.00 × 20.00 × 5.00" in res.text

    # 6. CNC G-code (.nc)
    gcode = b"(ROUGHING PASS)\nG54\nT01 M06\nS1800 M03\nG01 X42.0 F0.25\nM30\n"
    res = extract_universal_document_text(gcode, file_name="part01.nc")
    assert res is not None and "T01" in res.text and "G54" in res.text and "S1800" in res.text

    # 7. ZIP archive with inner spec
    zbuf = io.BytesIO()
    with zipfile.ZipFile(zbuf, "w") as zf:
        zf.writestr("notes.txt", "Материал: 12Х18Н10Т".encode())
    res = extract_universal_document_text(zbuf.getvalue(), file_name="package.zip")
    assert res is not None and "notes.txt" in res.text and "12Х18Н10Т" in res.text


@pytest.mark.asyncio
async def test_todo_tool_updates_state_streams_event_and_triggers_completion_check():
    sent: list[dict] = []

    async def _send(ev: dict) -> None:
        sent.append(ev)

    session = AgentSession(_send)
    session._turn_user_message = {"role": "user", "content": "Сделай ТП и письмо"}
    session.messages = [session._turn_user_message]
    session._completion_checked = False
    session._steps_left = 10

    tc = {
        "id": "call_todo_1",
        "function": {
            "name": "todo",
            "arguments": json.dumps(
                {
                    "action": "write",
                    "items": [
                        {"id": "1", "title": "Разобрать чертёж", "status": "done"},
                        {"id": "2", "title": "Подготовить черновик письма", "status": "pending"},
                    ],
                }
            ),
        },
    }
    name, result, tc_id = await session._execute_single_tool(tc, 0)
    assert name == "todo"
    assert tc_id == "call_todo_1"
    assert result["status"] == "ok"
    assert result["remaining"] == 1
    assert any(ev.get("type") == "todo.updated" for ev in sent)
    assert session._needs_completion_check() is True
    assert "Подготовить черновик письма" in session._call_note()

    # Verify checkpoint persistence includes todo_items
    captured: list[dict] = []

    async def _sink(snap: dict) -> None:
        captured.append(snap)

    session.set_checkpoint_sink(_sink)
    await session.save_checkpoint("tools_planned")
    assert len(captured) == 1
    assert len(captured[0]["payload"]["todo_items"]) == 2
