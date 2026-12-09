"""Domain generators for downloadable office and engineering files.

Produces clean, properly formatted bytes for ``.docx``, ``.xlsx``, ``.pdf``,
``.csv``, ``.md``, ``.txt``, ``.json``, ``.dxf``, and ``.nc`` files without
importing anything from ``app.api`` or ``app.tasks``.
"""

from __future__ import annotations

import csv
import io
import json
import mimetypes
import re
from pathlib import Path
from typing import Any

_SUPPORTED_FORMATS = frozenset({"docx", "xlsx", "pdf", "md", "csv", "txt", "json", "dxf", "nc"})
_SAFE_FILENAME_RE = re.compile(r"[^\wА-Яа-яЁё.\- ]+", re.UNICODE)


def sanitize_filename(name: str, fmt: str) -> str:
    """Return a flat, safe filename ending with ``.<fmt>``."""
    base = Path((name or "document").replace("\\", "/")).name
    clean = _SAFE_FILENAME_RE.sub("_", base).strip(" .")
    while ".." in clean:
        clean = clean.replace("..", "_")
    if not clean:
        clean = "document"
    ext = f".{fmt.lower()}"
    if not clean.lower().endswith(ext):
        clean = f"{clean}{ext}"
    return clean[:180]


def infer_format(file_name: str, explicit_format: str | None) -> str:
    if explicit_format:
        fmt = explicit_format.lower().lstrip(".")
        if fmt in _SUPPORTED_FORMATS:
            return fmt
        raise ValueError(f"Unsupported file format: {explicit_format}")
    ext = Path(file_name or "").suffix.lower().lstrip(".")
    if ext in _SUPPORTED_FORMATS:
        return ext
    return "md"


def _mime_for_format(fmt: str) -> str:
    explicit = {
        "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "pdf": "application/pdf",
        "md": "text/markdown; charset=utf-8",
        "csv": "text/csv; charset=utf-8",
        "txt": "text/plain; charset=utf-8",
        "json": "application/json; charset=utf-8",
        "dxf": "application/dxf",
        "nc": "text/plain; charset=utf-8",
    }
    return explicit.get(fmt) or mimetypes.guess_type(f"file.{fmt}")[0] or "application/octet-stream"


def _build_docx_stdlib(title: str, content: str, sections: list[dict[str, Any]]) -> bytes:
    """Zero-dependency valid OOXML (.docx) generator using stdlib zipfile + XML."""
    import zipfile
    from xml.sax.saxutils import escape

    w_ns = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    body_parts: list[str] = []

    def _p(text: str, *, bold: bool = False, size_half_pt: int | None = None) -> str:
        rpr = []
        if bold:
            rpr.append("<w:b/>")
        if size_half_pt:
            rpr.append(f'<w:sz w:val="{size_half_pt}"/>')
        rpr_xml = f"<w:rPr>{''.join(rpr)}</w:rPr>" if rpr else ""
        return f'<w:p><w:r>{rpr_xml}<w:t xml:space="preserve">{escape(text)}</w:t></w:r></w:p>'

    if title:
        body_parts.append(_p(title, bold=True, size_half_pt=32))
    if content:
        for block in content.split("\n\n"):
            if block.strip():
                body_parts.append(_p(block.strip()))
    for sec in sections:
        if not isinstance(sec, dict):
            continue
        heading = str(sec.get("heading") or sec.get("title") or "").strip()
        if heading:
            body_parts.append(_p(heading, bold=True, size_half_pt=26))
        for para in sec.get("paragraphs") or []:
            if str(para).strip():
                body_parts.append(_p(str(para).strip()))
        for bullet in sec.get("bullets") or []:
            if str(bullet).strip():
                body_parts.append(_p(f"• {str(bullet).strip()}"))
        tables = list(sec.get("tables") or [])
        if isinstance(sec.get("table"), dict):
            tables.insert(0, sec["table"])
        for tbl in tables:
            if not isinstance(tbl, dict):
                continue
            columns = [str(c) for c in (tbl.get("columns") or [])]
            rows = tbl.get("rows") or []
            if not columns and rows and isinstance(rows[0], dict):
                columns = [str(k) for k in rows[0].keys()]
            if not columns:
                continue
            tr_xml = [
                "<w:tr>" + "".join(f"<w:tc>{_p(c, bold=True)}</w:tc>" for c in columns) + "</w:tr>"
            ]
            for row in rows:
                vals = (
                    [row.get(c, "") for c in columns]
                    if isinstance(row, dict)
                    else list(row)
                    if isinstance(row, (list, tuple))
                    else [row]
                )
                cells = [
                    f"<w:tc>{_p('' if (vals[i] if i < len(vals) else '') is None else str(vals[i] if i < len(vals) else ''))}</w:tc>"
                    for i in range(len(columns))
                ]
                tr_xml.append("<w:tr>" + "".join(cells) + "</w:tr>")
            body_parts.append(
                "<w:tbl><w:tblPr><w:tblBorders>"
                '<w:top w:val="single" w:sz="4" w:color="94A3B8"/>'
                '<w:bottom w:val="single" w:sz="4" w:color="94A3B8"/>'
                '<w:left w:val="single" w:sz="4" w:color="94A3B8"/>'
                '<w:right w:val="single" w:sz="4" w:color="94A3B8"/>'
                '<w:insideH w:val="single" w:sz="4" w:color="CBD5E1"/>'
                '<w:insideV w:val="single" w:sz="4" w:color="CBD5E1"/>'
                "</w:tblBorders></w:tblPr>" + "".join(tr_xml) + "</w:tbl>"
            )

    doc_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<w:document xmlns:w="{w_ns}"><w:body>{"".join(body_parts)}<w:sectPr/></w:body></w:document>'
    )
    content_types = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/word/document.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
        "</Types>"
    )
    rels_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
        'Target="word/document.xml"/>'
        "</Relationships>"
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types.encode("utf-8"))
        zf.writestr("_rels/.rels", rels_xml.encode("utf-8"))
        zf.writestr("word/document.xml", doc_xml.encode("utf-8"))
    return buf.getvalue()


def _build_docx(title: str, content: str, sections: list[dict[str, Any]]) -> bytes:
    try:
        from docx import Document as DocxDocument
        from docx.shared import Pt
    except ImportError:
        return _build_docx_stdlib(title, content, sections)

    doc = DocxDocument()
    style = doc.styles["Normal"]
    style.font.name = "DejaVu Sans"
    style.font.size = Pt(10.5)

    if title:
        doc.add_heading(title, level=1)
    if content:
        for block in content.split("\n\n"):
            text = block.strip()
            if text:
                doc.add_paragraph(text)

    for sec in sections:
        if not isinstance(sec, dict):
            continue
        heading = str(sec.get("heading") or sec.get("title") or "").strip()
        if heading:
            level = int(sec.get("level") or 2)
            doc.add_heading(heading, level=max(1, min(level, 4)))
        for para in sec.get("paragraphs") or []:
            if str(para).strip():
                doc.add_paragraph(str(para).strip())
        for bullet in sec.get("bullets") or []:
            if str(bullet).strip():
                doc.add_paragraph(str(bullet).strip(), style="List Bullet")
        table_spec = sec.get("table")
        tables = list(sec.get("tables") or [])
        if isinstance(table_spec, dict):
            tables.insert(0, table_spec)
        for tbl in tables:
            if not isinstance(tbl, dict):
                continue
            columns = [str(c) for c in (tbl.get("columns") or [])]
            rows = tbl.get("rows") or []
            if not columns and rows and isinstance(rows[0], dict):
                columns = [str(k) for k in rows[0].keys()]
            if not columns:
                continue
            word_table = doc.add_table(rows=1, cols=len(columns))
            word_table.style = "Table Grid"
            hdr_cells = word_table.rows[0].cells
            for idx, col in enumerate(columns):
                hdr_cells[idx].text = col
                for p in hdr_cells[idx].paragraphs:
                    for run in p.runs:
                        run.bold = True
            for row in rows:
                row_cells = word_table.add_row().cells
                if isinstance(row, dict):
                    vals = [row.get(c, "") for c in columns]
                elif isinstance(row, (list, tuple)):
                    vals = list(row)
                else:
                    vals = [row]
                for idx in range(len(columns)):
                    val = vals[idx] if idx < len(vals) else ""
                    row_cells[idx].text = "" if val is None else str(val)

    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def _build_xlsx(
    title: str,
    content: str,
    sections: list[dict[str, Any]],
    sheets: list[dict[str, Any]],
) -> bytes:
    import openpyxl
    from openpyxl.styles import Alignment, Font, PatternFill

    wb = openpyxl.Workbook()
    default_ws = wb.active

    normalized_sheets: list[dict[str, Any]] = []
    for sh in sheets:
        if isinstance(sh, dict):
            normalized_sheets.append(sh)

    if not normalized_sheets:
        # Derive sheets from section tables or plain content
        for idx, sec in enumerate(sections, start=1):
            if not isinstance(sec, dict):
                continue
            tbl = sec.get("table")
            if isinstance(tbl, dict):
                normalized_sheets.append(
                    {
                        "name": str(sec.get("heading") or f"Лист {idx}")[:31],
                        "columns": tbl.get("columns") or [],
                        "rows": tbl.get("rows") or [],
                    }
                )
        if not normalized_sheets:
            lines = [[line] for line in (content or title or "Пустой документ").splitlines()]
            normalized_sheets.append(
                {
                    "name": (title or "Данные")[:31],
                    "columns": [title or "Содержимое"],
                    "rows": lines,
                }
            )

    # Fast path: build styled .xlsx via Rust rust_xlsxwriter (GIL released).
    try:
        import aidocs_fastcore

        rs_specs = [
            {
                "name": str(spec.get("name") or f"Лист {idx + 1}"),
                "columns": [str(c) for c in (spec.get("columns") or [])],
                "rows": spec.get("rows") or [],
            }
            for idx, spec in enumerate(normalized_sheets)
        ]
        return bytes(aidocs_fastcore.build_xlsx_bytes(json.dumps(rs_specs, default=str)))
    except Exception:  # noqa: BLE001 — fall back to openpyxl when native core unavailable
        pass

    header_font = Font(bold=True, color="FFFFFF")
    header_fill = PatternFill(start_color="1E3A5F", end_color="1E3A5F", fill_type="solid")

    for s_idx, spec in enumerate(normalized_sheets):
        raw_name = str(spec.get("name") or f"Лист {s_idx + 1}").strip()
        safe_sheet_name = re.sub(r"[:\\/?*\[\]]", "_", raw_name)[:31] or f"Sheet{s_idx + 1}"
        ws = default_ws if s_idx == 0 else wb.create_sheet(title=safe_sheet_name)
        if s_idx == 0:
            ws.title = safe_sheet_name

        columns = [str(c) for c in (spec.get("columns") or [])]
        rows = spec.get("rows") or []
        if not columns and rows and isinstance(rows[0], dict):
            columns = [str(k) for k in rows[0].keys()]

        col_widths: dict[int, int] = {}
        start_row = 1
        if columns:
            for c_idx, col_name in enumerate(columns, start=1):
                cell = ws.cell(row=1, column=c_idx, value=col_name)
                cell.font = header_font
                cell.fill = header_fill
                cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
                col_widths[c_idx] = max(12, min(len(col_name) + 4, 48))
            ws.freeze_panes = "A2"
            start_row = 2

        for r_offset, row in enumerate(rows):
            r_num = start_row + r_offset
            if isinstance(row, dict):
                vals = [row.get(c, "") for c in columns]
            elif isinstance(row, (list, tuple)):
                vals = list(row)
            else:
                vals = [row]
            for c_idx, val in enumerate(vals, start=1):
                cell = ws.cell(row=r_num, column=c_idx, value=val)
                cell.alignment = Alignment(vertical="top", wrap_text=True)
                text_len = len(str(val or ""))
                col_widths[c_idx] = max(col_widths.get(c_idx, 10), min(text_len + 3, 55))

        for c_idx, width in col_widths.items():
            col_letter = openpyxl.utils.get_column_letter(c_idx)
            ws.column_dimensions[col_letter].width = width

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _register_cyrillic_font() -> tuple[str, str]:
    """Register DejaVu Sans TTF for Cyrillic & engineering symbols (Ø, ±, Ra) in PDF."""
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont

    candidates = [
        (
            "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        ),
        (
            "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
            "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
        ),
    ]
    for regular, bold in candidates:
        if Path(regular).exists():
            if "AIWSans" not in pdfmetrics.getRegisteredFontNames():
                pdfmetrics.registerFont(TTFont("AIWSans", regular))
            bold_name = "AIWSans"
            if Path(bold).exists():
                if "AIWSans-Bold" not in pdfmetrics.getRegisteredFontNames():
                    pdfmetrics.registerFont(TTFont("AIWSans-Bold", bold))
                bold_name = "AIWSans-Bold"
            return "AIWSans", bold_name
    return "Helvetica", "Helvetica-Bold"


def _build_pdf_pymupdf(title: str, content: str, sections: list[dict[str, Any]]) -> bytes:
    """Render clean Cyrillic + table PDF via PyMuPDF (fitz) Story without reportlab."""
    from html import escape

    import fitz

    html_parts: list[str] = [
        "<style>"
        "body { font-family: sans-serif; font-size: 10pt; line-height: 1.4; color: #0f172a; }"
        "h1 { font-size: 15pt; margin-bottom: 8pt; color: #1e3a5f; }"
        "h2 { font-size: 12pt; margin-top: 10pt; margin-bottom: 4pt; color: #1e3a5f; }"
        "p { margin: 4pt 0; }"
        "ul { margin: 4pt 0 6pt 14pt; }"
        "table { width: 100%; border-collapse: collapse; margin: 6pt 0 10pt 0; font-size: 9pt; }"
        "th { background: #1e3a5f; color: #ffffff; text-align: left; padding: 4pt 6pt; border: 0.5pt solid #cbd5e1; }"
        "td { padding: 4pt 6pt; border: 0.5pt solid #cbd5e1; vertical-align: top; }"
        "</style>"
    ]
    if title:
        html_parts.append(f"<h1>{escape(title)}</h1>")
    if content:
        for block in content.split("\n\n"):
            if block.strip():
                html_parts.append(f"<p>{escape(block.strip()).replace(chr(10), '<br/>')}</p>")
    for sec in sections:
        if not isinstance(sec, dict):
            continue
        heading = str(sec.get("heading") or sec.get("title") or "").strip()
        if heading:
            html_parts.append(f"<h2>{escape(heading)}</h2>")
        for para in sec.get("paragraphs") or []:
            if str(para).strip():
                html_parts.append(f"<p>{escape(str(para).strip()).replace(chr(10), '<br/>')}</p>")
        bullets = [str(b).strip() for b in (sec.get("bullets") or []) if str(b).strip()]
        if bullets:
            html_parts.append("<ul>" + "".join(f"<li>{escape(b)}</li>" for b in bullets) + "</ul>")
        tables = list(sec.get("tables") or [])
        if isinstance(sec.get("table"), dict):
            tables.insert(0, sec["table"])
        for tbl in tables:
            if not isinstance(tbl, dict):
                continue
            columns = [str(c) for c in (tbl.get("columns") or [])]
            rows = tbl.get("rows") or []
            if not columns and rows and isinstance(rows[0], dict):
                columns = [str(k) for k in rows[0].keys()]
            if not columns:
                continue
            thead = "<tr>" + "".join(f"<th>{escape(c)}</th>" for c in columns) + "</tr>"
            tbody_rows = []
            for row in rows:
                vals = (
                    [row.get(c, "") for c in columns]
                    if isinstance(row, dict)
                    else list(row)
                    if isinstance(row, (list, tuple))
                    else [row]
                )
                tds = [
                    f"<td>{escape('' if (vals[i] if i < len(vals) else '') is None else str(vals[i] if i < len(vals) else ''))}</td>"
                    for i in range(len(columns))
                ]
                tbody_rows.append("<tr>" + "".join(tds) + "</tr>")
            html_parts.append(
                f"<table><thead>{thead}</thead><tbody>{''.join(tbody_rows)}</tbody></table>"
            )

    story = fitz.Story(html="".join(html_parts))
    writer_buf = io.BytesIO()
    mediabox = fitz.paper_rect("a4")
    where = mediabox + (36, 36, -36, -36)
    writer = fitz.DocumentWriter(writer_buf)
    more = True
    while more:
        dev = writer.begin_page(mediabox)
        more, _ = story.place(where)
        story.draw(dev)
        writer.end_page()
    writer.close()
    return writer_buf.getvalue()


def _build_pdf(title: str, content: str, sections: list[dict[str, Any]]) -> bytes:
    from xml.sax.saxutils import escape

    try:
        from reportlab.lib import colors
        from reportlab.lib.pagesizes import A4
        from reportlab.lib.styles import ParagraphStyle
        from reportlab.lib.units import mm
        from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle
    except ImportError:
        return _build_pdf_pymupdf(title, content, sections)

    font_reg, font_bold = _register_cyrillic_font()
    buf = io.BytesIO()
    doc = SimpleDocTemplate(
        buf,
        pagesize=A4,
        leftMargin=16 * mm,
        rightMargin=16 * mm,
        topMargin=16 * mm,
        bottomMargin=16 * mm,
    )
    h1 = ParagraphStyle("H1", fontName=font_bold, fontSize=14, leading=18, spaceAfter=8)
    h2 = ParagraphStyle(
        "H2", fontName=font_bold, fontSize=11.5, leading=15, spaceBefore=8, spaceAfter=4
    )
    body = ParagraphStyle("Body", fontName=font_reg, fontSize=9.5, leading=13, spaceAfter=5)
    cell_style = ParagraphStyle("Cell", fontName=font_reg, fontSize=8.5, leading=11)
    cell_bold = ParagraphStyle(
        "CellBold", fontName=font_bold, fontSize=8.5, leading=11, textColor=colors.white
    )

    story: list[Any] = []
    if title:
        story.append(Paragraph(escape(title), h1))
    if content:
        for block in content.split("\n\n"):
            text = block.strip()
            if text:
                story.append(Paragraph(escape(text).replace("\n", "<br/>"), body))

    for sec in sections:
        if not isinstance(sec, dict):
            continue
        heading = str(sec.get("heading") or sec.get("title") or "").strip()
        if heading:
            story.append(Paragraph(escape(heading), h2))
        for para in sec.get("paragraphs") or []:
            if str(para).strip():
                story.append(Paragraph(escape(str(para).strip()).replace("\n", "<br/>"), body))
        for bullet in sec.get("bullets") or []:
            if str(bullet).strip():
                story.append(Paragraph(f"• {escape(str(bullet).strip())}", body))
        tables = list(sec.get("tables") or [])
        if isinstance(sec.get("table"), dict):
            tables.insert(0, sec["table"])
        for tbl in tables:
            if not isinstance(tbl, dict):
                continue
            columns = [str(c) for c in (tbl.get("columns") or [])]
            rows = tbl.get("rows") or []
            if not columns and rows and isinstance(rows[0], dict):
                columns = [str(k) for k in rows[0].keys()]
            if not columns:
                continue
            data_rows = [[Paragraph(escape(c), cell_bold) for c in columns]]
            for row in rows:
                if isinstance(row, dict):
                    vals = [row.get(c, "") for c in columns]
                elif isinstance(row, (list, tuple)):
                    vals = list(row)
                else:
                    vals = [row]
                data_rows.append(
                    [
                        Paragraph(
                            escape(
                                ""
                                if (vals[i] if i < len(vals) else "") is None
                                else str(vals[i] if i < len(vals) else "")
                            ),
                            cell_style,
                        )
                        for i in range(len(columns))
                    ]
                )
            table = Table(data_rows, repeatRows=1)
            table.setStyle(
                TableStyle(
                    [
                        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1E3A5F")),
                        ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#CBD5E1")),
                        ("VALIGN", (0, 0), (-1, -1), "TOP"),
                        (
                            "ROWBACKGROUNDS",
                            (0, 1),
                            (-1, -1),
                            [colors.white, colors.HexColor("#F8FAFC")],
                        ),
                        ("LEFTPADDING", (0, 0), (-1, -1), 5),
                        ("RIGHTPADDING", (0, 0), (-1, -1), 5),
                        ("TOPPADDING", (0, 0), (-1, -1), 4),
                        ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
                    ]
                )
            )
            story.append(table)
            story.append(Spacer(1, 6))

    if not story:
        story.append(Paragraph("Документ", body))
    doc.build(story)
    return buf.getvalue()


def _build_csv(
    content: str,
    sections: list[dict[str, Any]],
    sheets: list[dict[str, Any]],
) -> bytes:
    if content and not sheets and not sections:
        return content.encode("utf-8-sig")
    spec = None
    if sheets and isinstance(sheets[0], dict):
        spec = sheets[0]
    else:
        for sec in sections:
            if isinstance(sec, dict) and isinstance(sec.get("table"), dict):
                spec = sec["table"]
                break
    if not spec:
        return (content or "").encode("utf-8-sig")
    columns = [str(c) for c in (spec.get("columns") or [])]
    rows = spec.get("rows") or []
    if not columns and rows and isinstance(rows[0], dict):
        columns = [str(k) for k in rows[0].keys()]
    buf = io.StringIO()
    writer = csv.writer(buf, delimiter=";")
    if columns:
        writer.writerow(columns)
    for row in rows:
        if isinstance(row, dict):
            writer.writerow([row.get(c, "") for c in columns])
        elif isinstance(row, (list, tuple)):
            writer.writerow(list(row))
        else:
            writer.writerow([row])
    return buf.getvalue().encode("utf-8-sig")


def build_workbench_file(
    *,
    file_name: str,
    fmt: str | None = None,
    title: str = "",
    content: str = "",
    sections: list[dict[str, Any]] | None = None,
    sheets: list[dict[str, Any]] | None = None,
) -> tuple[str, bytes, str]:
    """Generate ``(safe_file_name, raw_bytes, mime_type)`` for the requested format."""
    resolved_fmt = infer_format(file_name, fmt)
    safe_name = sanitize_filename(file_name, resolved_fmt)
    sec_list = list(sections or [])
    sheet_list = list(sheets or [])

    if resolved_fmt == "docx":
        raw = _build_docx(title, content, sec_list)
    elif resolved_fmt == "xlsx":
        raw = _build_xlsx(title, content, sec_list, sheet_list)
    elif resolved_fmt == "pdf":
        raw = _build_pdf(title, content, sec_list)
    elif resolved_fmt == "csv":
        raw = _build_csv(content, sec_list, sheet_list)
    elif resolved_fmt == "json":
        payload = content
        if not payload and (sec_list or sheet_list):
            payload = json.dumps(
                {"title": title, "sections": sec_list, "sheets": sheet_list},
                ensure_ascii=False,
                indent=2,
            )
        raw = payload.encode("utf-8")
    else:
        # md / txt / dxf / nc
        parts: list[str] = []
        if title and resolved_fmt == "md":
            parts.append(f"# {title}")
        if content:
            parts.append(content)
        for sec in sec_list:
            if not isinstance(sec, dict):
                continue
            heading = str(sec.get("heading") or sec.get("title") or "").strip()
            if heading:
                parts.append(f"## {heading}" if resolved_fmt == "md" else heading)
            for para in sec.get("paragraphs") or []:
                if str(para).strip():
                    parts.append(str(para).strip())
            for bullet in sec.get("bullets") or []:
                if str(bullet).strip():
                    parts.append(f"- {str(bullet).strip()}")
        raw = "\n\n".join(parts).encode("utf-8")

    return safe_name, raw, _mime_for_format(resolved_fmt)
