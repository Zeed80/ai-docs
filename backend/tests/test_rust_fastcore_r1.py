"""Package R1 contract & equivalence tests for Rust `aidocs_fastcore`.

Verifies bit-exact parity with pure-Python normalization/canonical matching,
styled `.xlsx` / CP1251 `.csv` roundtrip, and safe UTF-8 / Windows-1251 FNS
UPD XML parsing (including XXE rejection).
"""

from __future__ import annotations

import json
import time

import aidocs_fastcore
import pytest

from app.ai.parsers.registry import parse_document
from app.ai.universal_file_reader import _read_csv, _read_excel
from app.domain import canonical_matching, party_names, workbench_files


@pytest.mark.parametrize(
    "raw",
    [
        'ООО "ИНАТЕК-М"',
        "ООО «ИНАТЕК-М»",
        "Общество с ограниченной ответственностью ИНАТЕК-М",
        "Закрытое акционерное общество «Звезда-2»",
        "ПАО Сбербанк",
        "ИП Иванов Иван Иванович",
        "ООО «Берёзка»",
        "",
    ],
)
def test_company_core_name_bit_exact_with_python(raw: str):
    assert party_names.company_core_name(raw) == party_names._py_company_core_name(raw)


@pytest.mark.parametrize(
    "text",
    [
        "Фреза концевая Ø12 твердосплавная",
        "Болт М12×45 ГОСТ 7798-70 в сборе м",
        "Свёрло спиральное Ёлка 8.5мм",
        "   ",
    ],
)
def test_canonical_normalize_and_score_bit_exact_with_python(text: str):
    assert canonical_matching.normalize(text) == canonical_matching._py_normalize(text)
    aliases = ["Концевая фреза", "Болт М12 ГОСТ 7798"]
    for name in ("Фреза концевая", "Болт М12 ГОСТ 7798-70", "Сверло спиральное"):
        assert canonical_matching.score_pair(text, name, aliases) == (
            canonical_matching._py_score_pair(text, name, aliases)
        )


def test_canonical_batch_match_equivalence_and_speed():
    candidates = [
        ("c-1", "Фреза концевая", ["Концевая фреза", "End mill"]),
        ("c-2", "Сверло спиральное", ["Сверло по металлу"]),
        ("c-3", "Болт М12 ГОСТ 7798-70", ["Болт М12"]),
    ]
    entries = [
        "Фреза концевая Ø12 твердосплавная",
        "Сверло спиральное 8мм HSS",
        "Случайная деталь без совпадений",
    ] * 200  # 600 items

    t0 = time.perf_counter()
    batch = canonical_matching.batch_best_match(entries, candidates)
    elapsed = time.perf_counter() - t0

    assert len(batch) == len(entries)
    assert elapsed < 1.0
    for idx in range(3):
        expected = canonical_matching._py_best_match(entries[idx], candidates)
        assert batch[idx] == expected
    assert batch[0].decision == "auto"
    assert batch[0].canonical_item_id == "c-1"
    assert batch[2].decision == "none"


def test_xlsx_build_and_read_roundtrip_via_fastcore():
    xlsx_bytes = workbench_files._build_xlsx(
        title="Прайс",
        content="",
        sections=[],
        sheets=[
            {
                "name": "Инструмент:2026",
                "columns": ["Артикул", "Наименование", "Кол-во", "Цена"],
                "rows": [
                    ["FR-12", "Фреза концевая Ø12", 10, 1450.5],
                    {"Артикул": "SV-08", "Наименование": "Сверло 8мм", "Кол-во": 25, "Цена": 320},
                ],
            }
        ],
    )
    assert xlsx_bytes.startswith(b"PK")

    ufr = _read_excel(xlsx_bytes, ".xlsx", None)
    assert ufr.source == "universal_excel_rs"
    assert "Фреза концевая Ø12" in ufr.text
    assert "1450.5" in ufr.text

    parsed = parse_document(xlsx_bytes, filename="price.xlsx")
    assert parsed.parser_name == "xlsx_rs"
    assert "SV-08" in parsed.text

    sheets, rows, total = aidocs_fastcore.read_spreadsheet_rows(xlsx_bytes, None, 1, 10)
    assert len(sheets) == 1
    assert total == 3
    assert rows[0][0] == "FR-12"
    assert rows[1][2] == "25"


def test_csv_cp1251_preview_via_fastcore():
    raw = "Артикул;Наименование;Цена\nA-1;Шайба М12;4.5\n".encode("cp1251")
    res = _read_csv(raw, ".csv")
    assert res.source == "universal_csv_rs"
    assert res.metadata["delimiter"] == ";"
    assert res.metadata["rows"] == 2
    assert "Шайба М12" in res.text


def test_fns_upd_xml_windows1251_and_xxe_rejection():
    upd_xml = (
        '<?xml version="1.0" encoding="windows-1251"?>'
        '<Файл ИдФайл="ON_NSCHFDOPPR_TEST" ВерсФорм="5.01">'
        '<Документ КНД="1115131" Функция="СЧФДОП">'
        '<СвСчФакт НомерСчФ="УПД-99" ДатаСчФ="08.12.2026" КодОКВ="643">'
        '<СвПрод><ИдСв><СвЮЛУч НаимОрг="ООО «ИНСТРУМЕНТ»" ИННЮЛ="7707083893" КПП="770701001"/></ИдСв></СвПрод>'
        '<СвПокуп><ИдСв><СвЮЛУч НаимОрг="АО «ЗАВОД»" ИННЮЛ="5024123456" КПП="502401001"/></ИдСв></СвПокуп>'
        "</СвСчФакт>"
        "<ТаблСчФакт>"
        '<СведТов НомСтр="1" НаимТов="Пластина CNMG 120408" ОКЕИ_Тов="796" КолТов="10" ЦенаТов="450.00" СтТовБезНДС="4500.00" НалСт="20%" СтТовУчНал="5400.00">'
        '<ДопСведТов КодТов="CNMG-120408"/>'
        "</СведТов>"
        '<ВсегоОпл СтТовБезНДСВсего="4500.00" СтТовУчНалВсего="5400.00">'
        "<СумНалВсего><СумНал>900.00</СумНал></СумНалВсего>"
        "</ВсегоОпл>"
        "</ТаблСчФакт>"
        "</Документ></Файл>"
    ).encode("cp1251")

    doc = parse_document(upd_xml, filename="ON_NSCHFDOPPR_TEST.xml")
    assert doc.parser_name == "fns_upd_xml_rs"
    assert "УПД-99" in doc.text
    assert "CNMG-120408" in doc.text
    assert doc.meta["upd"]["totals"]["amount_with_vat"] == "5400.00"
    assert doc.meta["upd"]["totals"]["vat_amount"] == "900.00"

    # XXE / DTD entity attack must be rejected by Rust parser (never expanded).
    evil = b'<?xml version="1.0"?><!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]><foo>&xxe;</foo>'
    with pytest.raises(ValueError, match="xml_dtd_entity_forbidden"):
        aidocs_fastcore.parse_fns_upd_xml(evil)

    # Non-UPD XML returns None cleanly.
    assert aidocs_fastcore.parse_fns_upd_xml(b"<root><item>ok</item></root>") is None
    assert json.loads(aidocs_fastcore.parse_fns_upd_xml(upd_xml))["number"] == "УПД-99"
