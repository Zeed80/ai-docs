"""Package A tests: 74-format parser coverage, CP1251, hybrid PDF, XML UPD fast-path,
archive unpacking, auto_verify=false preservation, and missing Qdrant embed fix."""

from __future__ import annotations

import io
import json
import struct
import tarfile
import uuid
import zipfile
from unittest.mock import MagicMock

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.parsers import parse_document
from app.db.models import Document, DocumentStatus
from app.tasks.extraction import (
    _convert_fns_upd_to_extracted_invoice,
    _dispatch_post_classify_side_effects,
)


def test_cp1251_csv_and_cnc_parsed_cleanly():
    csv_cp1251 = (
        "Артикул;Наименование;Кол-во;Цена\nCNMG-120408;Пластина твёрдосплавная;10;450.00\n".encode(
            "cp1251"
        )
    )
    parsed_csv = parse_document(csv_cp1251, filename="price_1c.csv", mime_type="text/csv")
    assert "Пластина твёрдосплавная" in parsed_csv.text
    assert "\ufffd" not in parsed_csv.text

    gcode = "(Программа обработки вала)\nG21 G90\nT0101 M06\nS1200 M03\nG01 X40.0 Z-25.0 F0.15\nM30\n".encode(
        "cp1251"
    )
    parsed_nc = parse_document(gcode, filename="val_01.nc")
    assert "G01 X40.0" in parsed_nc.text
    assert "Программа обработки вала" in parsed_nc.text


def test_extended_office_and_3d_formats_parsed():
    # 1. RTF with CP1251 Russian text
    rtf_bytes = (
        r"{\rtf1\ansi\ansicpg1251 {\fonttbl{\f0 Arial;}} "
        r"\'d1\'f7\'b8\'f2 \'b9 42\par \'ce\'ce\'ce \'ab\'c7\'e0\'e2\'ee\'e4\'bb}"
    ).encode("latin-1")
    parsed_rtf = parse_document(rtf_bytes, filename="invoice_1c.rtf")
    assert parsed_rtf.parser_name == "rtf"
    assert "Счёт № 42" in parsed_rtf.text
    assert "Завод" in parsed_rtf.text

    # 2. ODS spreadsheet (minimal OpenDocument XML zip)
    ods_buf = io.BytesIO()
    with zipfile.ZipFile(ods_buf, "w") as zf:
        zf.writestr(
            "content.xml",
            (
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<office:document-content xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0" '
                'xmlns:table="urn:oasis:names:tc:opendocument:xmlns:table:1.0" '
                'xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0">'
                "<office:body><office:spreadsheet>"
                '<table:table table:name="Спецификация">'
                "<table:table-row>"
                "<table:table-cell><text:p>Позиция</text:p></table:table-cell>"
                "<table:table-cell><text:p>Болт М12</text:p></table:table-cell>"
                "</table:table-row>"
                "</table:table>"
                "</office:spreadsheet></office:body></office:document-content>"
            ),
        )
    parsed_ods = parse_document(ods_buf.getvalue(), filename="spec.ods")
    assert "Болт М12" in parsed_ods.text

    # 3. ODP presentation
    odp_buf = io.BytesIO()
    with zipfile.ZipFile(odp_buf, "w") as zf:
        zf.writestr(
            "content.xml",
            (
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<office:document-content xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0" '
                'xmlns:draw="urn:oasis:names:tc:opendocument:xmlns:drawing:1.0" '
                'xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0">'
                '<office:body><office:presentation><draw:page draw:name="page1">'
                "<text:p>Технологический маршрут</text:p>"
                "</draw:page></office:presentation></office:body></office:document-content>"
            ),
        )
    parsed_odp = parse_document(odp_buf.getvalue(), filename="deck.odp")
    assert "Технологический маршрут" in parsed_odp.text

    # 4. GLB binary glTF 2.0
    gltf_json = json.dumps(
        {
            "asset": {"version": "2.0"},
            "nodes": [{"name": "ShaftAssembly"}],
            "meshes": [{"name": "ShaftMesh"}],
            "materials": [{"name": "Steel45"}],
        }
    ).encode("utf-8")
    pad = (4 - (len(gltf_json) % 4)) % 4
    gltf_padded = gltf_json + b" " * pad
    glb_bytes = (
        struct.pack("<4sII", b"glTF", 2, 12 + 8 + len(gltf_padded))
        + struct.pack("<I4s", len(gltf_padded), b"JSON")
        + gltf_padded
    )
    parsed_glb = parse_document(glb_bytes, filename="shaft.glb")
    assert parsed_glb.parser_name == "gltf"
    assert "ShaftAssembly" in parsed_glb.text
    assert "Steel45" in parsed_glb.text

    # 5. BREP ASCII
    brep = b"DBRep_DrawableShape\nCASCADE Topology V1\nVe 1\nEd 1\nFa 1\nSo 1\n"
    parsed_brep = parse_document(brep, filename="part.brep")
    assert parsed_brep.parser_name == "brep"
    assert "тел=1" in parsed_brep.text

    # 6. FCStd FreeCAD ZIP
    fc_buf = io.BytesIO()
    with zipfile.ZipFile(fc_buf, "w") as zf:
        zf.writestr(
            "Document.xml",
            (
                '<?xml version="1.0" encoding="UTF-8"?>'
                "<Document><Objects>"
                '<Object type="PartDesign::Body" name="Body001" />'
                "</Objects><ObjectData><Object name='Body001'><Properties>"
                '<Property name="Label"><String value="Вал-шестерня"/></Property>'
                "</Properties></Object></ObjectData></Document>"
            ),
        )
    parsed_fc = parse_document(fc_buf.getvalue(), filename="gear.fcstd")
    assert parsed_fc.parser_name == "fcstd"
    assert "Вал-шестерня" in parsed_fc.text


def test_hybrid_pdf_detects_text_and_scanned_pages():
    import fitz
    from PIL import Image

    doc = fitz.open()
    # Page 1: rich text layer
    p1 = doc.new_page(width=595, height=842)
    p1.insert_text(
        (72, 72),
        "Contract No 123/2026 between Factory LLC and Supplier Inc. Delivery terms and pricing appendix.",
        fontsize=12,
    )
    # Page 2: pure raster scan image (no text layer)
    p2 = doc.new_page(width=595, height=842)
    img_buf = io.BytesIO()
    Image.new("RGB", (400, 600), color=(240, 240, 240)).save(img_buf, format="PNG")
    p2.insert_image(p2.rect, stream=img_buf.getvalue())

    pdf_bytes = doc.tobytes()
    doc.close()

    parsed = parse_document(
        pdf_bytes, filename="contract_with_scan.pdf", mime_type="application/pdf"
    )
    assert parsed.parser_name == "pdf_hybrid"
    assert parsed.meta["is_hybrid_pdf"] is True
    assert parsed.meta["ocr_missing_pages"] == [1]
    assert "Contract No 123/2026" in parsed.text


def test_fns_upd_xml_converter_deterministic():
    upd_xml = (
        '<?xml version="1.0" encoding="windows-1251"?>'
        '<Файл ИдФайл="ON_NSCHFDOPPR_FAST" ВерсФорм="5.01">'
        '<Документ КНД="1115131" Функция="СЧФДОП">'
        '<СвСчФакт НомерСчФ="УПД-501" ДатаСчФ="10.12.2026" КодОКВ="643">'
        '<СвПрод><ИдСв><СвЮЛУч НаимОрг="ООО «ИНСТРУМЕНТ»" ИННЮЛ="7707083893" КПП="770701001"/></ИдСв></СвПрод>'
        '<СвПокуп><ИдСв><СвЮЛУч НаимОрг="АО «ЗАВОД»" ИННЮЛ="5024123456" КПП="502401001"/></ИдСв></СвПокуп>'
        "</СвСчФакт>"
        "<ТаблСчФакт>"
        '<СведТов НомСтр="1" НаимТов="Фреза концевая D12" ОКЕИ_Тов="796" КолТов="5" ЦенаТов="1200.00" СтТовБезНДС="6000.00" НалСт="20%" СтТовУчНал="7200.00">'
        '<ДопСведТов КодТов="ENDMILL-12"/>'
        "</СведТов>"
        '<ВсегоОпл СтТовБезНДСВсего="6000.00" СтТовУчНалВсего="7200.00">'
        "<СумНалВсего><СумНал>1200.00</СумНал></СумНалВсего>"
        "</ВсегоОпл>"
        "</ТаблСчФакт>"
        "</Документ></Файл>"
    ).encode("cp1251")

    parsed = parse_document(upd_xml, filename="ON_NSCHFDOPPR_FAST.xml")
    assert parsed.parser_name == "fns_upd_xml_rs"
    extracted = _convert_fns_upd_to_extracted_invoice(parsed.meta["upd"])
    assert extracted["invoice_number"] == "УПД-501"
    assert extracted["currency"] == "RUB"
    assert extracted["supplier"]["inn"] == "7707083893"
    assert extracted["total_amount"] == 7200.0
    assert extracted["vat_amount"] == 1200.0
    assert len(extracted["lines"]) == 1
    assert extracted["lines"][0]["article"] == "ENDMILL-12"


def test_post_classify_side_effects_embeds_other(monkeypatch):
    called: list[str] = []
    mock_embed = MagicMock()
    mock_embed.delay.side_effect = lambda doc_id: called.append(doc_id)
    monkeypatch.setattr("app.tasks.embedding.embed_document", mock_embed)

    fake_doc = MagicMock()
    fake_doc.id = uuid.uuid4()
    fake_doc.metadata_ = {}
    _dispatch_post_classify_side_effects(fake_doc, "other")
    assert called == [str(fake_doc.id)]


@pytest.mark.asyncio
async def test_ingest_preserves_explicit_auto_verify_false_and_unpacks_tar_gz(
    client: AsyncClient,
    db_session: AsyncSession,
):
    # 1. Explicit auto_verify=false must persist False (not None)
    resp = await client.post(
        "/api/documents/ingest?auto_process=false&auto_verify=false",
        files={"file": ("explicit_false.pdf", b"%PDF-1.4 explicit false", "application/pdf")},
    )
    assert resp.status_code == 200
    doc_id = uuid.UUID(resp.json()["id"])
    doc = await db_session.get(Document, doc_id)
    assert doc is not None
    assert (doc.metadata_ or {}).get("auto_verify") is False

    # 2. Omitted auto_verify leaves key absent (inherits global setting)
    resp2 = await client.post(
        "/api/documents/ingest?auto_process=false",
        files={"file": ("omitted_verify.pdf", b"%PDF-1.4 omitted verify", "application/pdf")},
    )
    assert resp2.status_code == 200
    doc2 = await db_session.get(Document, uuid.UUID(resp2.json()["id"]))
    assert doc2 is not None
    assert "auto_verify" not in (doc2.metadata_ or {})

    # 3. .tar.gz archive unpacks children, marks parent approved, returns child_document_ids
    tar_buf = io.BytesIO()
    with tarfile.open(fileobj=tar_buf, mode="w:gz") as tf:
        payload = b"Part specification text inside tar.gz"
        info = tarfile.TarInfo(name="folder/spec_notes.txt")
        info.size = len(payload)
        tf.addfile(info, io.BytesIO(payload))

    resp3 = await client.post(
        "/api/documents/ingest?auto_process=false&unpack_archives=true",
        files={"file": ("bundle.tar.gz", tar_buf.getvalue(), "application/gzip")},
    )
    assert resp3.status_code == 200
    data3 = resp3.json()
    assert data3["status"] == DocumentStatus.approved.value
    assert len(data3["child_document_ids"]) == 1
    child_doc = await db_session.get(Document, uuid.UUID(data3["child_document_ids"][0]))
    assert child_doc is not None
    assert child_doc.file_name == "spec_notes.txt"
