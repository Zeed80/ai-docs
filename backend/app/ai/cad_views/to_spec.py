"""Результат метода `views` → спек в схеме ридера (`EngineeringDrawingSpec`).

Метод строит тело сам, но общий путь спека (`_build_spec_solid`) даёт то,
чего у прямого построения нет: граф модели и 3D-редактор, проверку B-Rep
против спека, лист по ЕСКД из тела, свойства для техпроцесса. Метод,
выдающий тот же спек, что и ридер, встаёт в конвейер без второго пути
(решение оператора: «пока параллельно, чтобы потом просто заменить»).

Каждое значение несёт свидетельство — рамку изображения на листе, по
которому оно измерено. Чего спек не выражает (вторая полость, разделённая
перемычкой), — в `optional_unresolved`, а не молча теряется.
"""

from __future__ import annotations

from typing import Any


def _sections(
    points: list[dict[str, float]], evidence: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Ломаная (r, z) → сечения: площадка — Ø и длина, наклон — конус."""
    sections: list[dict[str, Any]] = []
    for a, b in zip(points, points[1:]):
        length = float(b["z"]) - float(a["z"])
        if length <= 1e-6 or a["r"] <= 0 or b["r"] <= 0:
            continue
        section: dict[str, Any] = {
            "diameter_mm": round(2.0 * float(a["r"]), 4),
            "length_mm": round(length, 4),
            "evidence": evidence,
        }
        end = 2.0 * float(b["r"])
        if abs(end - section["diameter_mm"]) > 0.01 * max(end, section["diameter_mm"]):
            section["taper"] = {"kind": "end_diameter", "end_diameter_mm": round(end, 4)}
        sections.append(section)
    return sections


def _format_thread_designation(raw_text: str, value: float, pitch: float | None) -> str:
    """Build a canonical GOST/ISO thread designation accepted by cad-kernel.

    ``text.split()[0]`` turned spaced OCR strings like ``"M 24×1,5-6g"`` into
    bare ``"M"``, which cad-kernel rejected.
    """
    import re

    compact = re.sub(r"([MМ])\s+(\d)", r"\1\2", str(raw_text or "").strip())
    compact = compact.replace("×", "x").replace("х", "x").replace("Х", "x").replace(",", ".")
    m = re.search(
        r"[MМ]\d+(?:\.\d+)?(?:x\d+(?:\.\d+)?)?(?:-[0-9A-Za-z]+)?",
        compact,
    )
    if m:
        return m.group(0).replace("М", "M")[:40]
    if pitch:
        return f"M{value:g}x{pitch:g}"
    return f"M{value:g}"


def _threads(
    outer: list[dict[str, Any]], bore: list[dict[str, Any]], label_texts: list[str]
) -> None:
    """Резьба по надписи «M…» — на одном сечении с ближайшим номинальным Ø
    (наружном или расточке): одна надпись — одна резьба."""
    from app.ai.cad_views.labels import parse_label

    seen_values: set[tuple[float, float | None]] = set()
    for text in label_texts:
        label = parse_label(text)
        if label.kind != "thread" or not label.value:
            continue
        key = (round(float(label.value), 3), round(float(label.pitch), 3) if label.pitch else None)
        if key in seen_values:
            continue
        candidates = [
            (abs(section["diameter_mm"] - label.value), section, internal)
            for sections, internal in ((outer, False), (bore, True))
            for section in sections
            if not section.get("taper") and not section.get("thread")
        ]
        # Allow slightly undersized measured thread steps (down to 15% below nominal)
        # while keeping tight upper bound (+5%).
        candidates = [
            c
            for c in candidates
            if (label.value * 0.85 <= c[1]["diameter_mm"] <= label.value * 1.05)
            or c[0] <= 0.12 * label.value
        ]
        if not candidates:
            continue
        _gap, section, internal = min(candidates, key=lambda c: c[0])
        designation = _format_thread_designation(text, float(label.value), label.pitch)
        thread: dict[str, Any] = {
            "designation": designation,
            "nominal_diameter_mm": label.value,
            "internal": internal,
        }
        if label.pitch:
            thread["pitch_mm"] = label.pitch
        section["thread"] = thread
        section["diameter_mm"] = label.value
        seen_values.add(key)


def enrich_revolve_candidate_threads(
    candidate_dict: dict[str, Any],
    outer_pts: list[dict[str, float]],
    bore_pts: list[dict[str, float]],
    label_texts: list[str],
) -> int:
    """Attach external/internal `thread` features directly onto a `cad_views`
    revolve FeatureTreeCandidate using the same `_threads` matcher as `views_to_spec`.
    """
    outer_secs = _sections(outer_pts, [])
    bore_secs = _sections(bore_pts, []) if bore_pts else []
    _threads(outer_secs, bore_secs, label_texts)
    feats = candidate_dict.get("candidate", {}).get("features")
    if not isinstance(feats, list):
        return 0
    existing = {
        (
            f.get("params", {}).get("spec"),
            round(float(f.get("params", {}).get("axial_start_mm") or 0.0), 1),
        )
        for f in feats
        if f.get("kind") == "thread"
    }
    added = 0
    for sections, internal in ((outer_secs, False), (bore_secs, True)):
        z_cursor = 0.0
        for sec in sections:
            length = float(sec.get("length_mm") or 0.0)
            thr = sec.get("thread")
            if isinstance(thr, dict) and length > 0.5:
                spec_str = str(thr.get("designation") or f"M{thr.get('nominal_diameter_mm'):g}")
                key = (spec_str, round(z_cursor, 1))
                if key not in existing:
                    params: dict[str, Any] = {
                        "axial_start_mm": round(z_cursor, 3),
                        "length_mm": round(length, 3),
                        "diameter_mm": round(float(thr["nominal_diameter_mm"]), 3),
                        "internal": internal,
                        "spec": spec_str,
                    }
                    if thr.get("pitch_mm"):
                        params["pitch_mm"] = float(thr["pitch_mm"])
                    feats.append({"kind": "thread", "params": params, "confidence": 0.65})
                    existing.add(key)
                    added += 1
            z_cursor += length
    return added


def _views_list(
    profile: dict[str, Any],
    evidence: list[dict[str, Any]],
    reading: Any | None = None,
) -> list[dict[str, Any]]:
    """Build the spec ``views[]`` list from all recognized sheet regions."""
    views: list[dict[str, Any]] = []
    regions = getattr(reading, "regions", None) if reading is not None else None
    if regions:
        role_map = {
            "view": "front",
            "section": "section",
            "cross_section": "section",
            "detail": "detail",
            "detail_view": "detail",
        }
        for idx, reg in enumerate(regions):
            role = str(getattr(reg, "role", "") or "")
            if role not in role_map:
                continue
            name = str(getattr(reg, "name", "") or "").lower()
            kind = role_map[role]
            if kind == "front":
                if "сверху" in name or "план" in name or "top" in name:
                    kind = "top"
                elif "слева" in name or "сбоку" in name or "справа" in name or "side" in name:
                    kind = "side"
            box = getattr(reg, "box", None)
            reg_ev = (
                [{"image_index": 0, "bbox": [float(v) for v in box]}]
                if box and len(box) == 4
                else evidence
            )
            views.append(
                {
                    "kind": kind,
                    "view_id": f"views-{idx + 1}",
                    "label": getattr(reg, "name", None) or None,
                    "relation": "primary" if idx == 0 else "projected",
                    "evidence": reg_ev,
                }
            )
    if not views:
        views = [
            {
                "kind": "section" if profile.get("role") == "section" else "front",
                "view_id": "views-main",
                "relation": "primary",
                "evidence": evidence,
            }
        ]
    return views


def views_to_spec(
    result: Any,
    label_texts: list[str],
    *,
    source_box: tuple[int, int, int, int] | None,
    reading: Any | None = None,
) -> dict[str, Any] | None:
    """Спек по результату метода (rotation, extrude, prismatic, assembly)."""
    evidence = [{"image_index": 0, "bbox": [float(v) for v in source_box]}] if source_box else []
    unresolved: list[str] = []
    profile = result.profile or {}
    if profile.get("kind") == "vlm_spec" and isinstance(profile.get("spec"), dict):
        return dict(profile["spec"])
    kind = profile.get("kind")

    if kind == "assembly":
        components = profile.get("components") or []
        parts: list[dict[str, Any]] = []
        for comp in components:
            if not isinstance(comp, dict):
                continue
            bounds = comp.get("bounds_mm") or [20.0, 20.0, 20.0]
            part_entry: dict[str, Any] = {
                "body_index": int(comp.get("body_index", len(parts))),
                "name": str(
                    comp.get("name") or f"Поз. {comp.get('position_number', len(parts) + 1)}"
                ),
                "type": "plate",
                "profile": {
                    "shape": "rectangle",
                    "width_mm": max(1.0, float(bounds[0])),
                    "height_mm": max(1.0, float(bounds[1])),
                    "thickness_mm": max(1.0, float(bounds[2])),
                },
            }
            if isinstance(comp.get("placement"), dict):
                part_entry["placement"] = comp["placement"]
            parts.append(part_entry)
        if not parts:
            return None
        return {
            "schema_version": 1,
            "part": str(profile.get("part_name") or "Сборочная единица"),
            "main_view": parts[0],
            "parts": parts,
            "views": _views_list(profile, evidence, reading),
            "optional_unresolved": unresolved,
            "unresolved": [],
        }

    if kind == "prismatic":
        body_mm = profile.get("body_mm") or profile.get("bounds_mm") or []
        if len(body_mm) < 3:
            return None
        bx, by, bz = (max(1.0, float(body_mm[i])) for i in range(3))
        placed: list[dict[str, Any]] = []
        cand_features = ((result.candidate or {}).get("candidate") or {}).get("features") or []
        for feat in cand_features:
            if not isinstance(feat, dict):
                continue
            fkind = feat.get("kind")
            fparams = feat.get("params") or {}
            pl = fparams.get("placement")
            if fkind in ("hole", "pocket", "boss") and isinstance(pl, dict):
                item: dict[str, Any] = {
                    "kind": fkind,
                    "profile": fparams.get("profile") or "circle",
                    "origin_mm": [float(v) for v in pl.get("origin") or [0.0, 0.0, 0.0]],
                    "axis": [float(v) for v in pl.get("axis") or [0.0, 0.0, 1.0]],
                    "ref": [float(v) for v in pl.get("ref") or [1.0, 0.0, 0.0]],
                    "evidence": evidence,
                }
                for key in ("diameter_mm", "width_mm", "height_mm", "depth_mm", "through"):
                    if fparams.get(key) is not None:
                        item[key] = fparams[key]
                placed.append(item)
        body: dict[str, Any] = {
            "type": "plate",
            "profile": {
                "shape": "rectangle",
                "width_mm": round(bx, 3),
                "height_mm": round(by, 3),
                "thickness_mm": round(bz, 3),
            },
        }
        if placed:
            body["placed_features"] = placed
        return {
            "schema_version": 1,
            "part": "",
            "main_view": body,
            "views": _views_list(profile, evidence, reading),
            "optional_unresolved": unresolved,
            "unresolved": [],
        }

    if kind == "extrude":
        holes = []
        placed_extrude = []
        for feature in result.features or []:
            params = feature.get("params") or {}
            fkind = feature.get("kind")
            if fkind == "hole" and "diameter_mm" in params:
                hole_item: dict[str, Any] = {
                    "center_x_mm": float(params["center_x_mm"]),
                    "center_y_mm": float(params["center_y_mm"]),
                    "diameter_mm": float(params["diameter_mm"]),
                    "evidence": evidence,
                }
                if params.get("through") is False and params.get("depth_mm") is not None:
                    hole_item["depth_mm"] = float(params["depth_mm"])
                holes.append(hole_item)
            elif fkind in ("pocket", "boss") and params.get("width_mm") and params.get("height_mm"):
                placed_extrude.append(
                    {
                        "kind": fkind,
                        "profile": params.get("profile") or "rectangle",
                        "origin_mm": [
                            float(params.get("center_x_mm") or 0.0),
                            float(params.get("center_y_mm") or 0.0),
                            float(profile["thickness_mm"]),
                        ],
                        "axis": [0.0, 0.0, -1.0 if fkind == "pocket" else 1.0],
                        "ref": [1.0, 0.0, 0.0],
                        "width_mm": float(params["width_mm"]),
                        "height_mm": float(params["height_mm"]),
                        "depth_mm": float(params.get("depth_mm") or profile["thickness_mm"]),
                        "evidence": evidence,
                    }
                )
        body = {
            "type": "plate",
            "profile": {
                "shape": "sketch",
                "sketch": [
                    {
                        key: value
                        for key, value in segment.items()
                        if key in ("kind", "to", "center", "clockwise")
                    }
                    for segment in profile.get("sketch") or []
                ],
                "thickness_mm": float(profile["thickness_mm"]),
                "holes": holes,
            },
        }
        if placed_extrude:
            body["placed_features"] = placed_extrude
    else:
        outer = profile.get("outer") or []
        if len(outer) < 2:
            return None
        body = {"type": "rotation", "outer": _sections(outer, evidence)}
        bore = profile.get("bore") or []
        length = float(outer[-1]["z"])
        extra_bore_placed: list[dict[str, Any]] = []
        if bore:
            # Расточки — участки r > 0; основная идёт в bore[], встречная со
            # второго торца сохраняется в placed_features, а не теряется.
            runs: list[list[dict[str, float]]] = []
            for point in bore:
                if point["r"] > 0:
                    if runs and runs[-1] and runs[-1][-1]["r"] > 0:
                        runs[-1].append(point)
                    else:
                        runs.append([point])
                else:
                    runs.append([])
            runs = [run for run in runs if len(run) >= 2]
            opened = [run for run in runs if run[0]["z"] <= 0.15 or run[-1]["z"] >= length - 0.15]
            if opened:
                chosen = max(opened, key=lambda run: run[-1]["z"] - run[0]["z"])
                clipped = [{"r": p["r"], "z": min(max(p["z"], 0.0), length)} for p in chosen]
                from_right = chosen[0]["z"] > 0.15
                start = clipped[0]["z"]
                shifted = [{"r": p["r"], "z": p["z"] - start} for p in clipped]
                body["bore"] = _sections(shifted, evidence)
                if from_right:
                    body["bore_from_end"] = "right"
                    body["bore_start_mm"] = 0.0
                    body["bore_blind"] = True
                elif clipped[-1]["z"] < length - 0.15:
                    body["bore_blind"] = True
                for run in runs:
                    if run is chosen:
                        continue
                    r_z0 = min(max(run[0]["z"], 0.0), length)
                    r_z1 = min(max(run[-1]["z"], 0.0), length)
                    depth = r_z1 - r_z0
                    max_d = round(2.0 * max(p["r"] for p in run), 3)
                    if depth > 0.1 and (r_z0 <= 0.15 or r_z1 >= length - 0.15):
                        from_r = r_z0 > 0.15
                        extra_bore_placed.append(
                            {
                                "kind": "hole",
                                "profile": "circle",
                                "origin_mm": [0.0, 0.0, length if from_r else 0.0],
                                "axis": [0.0, 0.0, -1.0 if from_r else 1.0],
                                "ref": [1.0, 0.0, 0.0],
                                "diameter_mm": max_d,
                                "depth_mm": round(depth, 3),
                                "through": False,
                                "evidence": evidence,
                            }
                        )
                    else:
                        unresolved.append(
                            f"замкнутая полость Ø{max_d:.1f} на {r_z0:.1f}…{r_z1:.1f} мм "
                            "не открыта к торцам — требует проверки"
                        )
        _threads(body["outer"], body.get("bore") or [], label_texts)
        chamfers = []
        for ch in profile.get("chamfers") or []:
            if not isinstance(ch, dict) or not ch.get("size_mm"):
                continue
            loc = ch.get("location")
            if loc not in ("left_end", "right_end", "shoulder", "bore_mouth"):
                continue
            ch_entry: dict[str, Any] = {
                "size_mm": float(ch["size_mm"]),
                "angle_deg": float(ch.get("angle_deg") or 45.0),
                "location": loc,
                "evidence": evidence,
            }
            for opt in ("at_z_mm", "at_diameter_mm"):
                if ch.get(opt) is not None:
                    ch_entry[opt] = float(ch[opt])
            chamfers.append(ch_entry)
        if chamfers:
            body["chamfers"] = chamfers
        fillets = []
        for fl in profile.get("fillets") or []:
            if not isinstance(fl, dict) or not fl.get("radius_mm"):
                continue
            loc = fl.get("location") or "shoulder"
            if loc not in ("shoulder", "left_end", "right_end", "bore"):
                continue
            fl_entry: dict[str, Any] = {
                "radius_mm": float(fl["radius_mm"]),
                "location": loc,
                "evidence": evidence,
            }
            for opt in ("at_z_mm", "at_diameter_mm"):
                if fl.get(opt) is not None:
                    fl_entry[opt] = float(fl[opt])
            fillets.append(fl_entry)
        if fillets:
            body["fillets"] = fillets
        placed = list(extra_bore_placed)
        for feature in result.features or []:
            if feature.get("kind") not in ("hole", "pocket", "boss"):
                continue
            item = {
                "kind": feature["kind"],
                "profile": feature.get("profile") or "circle",
                "origin_mm": [float(v) for v in feature["origin_mm"]],
                "axis": [float(v) for v in feature["axis"]],
                "ref": [float(v) for v in feature.get("ref") or [1.0, 0.0, 0.0]],
                "evidence": evidence,
            }
            for key in ("diameter_mm", "width_mm", "height_mm", "depth_mm", "through"):
                if feature.get(key) is not None:
                    item[key] = feature[key]
            placed.append(item)
        if placed:
            body["placed_features"] = placed
    return {
        "schema_version": 1,
        "part": "",
        "main_view": body,
        "views": _views_list(profile, evidence, reading),
        "optional_unresolved": unresolved,
        "unresolved": [],
    }


__all__ = ["views_to_spec"]
