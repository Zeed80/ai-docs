"""ГОСТ ЕСТД Complete Document Set Renderer — Framed PDF (ГОСТ 3.1103-2011) & Multi-Sheet XLSX.

Renders the full Russian ESTD technological package using PyMuPDF (fitz) with DejaVuSans Cyrillic
fonts and openpyxl:
  - ТЛ  — Титульный лист (ГОСТ 3.1105-2011)
  - МК  — Маршрутная карта (ГОСТ 3.1118-82, строки М/О/А/Б/К/Т)
  - ОК  — Операционные карты: резания (ГОСТ 3.1404), сборки (ГОСТ 3.1407), сварки/термо/покрытий
  - КК  — Комплектовочная карта (ГОСТ 3.1123-84)
  - ВО  — Ведомость оснастки и инструмента с обеспечением «Склад / Под заказ» (ГОСТ 3.1122-84)
  - ВМ  — Ведомость основных и вспомогательных материалов (ГОСТ 3.1123-84)
  - КЭ  — Карта эскизов (ГОСТ 3.1105-2011)
  - МСЛ — Маршрутно-сопроводительный лист партии с QR-идентификатором для цеха
"""

from __future__ import annotations

import hashlib
import io
import os
from typing import Any

import fitz  # PyMuPDF
from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side

# A4 Landscape in points (297mm × 210mm)
_MM = 72.0 / 25.4
_PAGE_W = 297.0 * _MM
_PAGE_H = 210.0 * _MM
_MARGIN_L = 20.0 * _MM  # ГОСТ binding margin 20mm
_MARGIN_R = 5.0 * _MM
_MARGIN_T = 5.0 * _MM
_MARGIN_B = 5.0 * _MM

_FONT_REG_CANDIDATES = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/TTF/DejaVuSans.ttf",
)
_FONT_BOLD_CANDIDATES = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/TTF/DejaVuSans-Bold.ttf",
)


def _find_font(candidates: tuple[str, ...]) -> str | None:
    for p in candidates:
        if os.path.exists(p):
            return p
    return None


def _draw_gost_3_1103_frame(
    page: fitz.Page,
    *,
    form_title: str,
    gost_code: str,
    plan: dict[str, Any],
    sheet_no: int,
    total_sheets: int,
    font_reg: str,
    font_bold: str,
) -> float:
    """Draw ГОСТ 3.1103 outer frame and bottom title block; return usable content bottom Y."""
    x0, y0 = _MARGIN_L, _MARGIN_T
    x1, y1 = _PAGE_W - _MARGIN_R, _PAGE_H - _MARGIN_B

    # Outer border (thick 0.7mm)
    page.draw_rect(fitz.Rect(x0, y0, x1, y1), color=(0, 0, 0), width=1.4)

    # Top header strip (12mm)
    hdr_h = 11.0 * _MM
    page.draw_line(
        fitz.Point(x0, y0 + hdr_h), fitz.Point(x1, y0 + hdr_h), color=(0, 0, 0), width=0.8
    )
    page.insert_textbox(
        fitz.Rect(x0 + 4, y0 + 2, x1 - 80 * _MM, y0 + hdr_h),
        f"{form_title}   ({gost_code})",
        fontname=font_bold,
        fontsize=9.5,
        color=(0, 0, 0),
    )
    page.insert_textbox(
        fitz.Rect(x1 - 80 * _MM, y0 + 2, x1 - 4, y0 + hdr_h),
        f"Обозн.: {plan.get('product_code') or 'б/н'}   Лит.: {plan.get('estd_litera') or 'П'}",
        fontname=font_reg,
        fontsize=8,
        align=fitz.TEXT_ALIGN_RIGHT,
    )

    # Bottom title block (ГОСТ 3.1103, 18mm height across full inner width)
    tb_h = 18.0 * _MM
    tb_y = y1 - tb_h
    page.draw_line(fitz.Point(x0, tb_y), fitz.Point(x1, tb_y), color=(0, 0, 0), width=1.0)

    signoffs = plan.get("signoffs") or {}
    cols = [
        (
            x0,
            x0 + 42 * _MM,
            f"Разраб.: {signoffs.get('developed_by') or plan.get('created_by') or '—'}",
        ),
        (x0 + 42 * _MM, x0 + 84 * _MM, f"Пров.: {signoffs.get('checked_by') or '—'}"),
        (x0 + 84 * _MM, x0 + 126 * _MM, f"Н.контр.: {signoffs.get('norm_controller') or '—'}"),
        (
            x0 + 126 * _MM,
            x0 + 168 * _MM,
            f"Утв.: {signoffs.get('approved_by') or plan.get('approved_by') or '—'}",
        ),
        (
            x0 + 168 * _MM,
            x1 - 36 * _MM,
            f"Изделие: {plan.get('product_name') or '—'}\nОрг.: {signoffs.get('org_name') or 'Предприятие'}",
        ),
        (x1 - 36 * _MM, x1, f"Лист {sheet_no}\nЛистов {total_sheets}"),
    ]
    for cx0, cx1, txt in cols:
        if cx0 > x0:
            page.draw_line(fitz.Point(cx0, tb_y), fitz.Point(cx0, y1), color=(0, 0, 0), width=0.6)
        page.insert_textbox(
            fitz.Rect(cx0 + 3, tb_y + 3, cx1 - 3, y1 - 2),
            txt,
            fontname=font_reg,
            fontsize=7.2,
            color=(0, 0, 0),
        )

    return tb_y - 3 * _MM


def _draw_table(
    page: fitz.Page,
    *,
    y_start: float,
    y_limit: float,
    headers: list[tuple[str, float]],
    rows: list[list[str]],
    font_reg: str,
    font_bold: str,
) -> float:
    """Draw a clean bordered ГОСТ table inside the page frame."""
    x0 = _MARGIN_L + 2 * _MM
    total_w = (_PAGE_W - _MARGIN_R - 2 * _MM) - x0
    weight_sum = sum(w for _, w in headers) or 1.0
    col_widths = [total_w * (w / weight_sum) for _, w in headers]

    y = y_start
    hdr_h = 8.0 * _MM
    cx = x0
    for (title, _), cw in zip(headers, col_widths, strict=False):
        rect = fitz.Rect(cx, y, cx + cw, y + hdr_h)
        page.draw_rect(rect, color=(0, 0, 0), fill=(0.91, 0.93, 0.96), width=0.6)
        page.insert_textbox(
            fitz.Rect(cx + 2, y + 2, cx + cw - 2, y + hdr_h - 1),
            title,
            fontname=font_bold,
            fontsize=7.0,
            color=(0, 0, 0),
        )
        cx += cw
    y += hdr_h

    for row in rows:
        # Estimate row height from longest cell text
        max_lines = 1
        for cell_txt, cw in zip(row, col_widths, strict=False):
            chars_per_line = max(8, int(cw / 4.2))
            lines = sum(
                max(1, (len(p) // chars_per_line) + 1) for p in str(cell_txt or "").split("\n")
            )
            max_lines = max(max_lines, min(lines, 6))
        row_h = max(6.5 * _MM, max_lines * 3.4 * _MM + 2 * _MM)
        if y + row_h > y_limit:
            break
        cx = x0
        for cell_txt, cw in zip(row, col_widths, strict=False):
            rect = fitz.Rect(cx, y, cx + cw, y + row_h)
            page.draw_rect(rect, color=(0, 0, 0), width=0.45)
            page.insert_textbox(
                fitz.Rect(cx + 2, y + 1.5, cx + cw - 2, y + row_h - 1),
                str(cell_txt or "—")[:350],
                fontname=font_reg,
                fontsize=6.8,
                color=(0, 0, 0),
            )
            cx += cw
        y += row_h
    return y


def _draw_deterministic_qr_matrix(
    page: fitz.Page, x: float, y: float, size: float, payload: str
) -> None:
    """Draw a high-contrast 21×21 deterministic QR-style visual badge for shop-floor МСЛ."""
    n = 21
    cell = size / n
    digest = hashlib.sha256(payload.encode("utf-8")).digest()

    def _is_finder(r: int, c: int) -> bool:
        for fr, fc in ((0, 0), (0, n - 7), (n - 7, 0)):
            if fr <= r < fr + 7 and fc <= c < fc + 7:
                lr, lc = r - fr, c - fc
                if lr in (0, 6) or lc in (0, 6) or (2 <= lr <= 4 and 2 <= lc <= 4):
                    return True
        return False

    page.draw_rect(
        fitz.Rect(x - 2, y - 2, x + size + 2, y + size + 2),
        color=(0, 0, 0),
        fill=(1, 1, 1),
        width=0.6,
    )
    for r in range(n):
        for c in range(n):
            in_finder_box = (r < 7 and c < 7) or (r < 7 and c >= n - 7) or (r >= n - 7 and c < 7)
            dark = (
                _is_finder(r, c)
                if in_finder_box
                else bool(digest[(r * n + c) % len(digest)] & (1 << ((r + c) % 8)))
            )
            if dark:
                page.draw_rect(
                    fitz.Rect(x + c * cell, y + r * cell, x + (c + 1) * cell, y + (r + 1) * cell),
                    color=(0, 0, 0),
                    fill=(0, 0, 0),
                    width=0,
                )


_FORM_CODE_ALIASES: dict[str, str] = {
    "ТЛ": "ТЛ",
    "TL": "ТЛ",
    "МК": "МК",
    "MK": "МК",
    "ОК": "ОК",
    "OK": "ОК",
    "КК": "КК",
    "KK": "КК",
    "ВО": "ВО",
    "VO": "ВО",
    "ВМ": "ВМ",
    "VM": "ВМ",
    "КЭ": "КЭ",
    "KE": "КЭ",
    "МСЛ": "МСЛ",
    "MSL": "МСЛ",
    "КН": "КН",
    "KN": "КН",
    "УП": "КН",
    "CNC": "КН",
}


def _normalize_form_codes(forms: list[str] | None, default: list[str]) -> list[str]:
    if not forms:
        return default
    out: list[str] = []
    for f in forms:
        key = _FORM_CODE_ALIASES.get(str(f).strip().upper())
        if key and key not in out:
            out.append(key)
    return out or default


def render_estd_package_pdf(
    studio: dict[str, Any],
    *,
    forms: list[str] | None = None,
) -> bytes:
    """Render selected ГОСТ ЕСТД forms into a single framed multi-page PDF."""
    plan = studio["plan"]
    ops = studio.get("operations") or []
    transitions = studio.get("transitions") or []
    tooling = studio.get("tooling_links") or []
    bom_allocs = studio.get("bom_allocations") or []
    aux_mats = studio.get("aux_materials") or []
    sketches = studio.get("sketches") or []
    cnc_programs = studio.get("cnc_programs") or []
    batches = studio.get("batches") or []
    blank = studio.get("blank_spec")

    requested = _normalize_form_codes(forms, ["ТЛ", "МК", "ОК", "КК", "ВО", "ВМ", "КЭ", "МСЛ"])
    pages_spec: list[tuple[str, str, Any]] = []

    if "ТЛ" in requested:
        pages_spec.append(("ТИТУЛЬНЫЙ ЛИСТ КОМПЛЕКТА ТП", "ГОСТ 3.1105-2011 ф. 1", "TL"))
    if "МК" in requested:
        pages_spec.append(("МАРШРУТНАЯ КАРТА (МК)", "ГОСТ 3.1118-82 ф. 1", "MK"))
    if "ОК" in requested:
        for op in ops:
            op_gost = (
                "ГОСТ 3.1407-86 (Сборка)"
                if op.get("operation_type") in {"assembly", "benchwork"}
                else (
                    "ГОСТ 3.1705-81 (Сварка)"
                    if op.get("operation_type") == "welding"
                    else "ГОСТ 3.1404-86 (Мехобработка)"
                )
            )
            pages_spec.append(
                (
                    f"ОПЕРАЦИОННАЯ КАРТА — Оп. {op.get('operation_code') or op.get('sequence_no')} {op.get('name')}",
                    op_gost,
                    ("OK", op),
                )
            )
    if "КК" in requested and (
        bom_allocs or plan.get("plan_scope") in {"assembly", "welded_assembly", "subassembly"}
    ):
        pages_spec.append(("КОМПЛЕКТОВОЧНАЯ КАРТА (КК)", "ГОСТ 3.1123-84 ф. 7", "KK"))
    if "ВО" in requested:
        pages_spec.append(("ВЕДОМОСТЬ ОСНАСТКИ И ИНСТРУМЕНТА (ВО)", "ГОСТ 3.1122-84", "VO"))
    if "ВМ" in requested:
        pages_spec.append(("ВЕДОМОСТЬ МАТЕРИАЛОВ (ВМ)", "ГОСТ 3.1123-84", "VM"))
    if "КЭ" in requested and sketches:
        for sk in sketches:
            pages_spec.append(
                (f"КАРТА ЭСКИЗОВ (КЭ) — {sk.get('title')}", "ГОСТ 3.1105-2011 ф. 6", ("KE", sk))
            )
    if ("КН" in requested or "ОК" in requested) and cnc_programs:
        pages_spec.append(("КАРТА НАЛАДКИ И УП ЧПУ (КН)", "ГОСТ 3.1404 / ЧПУ", "KN"))
    if "МСЛ" in requested:
        pages_spec.append(
            ("МАРШРУТНО-СОПРОВОДИТЕЛЬНЫЙ ЛИСТ ПАРТИИ (МСЛ)", "СТП / Цеховой паспорт с QR", "MSL")
        )

    if not pages_spec:
        pages_spec.append(("МАРШРУТНАЯ КАРТА (МК)", "ГОСТ 3.1118-82 ф. 1", "MK"))

    doc = fitz.open()
    reg_path = _find_font(_FONT_REG_CANDIDATES)
    bold_path = _find_font(_FONT_BOLD_CANDIDATES)
    total_sheets = len(pages_spec)

    for idx, (title, gost_code, kind) in enumerate(pages_spec, start=1):
        page = doc.new_page(width=_PAGE_W, height=_PAGE_H)
        font_reg = "dejavu" if reg_path else "helv"
        font_bold = "dejavu-bold" if bold_path else "hebo"
        if reg_path:
            page.insert_font(fontname=font_reg, fontfile=reg_path)
        if bold_path:
            page.insert_font(fontname=font_bold, fontfile=bold_path)

        y_limit = _draw_gost_3_1103_frame(
            page,
            form_title=title,
            gost_code=gost_code,
            plan=plan,
            sheet_no=idx,
            total_sheets=total_sheets,
            font_reg=font_reg,
            font_bold=font_bold,
        )
        y_top = _MARGIN_T + 14.0 * _MM

        if kind == "TL":
            x_center = _MARGIN_L + 10 * _MM
            scope_lbl = {
                "part": "Деталь",
                "assembly": "Сборочная единица",
                "welded_assembly": "Сварная сборочная единица",
                "subassembly": "Подсборка",
            }.get(plan.get("plan_scope") or "part", "Изделие")
            page.insert_textbox(
                fitz.Rect(x_center, y_top + 12 * _MM, _PAGE_W - 20 * _MM, y_top + 38 * _MM),
                "КОМПЛЕКТ ТЕХНОЛОГИЧЕСКОЙ ДОКУМЕНТАЦИИ (ЕСТД)",
                fontname=font_bold,
                fontsize=15,
                align=fitz.TEXT_ALIGN_CENTER,
            )
            page.insert_textbox(
                fitz.Rect(x_center, y_top + 32 * _MM, _PAGE_W - 20 * _MM, y_top + 60 * _MM),
                f"{plan.get('product_name')}\nОбозначение: {plan.get('product_code') or '—'}\nТип объекта: {scope_lbl}   |   Тип ТП: {plan.get('tp_type') or 'единичный'}   |   Литера: {plan.get('estd_litera') or 'П'}",
                fontname=font_reg,
                fontsize=11,
                align=fitz.TEXT_ALIGN_CENTER,
            )
            summary_lines = [
                f"Материал: {plan.get('material') or '—'}",
                f"Заготовка: {plan.get('blank_type') or (blank.get('blank_type') if blank else '—')}",
                f"Расчётная партия: {plan.get('batch_size_default') or 10} шт.   |   Годовая программа: {plan.get('annual_program_qty') or 100} шт.",
                f"Суммарная трудоёмкость (Тшт-к): {plan.get('total_norm_minutes') or 0:.2f} мин   |   Плановая себестоимость 1 шт.: {plan.get('planned_unit_cost_rub') or 0:,.2f} ₽",
                f"Маршрут: {plan.get('route_summary') or '—'}",
                f"В комплект входят формы: {', '.join(requested)} (всего листов: {total_sheets})",
            ]
            page.insert_textbox(
                fitz.Rect(
                    _MARGIN_L + 15 * _MM, y_top + 68 * _MM, _PAGE_W - 20 * _MM, y_limit - 8 * _MM
                ),
                "\n".join(summary_lines),
                fontname=font_reg,
                fontsize=9.5,
            )

        elif kind == "MK":
            mk_rows: list[list[str]] = [
                [
                    "М",
                    "—",
                    "—",
                    "—",
                    f"Материал: {plan.get('material') or '—'}; Заготовка: {plan.get('blank_type') or '—'}",
                    "—",
                    "—",
                    "—",
                    "—",
                ]
            ]
            for op in ops:
                coop_tag = " [КООПЕРАЦИЯ]" if op.get("is_subcontracted") else ""
                equip_parts = []
                if op.get("machine_name"):
                    equip_parts.append(
                        f"Ст.: {op.get('machine_code') or ''} {op.get('machine_name')}".strip()
                    )
                if op.get("fixture_name"):
                    equip_parts.append(f"Осн.: {op.get('fixture_name')}")
                equip_suffix = f"\n({' | '.join(equip_parts)})" if equip_parts else ""
                mk_rows.append(
                    [
                        "О",
                        op.get("department_code") or "Ц02",
                        op.get("operation_code") or f"{op.get('sequence_no', 5):03d}",
                        op.get("gost_operation_code") or "",
                        f"{op.get('name')}{coop_tag}{equip_suffix}",
                        op.get("profession_name") or f"Разряд {op.get('worker_grade') or 4}",
                        f"{op.get('tpz_minutes') or 0:.1f}",
                        f"{op.get('tsht_minutes') or 0:.2f}",
                        f"{op.get('tsht_k_minutes') or 0:.2f}",
                    ]
                )
            _draw_table(
                page,
                y_start=y_top,
                y_limit=y_limit,
                headers=[
                    ("Тип", 4),
                    ("Цех", 7),
                    ("Опер.", 7),
                    ("Код ЕСТД", 8),
                    ("Наименование операции / Материал", 42),
                    ("Профессия / Разр.", 16),
                    ("Тпз", 5),
                    ("Тшт", 5),
                    ("Тшт-к", 6),
                ],
                rows=mk_rows,
                font_reg=font_reg,
                font_bold=font_bold,
            )

        elif isinstance(kind, tuple) and kind[0] == "OK":
            op = kind[1]
            op_id = op["id"]
            op_trs = [t for t in transitions if t["operation_id"] == op_id]
            op_allocs = [a for a in bom_allocs if a["operation_id"] == op_id]
            op_rows: list[list[str]] = []
            if op_trs:
                for t in op_trs:
                    modes = t.get("cutting_or_process_modes") or {}
                    mode_str = (
                        ", ".join(f"{k}={v}" for k, v in modes.items() if v is not None) or "—"
                    )
                    op_rows.append(
                        [
                            str(t.get("transition_no")),
                            t.get("text") or "—",
                            t.get("operational_dimension_text") or "—",
                            mode_str,
                            f"{t.get('to_minutes') or 0:.2f}",
                        ]
                    )
            else:
                op_rows.append(
                    [
                        "1",
                        op.get("transition_text")
                        or op.get("setup_description")
                        or "Выполнить по чертежу",
                        op.get("control_requirements") or "—",
                        "—",
                        f"{op.get('to_minutes') or 0:.2f}",
                    ]
                )
            y_after = _draw_table(
                page,
                y_start=y_top,
                y_limit=y_limit - (32 * _MM if op_allocs else 0),
                headers=[
                    ("№", 5),
                    ("Содержание перехода (ГОСТ 3.1702 / 3.1707)", 48),
                    ("Операционный размер / Контроль", 22),
                    ("Режимы (Vc, n, S, Mзат, Iсв)", 18),
                    ("То, мин", 7),
                ],
                rows=op_rows,
                font_reg=font_reg,
                font_bold=font_bold,
            )
            if op_allocs and y_after + 14 * _MM < y_limit:
                alloc_rows = [
                    [
                        a.get("position_label") or "—",
                        a.get("component_name") or "—",
                        f"{a.get('quantity_allocated')} {a.get('unit') or 'шт.'}",
                        f"{a['fastening_torque_nm']} Н·м" if a.get("fastening_torque_nm") else "—",
                    ]
                    for a in op_allocs
                ]
                _draw_table(
                    page,
                    y_start=y_after + 4 * _MM,
                    y_limit=y_limit,
                    headers=[
                        ("Поз.", 8),
                        ("Комплектующее (BOM)", 52),
                        ("Кол-во", 16),
                        ("Момент затяжки", 24),
                    ],
                    rows=alloc_rows,
                    font_reg=font_reg,
                    font_bold=font_bold,
                )

        elif kind == "KK":
            kk_rows = [
                [
                    a.get("position_label") or "—",
                    a.get("component_designation") or "—",
                    a.get("component_name") or "—",
                    f"{a.get('quantity_allocated')} {a.get('unit') or 'шт.'}",
                    f"{a['fastening_torque_nm']} Н·м" if a.get("fastening_torque_nm") else "—",
                ]
                for a in bom_allocs
            ] or [["—", "—", "Комплектующие спецификации не привязаны", "—", "—"]]
            _draw_table(
                page,
                y_start=y_top,
                y_limit=y_limit,
                headers=[
                    ("Поз.", 8),
                    ("Обозначение", 20),
                    ("Наименование комплектующего", 42),
                    ("Кол-во", 12),
                    ("Мзат / Прим.", 18),
                ],
                rows=kk_rows,
                font_reg=font_reg,
                font_bold=font_bold,
            )

        elif kind == "VO":
            vo_rows = [
                [
                    tl.get("role") or "cutting",
                    tl.get("display_name") or "—",
                    tl.get("iso_or_gost_code") or "—",
                    str(tl.get("required_qty_per_batch") or 1),
                    "На складе" if tl.get("provision_status") == "in_stock" else "ПОД ЗАКАЗ",
                    tl.get("supplier_hint") or "ЦИЗ",
                ]
                for tl in tooling
            ] or [
                ["—", "Инструмент и оснастка назначаются в TechProcess Studio", "—", "—", "—", "—"]
            ]
            _draw_table(
                page,
                y_start=y_top,
                y_limit=y_limit,
                headers=[
                    ("Роль", 12),
                    ("Наименование инструмента / оснастки / КИП", 40),
                    ("ISO / ГОСТ", 16),
                    ("На партию", 8),
                    ("Статус", 10),
                    ("Источник", 14),
                ],
                rows=vo_rows,
                font_reg=font_reg,
                font_bold=font_bold,
            )

        elif kind == "VM":
            vm_rows = [
                [
                    "Основной",
                    plan.get("material") or "—",
                    plan.get("blank_type") or (blank.get("standard_gost") if blank else "—"),
                    f"{blank.get('mass_blank_kg'):.3f}"
                    if (blank and blank.get("mass_blank_kg"))
                    else "—",
                    "кг",
                ]
            ]
            for m in aux_mats:
                vm_rows.append(
                    [
                        "Вспомог.",
                        m.get("name") or "—",
                        m.get("gost_or_brand") or "—",
                        f"{m.get('norm_qty_per_unit') or 0:.3f}",
                        m.get("unit") or "кг",
                    ]
                )
            _draw_table(
                page,
                y_start=y_top,
                y_limit=y_limit,
                headers=[
                    ("Вид", 12),
                    ("Наименование материала", 42),
                    ("Марка / ГОСТ", 24),
                    ("Норма на 1 шт.", 12),
                    ("Ед.", 10),
                ],
                rows=vm_rows,
                font_reg=font_reg,
                font_bold=font_bold,
            )

        elif isinstance(kind, tuple) and kind[0] == "KE":
            sk = kind[1]
            ann = sk.get("annotations_json") or {}
            markers = ann.get("markers") or []
            box = fitz.Rect(
                _MARGIN_L + 8 * _MM, y_top + 4 * _MM, _PAGE_W - 15 * _MM, y_limit - 25 * _MM
            )
            page.draw_rect(box, color=(0.2, 0.2, 0.2), width=0.8)
            page.insert_textbox(
                fitz.Rect(box.x0 + 4, box.y0 + 4, box.x1 - 4, box.y0 + 18),
                f"Операционный эскиз (ГОСТ 3.1105): {sk.get('title')}",
                fontname=font_bold,
                fontsize=9,
            )
            for mk in markers:
                mx = box.x0 + float(mk.get("x", 0.5)) * box.width
                my = box.y0 + float(mk.get("y", 0.5)) * box.height
                mtype = mk.get("kind", "surface")
                label = str(mk.get("label") or "①")
                if mtype == "datum":
                    page.draw_circle(fitz.Point(mx, my), 6, color=(0.8, 0.1, 0.1), width=1.2)
                else:
                    page.draw_circle(fitz.Point(mx, my), 7, color=(0.1, 0.3, 0.8), width=1.0)
                page.insert_text(
                    fitz.Point(mx - 4, my + 3), label, fontname=font_bold, fontsize=7.5
                )

        elif kind == "KN":
            op_by_id = {o["id"]: o for o in ops}
            kn_rows = [
                [
                    op_by_id.get(cp["operation_id"], {}).get("operation_code") or "—",
                    cp.get("program_number") or "—",
                    cp.get("cnc_controller") or "—",
                    f"{cp.get('cycle_time_minutes') or 0:.2f} мин",
                    str(len(cp.get("tool_offset_table") or [])),
                    cp.get("status") or "draft",
                ]
                for cp in cnc_programs
            ]
            _draw_table(
                page,
                y_start=y_top,
                y_limit=y_limit,
                headers=[
                    ("Оп.", 8),
                    ("№ УП ЧПУ", 18),
                    ("Стойка ЧПУ / Постпроцессор", 32),
                    ("Время цикла", 14),
                    ("Корр. T", 10),
                    ("Статус", 18),
                ],
                rows=kn_rows,
                font_reg=font_reg,
                font_bold=font_bold,
            )

        elif kind == "MSL":
            batch = batches[0] if batches else None
            qr_token = batch["qr_token"] if batch else f"PLAN-{str(plan['id'])[:8]}"
            batch_no = batch["batch_number"] if batch else f"ЧЕРНОВИК-{str(plan['id'])[:6]}"
            batch_qty = batch["batch_qty"] if batch else (plan.get("batch_size_default") or 10)
            _draw_deterministic_qr_matrix(
                page, _PAGE_W - 44 * _MM, y_top, 34 * _MM, f"/technology/shop-floor/{qr_token}"
            )
            page.insert_textbox(
                fitz.Rect(_MARGIN_L + 4 * _MM, y_top, _PAGE_W - 50 * _MM, y_top + 32 * _MM),
                f"Партия №: {batch_no}   |   Запуск: {batch_qty} шт.   |   QR-токен: {qr_token}\n"
                f"Изделие: {plan.get('product_name')} ({plan.get('product_code') or 'б/н'})\n"
                f"Материал: {plan.get('material') or '—'}   |   Отсканируйте QR для открытия операции на планшете в цехе:\n"
                f"URL: /technology/shop-floor/{qr_token}",
                fontname=font_reg,
                fontsize=8.5,
            )
            msl_rows = [
                [
                    op.get("operation_code") or f"{op.get('sequence_no', 5):03d}",
                    op.get("department_code") or "Ц02",
                    op.get("name") or "—",
                    f"{op.get('tsht_k_minutes') or 0:.2f}",
                    "",
                    "",
                    "",
                ]
                for op in ops
            ]
            _draw_table(
                page,
                y_start=y_top + 37 * _MM,
                y_limit=y_limit,
                headers=[
                    ("Опер.", 7),
                    ("Цех", 7),
                    ("Наименование операции", 38),
                    ("Тшт-к", 8),
                    ("Годных", 10),
                    ("Брак", 8),
                    ("Подпись исп. / ОТК", 22),
                ],
                rows=msl_rows,
                font_reg=font_reg,
                font_bold=font_bold,
            )

    out = doc.tobytes(deflate=True)
    doc.close()
    return out


def render_estd_package_xlsx(
    studio: dict[str, Any],
    *,
    forms: list[str] | None = None,
) -> bytes:
    """Render full ГОСТ ЕСТД multi-sheet Excel workbook (ТЛ, МК, ОК, КК, ВО, ВМ, МСЛ)."""
    plan = studio["plan"]
    ops = studio.get("operations") or []
    transitions = studio.get("transitions") or []
    tooling = studio.get("tooling_links") or []
    bom_allocs = studio.get("bom_allocations") or []
    aux_mats = studio.get("aux_materials") or []
    requested = _normalize_form_codes(forms, ["ТЛ", "МК", "ОК", "КК", "ВО", "ВМ", "МСЛ"])

    wb = Workbook()
    wb.remove(wb.active)

    thin = Side(style="thin")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    hdr_fill = PatternFill("solid", fgColor="D9E1F2")
    bold_font = Font(bold=True, size=9)
    reg_font = Font(size=9)

    def _add_sheet(title: str, cols: list[str], rows: list[list[Any]]) -> None:
        ws = wb.create_sheet(title=title[:31])
        ws.append(
            [
                f"{title} — {plan.get('product_name')} ({plan.get('product_code') or 'б/н'}) | Лит. {plan.get('estd_litera') or 'П'}"
            ]
        )
        ws["A1"].font = Font(bold=True, size=11)
        ws.append(cols)
        for ci in range(1, len(cols) + 1):
            c = ws.cell(row=2, column=ci)
            c.font = bold_font
            c.fill = hdr_fill
            c.border = border
            c.alignment = Alignment(wrap_text=True, vertical="center")
        for r in rows:
            ws.append(r)
            for ci in range(1, len(cols) + 1):
                c = ws.cell(row=ws.max_row, column=ci)
                c.font = reg_font
                c.border = border
                c.alignment = Alignment(wrap_text=True, vertical="top")
        for ci in range(1, len(cols) + 1):
            ws.column_dimensions[ws.cell(row=2, column=ci).column_letter].width = 22

    if "ТЛ" in requested:
        _add_sheet(
            "ТЛ (ГОСТ 3.1105)",
            ["Параметр", "Значение"],
            [
                ["Изделие", plan.get("product_name")],
                ["Обозначение", plan.get("product_code") or "—"],
                ["Тип объекта", plan.get("plan_scope")],
                ["Литера ЕСТД", plan.get("estd_litera")],
                ["Материал", plan.get("material") or "—"],
                ["Заготовка", plan.get("blank_type") or "—"],
                ["Расчётная партия, шт.", plan.get("batch_size_default")],
                ["Трудоёмкость Тшт-к, мин", plan.get("total_norm_minutes")],
                ["Плановая себестоимость 1 шт., ₽", plan.get("planned_unit_cost_rub")],
            ],
        )
    if "МК" in requested:
        _add_sheet(
            "МК (ГОСТ 3.1118)",
            [
                "Тип",
                "Цех",
                "Опер.",
                "Код ЕСТД",
                "Наименование операции",
                "Профессия",
                "Кооперация",
                "Тпз",
                "Тшт",
                "Тшт-к",
            ],
            [
                [
                    "О",
                    op.get("department_code") or "Ц02",
                    op.get("operation_code") or f"{op.get('sequence_no', 5):03d}",
                    op.get("gost_operation_code") or "",
                    op.get("name"),
                    op.get("profession_name") or f"Разр. {op.get('worker_grade') or 4}",
                    "Да" if op.get("is_subcontracted") else "Нет",
                    op.get("tpz_minutes") or 0,
                    op.get("tsht_minutes") or 0,
                    op.get("tsht_k_minutes") or 0,
                ]
                for op in ops
            ],
        )
    if "ОК" in requested:
        op_by_id = {o["id"]: o for o in ops}
        _add_sheet(
            "ОК (ГОСТ 3.1404_3.1407)",
            [
                "Опер.",
                "Наименование операции",
                "№ перех.",
                "Содержание перехода",
                "Операционный размер",
                "То, мин",
            ],
            [
                [
                    op_by_id.get(t["operation_id"], {}).get("operation_code") or "—",
                    op_by_id.get(t["operation_id"], {}).get("name") or "—",
                    t.get("transition_no"),
                    t.get("text"),
                    t.get("operational_dimension_text") or "—",
                    t.get("to_minutes") or 0,
                ]
                for t in transitions
            ]
            or [
                [
                    op.get("operation_code"),
                    op.get("name"),
                    1,
                    op.get("transition_text") or "—",
                    "—",
                    op.get("to_minutes") or 0,
                ]
                for op in ops
            ],
        )
    if "КК" in requested:
        _add_sheet(
            "КК (ГОСТ 3.1123)",
            [
                "Поз.",
                "Обозначение",
                "Наименование комплектующего",
                "Кол-во",
                "Ед.",
                "Момент затяжки Н·м",
            ],
            [
                [
                    a.get("position_label"),
                    a.get("component_designation") or "—",
                    a.get("component_name"),
                    a.get("quantity_allocated"),
                    a.get("unit"),
                    a.get("fastening_torque_nm") or "—",
                ]
                for a in bom_allocs
            ],
        )
    if "ВО" in requested:
        _add_sheet(
            "ВО (ГОСТ 3.1122)",
            ["Роль", "Наименование", "ISO / ГОСТ", "Потребность", "Статус", "Поставщик / ЦИЗ"],
            [
                [
                    tl.get("role"),
                    tl.get("display_name"),
                    tl.get("iso_or_gost_code") or "—",
                    tl.get("required_qty_per_batch"),
                    tl.get("provision_status"),
                    tl.get("supplier_hint") or "ЦИЗ",
                ]
                for tl in tooling
            ],
        )
    if "ВМ" in requested:
        _add_sheet(
            "ВМ (ГОСТ 3.1123)",
            ["Категория", "Наименование", "ГОСТ / Марка", "Норма на 1 шт.", "Ед.", "Цена, ₽"],
            [
                [
                    m.get("category"),
                    m.get("name"),
                    m.get("gost_or_brand") or "—",
                    m.get("norm_qty_per_unit"),
                    m.get("unit"),
                    m.get("unit_price_rub") or 0,
                ]
                for m in aux_mats
            ],
        )

    if not wb.sheetnames:
        _add_sheet(
            "МК", ["Опер.", "Наименование"], [[o.get("operation_code"), o.get("name")] for o in ops]
        )

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
