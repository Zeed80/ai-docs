"""Parser registry — map file type to a text extractor.

Every parser takes raw ``bytes`` and returns a :class:`ParsedDocument`. Parsers
never raise: on failure they return empty text with a descriptive
``parser_name`` so the caller can decide whether to fall back to OCR.

Confidentiality note: all parsing is local (no network, no cloud). OCR is left
to the caller; here we only flag ``needs_ocr`` for image / empty-text-layer PDF.
"""

from __future__ import annotations

import io
import json
from dataclasses import dataclass, field
from pathlib import Path

import structlog

logger = structlog.get_logger()


# Extension groups (lowercase, with leading dot).
TEXT_EXTENSIONS = {".txt", ".md", ".csv", ".json", ".xml", ".log"}
DOCX_EXTENSIONS = {".docx"}
DOC_EXTENSIONS = {".doc"}
ODT_EXTENSIONS = {".odt"}
ODS_EXTENSIONS = {".ods"}
ODP_EXTENSIONS = {".odp"}
RTF_EXTENSIONS = {".rtf"}
PPT_EXTENSIONS = {".ppt"}
PARQUET_EXTENSIONS = {".parquet"}
BREP_EXTENSIONS = {".brep", ".brp"}
FCSTD_EXTENSIONS = {".fcstd"}
MESH_3D_EXTENSIONS = {".glb", ".gltf", ".obj", ".ply"}
UNIVERSAL_DELEGATE_EXTENSIONS = {
    ".pptx",
    ".tsv",
    ".html",
    ".htm",
    ".stl",
    ".ifc",
    ".igs",
    ".iges",
    ".nc",
    ".gcode",
    ".mpf",
    ".tap",
    ".cnc",
    ".iso",
    ".yaml",
    ".yml",
    ".toml",
    ".ini",
    ".cfg",
    ".py",
    ".sql",
    ".tex",
    ".tar",
    ".gz",
    ".tgz",
    ".bz2",
    ".xz",
    ".zip",
    ".7z",
    ".rar",
    ".svg",
}
XLSX_EXTENSIONS = {".xlsx", ".xlsm"}
XLS_EXTENSIONS = {".xls"}
IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".tif", ".tiff", ".bmp", ".webp", ".gif"}
EMAIL_EXTENSIONS = {".eml"}
MSG_EXTENSIONS = {".msg"}
STEP_EXTENSIONS = {".step", ".stp"}
PDF_EXTENSIONS = {".pdf"}
DXF_EXTENSIONS = {".dxf"}
DWG_EXTENSIONS = {".dwg"}


@dataclass
class ParsedDocument:
    """Result of parsing a document's bytes into text.

    Attributes:
        text: Extracted plain text (empty if none / needs OCR).
        parser_name: Identifier of the parser that ran (for telemetry/UI).
        needs_ocr: True when the input is an image or a PDF with no text layer,
            i.e. the caller should run the VLM OCR fallback.
        page_count: Number of pages for paginated formats (PDF), else None.
        meta: Optional structured metadata (e.g. parsed email headers).
    """

    text: str = ""
    parser_name: str = "unknown"
    needs_ocr: bool = False
    page_count: int | None = None
    meta: dict = field(default_factory=dict)


def _ext_of(filename: str | None) -> str:
    return Path(filename or "").suffix.lower()


def parse_document(
    content: bytes,
    filename: str | None = None,
    mime_type: str | None = None,
) -> ParsedDocument:
    """Extract text from raw document bytes, dispatching by extension/MIME.

    Args:
        content: Raw file bytes.
        filename: Original filename (used for extension dispatch).
        mime_type: Optional MIME type (used as a secondary hint).

    Returns:
        ParsedDocument. Never raises — parser errors are swallowed and surfaced
        via empty text + a descriptive ``parser_name``.
    """
    if not content:
        return ParsedDocument(parser_name="empty_input")

    ext = _ext_of(filename)
    mime = (mime_type or "").lower()

    # PDF — prefer the text layer; flag for OCR when empty (scanned).
    if ext in PDF_EXTENSIONS or mime == "application/pdf":
        return _parse_pdf(content)

    # Office documents.
    if ext in DOCX_EXTENSIONS or "wordprocessingml" in mime:
        return _parse_docx(content)
    if ext in DOC_EXTENSIONS or mime == "application/msword":
        return _parse_doc(content)
    if ext in ODT_EXTENSIONS or "opendocument.text" in mime:
        return _parse_odt(content)
    if ext in ODS_EXTENSIONS or "opendocument.spreadsheet" in mime:
        return _parse_ods(content)
    if ext in ODP_EXTENSIONS or "opendocument.presentation" in mime:
        return _parse_odp(content)
    if ext in RTF_EXTENSIONS or "rtf" in mime:
        return _parse_rtf(content)
    if ext in PPT_EXTENSIONS or mime == "application/vnd.ms-powerpoint":
        return _parse_ppt(content)
    if ext in XLSX_EXTENSIONS or "spreadsheetml" in mime:
        return _parse_xlsx(content)
    if ext in XLS_EXTENSIONS or mime == "application/vnd.ms-excel":
        return _parse_xls(content)
    if ext in PARQUET_EXTENSIONS:
        return _parse_parquet(content)

    # Email.
    if ext in EMAIL_EXTENSIONS or mime == "message/rfc822":
        return _parse_eml(content)
    if ext in MSG_EXTENSIONS or "ms-outlook" in mime:
        return _parse_msg(content)

    # CAD & 3D engineering models.
    if ext in DXF_EXTENSIONS:
        return _parse_dxf(content)
    if ext in DWG_EXTENSIONS:
        return _parse_dwg(content)
    if ext in STEP_EXTENSIONS or "step" in mime:
        return _parse_step(content)
    if ext in BREP_EXTENSIONS:
        return _parse_brep(content)
    if ext in FCSTD_EXTENSIONS:
        return _parse_fcstd(content)
    if ext in MESH_3D_EXTENSIONS:
        return _parse_3d_mesh(content, ext)

    # Engineering, presentation, CNC, config, HTML, archive formats via universal reader.
    if ext in UNIVERSAL_DELEGATE_EXTENSIONS:
        delegated = _parse_via_universal_reader(content, filename, mime_type)
        if delegated is not None:
            return delegated

    # Images — defer to OCR.
    if ext in IMAGE_EXTENSIONS or mime.startswith("image/"):
        return ParsedDocument(parser_name="image", needs_ocr=True)

    # Plain text (and friends).
    if ext in TEXT_EXTENSIONS or mime.startswith("text/"):
        return _parse_plain_text(content, ext)

    # Unknown extension — try utf-8, but only accept the result if it actually
    # looks like text. Binary formats we cannot parse (legacy .doc, .odt zips,
    # etc.) would otherwise decode into replacement-char garbage; return empty
    # so the caller skips extraction cleanly instead of storing mush.
    decoded = _safe_decode(content)
    if _looks_textual(decoded):
        return ParsedDocument(text=decoded, parser_name=f"fallback_text{ext or ''}")
    return ParsedDocument(parser_name=f"unsupported{ext or ''}", needs_ocr=False)


# --------------------------------------------------------------------------- #
# Individual parsers (lazy imports, never raise).
# --------------------------------------------------------------------------- #


def _safe_decode(content: bytes) -> str:
    """Decode text bytes with UTF-8 / UTF-16 / Windows-1251 / Latin-1 detection."""
    try:
        from app.ai.universal_file_reader import decode_text_bytes

        return decode_text_bytes(content)
    except Exception:
        try:
            return content.decode("utf-8")
        except UnicodeDecodeError:
            try:
                return content.decode("cp1251")
            except UnicodeDecodeError:
                return content.decode("utf-8", errors="replace")


def _looks_textual(text: str) -> bool:
    """Heuristic: is a decoded string real text rather than binary garbage?

    Rejects strings dominated by Unicode replacement chars (from a failed utf-8
    decode of binary) or NUL/control bytes.
    """
    if not text.strip():
        return False
    sample = text[:4000]
    bad = sum(1 for ch in sample if ch == "�" or (ord(ch) < 9 and ch not in "\t\n\r"))
    return bad / max(len(sample), 1) < 0.05


def _parse_plain_text(content: bytes, ext: str) -> ParsedDocument:
    if ext == ".xml" or content.lstrip().startswith(b"<?xml"):
        try:
            import aidocs_fastcore

            upd_json = aidocs_fastcore.parse_fns_upd_xml(content)
            if upd_json:
                upd = json.loads(upd_json)
                return ParsedDocument(
                    text=upd.get("formatted_text", ""),
                    parser_name="fns_upd_xml_rs",
                    meta={"upd": upd},
                )
        except Exception as exc:  # noqa: BLE001 — fall back to plain text on malformed/non-UPD XML
            logger.debug("fns_upd_xml_rs_skipped", error=str(exc))
    return ParsedDocument(text=_safe_decode(content), parser_name=f"text{ext or ''}")


def _parse_pdf(content: bytes) -> ParsedDocument:
    """Extract PDF text layer per-page via PyMuPDF; detect scanned, hybrid, and vector pages."""
    import re as _re

    try:
        import fitz

        scanned_pages: list[int] = []
        vector_drawing_pages: list[int] = []
        page_texts: dict[str, str] = {}
        ordered_parts: list[str] = []

        with fitz.open(stream=content, filetype="pdf") as pdf:
            total_pages = len(pdf)
            for idx in range(total_pages):
                page = pdf[idx]
                raw_text = (page.get_text("text") or "").strip()
                compact_len = len(_re.sub(r"\s+", "", raw_text))
                page_area = max(float(page.rect.get_area()), 1.0)

                try:
                    drawings = page.get_drawings()
                    n_drawings = len(drawings)
                except Exception:
                    n_drawings = 0

                raster_area = 0.0
                has_images = False
                try:
                    imgs = page.get_images(full=True)
                    has_images = bool(imgs)
                    for img in imgs:
                        xref = img[0]
                        for rect in page.get_image_rects(xref):
                            raster_area += max(float(rect.get_area()), 0.0)
                except Exception:
                    raster_area = 0.0
                raster_ratio = min(1.0, raster_area / page_area)

                if n_drawings >= 25 and raster_ratio < 0.60:
                    vector_drawing_pages.append(idx)

                # A page with < 30 non-whitespace chars and an embedded raster image
                # (or no text & no vector primitives) needs OCR.
                is_scanned_page = (compact_len < 30 and (has_images or n_drawings < 15)) or (
                    compact_len == 0
                )
                if is_scanned_page:
                    scanned_pages.append(idx)
                else:
                    page_texts[str(idx)] = raw_text
                    if total_pages > 1:
                        ordered_parts.append(f"[Страница {idx + 1}]\n{raw_text}")
                    else:
                        ordered_parts.append(raw_text)

        is_hybrid = bool(scanned_pages) and bool(page_texts)
        is_vector_pdf = bool(vector_drawing_pages) and not scanned_pages
        meta: dict = {
            "total_pages": total_pages,
            "scanned_pages": scanned_pages,
            "vector_drawing_pages": vector_drawing_pages,
            "is_vector_pdf": is_vector_pdf,
            "is_hybrid_pdf": is_hybrid,
            "page_texts": page_texts,
        }
        if is_hybrid:
            meta["ocr_missing_pages"] = list(scanned_pages)

        if page_texts:
            return ParsedDocument(
                text="\n\n".join(ordered_parts),
                parser_name="pdf_hybrid" if is_hybrid else "pdf_text_layer",
                needs_ocr=False,
                page_count=total_pages,
                meta=meta,
            )

        # Text layer empty or scanner-watermark only → scanned PDF → OCR fallback.
        return ParsedDocument(
            parser_name="pdf_scanned",
            needs_ocr=True,
            page_count=total_pages,
            meta=meta,
        )
    except Exception as exc:
        logger.warning("pdf_parse_failed", error=str(exc))
        # Cannot read text layer — still let the caller try OCR.
        return ParsedDocument(parser_name="pdf_error", needs_ocr=True)


def _parse_docx(content: bytes) -> ParsedDocument:
    try:
        import docx  # python-docx
    except ImportError:
        logger.warning("docx_parser_unavailable")
        return ParsedDocument(parser_name="docx_unavailable")
    try:
        document = docx.Document(io.BytesIO(content))
        paragraphs = [p.text.strip() for p in document.paragraphs]
        table_rows: list[str] = []
        for table in document.tables:
            for row in table.rows:
                cells = [cell.text.strip() for cell in row.cells]
                if any(cells):
                    table_rows.append(" | ".join(cells))
        text = "\n".join(part for part in paragraphs + table_rows if part)
        return ParsedDocument(text=text, parser_name="docx")
    except Exception as exc:
        logger.warning("docx_parse_failed", error=str(exc))
        return ParsedDocument(parser_name="docx_error")


def _parse_xlsx(content: bytes) -> ParsedDocument:
    try:
        import aidocs_fastcore

        text, page_count, sheets = aidocs_fastcore.read_spreadsheet_preview(content, None, 2000)
        return ParsedDocument(
            text=text,
            parser_name="xlsx_rs",
            page_count=page_count,
            meta={"sheets": sheets},
        )
    except Exception:  # noqa: BLE001 — fall back to openpyxl
        pass
    try:
        import openpyxl
    except ImportError:
        logger.warning("xlsx_parser_unavailable")
        return ParsedDocument(parser_name="xlsx_unavailable")
    try:
        workbook = openpyxl.load_workbook(io.BytesIO(content), read_only=True, data_only=True)
        lines: list[str] = []
        for sheet in workbook.worksheets:
            lines.append(f"[Sheet: {sheet.title}]")
            for row in sheet.iter_rows(values_only=True):
                values = ["" if value is None else str(value) for value in row]
                if any(value.strip() for value in values):
                    lines.append(" | ".join(values))
        workbook.close()
        return ParsedDocument(text="\n".join(lines), parser_name="xlsx")
    except Exception as exc:
        logger.warning("xlsx_parse_failed", error=str(exc))
        return ParsedDocument(parser_name="xlsx_error")


def _parse_eml(content: bytes) -> ParsedDocument:
    """Parse a raw RFC822 email into a readable text block + header metadata.

    Reuses :func:`app.tasks.imap_client.parse_email_message` so direct ``.eml``
    upload and IMAP polling share one MIME parser. Attachment bytes are exposed
    via ``meta['attachments']`` for the ingest layer to store as linked docs.
    """
    try:
        from app.tasks.imap_client import parse_email_message

        parsed = parse_email_message(content)
        header_lines = [
            f"От: {parsed.from_address}",
            f"Кому: {', '.join(parsed.to_addresses)}",
            f"Тема: {parsed.subject}",
        ]
        if parsed.sent_at:
            header_lines.append(f"Дата: {parsed.sent_at.isoformat()}")
        body = parsed.body_text or _strip_html(parsed.body_html)
        text = "\n".join(header_lines) + "\n\n" + body
        return ParsedDocument(
            text=text.strip(),
            parser_name="eml",
            meta={
                "subject": parsed.subject,
                "from": parsed.from_address,
                "message_id": parsed.message_id,
                "attachments": [
                    {
                        "filename": att.filename,
                        "content": att.content,
                        "content_type": att.content_type,
                        "sha256": att.sha256,
                    }
                    for att in parsed.attachments
                ],
            },
        )
    except Exception as exc:
        logger.warning("eml_parse_failed", error=str(exc))
        return ParsedDocument(parser_name="eml_error")


def _strip_html(html: str) -> str:
    if not html:
        return ""
    import re

    text = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", html, flags=re.S | re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"\s+", " ", text)
    return text.strip()


def _parse_dxf(content: bytes) -> ParsedDocument:
    """Extract text annotations (TEXT/MTEXT/DIMENSION/etc.) from a DXF."""
    text = _dxf_text_entities(content)
    return ParsedDocument(text=text, parser_name="dxf")


def _parse_dwg(content: bytes) -> ParsedDocument:
    """Convert DWG → DXF via libredwg, then extract text annotations."""
    import os
    import shutil
    import subprocess
    import tempfile

    with tempfile.TemporaryDirectory(prefix="dwg_text_") as tmpdir:
        dwg_path = os.path.join(tmpdir, "input.dwg")
        dxf_path = os.path.join(tmpdir, "input.dxf")
        with open(dwg_path, "wb") as f:
            f.write(content)

        dwg2dxf_bin = shutil.which("dwg2dxf")
        if dwg2dxf_bin:
            try:
                result = subprocess.run(
                    [dwg2dxf_bin, "--as", "R2018", "-o", dxf_path, dwg_path],
                    timeout=60,
                    capture_output=True,
                )
                if result.returncode == 0 and os.path.exists(dxf_path):
                    with open(dxf_path, "rb") as f:
                        text = _dxf_text_entities(f.read())
                    if text.strip():
                        return ParsedDocument(
                            text=f"[DWG конвертирован в DXF]\n{text}",
                            parser_name="dwg_via_dxf",
                        )
            except Exception as exc:
                logger.warning("dwg_convert_failed", error=str(exc))

    return ParsedDocument(
        text=f"Технический чертёж DWG. Размер файла: {len(content)} байт. Требуется конвертация.",
        parser_name="dwg_stub",
        meta={
            "warning": (
                "Утилита dwg2dxf (libredwg) не найдена — автоматическое извлечение текста "
                "из DWG невозможно. Пожалуйста, конвертируйте файл в DXF или PDF вручную "
                "перед загрузкой, либо установите libredwg: https://savannah.gnu.org/projects/libredwg/"
            )
        },
    )


def _dxf_text_entities(content: bytes) -> str:
    """Extract all text annotations from DXF bytes using ezdxf."""
    try:
        import ezdxf
        import ezdxf.recover as recover
    except ImportError:
        return _safe_decode(content)[:2000]

    doc = None
    try:
        doc = ezdxf.read(io.StringIO(content.decode("utf-8", errors="replace")))
    except Exception:
        pass

    if doc is None:
        import os
        import tempfile

        with tempfile.NamedTemporaryFile(suffix=".dxf", delete=False) as tf:
            tf.write(content)
            tmp_path = tf.name
        try:
            try:
                doc = ezdxf.readfile(tmp_path)
            except Exception:
                doc, _ = recover.readfile(tmp_path)
        except Exception as exc:
            logger.warning("dxf_text_extraction_failed", error=str(exc))
            return _safe_decode(content)[:2000]
        finally:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass

    if doc is None:
        return _safe_decode(content)[:2000]

    texts: list[str] = []
    msp = doc.modelspace()
    for entity in msp:
        etype = entity.dxftype()
        try:
            if etype in ("TEXT", "ATTRIB", "ATTDEF"):
                t = str(entity.dxf.text or "")
                if t:
                    texts.append(t)
            elif etype == "MTEXT":
                t = entity.plain_mtext()
                if t:
                    texts.append(t)
            elif etype == "DIMENSION":
                try:
                    m = entity.dxf.actual_measurement
                    if m:
                        texts.append(str(m))
                except Exception:
                    pass
                try:
                    ov = entity.dxf.text
                    if ov:
                        texts.append(ov)
                except Exception:
                    pass
            elif etype == "TOLERANCE":
                try:
                    t = entity.dxf.string or ""
                    if t:
                        texts.append(t)
                except Exception:
                    pass
        except Exception:
            continue

    return "\n".join(texts)


def _parse_step(content: bytes) -> ParsedDocument:
    """Read the ISO-10303 header + entity counts (no geometry backend)."""
    text_content = _safe_decode(content)
    header = _step_header(text_content)
    entity_counts = _step_entity_counts(text_content)
    if not header and not entity_counts:
        return ParsedDocument(parser_name="step_empty")
    text = (
        "STEP header preview. Full geometry analysis requires FreeCAD/pythonOCC backend.\n"
        f"{header}\n"
        f"Entity counts: {json.dumps(entity_counts, ensure_ascii=False, sort_keys=True)}"
    ).strip()
    return ParsedDocument(text=text, parser_name="step_header")


def _step_header(content: str) -> str:
    header_start = content.find("HEADER;")
    data_start = content.find("DATA;")
    if header_start == -1:
        return ""
    header_end = data_start if data_start != -1 else min(len(content), header_start + 4000)
    lines = [line.strip() for line in content[header_start:header_end].splitlines()]
    interesting = [
        line for line in lines if line.startswith(("FILE_DESCRIPTION", "FILE_NAME", "FILE_SCHEMA"))
    ]
    return "\n".join(interesting)


def _step_entity_counts(content: str) -> dict[str, int]:
    counts: dict[str, int] = {}
    for line in content.splitlines():
        line = line.strip()
        if not line.startswith("#") or "=" not in line or "(" not in line:
            continue
        entity_name = line.split("=", 1)[1].split("(", 1)[0].strip().upper()
        if not entity_name:
            continue
        counts[entity_name] = counts.get(entity_name, 0) + 1
    return counts


def _parse_xls(content: bytes) -> ParsedDocument:
    """Parse legacy .xls binary Excel workbooks via Rust calamine or xlrd fallback."""
    try:
        import aidocs_fastcore

        text, page_count, sheets = aidocs_fastcore.read_spreadsheet_preview(content, None, 2000)
        return ParsedDocument(
            text=text,
            parser_name="xls_rs",
            page_count=page_count,
            meta={"sheets": sheets},
        )
    except Exception:  # noqa: BLE001 — fall back to xlrd
        pass
    try:
        import xlrd

        wb = xlrd.open_workbook(file_contents=content)
        parts: list[str] = []
        for sheet in wb.sheets():
            rows_txt: list[str] = []
            for r in range(sheet.nrows):
                vals = [str(sheet.cell_value(r, c)).strip() for c in range(sheet.ncols)]
                if any(vals):
                    rows_txt.append(" | ".join(vals))
            if rows_txt:
                parts.append(f"=== Лист: {sheet.name} ===\n" + "\n".join(rows_txt))
        return ParsedDocument(text="\n\n".join(parts), parser_name="xlrd")
    except Exception as exc:
        logger.warning("xls_parse_failed", error=str(exc))
        return ParsedDocument(parser_name="xls_failed")


def _parse_odt(content: bytes) -> ParsedDocument:
    """Parse OpenDocument Text (.odt) natively via zipfile + ElementTree."""
    try:
        import xml.etree.ElementTree as ET
        import zipfile

        with zipfile.ZipFile(io.BytesIO(content)) as zf:
            xml_bytes = zf.read("content.xml")
        root = ET.fromstring(xml_bytes)
        paragraphs: list[str] = []
        for elem in root.iter():
            tag = elem.tag.rsplit("}", 1)[-1]
            if tag in ("p", "h"):
                line = "".join(elem.itertext()).strip()
                if line:
                    paragraphs.append(line)
        return ParsedDocument(text="\n".join(paragraphs), parser_name="odt_xml")
    except Exception as exc:
        logger.warning("odt_parse_failed", error=str(exc))
        return ParsedDocument(parser_name="odt_failed")


def _parse_doc(content: bytes) -> ParsedDocument:
    """Parse legacy Word (.doc) via antiword / catdoc / LibreOffice headless."""
    import shutil
    import subprocess
    import tempfile

    try:
        with tempfile.TemporaryDirectory(prefix="doc_parse_") as tmpdir:
            src = Path(tmpdir) / "input.doc"
            src.write_bytes(content)

            for tool, args in (
                ("antiword", ["antiword", "-m", "UTF-8.txt", str(src)]),
                ("catdoc", ["catdoc", "-d", "utf-8", str(src)]),
            ):
                if shutil.which(tool):
                    proc = subprocess.run(args, capture_output=True, timeout=30)
                    if proc.returncode == 0 and proc.stdout.strip():
                        return ParsedDocument(
                            text=proc.stdout.decode("utf-8", errors="replace").strip(),
                            parser_name=tool,
                        )

            soffice = shutil.which("soffice") or shutil.which("libreoffice")
            if soffice:
                proc = subprocess.run(
                    [
                        soffice,
                        "--headless",
                        "--convert-to",
                        "txt:Text",
                        "--outdir",
                        tmpdir,
                        str(src),
                    ],
                    capture_output=True,
                    timeout=60,
                )
                txt_path = Path(tmpdir) / "input.txt"
                if proc.returncode == 0 and txt_path.exists():
                    return ParsedDocument(
                        text=txt_path.read_text(encoding="utf-8", errors="replace").strip(),
                        parser_name="libreoffice_doc",
                    )
    except Exception as exc:
        logger.warning("doc_parse_failed", error=str(exc))
    return ParsedDocument(parser_name="doc_failed")


def _parse_msg(content: bytes) -> ParsedDocument:
    """Parse Outlook .msg (OLE2) natively via olefile."""
    try:
        import olefile

        with olefile.OleFileIO(io.BytesIO(content)) as ole:

            def _read_stream(prefix: str) -> str:
                # 001F = UTF-16LE Unicode, 001E = ANSI/CP1251
                for suffix, enc in (("001F", "utf-16-le"), ("001E", "cp1251")):
                    name = f"__substg1.0_{prefix}{suffix}"
                    if ole.exists(name):
                        raw = ole.openstream(name).read()
                        return raw.decode(enc, errors="replace").replace("\x00", "").strip()
                return ""

            subject = _read_stream("0037")
            sender = _read_stream("0C1A") or _read_stream("0C1F")
            to = _read_stream("0E04")
            body = _read_stream("1000")
            parts: list[str] = []
            if subject:
                parts.append(f"Тема: {subject}")
            if sender:
                parts.append(f"От: {sender}")
            if to:
                parts.append(f"Кому: {to}")
            if body:
                parts.append(body)
            return ParsedDocument(
                text="\n\n".join(parts).strip(),
                parser_name="olefile_msg",
                meta={"subject": subject, "sender": sender, "to": to},
            )
    except Exception as exc:
        logger.warning("msg_parse_failed", error=str(exc))
        return ParsedDocument(parser_name="msg_failed")


def _parse_via_universal_reader(
    content: bytes,
    filename: str | None,
    mime_type: str | None,
) -> ParsedDocument | None:
    """Delegate extended engineering/office/archive/CNC formats to universal_file_reader."""
    try:
        from app.ai.universal_file_reader import extract_universal_document_text

        result = extract_universal_document_text(
            content,
            file_name=filename or "",
            mime_type=mime_type,
        )
        if result is not None and result.text.strip():
            return ParsedDocument(
                text=result.text,
                parser_name=result.source,
                page_count=result.pages_total,
                meta=dict(result.metadata or {}),
            )
    except Exception as exc:
        logger.warning("universal_reader_delegate_failed", filename=filename, error=str(exc))
    return None


def _parse_ods(content: bytes) -> ParsedDocument:
    """Parse OpenDocument Spreadsheet (.ods) via Rust calamine or native XML fallback."""
    try:
        import aidocs_fastcore

        text, page_count, sheets = aidocs_fastcore.read_spreadsheet_preview(content, None, 3000)
        if text and text.strip():
            return ParsedDocument(
                text=text,
                parser_name="ods_rs",
                page_count=page_count,
                meta={"sheets": sheets},
            )
    except Exception as exc:
        logger.debug("ods_rs_fallback", error=str(exc))

    try:
        import xml.etree.ElementTree as ET
        import zipfile

        with zipfile.ZipFile(io.BytesIO(content)) as zf:
            xml_bytes = zf.read("content.xml")
        root = ET.fromstring(xml_bytes)
        sections: list[str] = []
        sheet_names: list[str] = []
        for elem in root.iter():
            tag = elem.tag.rsplit("}", 1)[-1]
            if tag != "table":
                continue
            sheet_name = next(
                (v for k, v in elem.attrib.items() if k.endswith("}name") or k == "name"),
                f"Sheet{len(sheet_names) + 1}",
            )
            sheet_names.append(sheet_name)
            rows_txt: list[str] = [f"[Sheet: {sheet_name}]"]
            for row in elem:
                if row.tag.rsplit("}", 1)[-1] != "table-row":
                    continue
                vals: list[str] = []
                for cell in row:
                    ctag = cell.tag.rsplit("}", 1)[-1]
                    if ctag not in ("table-cell", "covered-table-cell"):
                        continue
                    rep_str = next(
                        (
                            v
                            for k, v in cell.attrib.items()
                            if k.endswith("}number-columns-repeated")
                        ),
                        "1",
                    )
                    try:
                        rep = min(int(rep_str), 32)
                    except ValueError:
                        rep = 1
                    cell_text = " ".join(
                        "".join(p.itertext()).strip()
                        for p in cell
                        if p.tag.rsplit("}", 1)[-1] == "p"
                    ).strip()
                    if cell_text:
                        vals.extend([cell_text] * rep)
                    elif rep <= 8:
                        vals.extend([""] * rep)
                while vals and not vals[-1]:
                    vals.pop()
                if any(vals):
                    rows_txt.append(" | ".join(vals))
                if len(rows_txt) >= 3000:
                    break
            if len(rows_txt) > 1:
                sections.append("\n".join(rows_txt))
        return ParsedDocument(
            text="\n\n".join(sections),
            parser_name="ods_xml",
            page_count=len(sheet_names) or None,
            meta={"sheets": sheet_names},
        )
    except Exception as exc:
        logger.warning("ods_parse_failed", error=str(exc))
        return ParsedDocument(parser_name="ods_failed")


def _parse_odp(content: bytes) -> ParsedDocument:
    """Parse OpenDocument Presentation (.odp) via zipfile + content.xml."""
    try:
        import xml.etree.ElementTree as ET
        import zipfile

        with zipfile.ZipFile(io.BytesIO(content)) as zf:
            xml_bytes = zf.read("content.xml")
        root = ET.fromstring(xml_bytes)
        slides: list[str] = []
        slide_idx = 0
        for elem in root.iter():
            tag = elem.tag.rsplit("}", 1)[-1]
            if tag == "page":
                slide_idx += 1
                lines: list[str] = []
                for sub in elem.iter():
                    if sub.tag.rsplit("}", 1)[-1] in ("p", "h"):
                        txt = "".join(sub.itertext()).strip()
                        if txt:
                            lines.append(txt)
                if lines:
                    slides.append(f"[Слайд {slide_idx}]\n" + "\n".join(lines))
        if not slides:
            fallback = [
                "".join(e.itertext()).strip()
                for e in root.iter()
                if e.tag.rsplit("}", 1)[-1] in ("p", "h") and "".join(e.itertext()).strip()
            ]
            return ParsedDocument(text="\n".join(fallback), parser_name="odp_xml")
        return ParsedDocument(
            text="\n\n".join(slides),
            parser_name="odp_xml",
            page_count=slide_idx or None,
        )
    except Exception as exc:
        logger.warning("odp_parse_failed", error=str(exc))
        return ParsedDocument(parser_name="odp_failed")


def _parse_rtf(content: bytes) -> ParsedDocument:
    """Deterministic RTF text extractor with CP1251 hex escapes and Unicode \\uN support."""
    import re as _re

    try:
        raw = content.decode("latin-1", errors="ignore")
        cpg_match = _re.search(r"\\ansicpg(\d+)", raw[:2000])
        codepage = f"cp{cpg_match.group(1)}" if cpg_match else "cp1251"
        uc_skip = 1

        skip_destinations = {
            "fonttbl",
            "colortbl",
            "stylesheet",
            "info",
            "pict",
            "object",
            "header",
            "footer",
            "themedata",
            "colorschememapping",
            "datastore",
            "latentstyles",
            "xmlnstbl",
            "listtable",
            "listoverridetable",
            "rsidtbl",
        }
        out: list[str] = []
        hex_buf = bytearray()
        stack: list[tuple[int, bool]] = []
        ignorable = False
        i = 0
        n = len(raw)

        def _flush_hex() -> None:
            if hex_buf:
                try:
                    out.append(hex_buf.decode(codepage, errors="replace"))
                except LookupError:
                    out.append(hex_buf.decode("cp1251", errors="replace"))
                hex_buf.clear()

        while i < n:
            ch = raw[i]
            if ch == "{":
                _flush_hex()
                stack.append((uc_skip, ignorable))
                i += 1
            elif ch == "}":
                _flush_hex()
                if stack:
                    uc_skip, ignorable = stack.pop()
                i += 1
            elif ch in ("\r", "\n"):
                i += 1
            elif ch == "\\":
                i += 1
                if i >= n:
                    break
                nxt = raw[i]
                if nxt == "'":
                    if i + 2 < n:
                        try:
                            bval = int(raw[i + 1 : i + 3], 16)
                            if not ignorable:
                                hex_buf.append(bval)
                        except ValueError:
                            pass
                        i += 3
                    else:
                        i += 1
                elif nxt == "*":
                    _flush_hex()
                    ignorable = True
                    i += 1
                elif nxt in ("\\", "{", "}"):
                    _flush_hex()
                    if not ignorable:
                        out.append(nxt)
                    i += 1
                elif nxt == "~":
                    _flush_hex()
                    if not ignorable:
                        out.append(" ")
                    i += 1
                elif nxt in ("-", "_"):
                    _flush_hex()
                    if not ignorable:
                        out.append("-")
                    i += 1
                elif nxt.isalpha():
                    _flush_hex()
                    j = i
                    while j < n and raw[j].isalpha():
                        j += 1
                    word = raw[i:j]
                    k = j
                    if k < n and raw[k] == "-":
                        k += 1
                    while k < n and raw[k].isdigit():
                        k += 1
                    param = raw[j:k]
                    i = k + 1 if k < n and raw[k] == " " else k
                    if word in skip_destinations:
                        ignorable = True
                    elif word == "uc" and param:
                        try:
                            uc_skip = max(0, int(param))
                        except ValueError:
                            pass
                    elif not ignorable:
                        if word in ("par", "line", "row"):
                            out.append("\n")
                        elif word in ("tab", "cell"):
                            out.append(" | ")
                        elif word == "u" and param:
                            try:
                                code = int(param)
                                if code < 0:
                                    code += 65536
                                out.append(chr(code))
                            except (ValueError, OverflowError):
                                pass
                            # Skip fallback replacement characters after \uN.
                            skipped = 0
                            while skipped < uc_skip and i < n:
                                if raw[i] == "\\" and i + 3 < n and raw[i + 1] == "'":
                                    i += 4
                                else:
                                    i += 1
                                skipped += 1
                else:
                    i += 1
            else:
                _flush_hex()
                if not ignorable:
                    out.append(ch)
                i += 1

        _flush_hex()
        text = _re.sub(r"\n{3,}", "\n\n", "".join(out)).strip()
        if text:
            return ParsedDocument(text=text, parser_name="rtf")
    except Exception as exc:
        logger.warning("rtf_parse_failed", error=str(exc))
    return ParsedDocument(parser_name="rtf_failed")


def _parse_ppt(content: bytes) -> ParsedDocument:
    """Parse legacy PowerPoint (.ppt) via LibreOffice headless or OLE2 text atoms."""
    import shutil
    import struct
    import subprocess
    import tempfile

    try:
        soffice = shutil.which("soffice") or shutil.which("libreoffice")
        if soffice:
            with tempfile.TemporaryDirectory(prefix="ppt_parse_") as tmpdir:
                src = Path(tmpdir) / "input.ppt"
                src.write_bytes(content)
                proc = subprocess.run(
                    [
                        soffice,
                        "--headless",
                        "--convert-to",
                        "txt:Text",
                        "--outdir",
                        tmpdir,
                        str(src),
                    ],
                    capture_output=True,
                    timeout=60,
                )
                txt_path = Path(tmpdir) / "input.txt"
                if proc.returncode == 0 and txt_path.exists():
                    txt = txt_path.read_text(encoding="utf-8", errors="replace").strip()
                    if txt:
                        return ParsedDocument(text=txt, parser_name="libreoffice_ppt")
    except Exception as exc:
        logger.debug("ppt_libreoffice_failed", error=str(exc))

    try:
        import olefile

        with olefile.OleFileIO(io.BytesIO(content)) as ole:
            if ole.exists("PowerPoint Document"):
                stream = ole.openstream("PowerPoint Document").read()
                chunks: list[str] = []
                pos = 0
                slen = len(stream)
                while pos + 8 <= slen:
                    ver_inst, rec_type, rec_len = struct.unpack_from("<HHI", stream, pos)
                    pos += 8
                    if rec_len > slen - pos:
                        break
                    if rec_type == 0x0FA0:  # TextCharsAtom (UTF-16LE)
                        txt = (
                            stream[pos : pos + rec_len].decode("utf-16-le", errors="ignore").strip()
                        )
                        if txt:
                            chunks.append(txt)
                    elif rec_type == 0x0FA8:  # TextBytesAtom (Latin-1/CP1251)
                        txt = stream[pos : pos + rec_len].decode("cp1251", errors="ignore").strip()
                        if txt:
                            chunks.append(txt)
                    if (ver_inst & 0x000F) != 0x000F:
                        pos += rec_len
                if chunks:
                    return ParsedDocument(text="\n".join(chunks), parser_name="olefile_ppt")
    except Exception as exc:
        logger.warning("ppt_parse_failed", error=str(exc))
    return ParsedDocument(parser_name="ppt_failed")


def _parse_parquet(content: bytes) -> ParsedDocument:
    """Parse Apache Parquet (.parquet) schema and preview rows via pyarrow when available."""
    try:
        import pyarrow.parquet as pq

        pf = pq.ParquetFile(io.BytesIO(content))
        schema_names = list(pf.schema_arrow.names)
        num_rows = pf.metadata.num_rows if pf.metadata else 0
        lines = [
            f"Parquet таблица ({num_rows} строк, {len(schema_names)} колонок): {', '.join(schema_names)}"
        ]
        if num_rows > 0:
            batch = next(pf.iter_batches(batch_size=50), None)
            if batch is not None:
                rows = batch.to_pylist()
                lines.append(" | ".join(schema_names))
                for row in rows[:50]:
                    lines.append(" | ".join(str(row.get(col, "")) for col in schema_names))
        return ParsedDocument(
            text="\n".join(lines),
            parser_name="parquet",
            meta={"rows": num_rows, "columns": schema_names},
        )
    except Exception as exc:
        logger.debug("parquet_pyarrow_unavailable", error=str(exc))
    if content[:4] == b"PAR1" and content[-4:] == b"PAR1":
        return ParsedDocument(
            text=f"Apache Parquet файл ({len(content)} байт). Для полного анализа используйте workbench.run_python.",
            parser_name="parquet_header",
        )
    return ParsedDocument(parser_name="parquet_failed")


def _parse_brep(content: bytes) -> ParsedDocument:
    """Extract OpenCascade ASCII B-Rep (.brep/.brp) header and topology summary."""
    text_content = _safe_decode(content)
    lines = text_content.splitlines()
    header = lines[0].strip() if lines else ""
    if "DBRep_DrawableShape" not in header and "CASCADE Topology" not in text_content[:500]:
        return ParsedDocument(
            text=f"OpenCascade B-Rep файл ({len(content)} байт).",
            parser_name="brep_stub",
        )
    counts = {
        "vertices": sum(1 for ln in lines if ln.startswith("Ve ")),
        "edges": sum(1 for ln in lines if ln.startswith("Ed ")),
        "faces": sum(1 for ln in lines if ln.startswith("Fa ")),
        "solids": sum(1 for ln in lines if ln.startswith("So ")),
    }
    summary = (
        f"OpenCascade B-Rep 3D-модель ({header})\n"
        f"Топология: тел={counts['solids']}, граней={counts['faces']}, "
        f"рёбер={counts['edges']}, вершин={counts['vertices']}."
    )
    return ParsedDocument(text=summary, parser_name="brep", meta=counts)


def _parse_fcstd(content: bytes) -> ParsedDocument:
    """Extract FreeCAD (.fcstd) Document.xml object tree and labels."""
    try:
        import xml.etree.ElementTree as ET
        import zipfile

        with zipfile.ZipFile(io.BytesIO(content)) as zf:
            xml_bytes = zf.read("Document.xml")
        root = ET.fromstring(xml_bytes)
        objects: list[str] = []
        for obj in root.findall(".//Objects/Object"):
            otype = obj.attrib.get("type", "")
            oname = obj.attrib.get("name", "")
            if oname:
                objects.append(f"- {oname} ({otype})")
        labels: list[str] = []
        for prop in root.findall(".//Property[@name='Label']/String"):
            val = prop.attrib.get("value", "").strip()
            if val:
                labels.append(val)
        parts = [f"FreeCAD проект (.fcstd), объектов: {len(objects)}"]
        if labels:
            parts.append("Наименования деталей/узлов: " + ", ".join(dict.fromkeys(labels))[:500])
        if objects:
            parts.append("\n".join(objects[:60]))
        return ParsedDocument(
            text="\n".join(parts),
            parser_name="fcstd",
            meta={"object_count": len(objects), "labels": labels[:60]},
        )
    except Exception as exc:
        logger.warning("fcstd_parse_failed", error=str(exc))
        return ParsedDocument(parser_name="fcstd_failed")


def _parse_3d_mesh(content: bytes, ext: str) -> ParsedDocument:
    """Extract metadata summary from 3D mesh formats (.glb, .gltf, .obj, .ply)."""
    import struct

    try:
        if ext == ".glb" and len(content) >= 20 and content[:4] == b"glTF":
            _magic, version, _total_len = struct.unpack_from("<4sII", content, 0)
            chunk_len, chunk_type = struct.unpack_from("<I4s", content, 12)
            if chunk_type == b"JSON" and 20 + chunk_len <= len(content):
                gltf = json.loads(content[20 : 20 + chunk_len].decode("utf-8", errors="replace"))
                return _summarize_gltf_dict(gltf, f"glTF Binary v{version}")
        if ext == ".gltf":
            gltf = json.loads(_safe_decode(content))
            return _summarize_gltf_dict(gltf, "glTF JSON")
        if ext == ".obj":
            lines = _safe_decode(content).splitlines()
            v_cnt = sum(1 for ln in lines if ln.startswith("v "))
            f_cnt = sum(1 for ln in lines if ln.startswith("f "))
            objs = [ln[2:].strip() for ln in lines if ln.startswith(("o ", "g "))][:30]
            txt = f"Wavefront OBJ 3D-сетка: вершин={v_cnt}, граней={f_cnt}."
            if objs:
                txt += "\nОбъекты: " + ", ".join(objs)
            return ParsedDocument(
                text=txt,
                parser_name="obj_mesh",
                meta={"vertices": v_cnt, "faces": f_cnt, "objects": objs},
            )
        if ext == ".ply":
            head = content[:4096].decode("ascii", errors="ignore")
            header_end = head.find("end_header")
            header_txt = head[:header_end] if header_end != -1 else head
            return ParsedDocument(
                text=f"PLY 3D-сетка ({len(content)} байт):\n{header_txt.strip()}",
                parser_name="ply_mesh",
            )
    except Exception as exc:
        logger.warning("mesh_3d_parse_failed", ext=ext, error=str(exc))
    return ParsedDocument(
        text=f"3D-файл {ext} ({len(content)} байт).",
        parser_name=f"mesh_{ext.lstrip('.')}",
    )


def _summarize_gltf_dict(gltf: dict, label: str) -> ParsedDocument:
    meshes = [m.get("name") or f"mesh_{i}" for i, m in enumerate(gltf.get("meshes") or [])]
    nodes = [nd.get("name") for nd in (gltf.get("nodes") or []) if nd.get("name")]
    materials = [m.get("name") for m in (gltf.get("materials") or []) if m.get("name")]
    parts = [
        f"{label} 3D-модель: мешей={len(meshes)}, узлов={len(gltf.get('nodes') or [])}, материалов={len(gltf.get('materials') or [])}"
    ]
    if nodes:
        parts.append("Узлы: " + ", ".join(nodes[:40]))
    if materials:
        parts.append("Материалы: " + ", ".join(materials[:20]))
    return ParsedDocument(
        text="\n".join(parts),
        parser_name="gltf",
        meta={"meshes": len(meshes), "nodes": nodes[:40], "materials": materials[:20]},
    )
