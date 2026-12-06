"""Размерные линии вдоль оси тела вращения — по геометрии листа, без текста.

Надпись говорит «сколько», а какую пару станций она мерит — говорит место её
размерной линии. Без него на листе не в масштабе надпись привязывается к
ближайшему по длине звену и промахивается (шпиндель 793539cc_p013: «10» от
торца нарисовано 14 мм, а уступ за канавкой — ровно 10 мм от неё). Размерная
линия — тонкая горизонталь вне контура со стрелками на концах; её концы
лежат на выносных линиях, которые идут от контура детали. Пара выносных —
пара станций.
"""

from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any


@dataclass
class AxialSpan:
    """Размер вдоль оси: столбцы двух выносных (px листа) и строка линии."""

    a: float
    b: float
    row: float

    @property
    def length(self) -> float:
        return self.b - self.a


def _runs(mask: Any) -> list[tuple[int, int]]:
    import numpy as np

    edges = np.diff(np.concatenate([[0], mask.astype(np.int8), [0]]))
    return list(zip(np.where(edges == 1)[0].tolist(), (np.where(edges == -1)[0] - 1).tolist()))


def axial_spans(
    gray: Any,
    x0: float,
    x1: float,
    axis: float,
    radius_at: Callable[[float], float],
    line: float,
    reach: float,
    stations: list[float] | None = None,
) -> list[AxialSpan]:
    """Размерные линии вдоль горизонтальной оси вида (координаты листа).

    ``radius_at(x)`` — радиус контура детали в столбце x (px), ``reach`` —
    насколько далеко от оси искать ряды размеров (px)."""
    import cv2
    import numpy as np

    from app.ai.cad_views.section_material import ink_mask

    g = np.asarray(gray)
    height, width = g.shape[:2]
    pad = 0.08 * (x1 - x0) + 10 * line
    cx0, cx1 = int(max(0, x0 - pad)), int(min(width, x1 + pad))
    cy0, cy1 = int(max(0, axis - reach)), int(min(height, axis + reach))
    if cx1 - cx0 < 10 or cy1 - cy0 < 10:
        return []
    ink = ink_mask(g[cy0:cy1, cx0:cx1], line).astype(np.uint8)
    step = max(2.0, line)
    long = max(9, int(round(5 * step)))
    horizontal = cv2.morphologyEx(ink, cv2.MORPH_OPEN, np.ones((1, long), np.uint8))
    vertical = cv2.morphologyEx(ink, cv2.MORPH_OPEN, np.ones((long, 1), np.uint8))
    a_axis = axis - cy0

    def outline_r(column: float) -> float:
        # Радиус у столбца — наибольший в окрестности: выносная у уступа
        # начинается от большей ступени.
        x = column + cx0
        window = 2 * step
        return max(radius_at(x - window), radius_at(x), radius_at(x + window))

    # Выносные — вертикали, ближний к оси конец которых у контура детали.
    count, _labels, stats, _c = cv2.connectedComponentsWithStats(vertical, 8)
    witnesses: list[tuple[float, int, int]] = []
    for index in range(1, count):
        left, top, w, h, _area = (int(v) for v in stats[index])
        if w > 3 * step:
            continue
        column = left + (w - 1) / 2.0
        near = 0.0 if top <= a_axis <= top + h else min(abs(top - a_axis), abs(top + h - a_axis))
        r = outline_r(column)
        # Выносная начинается у контура; с зазором (учебные листы рисуют её
        # отступив от детали: золотник p014 — 51 px при линии 6 px) — только
        # на станции профиля: чужая вертикаль с зазором делила размер 60
        # синтетического вала надвое.
        if r <= 0 or near > r + 12 * step:
            continue
        if near > r + 4 * step and not any(
            abs(column + cx0 - x) <= 2 * step for x in (stations or [])
        ):
            continue
        witnesses.append((column, top, top + h - 1))

    # Размерные линии — горизонтали вне контура.
    count, labels_h, stats, _c = cv2.connectedComponentsWithStats(horizontal, 8)
    spans: list[AxialSpan] = []
    for index in range(1, count):
        left, top, w, h, _area = (int(v) for v in stats[index])
        if h > 3 * step:
            continue
        # Строка линии — по средней половине: стрелки на концах утолщают
        # компоненту, и её середина уходит со штриха.
        middle = labels_h[top : top + h, left + w // 4 : left + 3 * w // 4 + 1] == index
        # Строка с наибольшим заполнением: низ цифр надписи касается линии.
        filled = middle.sum(axis=1)
        best = np.nonzero(filled >= 0.8 * filled.max())[0] if filled.size and filled.max() else []
        row = top + float(np.mean(best)) if len(best) else top + (h - 1) / 2.0
        columns = np.arange(left, left + w, max(1, w // 40))
        if any(abs(row - a_axis) <= outline_r(float(c)) + 1.5 * step for c in columns):
            continue
        crossing = sorted(
            column
            for column, w_top, w_bottom in witnesses
            if left - 2 * step <= column <= left + w - 1 + 2 * step
            and w_top - step <= row <= w_bottom + step
        )
        merged: list[float] = []
        for column in crossing:
            if merged and column - merged[-1] <= 2 * step:
                continue
            merged.append(column)
        # Толщина самой размерной линии — по середине горизонтали (стрелки
        # на концах её утолщают): стрелка — штрих заметно толще этой линии.
        thin = []
        for c in columns[len(columns) // 4 : 3 * len(columns) // 4 + 1]:
            r0 = int(max(0, row - 2 * step))
            for s, e in _runs(ink[r0 : int(row + 2 * step) + 1, int(c)] > 0):
                if s + r0 <= row + 1 and e + r0 >= row - 1:
                    thin.append(e - s + 1)
        # Нижняя четверть: надпись над линией местами сливается с ней.
        width_px = float(np.percentile(thin, 25)) if thin else 1.0
        # Концы размера — выносные со стрелкой на этой линии; чужая выносная,
        # пересекающая линию без стрелки, размер не делит (цепочка в один ряд
        # — делит: стрелки у каждой выносной).
        arrowed = [c for c in merged if _arrow(ink, c, row, +1, step, width_px)]
        for a, b in zip(arrowed, arrowed[1:]):
            if b - a >= 2 * step:
                spans.append(AxialSpan(a + cx0, b + cx0, row + cy0))
    return spans


def _arrow(ink: Any, column: float, row: float, inward: int, step: float, width_px: float) -> bool:
    """Стрелка у конца размерной линии — внутри или снаружи пары выносных:
    рядом с концом штрих выше и ниже линии толще самой линии."""
    import numpy as np

    height, width = ink.shape
    r0, r1 = int(max(0, row - 4 * step)), int(min(height, row + 4 * step + 1))
    for direction in (inward, -inward):
        thickest = 0
        for offset in np.arange(1.5 * step, 6 * step, 1.0):
            x = int(round(column + direction * offset))
            if not 0 <= x < width:
                break
            runs = [
                (s, e)
                for s, e in _runs(ink[r0:r1, x] > 0)
                if s + r0 <= row + step and e + r0 >= row - step
            ]
            if runs:
                thickest = max(thickest, max(e - s + 1 for s, e in runs))
        if thickest >= max(3.0, 2.5 * width_px):
            return True
    return False


def match_spans(
    spans: list[tuple[float, float]],
    labels: list[float],
    scale: float | None = None,
    spread: float = 2.0,
    slack_px: float = 0.0,
) -> list[tuple[float, float, float]]:
    """Надписи — размерным линиям по порядку длин: [(a, b, надпись)].

    Лист не в масштабе искажает пропорции, но не порядок: размер больше —
    линия длиннее (шпиндель: 33, 135, 152, 226, 809, 1200 px — «2», «10»,
    «14», «22», «85», «127»). Сопоставление — монотонное с пропусками:
    наибольшее число пар при наименьшем отклонении от общего масштаба
    (наибольшая надпись — наибольшая линия, или заданный ``scale`` мм/px),
    не дальше чем в ``spread`` раз."""
    import math

    ordered = sorted(spans, key=lambda s: s[1] - s[0])
    values = sorted(v for v in labels if v > 0)
    if not ordered or not values:
        return []
    if scale is not None and spread <= 1.1:
        # Лист в масштабе: каждой линии — ближайшая надпись в 1,5 %; порядок
        # длин не нужен, а ложная линия соседнего ряда при нём «крадёт»
        # надпись у настоящей (part_01: «16» ушло линии 15,8 мм).
        out = []
        for a, b in ordered:
            mm = (b - a) * scale
            nearest = min(values, key=lambda v: abs(v - mm))
            # Допуск — 1,5 % или две толщины линии: у коротких размеров
            # погрешность концов в пикселях больше доли (shaft-2: «20» — 19,6).
            if abs(nearest - mm) <= max(0.015 * nearest, slack_px * scale):
                out.append((a, b, nearest))
        return out
    if scale is None:
        scale = values[-1] / max(1e-9, ordered[-1][1] - ordered[-1][0])
    n, m = len(ordered), len(values)
    # best[i][j] — (число пар, −отклонение) для первых i линий и j надписей.
    best = [[(0, 0.0)] * (m + 1) for _ in range(n + 1)]
    move = [[0] * (m + 1) for _ in range(n + 1)]
    for i in range(1, n + 1):
        for j in range(1, m + 1):
            options = [(best[i - 1][j], 1), (best[i][j - 1], 2)]
            px = ordered[i - 1][1] - ordered[i - 1][0]
            ratio = values[j - 1] / max(1e-9, px * scale)
            if 1.0 / spread <= ratio <= spread:
                count, cost = best[i - 1][j - 1]
                options.append(((count + 1, cost - abs(math.log(ratio))), 3))
            best[i][j], move[i][j] = max(options, key=lambda o: o[0])
    out = []
    i, j = n, m
    while i > 0 and j > 0:
        if move[i][j] == 3:
            out.append((ordered[i - 1][0], ordered[i - 1][1], values[j - 1]))
            i, j = i - 1, j - 1
        elif move[i][j] == 1:
            i -= 1
        else:
            j -= 1
    return out[::-1]


def stations_from_spans(
    stations: list[float],
    matched: list[tuple[float, float, float]],
    tolerance: float,
    interpolate: bool = True,
    primary_stations: list[float] | None = None,
    priority_spans: list[tuple[float, float, float]] | None = None,
) -> dict[float, float]:
    """{станция px: номинал мм} — от левого и правого торцов по размерам,
    привязанным к парам станций.

    ``primary_stations`` — основные вертикальные уступы (предпочитаются при
    привязке выносных линий, когда рядом с уступом есть узкая канавка/галтель).
    ``priority_spans`` — напрямую прочитанные спаны (имеют приоритет при
    распространении номиналов по графу станций).
    """
    raw = sorted(set(stations))
    if len(raw) < 2:
        return {}
    primary_set = set(primary_stations or [])
    # Точки одной станции (уступ замером — две близкие точки, край канавки
    # у уступа) — одна станция: иначе два размера к одному уступу ложились
    # на разные точки и разводили его (shaft-4: 19,86 → 15 при 20 → 20).
    groups: list[list[float]] = []
    for x in raw:
        if groups and x - groups[-1][-1] <= tolerance:
            groups[-1].append(x)
        else:
            groups.append([x])

    # Representative of each cluster: prefer a primary shoulder vertex if present.
    def _rep(group: list[float]) -> float:
        prim = [x for x in group if x in primary_set]
        return prim[0] if prim else group[0]

    points = [_rep(g) for g in groups]
    member = {x: _rep(g) for g in groups for x in g}

    def nearest(x: float) -> float | None:
        if primary_set:
            prim_candidates = [p for p in raw if p in primary_set and abs(p - x) <= tolerance]
            if prim_candidates:
                best_p = min(prim_candidates, key=lambda p: abs(p - x))
                return member[best_p]
        best = min(raw, key=lambda p: abs(p - x))
        return member[best] if abs(best - x) <= tolerance else None

    priority_keys: set[tuple[float, float, float]] = set()
    for a, b, value in priority_spans or []:
        pa, pb = nearest(a), nearest(b)
        if pa is not None and pb is not None and pa != pb:
            priority_keys.add((min(pa, pb), max(pa, pb), round(float(value), 4)))

    edges: list[tuple[float, float, float, bool]] = []
    for a, b, value in matched:
        pa, pb = nearest(a), nearest(b)
        if pa is None or pb is None or pa == pb:
            continue
        key = (min(pa, pb), max(pa, pb), round(float(value), 4))
        edges.append((key[0], key[1], float(value), key in priority_keys))

    known: dict[float, float] = {points[0]: 0.0}
    # If an overall span connects both ends (points[0] -> points[-1]), seed the
    # right datum immediately so chains referenced from the right face resolve
    # even when intermediate steps are not connected from the left face.
    overall_edges = [e for e in edges if e[0] == points[0] and e[1] == points[-1]]
    if overall_edges:
        # Prefer priority (directly read) overall span if present.
        overall_edges.sort(key=lambda e: (not e[3], -e[2]))
        known[points[-1]] = overall_edges[0][2]

    conflicts: set[tuple[float, float, float]] = set()
    # Propagate priority (direct) edges first, largest spans first, then heuristic edges.
    edges.sort(key=lambda e: (not e[3], -e[2]))
    changed = True
    while changed:
        changed = False
        for a, b, value, _is_pri in edges:
            if a in known and b not in known:
                known[b] = known[a] + value
                changed = True
            elif b in known and a not in known:
                known[a] = known[b] - value
                changed = True
            elif (
                a in known
                and b in known
                and abs(known[b] - known[a] - value) > max(0.01 * value, 0.15)
            ):
                conflicts.add((a, b, value))
    # Противоречащих размеров много — привязка по порядку длин неверна.
    if len(known) < 2 or (edges and 3 * len(conflicts) > len(edges)):
        return {}
    fixed = sorted(known)
    if any(known[q] <= known[p] for p, q in zip(fixed, fixed[1:])):
        return {}
    out = dict(known)
    for x in points if interpolate else []:
        if x in out:
            continue
        left = [p for p in fixed if p < x]
        right = [p for p in fixed if p > x]
        if left and right:
            p, q = left[-1], right[0]
            out[x] = known[p] + (known[q] - known[p]) * (x - p) / (q - p)
    return {x: out[member[x]] for x in raw if member[x] in out}


def scale_from_spans(
    spans: list[tuple[float, float]], labels: list[float], share: float = 0.015
) -> tuple[float | None, int]:
    """(мм/px, число размерных линий, объяснённых надписями) — масштаб вдоль
    оси по самим размерным линиям.

    На листе с плотным рядом близких Ø (24,5; 25; 29,5 … 35) масштаб по Ø
    подбирается неверно (вал-шестерня part_01: на 12 %), а цепочка размеров
    при верном масштабе сходится вся — 16, 56, 54, 14,5, 18, 23,5 и 182."""
    values = sorted({v for v in labels if v > 0})
    lengths = [b - a for a, b in spans if b - a > 0]
    if not values or not lengths:
        return None, 0
    best: tuple[int, float, float] | None = None
    for px in lengths:
        for value in values:
            scale = value / px
            hits, residual = 0, 0.0
            for other in lengths:
                mm = other * scale
                nearest = min(values, key=lambda v: abs(v - mm))
                if abs(nearest - mm) <= share * nearest:
                    hits += 1
                    residual += abs(nearest - mm) / nearest
            key = (hits, -residual, scale)
            if best is None or key[:2] > best[:2]:
                best = key
    return (best[2], best[0]) if best else (None, 0)


SPAN_LABELS_PROMPT = (
    "На картинке — пронумерованные фрагменты технического чертежа (#1, #2, …). "
    "В каждом фрагменте показана ОДНА горизонтальная размерная линия со стрелками "
    "и размерная надпись прямо над ней (или рядом). "
    "Для КАЖДОГО номера выпиши ТОЛЬКО размерную надпись этой размерной линии, "
    "точно как написано (с запятой/точкой, допусками, Ø/R/M, если они есть). "
    "Не выписывай соседние чужие размеры, которые случайно попали в край кадра. "
    "Если над этой размерной линией числа нет или оно неразборчиво — верни null. "
    'Ответ — ОДНОЙ строкой JSON: {"items": [{"n": 1, "text": "16"}, ...]}'
)

SPAN_LABELS_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "items": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "n": {"type": "integer"},
                    "text": {"type": ["string", "null"]},
                },
                "required": ["n", "text"],
            },
        }
    },
    "required": ["items"],
}


def _dedupe_spans(spans: list[AxialSpan], line: float) -> list[AxialSpan]:
    """Схлопнуть почти совпадающие размерные линии (одна и та же пара выносных)."""
    ordered = sorted(spans, key=lambda s: (round(s.row), round(s.a), round(s.b)))
    out: list[AxialSpan] = []
    tol = max(2.0 * line, 4.0)
    for span in ordered:
        if any(
            abs(span.a - other.a) <= tol
            and abs(span.b - other.b) <= tol
            and abs(span.row - other.row) <= 2.0 * tol
            for other in out
        ):
            continue
        out.append(span)
    return out


def build_span_contact_sheet(
    image: Any,
    spans: list[AxialSpan],
    line: float,
    *,
    max_spans: int = 20,
    tile_w: int = 420,
    tile_h: int = 130,
) -> tuple[Any, list[AxialSpan]]:
    """Собрать пронумерованный контакт-лист вырезов над найденными размерными линиями.

    Возвращает ``(PIL.Image, selected_spans)``, где номер ``i + 1`` на картинке
    соответствует ``selected_spans[i]``.
    """
    import cv2
    import numpy as np
    from PIL import Image

    g = np.asarray(image)
    height, width = g.shape[:2]
    selected = _dedupe_spans(spans, line)[:max_spans]
    if not selected:
        return Image.new("RGB", (tile_w, tile_h), (255, 255, 255)), []

    cols = 2 if len(selected) <= 10 else 3
    rows = (len(selected) + cols - 1) // cols
    margin = 10
    canvas_w = cols * tile_w + (cols + 1) * margin
    canvas_h = rows * tile_h + (rows + 1) * margin
    canvas = np.full((canvas_h, canvas_w, 3), 245, dtype=np.uint8)

    band_above = max(12.0 * line, 48.0)
    band_below = max(4.0 * line, 18.0)
    for idx, span in enumerate(selected):
        span_len = max(1.0, span.b - span.a)
        pad_x = max(6.0 * line, 0.14 * span_len, 24.0)
        x0 = int(max(0, math.floor(span.a - pad_x)))
        x1 = int(min(width, math.ceil(span.b + pad_x)))
        y0 = int(max(0, math.floor(span.row - band_above)))
        y1 = int(min(height, math.ceil(span.row + band_below)))
        if x1 - x0 < 4 or y1 - y0 < 4:
            continue
        crop_gray = g[y0:y1, x0:x1]
        crop_bgr = cv2.cvtColor(crop_gray, cv2.COLOR_GRAY2BGR)
        # Подсветить саму целевую размерную линию тонкой синей полосой под ней,
        # чтобы модель точно знала, к какой линии относится номер.
        line_y = int(round(span.row - y0))
        ax = int(round(span.a - x0))
        bx = int(round(span.b - x0))
        if 0 <= line_y < crop_bgr.shape[0]:
            cv2.line(
                crop_bgr,
                (max(0, ax), min(crop_bgr.shape[0] - 1, line_y + 2)),
                (min(crop_bgr.shape[1] - 1, bx), min(crop_bgr.shape[0] - 1, line_y + 2)),
                (220, 120, 40),
                max(1, int(round(line * 0.4))),
            )
        ch, cw = crop_bgr.shape[:2]
        inner_w, inner_h = tile_w - 8, tile_h - 8
        scale = min(inner_w / max(1, cw), inner_h / max(1, ch))
        nw, nh = max(1, int(round(cw * scale))), max(1, int(round(ch * scale)))
        resized = cv2.resize(
            crop_bgr,
            (nw, nh),
            interpolation=cv2.INTER_CUBIC if scale > 1.0 else cv2.INTER_AREA,
        )
        r_idx, c_idx = divmod(idx, cols)
        tx = margin + c_idx * (tile_w + margin)
        ty = margin + r_idx * (tile_h + margin)
        tile = np.full((tile_h, tile_w, 3), 255, dtype=np.uint8)
        ox = (tile_w - nw) // 2
        oy = (tile_h - nh) // 2
        tile[oy : oy + nh, ox : ox + nw] = resized
        cv2.rectangle(tile, (0, 0), (tile_w - 1, tile_h - 1), (180, 180, 180), 1)
        badge = f"#{idx + 1}"
        (tw, th), _ = cv2.getTextSize(badge, cv2.FONT_HERSHEY_SIMPLEX, 0.65, 2)
        cv2.rectangle(tile, (2, 2), (tw + 10, th + 10), (0, 0, 220), -1)
        cv2.putText(
            tile,
            badge,
            (6, th + 6),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.65,
            (255, 255, 255),
            2,
        )
        canvas[ty : ty + tile_h, tx : tx + tile_w] = tile

    return Image.fromarray(cv2.cvtColor(canvas, cv2.COLOR_BGR2RGB)), selected


def scale_from_direct_spans(
    direct_spans: list[tuple[float, float, float]], share: float = 0.025
) -> tuple[float | None, int]:
    """(мм/px, число согласных пар) — осевой масштаб по напрямую прочитанным линиям.

    В отличие от слепого перебора ``scale_from_spans``, каждая пара уже знает
    своё число: берётся медиана наибольшего кластера отношений ``value / px``.
    """
    import statistics

    ratios = [
        (value / (b - a), a, b, value) for a, b, value in direct_spans if b - a > 1.0 and value > 0
    ]
    if not ratios:
        return None, 0
    best_cluster: list[float] = []
    for base, _a, _b, _v in ratios:
        cluster = [r for r, _, _, _ in ratios if abs(r - base) <= share * base]
        if len(cluster) > len(best_cluster):
            best_cluster = cluster
    if not best_cluster:
        return None, 0
    return float(statistics.median(best_cluster)), len(best_cluster)


async def read_span_labels(
    image: Any,
    spans: list[AxialSpan],
    line: float,
    *,
    router: Any = None,
    confidential: bool = True,
) -> tuple[list[tuple[float, float, float]], list[str]]:
    """Прочитать надписи прямо над найденными размерными линиями одним вызовом VLM.

    Возвращает ``([(a, b, linear_mm), ...], raw_texts)``.
    """
    from app.ai.cad_recognize.spec_fragments import _ask
    from app.ai.cad_views.labels import parse_label

    if not spans:
        return [], []
    if router is None:
        from app.ai.router import ai_router

        router = ai_router
    sheet_img, selected = build_span_contact_sheet(image, spans, line)
    if not selected:
        return [], []
    answer = await _ask(
        SPAN_LABELS_PROMPT,
        sheet_img,
        router=router,
        confidential=confidential,
        num_predict=1500,
        schema=SPAN_LABELS_SCHEMA,
        thinking=False,
        timeout_seconds=120.0,
    )
    direct: list[tuple[float, float, float]] = []
    raw_texts: list[str] = []
    for item in (answer or {}).get("items") or []:
        if not isinstance(item, dict) or not isinstance(item.get("n"), int):
            continue
        idx = item["n"] - 1
        text = str(item.get("text") or "").strip()
        if not (0 <= idx < len(selected)) or not text:
            continue
        raw_texts.append(text)
        label = parse_label(text)
        if label.kind == "linear" and label.value and label.value > 0:
            span = selected[idx]
            direct.append((span.a, span.b, float(label.value)))
    return direct, raw_texts
