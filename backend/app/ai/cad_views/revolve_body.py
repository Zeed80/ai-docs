"""Тело вращения по полупрофилю вида/разреза — операция ядра `revolve`.

Масштабы раздельные: вдоль оси (линейные надписи) и по радиусу (надписи Ø)
— выпрямленное фото анизотропно (`revolve_profile.fit_axial_scale`).
Расточка — вторым профилем `bore_points`: ядро вращает его и вычитает.
"""

from __future__ import annotations

from typing import Any

from app.ai.cad_views.revolve_profile import HalfProfile


def accessible_inner(profile: HalfProfile) -> list[tuple[float, float]]:
    """Внутренний контур без полостей, не выходящих ни на один торец.

    Осевое отверстие тела вращения обрабатывается с торца: полость внутри,
    не открытая к торцам, — это местный разрез шпоночного паза или след
    радиального отверстия (part_02: «расточка» 3,3 мм на станциях 32–38 у
    сплошного вала), а не расточка. Радиальные отверстия — дело видов (D3).
    """
    points = list(profile.inner)
    if not points:
        return points
    near = 2.0 * profile.line_px
    runs: list[list[int]] = []
    for index, (_x, r) in enumerate(points):
        if r > 0.5 * profile.line_px:
            if runs and runs[-1][1] == index - 1:
                runs[-1][1] = index
            else:
                runs.append([index, index])
    out = list(points)
    for start, end in runs:
        opens = points[start][0] <= profile.x0 + near or points[end][0] >= profile.x1 - near
        if not opens:
            for index in range(start, end + 1):
                out[index] = (points[index][0], 0.0)
    return out


def _split_bore_runs(bore: list[dict[str, float]]) -> list[list[dict[str, float]]]:
    """Split a converted (r, z) bore polyline into contiguous r > 0 runs."""
    runs: list[list[dict[str, float]]] = []
    current: list[dict[str, float]] = []
    for pt in bore:
        if pt["r"] > 1e-6:
            current.append(dict(pt))
        else:
            if len(current) >= 2:
                runs.append(current)
            current = []
    if len(current) >= 2:
        runs.append(current)
    return runs


def revolve_points(
    profile: HalfProfile, axial_mm_per_px: float, radial_mm_per_px: float
) -> tuple[list[dict[str, float]], list[dict[str, float]]]:
    """(profile_points, bore_points) в мм: z от левого торца, r от оси."""

    def convert(points: list[tuple[float, float]]) -> list[dict[str, float]]:
        out: list[dict[str, float]] = []
        for x, r in points:
            z = round((x - profile.x0) * axial_mm_per_px, 4)
            radius = round(max(0.0, r) * radial_mm_per_px, 4)
            if out and abs(out[-1]["z"] - z) < 1e-6:
                if abs(out[-1]["r"] - radius) < 1e-6:
                    continue  # exact duplicate point
                if len(out) >= 2 and abs(out[-2]["z"] - z) < 1e-6:
                    # Collapse 3+ colinear vertical points at the same axial station.
                    out[-1]["r"] = radius
                    continue
                # Preserve true vertical shoulder (r1, z) -> (r2, z) without overwriting r1!
                out.append({"r": radius, "z": z})
                continue
            out.append({"r": radius, "z": z})
        return out

    outer = convert(profile.outer)
    bore = convert(accessible_inner(profile)) if profile.inner else []
    if bore and not any(p["r"] > 0 for p in bore):
        bore = []
    if bore and outer:
        length = outer[-1]["z"]
        end_tol = max(0.2, 1.5 * float(profile.line_px) * axial_mm_per_px)
        # Only extend past an end face when the bore actually opens to that end;
        # extending a blind bore blindly punches through the closed end wall!
        first_pos = next((i for i, p in enumerate(bore) if p["r"] > 1e-6), None)
        last_pos = next((i for i in range(len(bore) - 1, -1, -1) if bore[i]["r"] > 1e-6), None)
        if first_pos is not None and bore[first_pos]["z"] <= end_tol:
            bore[first_pos]["z"] = min(bore[first_pos]["z"], 0.0) - 0.05
        if last_pos is not None and bore[last_pos]["z"] >= length - end_tol:
            bore[last_pos]["z"] = max(bore[last_pos]["z"], length) + 0.05
        # Стенка не тоньше 0,05 мм: у тонкой стенки замер радиусов шумит.
        for point in bore:
            limit = max((p["r"] for p in outer if abs(p["z"] - point["z"]) <= 0.5), default=None)
            if limit is not None and point["r"] > limit - 0.05:
                point["r"] = max(0.0, limit - 0.05)
    return outer, bore


def revolve_candidate(
    outer: list[dict[str, float]], bore: list[dict[str, float]], label: str
) -> dict[str, Any]:
    params: dict[str, Any] = {"profile_points": outer}
    if bore and any(p["r"] > 0 for p in bore):
        runs = _split_bore_runs(bore)
        if len(runs) > 1:
            # Opposing / disconnected bores (e.g. left and right blind cavities)
            params["bore_runs"] = runs
        elif len(runs) == 1:
            params["bore_points"] = runs[0]
        else:
            params["bore_points"] = bore
    return {
        "candidate": {
            "features": [{"kind": "revolve", "params": params, "confidence": 0.7}],
            "score": 0.7,
            "label": label,
        },
        "confirm_assumptions": True,
        "metadata": {"source": "cad_views"},
    }
