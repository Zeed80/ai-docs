"""Multi-controller CNC Postprocessor, Tool Offset Sheet Generator & 2D G-Code Backplot Analyzer.

Supports 5 industrial CNC dialects used in Russian machine-building:
  - fanuc      : Fanuc 0i-TF / 31i (.nc)
  - siemens    : Siemens Sinumerik 828D / 840D sl (.mpf)
  - haas       : Haas NGC (.nc)
  - heidenhain : Heidenhain TNC 640 (.h)
  - baltsystem : Отечественная УЧПУ «Балт-Систем» NC-210 / NC-230 (.nc)
"""

from __future__ import annotations

import math
import re
from typing import Any

CNC_DIALECTS: dict[str, dict[str, str]] = {
    "fanuc": {
        "controller": "Fanuc 0i-TF / 31i",
        "postprocessor": "Fanuc_ISO_Metric_v2",
        "ext": "nc",
    },
    "siemens": {
        "controller": "Siemens Sinumerik 840D / 828D",
        "postprocessor": "Sinumerik_840D_MPF_v2",
        "ext": "mpf",
    },
    "haas": {
        "controller": "Haas NGC",
        "postprocessor": "Haas_NGC_ISO_v2",
        "ext": "nc",
    },
    "heidenhain": {
        "controller": "Heidenhain TNC 640",
        "postprocessor": "Heidenhain_TNC640_v2",
        "ext": "h",
    },
    "baltsystem": {
        "controller": "Балт-Систем NC-210 / NC-230",
        "postprocessor": "BaltSystem_NC210_GOST_v2",
        "ext": "nc",
    },
}

CNC_CAPABLE_OP_TYPES = {
    "turning",
    "milling",
    "drilling",
    "boring",
    "grinding",
    "laser_cutting",
    "bending",
    "plasma_cutting",
}


def detect_controller_dialect(
    cnc_system: str | None,
    requested: str | None = None,
) -> tuple[str, str, str]:
    """Resolve (dialect_key, controller_label, postprocessor_name) from user request or machine passport."""
    req = (requested or "").strip().lower()
    if req in CNC_DIALECTS:
        meta = CNC_DIALECTS[req]
        return req, meta["controller"], meta["postprocessor"]

    raw = (cnc_system or "").lower()
    if "siemens" in raw or "sinumerik" in raw or "828" in raw or "840" in raw:
        key = "siemens"
    elif "haas" in raw:
        key = "haas"
    elif "heidenhain" in raw or "tnc" in raw:
        key = "heidenhain"
    elif "балт" in raw or "balt" in raw or "nc-210" in raw or "nc210" in raw or "нц" in raw:
        key = "baltsystem"
    else:
        key = "fanuc"
    meta = CNC_DIALECTS[key]
    return key, cnc_system or meta["controller"], meta["postprocessor"]


def file_extension_for_controller(cnc_controller: str | None) -> str:
    key, _, _ = detect_controller_dialect(cnc_controller)
    return CNC_DIALECTS.get(key, CNC_DIALECTS["fanuc"])["ext"]


def _extract_diameter_mm(texts: list[str], default: float = 50.0) -> float:
    for t in texts:
        m = re.search(r"[ØøDdДд]\s*(\d+(?:[.,]\d+)?)", t or "")
        if m:
            val = float(m.group(1).replace(",", "."))
            if 2.0 <= val <= 1500.0:
                return val
    return default


def _extract_length_mm(texts: list[str], default: float = 120.0) -> float:
    for t in texts:
        m = re.search(r"[LlЛл]\s*=?\s*(\d+(?:[.,]\d+)?)", t or "")
        if m:
            val = float(m.group(1).replace(",", "."))
            if 5.0 <= val <= 3000.0:
                return val
    return default


def synthesize_cnc_program(
    *,
    product_name: str,
    product_code: str | None,
    material: str | None,
    blank_type: str | None,
    op_code: str,
    op_name: str,
    op_type: str,
    machine_name: str | None,
    machine_cnc: str | None,
    fixture_name: str | None,
    transitions: list[dict[str, Any]],
    tooling_links: list[dict[str, Any]],
    dialect: str | None = None,
) -> dict[str, Any]:
    """Generate a realistic, commented G-code program, tool offset sheet, and 2D backplot analysis."""
    d_key, controller_label, post_name = detect_controller_dialect(machine_cnc, dialect)
    is_lathe = op_type == "turning" or "токар" in op_name.lower()
    is_laser = op_type in {"laser_cutting", "plasma_cutting"} or "лазер" in op_name.lower()

    texts = [blank_type or ""] + [
        f"{t.get('text') or ''} {t.get('operational_dimension_text') or ''}" for t in transitions
    ]
    dia = _extract_diameter_mm(texts, default=48.0 if is_lathe else 80.0)
    length = _extract_length_mm(texts, default=120.0)

    # Build Tool Offset Table (Карта наладки инструмента ЧПУ)
    cutting_links = [lnk for lnk in tooling_links if lnk.get("role") in {"cutting", "auxiliary"}]
    tool_offset_table: list[dict[str, Any]] = []
    for idx, tl in enumerate(cutting_links[:8], start=1):
        vc = 180 if is_lathe else 140
        t_dia = _extract_diameter_mm(
            [tl.get("display_name") or "", tl.get("iso_or_gost_code") or ""], default=12.0
        )
        rpm = min(
            4500,
            max(300, round((1000.0 * vc) / (math.pi * max(t_dia if not is_lathe else dia, 6.0)))),
        )
        tool_offset_table.append(
            {
                "t_number": f"T{idx:02d}",
                "h_offset": f"H{idx:02d}",
                "d_offset": f"D{idx:02d}",
                "tool_name": tl.get("display_name") or f"Инструмент T{idx:02d}",
                "iso_code": tl.get("iso_or_gost_code") or "ISO",
                "diameter_mm": round(t_dia, 1),
                "overhang_mm": 45.0 if is_lathe else 55.0,
                "vc_m_min": vc,
                "rpm": rpm,
                "feed": 0.18 if is_lathe else 380,
                "provision_status": tl.get("provision_status") or "in_stock",
            }
        )

    if not tool_offset_table:
        if is_lathe:
            tool_offset_table = [
                {
                    "t_number": "T01",
                    "h_offset": "H01",
                    "d_offset": "D01",
                    "tool_name": "Резец проходной черновой CNMG 120408",
                    "iso_code": "CNMG120408-PM",
                    "diameter_mm": 0.8,
                    "overhang_mm": 40.0,
                    "vc_m_min": 180,
                    "rpm": 1200,
                    "feed": 0.22,
                    "provision_status": "in_stock",
                },
                {
                    "t_number": "T02",
                    "h_offset": "H02",
                    "d_offset": "D02",
                    "tool_name": "Резец проходной чистовой DNMG 150604",
                    "iso_code": "DNMG150604-PF",
                    "diameter_mm": 0.4,
                    "overhang_mm": 40.0,
                    "vc_m_min": 220,
                    "rpm": 1500,
                    "feed": 0.10,
                    "provision_status": "in_stock",
                },
            ]
        elif is_laser:
            tool_offset_table = [
                {
                    "t_number": "T01",
                    "h_offset": "H01",
                    "d_offset": "D01",
                    "tool_name": "Сопло лазерное Ø1.5 мм (N2/O2)",
                    "iso_code": "NOZZLE-D1.5",
                    "diameter_mm": 0.15,
                    "overhang_mm": 1.0,
                    "vc_m_min": 0,
                    "rpm": 0,
                    "feed": 3200,
                    "provision_status": "in_stock",
                },
            ]
        else:
            tool_offset_table = [
                {
                    "t_number": "T01",
                    "h_offset": "H01",
                    "d_offset": "D01",
                    "tool_name": "Фреза торцевая Ø50 Z=5",
                    "iso_code": "APMT1604-D50",
                    "diameter_mm": 50.0,
                    "overhang_mm": 55.0,
                    "vc_m_min": 160,
                    "rpm": 1020,
                    "feed": 420,
                    "provision_status": "in_stock",
                },
                {
                    "t_number": "T02",
                    "h_offset": "H02",
                    "d_offset": "D02",
                    "tool_name": "Фреза концевая тв. сплав Ø12 Z=4",
                    "iso_code": "EM-4F-D12",
                    "diameter_mm": 12.0,
                    "overhang_mm": 45.0,
                    "vc_m_min": 140,
                    "rpm": 3700,
                    "feed": 550,
                    "provision_status": "in_stock",
                },
            ]

    digits = re.sub(r"\D", "", op_code) or "005"
    prog_no = f"O1{digits.zfill(3)[:3]}"
    safe_code = re.sub(r"[^A-Za-z0-9_.-]+", "_", product_code or "PART")[:24]

    lines: list[str] = []
    if d_key == "siemens":
        prog_no = f"OP{digits.zfill(3)}_{safe_code}"
        lines.append(f"%_N_{prog_no}_MPF")
        lines.append(f"; Изделие: {product_name} ({product_code or 'б/н'})")
        lines.append(f"; Операция: {op_code} {op_name} | Станок: {machine_name or 'ЧПУ'}")
        lines.append(
            f"; Материал: {material or 'Сталь'} | Оснастка: {fixture_name or 'Стандартная'}"
        )
        lines.append("G71 G90 G40 G54")
    elif d_key == "heidenhain":
        prog_no = f"PGM_{digits.zfill(3)}"
        lines.append(f"BEGIN PGM {prog_no} MM")
        lines.append(f"; {product_name} ({product_code or 'б/н'}) - Оп. {op_code} {op_name}")
        lines.append(f"BLK FORM 0.1 Z X0 Y0 Z-{round(dia / 2, 1)}")
        lines.append(f"BLK FORM 0.2 X{round(length, 1)} Y{round(dia, 1)} Z0")
    else:
        lines.append("%")
        lines.append(f"{prog_no} ({product_code or 'PART'} - OP.{op_code})")
        lines.append(f"(ИЗДЕЛИЕ: {product_name})")
        lines.append(f"(ОПЕРАЦИЯ: {op_code} {op_name})")
        lines.append(
            f"(СТАНОК: {machine_name or controller_label} | ОСНАСТКА: {fixture_name or 'ГОСТ 21495'})"
        )
        lines.append(
            f"(МАТЕРИАЛ: {material or 'Сталь 45'} | ЗАГОТОВКА: {blank_type or 'По чертежу'})"
        )
        if d_key == "baltsystem":
            lines.append("G90 G71 G40 G80 G54 (УЧПУ БАЛТ-СИСТЕМ NC-210)")
        elif is_lathe:
            lines.append("G21 G99 G40 G80 G54 G18")
        else:
            lines.append("G00 G17 G21 G40 G49 G80 G90 G54")

    # Emit realistic toolpaths per operation family
    if is_lathe:
        t1 = tool_offset_table[0]
        t2 = tool_offset_table[1] if len(tool_offset_table) > 1 else t1
        r_blank = round(dia + 4.0, 2)
        r_mid = round(dia + 0.8, 2)
        r_fin = round(dia, 2)
        r_step = round(max(12.0, dia * 0.72), 2)
        l_step = round(length * 0.45, 2)
        l_tot = round(length, 2)

        lines.append("")
        lines.append(f"(ПЕРЕХОД 1: ПОДРЕЗКА ТОРЦА И ЧЕРНОВОЕ ТОЧЕНИЕ - {t1['tool_name']})")
        if d_key == "siemens":
            lines.append(f'T="{t1["t_number"]}" D1 M6')
            lines.append(f"G96 S{t1['vc_m_min']} LIMS=3000 M3 M8")
        else:
            lines.append(f"{t1['t_number']}01 ({t1['iso_code']})")
            lines.append("G50 S3000")
            lines.append(f"G96 S{t1['vc_m_min']} M03 M08")
        lines.append(f"G00 X{r_blank + 4:.1f} Z2.0")
        lines.append(f"G01 Z0.0 F{t1['feed']}")
        lines.append("G01 X-1.0 F0.15")
        lines.append(f"G00 X{r_blank:.1f} Z2.0")
        lines.append(f"G01 X{r_mid:.1f} Z0.0 F{t1['feed']}")
        lines.append(f"G01 Z-{l_tot:.1f} F{t1['feed']}")
        lines.append(f"G00 X{r_blank + 4:.1f}")
        lines.append("G00 Z2.0")
        lines.append(f"G01 X{r_step + 0.8:.1f} Z0.0 F{t1['feed']}")
        lines.append(f"G01 Z-{l_step:.1f} F{t1['feed']}")
        lines.append(f"G01 X{r_mid:.1f}")
        lines.append("G00 X120.0 Z80.0 M09")

        lines.append("")
        lines.append(f"(ПЕРЕХОД 2: ЧИСТОВОЕ ТОЧЕНИЕ В РАЗМЕР - {t2['tool_name']})")
        if d_key == "siemens":
            lines.append(f'T="{t2["t_number"]}" D1 M6')
            lines.append(f"G96 S{t2['vc_m_min']} LIMS=3500 M3 M8")
        else:
            lines.append(f"{t2['t_number']}02 ({t2['iso_code']})")
            lines.append(f"G96 S{t2['vc_m_min']} M03 M08")
        lines.append(f"G00 X{r_step - 2:.1f} Z2.0")
        lines.append(f"G01 Z0.0 F{t2['feed']}")
        lines.append(f"G01 X{r_step:.1f} Z-1.0 F{t2['feed']} (ФАСКА 1x45)")
        lines.append(f"G01 Z-{l_step:.1f}")
        lines.append(f"G01 X{r_fin - 2:.1f}")
        lines.append(f"G01 X{r_fin:.1f} Z-{l_step + 1:.1f}")
        lines.append(f"G01 Z-{l_tot:.1f}")
        lines.append(f"G00 X{r_blank + 10:.1f} Z100.0 M09")
    elif is_laser:
        w = round(length, 1)
        h = round(dia, 1)
        lines.append("")
        lines.append("(ЛАЗЕРНЫЙ РАСКРОЙ КОНТУРА И ОТВЕРСТИЙ)")
        lines.append("G00 X0.0 Y0.0")
        lines.append("G00 X20.0 Y20.0 (ВРЕЗКА ОТВЕРСТИЯ 1)")
        lines.append("M03 S1000 (ЛАЗЕР ВКЛ)")
        lines.append("G01 X26.0 Y20.0 F2800")
        lines.append("G02 X26.0 Y20.0 I-6.0 J0.0 F2800")
        lines.append("M05 (ЛАЗЕР ВЫКЛ)")
        lines.append(f"G00 X{w - 20:.1f} Y20.0 (ВРЕЗКА ОТВЕРСТИЯ 2)")
        lines.append("M03 S1000")
        lines.append(f"G01 X{w - 14:.1f} Y20.0 F2800")
        lines.append(f"G02 X{w - 14:.1f} Y20.0 I-6.0 J0.0 F2800")
        lines.append("M05")
        lines.append("G00 X-4.0 Y0.0 (НАРУЖНЫЙ КОНТУР)")
        lines.append("M03 S1000")
        lines.append("G01 X0.0 Y0.0 F3200")
        lines.append(f"G01 X{w:.1f} Y0.0 F3200")
        lines.append(f"G01 X{w:.1f} Y{h:.1f}")
        lines.append(f"G01 X0.0 Y{h:.1f}")
        lines.append("G01 X0.0 Y0.0")
        lines.append("M05")
        lines.append("G00 X0.0 Y0.0")
    else:
        # Milling / Drilling / Grinding / Machining Center (XY + Z)
        t1 = tool_offset_table[0]
        t2 = tool_offset_table[1] if len(tool_offset_table) > 1 else t1
        w = round(length, 1)
        h = round(dia, 1)

        lines.append("")
        lines.append(f"(ПЕРЕХОД 1: ФРЕЗЕРОВАНИЕ БАЗОВОЙ ПЛОСКОСТИ - {t1['tool_name']})")
        if d_key == "heidenhain":
            lines.append(f"TOOL CALL 1 Z S{t1['rpm']}")
            lines.append("L X-15 Y15 Z50 R0 FMAX M03 M08")
            lines.append(f"L Z-1.0 F{t1['feed']}")
            lines.append(f"L X{w + 15:.1f} Y15 F{t1['feed']}")
            lines.append(f"L Y{h - 15:.1f} F{t1['feed']}")
            lines.append("L X-15 FMAX")
        else:
            if d_key == "siemens":
                lines.append(f'T="{t1["t_number"]}" D1 M6')
            else:
                lines.append(f"{t1['t_number']} M06 ({t1['iso_code']})")
            lines.append(f"S{t1['rpm']} M03 M08")
            lines.append("G00 X-15.0 Y15.0")
            lines.append(f"G43 {t1['h_offset']} Z50.0")
            lines.append(f"G01 Z-1.0 F{max(120, round(t1['feed'] * 0.4))}")
            lines.append(f"G01 X{w + 15:.1f} Y15.0 F{t1['feed']}")
            lines.append(f"G01 Y{h - 15:.1f}")
            lines.append("G01 X-15.0")
            lines.append("G00 Z50.0 M09")

        lines.append("")
        lines.append(f"(ПЕРЕХОД 2: КОНТУР И КАРМАН - {t2['tool_name']})")
        if d_key == "heidenhain":
            lines.append(f"TOOL CALL 2 Z S{t2['rpm']}")
            lines.append("L X10 Y10 Z50 R0 FMAX M03 M08")
            lines.append(f"L Z-6.0 F{t2['feed']}")
            lines.append(f"L X{w - 10:.1f} Y10 F{t2['feed']}")
            lines.append(f"L X{w - 10:.1f} Y{h - 10:.1f}")
            lines.append(f"L X10 Y{h - 10:.1f}")
            lines.append("L X10 Y10")
            lines.append("L Z80 FMAX M09")
        else:
            if d_key == "siemens":
                lines.append(f'T="{t2["t_number"]}" D1 M6')
            else:
                lines.append(f"{t2['t_number']} M06 ({t2['iso_code']})")
            lines.append(f"S{t2['rpm']} M03 M08")
            lines.append("G00 X10.0 Y10.0")
            lines.append(f"G43 {t2['h_offset']} Z50.0")
            lines.append(f"G01 Z-6.0 F{max(100, round(t2['feed'] * 0.35))}")
            lines.append(f"G01 X{w - 10:.1f} Y10.0 F{t2['feed']}")
            lines.append(f"G01 X{w - 10:.1f} Y{h - 10:.1f}")
            lines.append(f"G01 X10.0 Y{h - 10:.1f}")
            lines.append("G01 X10.0 Y10.0")
            lines.append("G00 Z80.0 M09")

    # Add user transition notes as explicit blocks
    for idx, tr in enumerate(transitions[:6], start=1):
        txt = (tr.get("text") or "").strip().replace("(", "[").replace(")", "]")
        dim = (tr.get("operational_dimension_text") or "").strip()
        if txt:
            comment = f"{idx}. {txt[:90]}" + (f" [{dim}]" if dim else "")
            lines.append(f"; {comment}" if d_key in {"siemens", "heidenhain"} else f"({comment})")

    # Program end
    lines.append("")
    if d_key == "heidenhain":
        lines.append("M05")
        lines.append(f"END PGM {prog_no} MM")
    elif d_key == "baltsystem":
        lines.append("M05 M09")
        lines.append("M02")
        lines.append("%")
    else:
        lines.append("M05 M09")
        if d_key == "haas":
            lines.append("G00 G53 Z0.")
        lines.append("M30")
        if d_key != "siemens":
            lines.append("%")

    gcode = "\n".join(lines)
    analysis = analyze_gcode(gcode, is_lathe=is_lathe)
    return {
        "program_number": prog_no,
        "cnc_controller": controller_label,
        "postprocessor_name": post_name,
        "gcode_preview": gcode,
        "cycle_time_minutes": analysis["estimated_cycle_minutes"],
        "tool_offset_table": tool_offset_table,
        "analysis": analysis,
    }


def analyze_gcode(gcode: str, *, is_lathe: bool = False) -> dict[str, Any]:
    """Parse ISO G-code / Heidenhain blocks to extract 2D backplot segments, cycle time & safety checks."""
    raw_lines = (gcode or "").splitlines()
    x = 0.0
    y = 0.0
    z = 0.0
    mode = "rapid"
    feed = 300.0
    tool = "T01"
    rapid_len = 0.0
    cut_len = 0.0
    tool_changes = 0

    has_metric = False
    has_abs = False
    has_spindle = False
    has_coolant = False
    has_end = False

    segments: list[dict[str, Any]] = []

    coord_re = re.compile(r"([XYZIJKFSTGM])\s*(-?\d+(?:\.\d+)?)")

    for line_no, raw in enumerate(raw_lines, start=1):
        # Strip comments (...) and ;...
        clean = re.sub(r"\([^)]*\)", "", raw).split(";")[0].strip().upper()
        if not clean:
            continue
        if "G21" in clean or "G71" in clean or " MM" in clean:
            has_metric = True
        if "G90" in clean or "BEGIN PGM" in clean:
            has_abs = True
        if "M03" in clean or "M3" in clean or "M04" in clean or "M4" in clean:
            has_spindle = True
        if "M08" in clean or "M8" in clean:
            has_coolant = True
        if "M30" in clean or "M02" in clean or "M2" in clean or "END PGM" in clean:
            has_end = True

        tokens = coord_re.findall(clean)
        if not tokens:
            continue

        nx, ny, nz = x, y, z
        moved = False
        seg_mode = mode

        for letter, val_str in tokens:
            val = float(val_str)
            if letter == "G":
                gi = int(round(val))
                if gi == 0:
                    mode = "rapid"
                    seg_mode = "rapid"
                elif gi == 1:
                    mode = "cut"
                    seg_mode = "cut"
                elif gi in (2, 3):
                    mode = "arc"
                    seg_mode = "arc"
            elif letter == "T":
                t_num = f"T{int(val):02d}"
                if t_num != tool:
                    tool_changes += 1
                    tool = t_num
            elif letter == "F" and val > 0:
                feed = val
            elif letter == "X":
                nx = val
                moved = True
            elif letter == "Y":
                ny = val
                moved = True
            elif letter == "Z":
                nz = val
                moved = True

        if "FMAX" in clean:
            seg_mode = "rapid"
        elif clean.startswith("L ") and "FMAX" not in clean:
            seg_mode = "cut"

        if moved:
            dist = math.sqrt((nx - x) ** 2 + (ny - y) ** 2 + (nz - z) ** 2)
            if seg_mode == "rapid":
                rapid_len += dist
            else:
                cut_len += dist

            # Project to 2D backplot plane: lathe=(Z, X/2), mill/laser=(X, Y)
            px1, py1 = (z, x / 2.0) if is_lathe else (x, y)
            px2, py2 = (nz, nx / 2.0) if is_lathe else (nx, ny)
            if abs(px2 - px1) > 1e-4 or abs(py2 - py1) > 1e-4:
                segments.append(
                    {
                        "idx": len(segments) + 1,
                        "line_no": line_no,
                        "mode": seg_mode,
                        "x1": round(px1, 2),
                        "y1": round(py1, 2),
                        "x2": round(px2, 2),
                        "y2": round(py2, 2),
                        "z": round(nz, 2),
                        "tool": tool,
                        "code": raw.strip()[:60],
                    }
                )
            x, y, z = nx, ny, nz

    xs = [p for s in segments for p in (s["x1"], s["x2"])] or [0.0, 100.0]
    ys = [p for s in segments for p in (s["y1"], s["y2"])] or [0.0, 50.0]

    # Physics-based cycle time estimate
    eff_feed = feed * 1000.0 if (is_lathe and feed < 5.0) else max(feed, 80.0)
    rapid_min = rapid_len / 6000.0
    cut_min = cut_len / max(eff_feed, 80.0)
    cycle_min = round(max(0.5, rapid_min + cut_min + tool_changes * 0.2 + 0.35), 2)

    safety_checks = [
        {"code": "METRIC", "ok": has_metric, "label": "Метрическая система (G21 / G71 / MM)"},
        {"code": "ABS", "ok": has_abs, "label": "Абсолютные координаты (G90)"},
        {"code": "SPINDLE", "ok": has_spindle, "label": "Включение шпинделя / луча (M03/M04)"},
        {
            "code": "COOLANT",
            "ok": has_coolant or not has_spindle,
            "label": "Управление СОЖ (M08/M09)",
        },
        {"code": "END", "ok": has_end, "label": "Корректный конец программы (M30 / M02 / END PGM)"},
    ]

    return {
        "plane": "XZ" if is_lathe else "XY",
        "segments": segments[:400],
        "bounds": {
            "min_x": round(min(xs), 2),
            "max_x": round(max(xs), 2),
            "min_y": round(min(ys), 2),
            "max_y": round(max(ys), 2),
        },
        "rapid_length_mm": round(rapid_len, 1),
        "cut_length_mm": round(cut_len, 1),
        "tool_changes": tool_changes,
        "estimated_cycle_minutes": cycle_min,
        "line_count": len(raw_lines),
        "safety_checks": safety_checks,
    }
