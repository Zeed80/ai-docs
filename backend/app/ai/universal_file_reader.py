"""Universal on-demand document reader for engineering, CAD, office, and archive files.

Allows the agent (via ``documents.read``) to inspect virtually any uploaded file
immediately after attachment without waiting for async OCR or failing with 422
on spreadsheets, Word/PowerPoint documents, DXF/STEP/IFC/STL models, CNC G-code,
archives, emails, or Windows-1251 text files.
"""

from __future__ import annotations

import csv
import email as _stdlib_email
import io
import json
import re
import struct
import tarfile
import zipfile
from dataclasses import dataclass, field
from email import policy as _email_policy
from html.parser import HTMLParser
from pathlib import Path
from typing import Any


@dataclass(slots=True)
class UniversalReadResult:
    text: str
    source: str
    pages_total: int | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


_TEXT_EXTENSIONS = frozenset(
    {
        ".txt",
        ".md",
        ".json",
        ".yaml",
        ".yml",
        ".toml",
        ".ini",
        ".cfg",
        ".xml",
        ".svg",
        ".log",
        ".py",
        ".sql",
        ".tex",
        ".rtf",
    }
)
_CNC_EXTENSIONS = frozenset({".nc", ".gcode", ".mpf", ".tap", ".cnc", ".iso"})
_STEP_EXTENSIONS = frozenset({".step", ".stp", ".iges", ".igs", ".ifc"})
_ARCHIVE_EXTENSIONS = frozenset({".zip", ".tar", ".gz", ".tgz", ".bz2", ".xz", ".7z"})

_MAX_EXCEL_ROWS_PER_SHEET = 5000
_MAX_ARCHIVE_ENTRIES = 200
_MAX_ARCHIVE_INLINE_BYTES = 2 * 1024 * 1024


def decode_text_bytes(data: bytes) -> str:
    """Decode bytes with automatic UTF-8 / UTF-8-SIG / CP1251 / Latin-1 detection."""
    if not data:
        return ""
    if data.startswith(b"\xef\xbb\xbf"):
        return data.decode("utf-8-sig", errors="replace")
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return data.decode("utf-16", errors="replace")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        pass
    try:
        return data.decode("cp1251")
    except UnicodeDecodeError:
        return data.decode("latin-1", errors="replace")


class _HTMLTextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self._skip = 0
        self._parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in {"script", "style", "noscript"}:
            self._skip += 1
        elif tag in {"p", "br", "div", "tr", "li", "h1", "h2", "h3", "h4", "h5", "h6"}:
            self._parts.append("\n")
        elif tag in {"td", "th"}:
            self._parts.append(" | ")

    def handle_endtag(self, tag: str) -> None:
        if tag in {"script", "style", "noscript"} and self._skip > 0:
            self._skip -= 1

    def handle_data(self, data: str) -> None:
        if self._skip == 0 and data.strip():
            self._parts.append(data.strip() + " ")

    def text(self) -> str:
        raw = "".join(self._parts)
        return re.sub(r"\n{3,}", "\n\n", raw).strip()


def _read_excel(data: bytes, ext: str, sheet: str | None) -> UniversalReadResult:
    try:
        import aidocs_fastcore

        text, count, names = aidocs_fastcore.read_spreadsheet_preview(
            data, sheet, _MAX_EXCEL_ROWS_PER_SHEET
        )
        return UniversalReadResult(
            text=text,
            source="universal_excel_rs",
            pages_total=count,
            metadata={"sheets": names},
        )
    except Exception:  # noqa: BLE001 — fall back to Python xlrd/openpyxl
        pass

    import openpyxl

    if ext == ".xls":
        try:
            import xlrd

            book = xlrd.open_workbook(file_contents=data)
            names = list(book.sheet_names())
            target_names = [sheet] if sheet and sheet in names else names
            sections: list[str] = [f"Листы Excel (.xls): {', '.join(names)}"]
            for name in target_names:
                sh = book.sheet_by_name(name)
                lines = [f"\n## Лист: {name} ({sh.nrows} строк × {sh.ncols} столбцов)"]
                limit = min(sh.nrows, _MAX_EXCEL_ROWS_PER_SHEET)
                for r in range(limit):
                    vals = [str(sh.cell_value(r, c)).strip() for c in range(sh.ncols)]
                    if any(vals):
                        lines.append(" | ".join(vals))
                if sh.nrows > limit:
                    lines.append(
                        f"... (показано {limit} из {sh.nrows} строк; для полного анализа используй workbench.run_python)"
                    )
                sections.append("\n".join(lines))
            return UniversalReadResult(
                text="\n\n".join(sections).strip(),
                source="universal_excel",
                pages_total=len(names),
                metadata={"sheets": names},
            )
        except Exception:
            pass

    wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    try:
        names = list(wb.sheetnames)
        target_names = [sheet] if sheet and sheet in names else names
        sections = [f"Листы Excel: {', '.join(names)}"]
        for name in target_names:
            ws = wb[name]
            rows_out: list[str] = []
            total_rows = 0
            for row in ws.iter_rows(values_only=True):
                total_rows += 1
                if total_rows <= _MAX_EXCEL_ROWS_PER_SHEET:
                    vals = ["" if v is None else str(v).strip() for v in row]
                    if any(vals):
                        rows_out.append(" | ".join(vals))
            header = f"\n## Лист: {name} (строк: {total_rows})"
            if total_rows > _MAX_EXCEL_ROWS_PER_SHEET:
                rows_out.append(
                    f"... (показано {_MAX_EXCEL_ROWS_PER_SHEET} из {total_rows} строк; для полной обработки используй workbench.run_python)"
                )
            sections.append(header + "\n" + "\n".join(rows_out))
        return UniversalReadResult(
            text="\n\n".join(sections).strip(),
            source="universal_excel",
            pages_total=len(names),
            metadata={"sheets": names},
        )
    finally:
        wb.close()


def _read_csv(data: bytes, ext: str) -> UniversalReadResult:
    try:
        import aidocs_fastcore

        text, total_rows, delimiter = aidocs_fastcore.read_csv_preview(
            data, ext, _MAX_EXCEL_ROWS_PER_SHEET
        )
        return UniversalReadResult(
            text=text,
            source="universal_csv_rs",
            metadata={"rows": total_rows, "delimiter": delimiter},
        )
    except Exception:  # noqa: BLE001 — fall back to Python csv reader
        pass

    decoded = decode_text_bytes(data)
    delimiter = "\t" if ext == ".tsv" else (";" if decoded.count(";") > decoded.count(",") else ",")
    reader = csv.reader(io.StringIO(decoded), delimiter=delimiter)
    lines: list[str] = []
    total_rows = 0
    for row in reader:
        total_rows += 1
        if total_rows <= _MAX_EXCEL_ROWS_PER_SHEET:
            if any(cell.strip() for cell in row):
                lines.append(" | ".join(cell.strip() for cell in row))
    if total_rows > _MAX_EXCEL_ROWS_PER_SHEET:
        lines.append(
            f"... (показано {_MAX_EXCEL_ROWS_PER_SHEET} из {total_rows} строк; для полной обработки используй workbench.run_python)"
        )
    return UniversalReadResult(
        text=f"CSV/TSV таблица (всего строк: {total_rows}, разделитель '{delimiter}'):\n"
        + "\n".join(lines),
        source="universal_csv",
        metadata={"rows": total_rows, "delimiter": delimiter},
    )


def _read_docx(data: bytes) -> UniversalReadResult:
    try:
        from docx import Document as DocxDocument

        doc = DocxDocument(io.BytesIO(data))
        parts: list[str] = []
        for para in doc.paragraphs:
            if para.text and para.text.strip():
                parts.append(para.text.strip())
        for idx, table in enumerate(doc.tables, start=1):
            rows_md: list[str] = [f"\n### Таблица {idx}"]
            for row in table.rows:
                cells = [" ".join(c.text.split()) for c in row.cells]
                if any(cells):
                    rows_md.append("| " + " | ".join(cells) + " |")
            if len(rows_md) > 1:
                parts.append("\n".join(rows_md))
        return UniversalReadResult(text="\n\n".join(parts).strip(), source="universal_docx")
    except ImportError:
        import xml.etree.ElementTree as ET

        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            xml_bytes = zf.read("word/document.xml")
        root = ET.fromstring(xml_bytes)
        ns = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
        lines: list[str] = []
        for p in root.findall(".//w:p", ns):
            txt = "".join(t.text or "" for t in p.findall(".//w:t", ns)).strip()
            if txt:
                lines.append(txt)
        return UniversalReadResult(text="\n\n".join(lines).strip(), source="universal_docx")


def _read_pptx(data: bytes) -> UniversalReadResult:
    from pptx import Presentation

    prs = Presentation(io.BytesIO(data))
    slides_out: list[str] = []
    for idx, slide in enumerate(prs.slides, start=1):
        lines = [f"## Слайд {idx}"]
        for shape in slide.shapes:
            if getattr(shape, "has_text_frame", False) and shape.text_frame:
                txt = shape.text_frame.text.strip()
                if txt:
                    lines.append(txt)
            if getattr(shape, "has_table", False) and shape.table:
                for row in shape.table.rows:
                    cells = [" ".join(c.text.split()) for c in row.cells]
                    if any(cells):
                        lines.append("| " + " | ".join(cells) + " |")
        slides_out.append("\n".join(lines))
    return UniversalReadResult(
        text="\n\n".join(slides_out).strip(),
        source="universal_pptx",
        pages_total=len(prs.slides),
    )


def _read_dxf(data: bytes) -> UniversalReadResult:
    try:
        import ezdxf

        doc = ezdxf.read(io.StringIO(decode_text_bytes(data)))
        msp = doc.modelspace()
        layers = [layer.dxf.name for layer in doc.layers]
        counts: dict[str, int] = {}
        texts: list[str] = []
        dims: list[str] = []
        for ent in msp:
            etype = ent.dxftype()
            counts[etype] = counts.get(etype, 0) + 1
            if etype == "TEXT":
                val = str(getattr(ent.dxf, "text", "") or "").strip()
                if val:
                    texts.append(val)
            elif etype == "MTEXT":
                val = str(ent.plain_text() or "").strip()
                if val:
                    texts.append(val)
            elif etype == "DIMENSION":
                override = str(getattr(ent.dxf, "text", "") or "").strip()
                meas = getattr(ent.dxf, "actual_measurement", None)
                label = override if override and override != "<>" else ""
                if meas is not None:
                    dims.append(f"{label} ({meas:.3f})".strip() if label else f"{meas:.3f}")
                elif label:
                    dims.append(label)
        extmin = doc.header.get("$EXTMIN")
        extmax = doc.header.get("$EXTMAX")
        lines = [
            f"DXF чертёж (версия: {doc.dxfversion})",
            f"Слои ({len(layers)}): {', '.join(layers[:40])}",
            "Примитивы: " + ", ".join(f"{k}={v}" for k, v in sorted(counts.items())),
        ]
        if extmin and extmax:
            try:
                dx = abs(float(extmax[0]) - float(extmin[0]))
                dy = abs(float(extmax[1]) - float(extmin[1]))
                lines.append(f"Габариты (EXTMIN..EXTMAX): {dx:.2f} × {dy:.2f}")
            except Exception:
                pass
        if dims:
            lines.append("\n## Размеры (DIMENSION):\n" + "\n".join(f"- {d}" for d in dims[:300]))
        if texts:
            lines.append(
                "\n## Надписи и штамп (TEXT/MTEXT):\n" + "\n".join(f"- {t}" for t in texts[:400])
            )
        return UniversalReadResult(
            text="\n".join(lines).strip(),
            source="universal_dxf",
            metadata={"layers": layers, "entity_counts": counts},
        )
    except Exception:
        # Fallback: extract group-code 1 text annotations from raw DXF
        raw = decode_text_bytes(data)
        lines_raw = raw.splitlines()
        extracted: list[str] = []
        for i in range(len(lines_raw) - 1):
            if lines_raw[i].strip() == "1" and lines_raw[i + 1].strip():
                extracted.append(lines_raw[i + 1].strip())
        return UniversalReadResult(
            text="DXF (текстовое извлечение):\n" + "\n".join(extracted[:500]),
            source="universal_dxf_raw",
        )


def _read_step_iges_ifc(data: bytes, ext: str) -> UniversalReadResult:
    raw = decode_text_bytes(data[: 20 * 1024 * 1024])
    header_match = re.search(r"HEADER;(.*?)ENDSEC;", raw, flags=re.S | re.I)
    header = header_match.group(1).strip() if header_match else raw[:2000]
    products = re.findall(r"PRODUCT\s*\(\s*'([^']*)'\s*,\s*'([^']*)'", raw, flags=re.I)
    solids = len(re.findall(r"MANIFOLD_SOLID_BREP\s*\(", raw, flags=re.I))
    faces = len(re.findall(r"ADVANCED_FACE\s*\(", raw, flags=re.I))
    cylinders = len(re.findall(r"CYLINDRICAL_SURFACE\s*\(", raw, flags=re.I))
    planes = len(re.findall(r"\bPLANE\s*\(", raw, flags=re.I))
    assemblies = len(re.findall(r"NEXT_ASSEMBLY_USAGE_OCCURRENCE\s*\(", raw, flags=re.I))
    ifc_types: dict[str, int] = {}
    if ext == ".ifc":
        for m in re.findall(r"=\s*(IFC[A-Z0-9_]+)\s*\(", raw):
            ifc_types[m] = ifc_types.get(m, 0) + 1
    lines = [
        f"CAD/BIM модель ({ext.upper()}, размер {len(data)} байт)",
        f"Заголовок:\n{header[:1500]}",
    ]
    if products:
        unique_prods = list(dict.fromkeys(f"{p[0]} / {p[1]}".strip(" /") for p in products))
        lines.append(
            "\n## Изделия и детали (PRODUCT):\n" + "\n".join(f"- {p}" for p in unique_prods[:200])
        )
    if ext in {".step", ".stp"}:
        lines.append(
            f"\n## Геометрия B-Rep: тел={solids}, сборочных вхождений={assemblies}, "
            f"граней={faces}, плоскостей={planes}, цилиндров={cylinders}"
        )
    if ifc_types:
        top = sorted(ifc_types.items(), key=lambda kv: kv[1], reverse=True)[:40]
        lines.append("\n## Сущности IFC:\n" + "\n".join(f"- {k}: {v}" for k, v in top))
    return UniversalReadResult(
        text="\n".join(lines).strip(),
        source="universal_cad_step",
    )


def _read_stl(data: bytes) -> UniversalReadResult:
    if len(data) >= 84:
        tri_count = struct.unpack_from("<I", data, 80)[0]
        if 84 + tri_count * 50 == len(data):
            header_txt = data[:80].decode("ascii", errors="ignore").strip("\x00 ").strip()
            xs, ys, zs = [], [], []
            offset = 84
            # Sample up to 200k triangles for instant bounding box
            step = max(1, tri_count // 200_000)
            for idx in range(0, tri_count, step):
                pos = offset + idx * 50 + 12  # skip normal (12 bytes)
                for _ in range(3):
                    vx, vy, vz = struct.unpack_from("<fff", data, pos)
                    xs.append(vx)
                    ys.append(vy)
                    zs.append(vz)
                    pos += 12
            if xs:
                dx, dy, dz = max(xs) - min(xs), max(ys) - min(ys), max(zs) - min(zs)
                bbox = f"{dx:.2f} × {dy:.2f} × {dz:.2f} мм"
            else:
                bbox = "не определены"
            return UniversalReadResult(
                text=(
                    f"Binary STL модель: {header_txt or 'без заголовка'}\n"
                    f"Треугольников: {tri_count}\n"
                    f"Габариты (X × Y × Z): {bbox}"
                ),
                source="universal_stl",
            )
    decoded = decode_text_bytes(data[: 2 * 1024 * 1024])
    verts = re.findall(r"vertex\s+([-+0-9.eE]+)\s+([-+0-9.eE]+)\s+([-+0-9.eE]+)", decoded)
    if verts:
        xs = [float(v[0]) for v in verts]
        ys = [float(v[1]) for v in verts]
        zs = [float(v[2]) for v in verts]
        dx, dy, dz = max(xs) - min(xs), max(ys) - min(ys), max(zs) - min(zs)
        return UniversalReadResult(
            text=(
                f"ASCII STL модель\n"
                f"Вершин: {len(verts)} (треугольников ≈ {len(verts) // 3})\n"
                f"Габариты (X × Y × Z): {dx:.2f} × {dy:.2f} × {dz:.2f} мм"
            ),
            source="universal_stl",
        )
    return UniversalReadResult(text=decoded[:4000], source="universal_stl")


def _read_cnc_gcode(data: bytes) -> UniversalReadResult:
    text = decode_text_bytes(data)
    tools = sorted(set(re.findall(r"\bT\d{1,4}\b", text, flags=re.I)))
    speeds = sorted(set(re.findall(r"\bS\d+(?:\.\d+)?\b", text, flags=re.I)))[:30]
    feeds = sorted(set(re.findall(r"\bF\d+(?:\.\d+)?\b", text, flags=re.I)))[:30]
    wcs = sorted(set(re.findall(r"\bG5[4-9]\b", text, flags=re.I)))
    comments = re.findall(r"\(([^)]{1,120})\)|;\s*([^\n]{1,120})", text)
    comment_list = [c[0] or c[1] for c in comments if (c[0] or c[1]).strip()][:40]
    summary = [
        f"Управляющая программа ЧПУ ({len(text.splitlines())} строк):",
        f"Инструменты: {', '.join(tools) if tools else 'не обнаружены'}",
        f"Системы координат: {', '.join(wcs) if wcs else 'не указаны'}",
        f"Обороты (S): {', '.join(speeds) if speeds else '—'}",
        f"Подачи (F): {', '.join(feeds) if feeds else '—'}",
    ]
    if comment_list:
        summary.append(
            "Комментарии программы:\n" + "\n".join(f"- {c.strip()}" for c in comment_list)
        )
    summary.append("\n## Текст программы:\n" + text)
    return UniversalReadResult(text="\n".join(summary), source="universal_cnc")


def _read_eml(data: bytes) -> UniversalReadResult:
    msg = _stdlib_email.message_from_bytes(data, policy=_email_policy.default)
    headers = [
        f"From: {msg.get('From', '')}",
        f"To: {msg.get('To', '')}",
        f"Cc: {msg.get('Cc', '')}",
        f"Date: {msg.get('Date', '')}",
        f"Subject: {msg.get('Subject', '')}",
    ]
    body_parts: list[str] = []
    attachments: list[str] = []
    if msg.is_multipart():
        for part in msg.walk():
            disp = str(part.get_content_disposition() or "")
            fname = part.get_filename()
            if fname or disp == "attachment":
                attachments.append(fname or "unnamed_attachment")
                continue
            ctype = part.get_content_type()
            if ctype == "text/plain":
                payload = part.get_payload(decode=True)
                if payload:
                    body_parts.append(decode_text_bytes(payload))
            elif ctype == "text/html" and not body_parts:
                payload = part.get_payload(decode=True)
                if payload:
                    parser = _HTMLTextExtractor()
                    parser.feed(decode_text_bytes(payload))
                    body_parts.append(parser.text())
    else:
        payload = msg.get_payload(decode=True)
        if payload:
            body_parts.append(decode_text_bytes(payload))
    out = "\n".join(h for h in headers if not h.endswith(": "))
    if attachments:
        out += "\nВложения: " + ", ".join(attachments)
    out += "\n\n" + "\n\n".join(body_parts).strip()
    return UniversalReadResult(text=out.strip(), source="universal_eml")


def _read_archive(data: bytes, ext: str) -> UniversalReadResult:
    entries: list[str] = []
    inline_snippets: list[str] = []
    inline_budget = _MAX_ARCHIVE_INLINE_BYTES

    if ext == ".zip":
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            infos = [i for i in zf.infolist() if not i.is_dir()]
            for info in infos[:_MAX_ARCHIVE_ENTRIES]:
                entries.append(f"- {info.filename} ({info.file_size} байт)")
                inner_ext = Path(info.filename).suffix.lower()
                if inner_ext in (
                    _TEXT_EXTENSIONS | _CNC_EXTENSIONS | {".csv", ".tsv"}
                ) and 0 < info.file_size <= min(256 * 1024, inline_budget):
                    raw = zf.read(info)
                    inline_budget -= len(raw)
                    inline_snippets.append(
                        f"### Файл в архиве: {info.filename}\n{decode_text_bytes(raw)[:8000]}"
                    )
            header = f"ZIP-архив (всего файлов: {len(infos)}):\n" + "\n".join(entries)
            if inline_snippets:
                header += "\n\n" + "\n\n".join(inline_snippets)
            return UniversalReadResult(
                text=header.strip(),
                source="universal_archive",
                metadata={"entries": len(infos)},
            )

    if ext in {".tar", ".gz", ".tgz", ".bz2", ".xz"}:
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:*") as tf:
            members = [m for m in tf.getmembers() if m.isfile()]
            for m in members[:_MAX_ARCHIVE_ENTRIES]:
                entries.append(f"- {m.name} ({m.size} байт)")
                inner_ext = Path(m.name).suffix.lower()
                if inner_ext in (
                    _TEXT_EXTENSIONS | _CNC_EXTENSIONS | {".csv", ".tsv"}
                ) and 0 < m.size <= min(256 * 1024, inline_budget):
                    extracted = tf.extractfile(m)
                    if extracted is not None:
                        raw = extracted.read()
                        inline_budget -= len(raw)
                        inline_snippets.append(
                            f"### Файл в архиве: {m.name}\n{decode_text_bytes(raw)[:8000]}"
                        )
            header = f"TAR-архив (всего файлов: {len(members)}):\n" + "\n".join(entries)
            if inline_snippets:
                header += "\n\n" + "\n\n".join(inline_snippets)
            return UniversalReadResult(
                text=header.strip(),
                source="universal_archive",
                metadata={"entries": len(members)},
            )

    return UniversalReadResult(
        text=(
            f"Архив {ext} (размер {len(data)} байт). Для глубокой распаковки и анализа "
            "содержимого передай document_id в workbench.run_python."
        ),
        source="universal_archive",
    )


def extract_universal_document_text(
    data: bytes,
    *,
    file_name: str,
    mime_type: str | None = None,
    sheet: str | None = None,
) -> UniversalReadResult | None:
    """Extract readable text/structure from any supported engineering or office file."""
    if not data:
        return None
    ext = Path(file_name or "").suffix.lower()
    ctype = (mime_type or "").lower()

    try:
        if ext in {".xlsx", ".xlsm", ".xls"} or "spreadsheet" in ctype or "excel" in ctype:
            return _read_excel(data, ext, sheet)
        if ext in {".csv", ".tsv"} or ctype in {"text/csv", "text/tab-separated-values"}:
            return _read_csv(data, ext)
        if ext == ".docx" or "wordprocessingml" in ctype:
            return _read_docx(data)
        if ext == ".pptx" or "presentationml" in ctype:
            return _read_pptx(data)
        if ext == ".dxf":
            return _read_dxf(data)
        if ext in _STEP_EXTENSIONS:
            return _read_step_iges_ifc(data, ext)
        if ext == ".stl":
            return _read_stl(data)
        if ext in _CNC_EXTENSIONS:
            return _read_cnc_gcode(data)
        if ext == ".eml" or ctype == "message/rfc822":
            return _read_eml(data)
        if ext in _ARCHIVE_EXTENSIONS:
            return _read_archive(data, ext)
        if ext in {".html", ".htm"} or ctype == "text/html":
            parser = _HTMLTextExtractor()
            parser.feed(decode_text_bytes(data))
            return UniversalReadResult(text=parser.text(), source="universal_html")
        if ext == ".json" or ctype == "application/json":
            decoded = decode_text_bytes(data)
            try:
                parsed = json.loads(decoded)
                formatted = json.dumps(parsed, ensure_ascii=False, indent=2)
                return UniversalReadResult(text=formatted, source="universal_json")
            except Exception:
                return UniversalReadResult(text=decoded, source="universal_text")
        if ext in _TEXT_EXTENSIONS or ctype.startswith("text/"):
            return UniversalReadResult(text=decode_text_bytes(data), source="universal_text")
    except Exception:
        return None

    # Last-resort UTF-8/CP1251 sniff for unknown text-like payloads without NUL bytes
    sample = data[:4096]
    if b"\x00" not in sample:
        decoded = decode_text_bytes(data)
        if decoded.strip():
            return UniversalReadResult(text=decoded, source="universal_text_sniff")
    return None
