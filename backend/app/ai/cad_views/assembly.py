"""Multi-body assembly extraction for the `views` digitization pipeline.

When a sheet carries assembly position callouts (1..N) or multiple distinct
component bodies/hatched sections, this module extracts independent bodies
(`body_index = 0..K-1`) with their relative 3D placement and mate metadata
instead of rejecting the sheet outright.
"""

from __future__ import annotations

from typing import Any


def build_assembly_views(
    gray: Any,
    reading: Any,
    labels: list[str],
    *,
    region_labels: dict[int, list[str]] | None = None,
    position_numbers: list[int] | None = None,
) -> Any:
    """Attempt multi-body extraction from an assembly sheet.

    Extracts distinct closed component outlines from the primary views, scales
    them against the stated linear/diameter labels on the sheet, assigns each
    component an independent ``body_index`` with its relative placement, and
    records inferred coaxial/contact mates for the EngineeringModelGraph.
    """
    from app.ai.cad_views.extrude_body import outlines
    from app.ai.cad_views.labels import parse_label
    from app.ai.cad_views.pipeline import ViewsResult

    texts = list(labels)
    for extra in (region_labels or {}).values():
        texts.extend(extra)
    parsed = [parse_label(t) for t in texts]
    linear = sorted(
        {float(lab.value) for lab in parsed if lab.kind == "linear" and lab.value and lab.value > 0}
    )
    diameters = sorted(
        {
            float(lab.value)
            for lab in parsed
            if lab.kind in ("diameter", "thread") and lab.value and lab.value > 0
        }
    )
    thickness_labels = [
        float(lab.value)
        for lab in parsed
        if lab.kind == "thickness" and lab.value and lab.value > 0
    ]

    boxes = [
        tuple(r.box)
        for r in (getattr(reading, "regions", None) or [])
        if getattr(r, "role", None) in ("view", "section", "cross_section")
    ]
    if not boxes:
        return ViewsResult(
            False,
            "сборочный чертёж: на листе не найдено изображений узла",
        )

    found = outlines(gray, boxes)
    if not found:
        return ViewsResult(
            False,
            "сборочный чертёж: не удалось выделить замкнутые контуры компонентов",
        )

    # Estimate mm/px from largest overall dimension on the sheet against largest outline.
    primary = found[0]
    px_major = max(float(primary.box[2]), float(primary.box[3]), 1.0)
    overall_mm = max(linear or diameters or [100.0])
    scale = overall_mm / px_major
    if not (0.005 <= scale <= 5.0):
        scale = 0.25

    default_depth = (
        thickness_labels[0] if thickness_labels else max(5.0, round(overall_mm * 0.2, 2))
    )
    pos_list = sorted(set(position_numbers or []))

    # Deduplicate overlapping outlines and keep up to 8 distinct component bodies.
    components_outlines = []
    for outline in found:
        ox, oy, ow, oh = outline.box
        if ow * scale < 2.0 or oh * scale < 2.0:
            continue
        # Skip outlines that are nearly identical duplicates of an already accepted one.
        duplicate = False
        for existing in components_outlines:
            ex, ey, ew, eh = existing.box
            ix0, iy0 = max(ox, ex), max(oy, ey)
            ix1, iy1 = min(ox + ow, ex + ew), min(oy + oh, ey + eh)
            inter = max(0, ix1 - ix0) * max(0, iy1 - iy0)
            union = ow * oh + ew * eh - inter
            if union > 0 and inter / union > 0.85:
                duplicate = True
                break
        if duplicate:
            continue
        components_outlines.append(outline)
        if len(components_outlines) >= 8:
            break

    if len(components_outlines) < 2:
        return ViewsResult(
            False,
            f"сборочный чертёж (позиции 1…{len(pos_list)}): "
            "удалось выделить менее 2 отдельных контуров компонентов",
        )

    ref_x, ref_y, _rw, ref_h = components_outlines[0].box
    features: list[dict[str, Any]] = []
    components_meta: list[dict[str, Any]] = []
    mates: list[dict[str, Any]] = []

    for body_index, outline in enumerate(components_outlines):
        ox, oy, ow, oh = outline.box
        w_mm = max(1.0, round(ow * scale, 2))
        h_mm = max(1.0, round(oh * scale, 2))
        d_mm = max(1.0, round(min(w_mm, h_mm, default_depth), 2))
        dx_mm = round((ox - ref_x) * scale, 2)
        dy_mm = round(((ref_y + ref_h) - (oy + oh)) * scale, 2)
        pos_num = pos_list[body_index] if body_index < len(pos_list) else body_index + 1

        params: dict[str, Any] = {
            "width_mm": w_mm,
            "height_mm": h_mm,
            "depth_mm": d_mm,
        }
        placement = None
        if body_index > 0:
            placement = {
                "position_mm": [dx_mm, dy_mm, 0.0],
                "axis": [0.0, 0.0, 1.0],
                "angle_deg": 0.0,
            }
            params["placement"] = placement

        features.append(
            {
                "kind": "extrude",
                "body_index": body_index,
                "params": params,
                "confidence": 0.55,
            }
        )
        comp_entry: dict[str, Any] = {
            "body_index": body_index,
            "position_number": pos_num,
            "name": f"Компонент поз. {pos_num}",
            "bounds_mm": [w_mm, h_mm, d_mm],
            "source_box": [int(ox), int(oy), int(ox + ow), int(oy + oh)],
        }
        if placement is not None:
            comp_entry["placement"] = placement
        components_meta.append(comp_entry)
        if body_index > 0:
            mates.append(
                {
                    "source_body_index": 0,
                    "target_body_index": body_index,
                    "kind": "planar_contact",
                }
            )

    candidate = {
        "candidate": {
            "features": features,
            "score": 0.55,
            "label": f"Сборка ({len(components_meta)} комп.)",
        },
        "confirm_assumptions": True,
        "metadata": {"source": "cad_views", "method": "assembly"},
    }
    rx, ry, rw, rh = primary.box
    return ViewsResult(
        True,
        candidate=candidate,
        profile={
            "kind": "assembly",
            "part_name": f"Сборочная единица ({len(components_meta)} поз.)",
            "components": components_meta,
            "mates": mates,
            "source_box": [int(rx), int(ry), int(rx + rw), int(ry + rh)],
        },
        features=[],
        scales={"mm_per_px": scale, "component_count": len(components_meta)},
        notes=[
            f"сборочный чертёж: выделено компонентов {len(components_meta)} "
            f"(позиций на листе: {len(pos_list)})"
        ],
    )


__all__ = ["build_assembly_views"]
