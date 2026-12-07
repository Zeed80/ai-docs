"""Inter-operational machining allowance & operational dimension calculator (ГОСТ 7505 / 2590 / 19903).

Builds a stage-by-stage operational dimension chain (e.g. rough turning -> finish turning ->
heat treatment -> rough grinding -> finish grinding) so shop-floor operation cards show exact
intermediate dimensions with allowances instead of final drawing dimensions.
"""

from __future__ import annotations

import math
import re
from typing import Any

# Standard material densities (kg/dm^3) for blank mass & KIM calculation
_DENSITY_KG_DM3: dict[str, float] = {
    "steel": 7.85,
    "stainless": 7.90,
    "cast_iron": 7.20,
    "aluminum": 2.75,
    "titanium": 4.50,
    "brass": 8.50,
    "bronze": 8.80,
}


def _detect_density(material: str | None) -> float:
    m = (material or "").lower()
    if any(k in m for k in ("д16", "амг", "амц", "ад31", "в95", "алюм", "6061", "7075")):
        return _DENSITY_KG_DM3["aluminum"]
    if any(k in m for k in ("вт", "титан", "ti-")):
        return _DENSITY_KG_DM3["titanium"]
    if any(k in m for k in ("латун", "лс59", "л63")):
        return _DENSITY_KG_DM3["brass"]
    if any(k in m for k in ("бронз", "браж", "броцс")):
        return _DENSITY_KG_DM3["bronze"]
    if any(k in m for k in ("сч", "вч", "чугун")):
        return _DENSITY_KG_DM3["cast_iron"]
    if any(k in m for k in ("12х18", "08х18", "нерж", "aisi", "304", "316")):
        return _DENSITY_KG_DM3["stainless"]
    return _DENSITY_KG_DM3["steel"]


def _parse_it_grade(tolerance: str | None, roughness_ra: float | None) -> int:
    if tolerance:
        m = re.search(r"(?:IT|[a-zA-Z]{1,2})(\d{1,2})", tolerance)
        if m:
            grade = int(m.group(1))
            if 5 <= grade <= 14:
                return grade
        if re.search(r"±\s*0[.,]0[01]", tolerance):
            return 6
        if re.search(r"±\s*0[.,]0[23]", tolerance):
            return 7
        if re.search(r"±\s*0[.,]0[5-9]", tolerance):
            return 9
    if roughness_ra is not None:
        if roughness_ra <= 0.4:
            return 6
        if roughness_ra <= 0.8:
            return 7
        if roughness_ra <= 1.6:
            return 8
        if roughness_ra <= 3.2:
            return 10
    return 11


def calculate_operational_dimensions(
    *,
    surface_type: str,
    nominal_mm: float,
    tolerance: str | None = None,
    roughness_ra: float | None = None,
    heat_treated: bool = False,
) -> dict[str, Any]:
    """Compute intermediate operational dimensions and allowances from blank to final size."""
    it_grade = _parse_it_grade(tolerance, roughness_ra)
    needs_grinding = (
        (roughness_ra is not None and roughness_ra <= 0.8) or it_grade <= 6 or heat_treated
    )
    needs_finish = (
        needs_grinding or (roughness_ra is not None and roughness_ra <= 3.2) or it_grade <= 9
    )

    stype = (surface_type or "external_cylinder").lower()
    is_internal = stype in {"hole", "blind_hole", "through_hole", "internal_cylinder"}
    is_diameter = is_internal or stype in {"external_cylinder", "external_cylindrical"}
    sign = -1.0 if is_internal else 1.0  # external shrinks during machining; internal grows

    # Build stages from final backwards to rough
    stages_rev: list[dict[str, Any]] = []
    cur_dim = float(nominal_mm)

    if needs_grinding:
        # Final grinding
        z_fin_g = 0.08 if is_diameter else 0.05
        stages_rev.append(
            {
                "stage": "Чистовое шлифование",
                "operation_type": "grinding",
                "allowance_mm": z_fin_g,
                "target_ra": roughness_ra or 0.4,
                "target_it": f"IT{min(it_grade, 6)}",
                "operational_dim_mm": round(cur_dim, 3),
                "dim_text": (
                    f"{'Ø' if is_diameter else ''}{cur_dim:.2f} {tolerance or 'h6'}; Ra {roughness_ra or 0.4}"
                ),
            }
        )
        cur_dim += sign * z_fin_g

        # Rough grinding
        z_rgh_g = 0.35 if is_diameter else 0.25
        stages_rev.append(
            {
                "stage": "Предварительное шлифование",
                "operation_type": "grinding",
                "allowance_mm": z_rgh_g,
                "target_ra": 1.6,
                "target_it": "IT8",
                "operational_dim_mm": round(cur_dim, 3),
                "dim_text": (
                    f"{'Ø' if is_diameter else ''}{cur_dim:.2f} {'+0,03' if is_internal else '-0,03'}; Ra 1.6"
                ),
            }
        )
        cur_dim += sign * z_rgh_g

        if heat_treated:
            stages_rev.append(
                {
                    "stage": "Термическая обработка (закалка + отпуск)",
                    "operation_type": "heat_treatment",
                    "allowance_mm": 0.0,
                    "target_ra": None,
                    "target_it": None,
                    "operational_dim_mm": round(cur_dim, 3),
                    "dim_text": f"Припуск под шлифование {(z_fin_g + z_rgh_g):.2f} мм",
                }
            )

    if needs_finish:
        z_fin = 0.8 if is_diameter else 0.5
        op_type = (
            "boring"
            if is_internal and nominal_mm >= 30
            else (
                "reaming"
                if is_internal and it_grade <= 8
                else ("turning" if is_diameter else "milling")
            )
        )
        stage_name = (
            "Чистовое развёртывание / растачивание"
            if is_internal
            else ("Чистовое точение" if is_diameter else "Чистовое фрезерование")
        )
        final_tol = tolerance if not needs_grinding else ("+0,10" if is_internal else "-0,10")
        stages_rev.append(
            {
                "stage": stage_name,
                "operation_type": op_type,
                "allowance_mm": z_fin,
                "target_ra": 1.6 if not needs_grinding else 3.2,
                "target_it": f"IT{it_grade}" if not needs_grinding else "IT10",
                "operational_dim_mm": round(cur_dim, 3),
                "dim_text": (
                    f"{'Ø' if is_diameter else ''}{cur_dim:.2f} {final_tol or '±0,05'}; "
                    f"Ra {roughness_ra or 1.6 if not needs_grinding else 3.2}"
                ),
            }
        )
        cur_dim += sign * z_fin

    # Roughing
    z_rough = 2.5 if is_diameter else 1.8
    rough_op = "drilling" if is_internal else ("turning" if is_diameter else "milling")
    rough_name = (
        "Сверление / черновое растачивание"
        if is_internal
        else ("Черновое точение" if is_diameter else "Черновое фрезерование")
    )
    stages_rev.append(
        {
            "stage": rough_name,
            "operation_type": rough_op,
            "allowance_mm": z_rough,
            "target_ra": 12.5,
            "target_it": "IT12",
            "operational_dim_mm": round(cur_dim, 3),
            "dim_text": (
                f"{'Ø' if is_diameter else ''}{cur_dim:.2f} {'+0,30' if is_internal else '-0,34'}; Ra 12.5"
            ),
        }
    )

    stages = list(reversed(stages_rev))
    total_allowance = round(sum(s["allowance_mm"] for s in stages), 3)
    blank_dim = round(cur_dim + sign * z_rough, 2)

    return {
        "surface_type": surface_type,
        "final_nominal_mm": nominal_mm,
        "it_grade": f"IT{it_grade}",
        "total_allowance_mm": total_allowance,
        "recommended_blank_dim_mm": max(1.0, blank_dim),
        "stages": stages,
    }


def calculate_blank_and_kim(
    *,
    part_class: str,
    material: str | None,
    overall_d_mm: float | None = None,
    overall_l_mm: float | None = None,
    overall_w_mm: float | None = None,
    overall_h_mm: float | None = None,
    sheet_thickness_mm: float | None = None,
    bend_count: int = 0,
    annual_program_qty: int = 100,
) -> dict[str, Any]:
    """Recommend blank type (прокат/лист/поковка), standard GOST, blank mass, part mass & KIM."""
    density = _detect_density(material)
    pclass = (part_class or "rotational").lower()

    if pclass == "sheet":
        s = max(0.5, float(sheet_thickness_mm or overall_h_mm or 3.0))
        l_mm = max(20.0, float(overall_l_mm or 200.0))
        w_mm = max(20.0, float(overall_w_mm or 120.0))
        # Flat pattern allowance for bends (K-factor = 0.42)
        bend_allowance = bend_count * (math.pi / 2.0) * (1.2 * s + 0.42 * s)
        blank_l = round(l_mm + bend_allowance + 10.0, 1)
        blank_w = round(w_mm + 10.0, 1)
        vol_blank_dm3 = (blank_l * blank_w * s) / 1_000_000.0
        vol_part_dm3 = (l_mm * w_mm * s * 0.82) / 1_000_000.0
        mass_blank = round(vol_blank_dm3 * density, 3)
        mass_part = round(vol_part_dm3 * density, 3)
        kim = round(min(0.95, mass_part / max(mass_blank, 0.001)), 3)
        return {
            "blank_type": "лист",
            "standard_gost": "ГОСТ 19903-2015 / ГОСТ 19904-90",
            "description": f"Лист s={s:g} мм, развёртка {blank_l:g}×{blank_w:g} мм ({material or 'Сталь 09Г2С'})",
            "dimensions": {"s_mm": s, "a_mm": blank_l, "b_mm": blank_w},
            "mass_blank_kg": mass_blank,
            "mass_part_kg": mass_part,
            "utilization_factor": kim,
            "bend_v_die_mm": round(s * 8.0, 1),
            "bend_force_tons_per_m": round(1.42 * 450.0 * (s**2) / max(s * 8.0, 4.0) / 10.0, 1),
        }

    if pclass == "prismatic":
        l_mm = max(20.0, float(overall_l_mm or 120.0))
        w_mm = max(20.0, float(overall_w_mm or 80.0))
        h_mm = max(10.0, float(overall_h_mm or 40.0))
        bl, bw, bh = round(l_mm + 8.0, 1), round(w_mm + 8.0, 1), round(h_mm + 6.0, 1)
        vol_blank_dm3 = (bl * bw * bh) / 1_000_000.0
        vol_part_dm3 = (l_mm * w_mm * h_mm * 0.62) / 1_000_000.0
        mass_blank = round(vol_blank_dm3 * density, 3)
        mass_part = round(vol_part_dm3 * density, 3)
        kim = round(min(0.92, mass_part / max(mass_blank, 0.001)), 3)
        btype = "отливка" if annual_program_qty >= 500 else "прокат (плита/полоса)"
        gost = "ГОСТ Р 53464-2009" if btype == "отливка" else "ГОСТ 19903-2015 / ГОСТ 103-2006"
        return {
            "blank_type": btype,
            "standard_gost": gost,
            "description": f"Плита {bl:g}×{bw:g}×{bh:g} мм ({material or 'Сталь 45'})",
            "dimensions": {"a_mm": bl, "b_mm": bw, "h_mm": bh},
            "mass_blank_kg": mass_blank,
            "mass_part_kg": mass_part,
            "utilization_factor": kim,
        }

    # Rotational (shaft / bushing / flange)
    d_mm = max(10.0, float(overall_d_mm or 60.0))
    l_mm = max(10.0, float(overall_l_mm or 120.0))
    # Round up to nearest standard rolled bar diameter
    std_bars = [
        12,
        16,
        20,
        22,
        25,
        28,
        30,
        32,
        36,
        40,
        45,
        50,
        55,
        60,
        65,
        70,
        75,
        80,
        90,
        100,
        110,
        120,
        130,
        140,
        150,
        160,
        180,
        200,
        220,
        250,
        300,
    ]
    target_d = d_mm + 5.0
    blank_d = next((b for b in std_bars if b >= target_d), math.ceil(target_d / 10.0) * 10.0)
    blank_l = round(l_mm + 6.0, 1)
    vol_blank_dm3 = (math.pi * (blank_d / 2.0) ** 2 * blank_l) / 1_000_000.0
    vol_part_dm3 = (math.pi * (d_mm / 2.0) ** 2 * l_mm * 0.68) / 1_000_000.0
    mass_blank = round(vol_blank_dm3 * density, 3)
    mass_part = round(vol_part_dm3 * density, 3)
    kim = round(min(0.92, mass_part / max(mass_blank, 0.001)), 3)
    btype = (
        "штамповка"
        if annual_program_qty >= 1000
        else ("поковка" if blank_d >= 160 else "прокат (круг)")
    )
    gost = "ГОСТ 7505-89" if btype in {"штамповка", "поковка"} else "ГОСТ 2590-2006"
    return {
        "blank_type": btype,
        "standard_gost": gost,
        "description": f"Круг Ø{blank_d:g} {gost}, L={blank_l:g} мм ({material or 'Сталь 45'})",
        "dimensions": {"d_mm": blank_d, "l_mm": blank_l},
        "mass_blank_kg": mass_blank,
        "mass_part_kg": mass_part,
        "utilization_factor": kim,
    }
