"""Этап A: что где на листе — как это видит инженер.

Зрение предлагает области (скопления линий: виды, штамп, таблицы, текст),
модель получает лист с пронумерованными рамками и называет роль каждой рамки:
вид, разрез, сечение, выносной элемент, аксонометрия, основная надпись,
спецификация, технические требования, подпись к другой рамке. Рамки,
относящиеся к одной детали, модель группирует. Геометрию модель не выдаёт —
только смысл; геометрия будет мериться по самим рамкам (этап B).

Никаких правил под класс детали: одинаково для вала, корпуса, сборки, схемы.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

# Роли рамок. «label» — надпись, относящаяся к другой рамке (обозначение
# вида «А-А», «Б (4:1)», подпись рисунка): её рамка склеивается с той.
ROLES = (
    "view",  # вид (главный, сверху, слева, по стрелке)
    "section",  # разрез
    "cross_section",  # сечение (вынесенное/наложенное)
    "detail_view",  # выносной элемент
    "isometric",  # аксонометрия / 3D-изображение
    "title_block",  # основная надпись (штамп)
    "specification",  # спецификация / перечень / таблица составных частей
    "table",  # прочая таблица (параметры зубчатого колеса и т.п.)
    "notes",  # технические требования, текст
    "label",  # надпись, принадлежащая другой рамке
    "other",
)
SHEET_KINDS = ("detail", "detail_set", "assembly", "scheme", "specification", "text", "other")
PART_ARCHETYPES = (
    "rotation",
    "plate",
    "prismatic",
    "weldment",
    "sheet_metal",
    "assembly",
    "other",
)

PROMPT = (
    "Ты — инженер-конструктор, читаешь технический чертёж. На листе рамками с "
    "номерами обведены области. Для КАЖДОЙ рамки скажи, что в ней:\n"
    "view — вид детали (главный, сверху, слева, по стрелке);\n"
    "section — разрез; cross_section — сечение; detail_view — выносной элемент;\n"
    "isometric — аксонометрия или 3D-изображение;\n"
    "title_block — основная надпись (штамп в углу листа); specification — спецификация или "
    "таблица составных частей; table — другая таблица (например, параметры "
    "зубчатого венца); notes — технические требования или текст;\n"
    "label — надпись, которая относится к другой рамке (обозначение «А-А», "
    "«Б (4:1)», «Вид В», подпись рисунка) — укажи номер той рамки в of;\n"
    "Если рамка — лишь часть изображения, которое продолжается в другой рамке, "
    "дай ей ту же роль и в of — номер рамки с основной частью этого изображения.\n"
    "other — прочее (размерная надпись, колонка размеров или выносных линий без "
    "контура детали, рамка листа). Никогда не называй колонку размеров view или main, "
    "и никогда не пропускай крупную рамку с контуром детали.\n"
    "Для видов, разрезов и сечений дай name («главный вид», «вид слева», «А-А», «Б (4:1)»), "
    "part — название детали, и view_scale — если у выносного элемента/вида указан свой масштаб (например «4:1»).\n"
    "Также укажи: sheet_kind — detail/detail_set/assembly/scheme/specification/text; "
    "main — номер рамки главного вида; "
    "part_archetype — rotation (вал/втулка/фланец/колесо с осью вращения), plate (плоская пластина/планка), "
    "prismatic (корпус/кронштейн/проушина/гайка по нескольким видам), weldment (сварной кронштейн/узел), "
    "sheet_metal (гнутая листовая), assembly (сборка), other; "
    "hollow — true, если на разрезе/виде есть внутреннее отверстие или полость вдоль детали.\n"
    "Не придумывай рамок, которых нет. Ответ — ОДНОЙ строкой JSON."
)

SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "sheet_kind": {"type": "string", "enum": list(SHEET_KINDS)},
        "main": {"type": ["integer", "null"]},
        "part_archetype": {"type": ["string", "null"], "enum": [*PART_ARCHETYPES, None]},
        "hollow": {"type": ["boolean", "null"]},
        "regions": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "n": {"type": "integer"},
                    "role": {"type": "string", "enum": list(ROLES)},
                    "name": {"type": ["string", "null"]},
                    "part": {"type": ["string", "null"]},
                    "of": {"type": ["integer", "null"]},
                    "view_scale": {"type": ["string", "null"]},
                },
                "required": ["n", "role"],
            },
        },
    },
    "required": ["sheet_kind", "regions"],
}


@dataclass
class Region:
    """Область листа: рамка в пикселях исходного листа и её смысл."""

    n: int
    box: tuple[int, int, int, int]
    role: str = "other"
    name: str | None = None
    part: str | None = None
    of: int | None = None
    view_scale: str | None = None


@dataclass
class SheetReading:
    sheet_kind: str
    main: int | None
    regions: list[Region] = field(default_factory=list)
    raw: dict[str, Any] = field(default_factory=dict)
    part_archetype: str | None = None
    hollow: bool | None = None

    def views(self) -> list[Region]:
        return [
            r for r in self.regions if r.role in ("view", "section", "cross_section", "detail_view")
        ]


def is_non_geometry_region(
    region: Any,
    title_block_box: tuple[int, int, int, int] | None = None,
) -> bool:
    """Return True if a region is non-geometry metadata (title block, table, notes)
    or heavily overlaps the detected GOST title block."""
    if getattr(region, "role", None) in ("title_block", "specification", "table", "notes"):
        return True
    if title_block_box is not None:
        rx0, ry0, rx1, ry1 = region.box
        tx0, ty0, tx1, ty1 = title_block_box
        ix = max(0, min(rx1, tx1) - max(rx0, tx0))
        iy = max(0, min(ry1, ty1) - max(ry0, ty0))
        inter = ix * iy
        if inter > 0:
            r_area = max(1, (rx1 - rx0) * (ry1 - ry0))
            t_area = max(1, (tx1 - tx0) * (ty1 - ty0))
            if inter / r_area >= 0.40 or inter / t_area >= 0.55:
                return True
    return False


def _frame_lines(ink: Any) -> Any:
    """Линии рамок листа — и вложенных (лист в странице методички, два листа
    на слайде): длинные линии, замкнутые в большой прямоугольник.

    Порог «почти через весь лист» ловил только внешнюю рамку; лист внутри
    страницы оставался одной областью во весь чертёж (методички: 4 листа из
    41). Одиночная длинная линия (контур вала, линия таблицы) рамкой не
    считается — у рамки есть стороны по всем четырём краям.
    """
    import cv2
    import numpy as np

    height, width = ink.shape
    # Allow slight scan/photo tilt (~1-2 deg) by dilating perpendicularly before
    # linear opening, then intersecting back with original ink.
    tol_y = max(2, int(round(height * 0.003)))
    tol_x = max(2, int(round(width * 0.003)))
    ink_h = cv2.dilate(ink, np.ones((2 * tol_y + 1, 1), np.uint8))
    ink_v = cv2.dilate(ink, np.ones((1, 2 * tol_x + 1), np.uint8))
    long_h = (
        cv2.morphologyEx(
            ink_h, cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_RECT, (int(width * 0.2), 1))
        )
        & ink
    )
    long_v = (
        cv2.morphologyEx(
            ink_v, cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_RECT, (1, int(height * 0.2)))
        )
        & ink
    )
    lines = (long_h | long_v).astype(np.uint8)
    count, labels, stats, _ = cv2.connectedComponentsWithStats(
        cv2.dilate(lines, np.ones((9, 9), np.uint8)), 8
    )
    frames = np.zeros_like(lines)
    for index in range(1, count):
        x, y, w, h, _area = stats[index]
        if w * h < 0.24 * width * height or (w < 0.45 * width and h < 0.45 * height):
            continue
        part = (labels[y : y + h, x : x + w] == index) & (lines[y : y + h, x : x + w] > 0)
        band = max(10, int(0.025 * min(w, h)))
        sides = (
            part[:band].any(axis=0).mean(),
            part[-band:].any(axis=0).mean(),
            part[:, :band].any(axis=1).mean(),
            part[:, -band:].any(axis=1).mean(),
        )
        n_strong = sum(1 for s in sides if s >= 0.65)
        if (min(sides) >= 0.65 and w * h >= 0.35 * width * height) or (
            n_strong >= 3 and w * h >= 0.50 * width * height
        ):
            # Perimeter strip only: long shaft edges touching the frame would
            # otherwise be removed with it.
            rim = np.zeros_like(part)
            if sides[0] >= 0.5:
                rim[:band] = True
            if sides[1] >= 0.5:
                rim[-band:] = True
            if sides[2] >= 0.5:
                rim[:, :band] = True
            if sides[3] >= 0.5:
                rim[:, -band:] = True
            frames[y : y + h, x : x + w] |= (part & rim).astype(np.uint8)
    # Near-full-sheet lines (open frame, page rule) with tilt tolerance.
    very_h = (
        cv2.morphologyEx(
            ink_h, cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_RECT, (int(width * 0.72), 1))
        )
        & ink
    )
    very_v = (
        cv2.morphologyEx(
            ink_v,
            cv2.MORPH_OPEN,
            cv2.getStructuringElement(cv2.MORPH_RECT, (1, int(height * 0.72))),
        )
        & ink
    )
    # Screen/photo crop bars hugging the outer 8 px edge (>= 25% of side length).
    edge_px = min(8, max(2, min(height, width) // 100))
    edge_mask = np.zeros_like(ink)
    if ink[:edge_px, :].any(axis=0).mean() >= 0.25:
        edge_mask[:edge_px, :] = ink[:edge_px, :]
    if ink[-edge_px:, :].any(axis=0).mean() >= 0.25:
        edge_mask[-edge_px:, :] = ink[-edge_px:, :]
    if ink[:, :edge_px].any(axis=1).mean() >= 0.25:
        edge_mask[:, :edge_px] = ink[:, :edge_px]
    if ink[:, -edge_px:].any(axis=1).mean() >= 0.25:
        edge_mask[:, -edge_px:] = ink[:, -edge_px:]
    return frames | very_h | very_v | edge_mask


def propose_regions(gray: Any) -> list[tuple[int, int, int, int]]:
    """Кандидатные области: изображения — по основным линиям, прочее — отдельно.

    Рамка листа и линии штампа, идущие почти через весь лист, убираются —
    иначе они склеивают главный вид с собой в одну «область» (вал и втулка из
    методички: главного вида среди рамок не было вовсе). Изображения
    собираются по ОСНОВНЫМ линиям: тонкие размерные и выносные тянутся между
    видами и сшивали бы их. Остаток (таблицы, текст, штамп) — своими рамками.
    Дробление одного изображения на части допустимо: модель связывает части
    ссылкой ``of``.
    """
    import cv2
    import numpy as np

    g = np.asarray(gray)
    height, width = g.shape
    threshold, _ = cv2.threshold(g, 0, 255, cv2.THRESH_BINARY_INV + cv2.THRESH_OTSU)
    ink = (g < max(1.0, min(float(threshold), 200.0))).astype(np.uint8)
    work = ink & (1 - cv2.dilate(_frame_lines(ink), np.ones((5, 5), np.uint8)))
    runs: list[int] = []
    for y in range(0, height, max(1, height // 200)):
        edges = np.diff(np.concatenate([[0], work[y], [0]]))
        starts, ends = np.where(edges == 1)[0], np.where(edges == -1)[0]
        runs.extend(int(r) for r in ends - starts if 1 <= r <= 40)
    thin = float(np.percentile(runs, 30)) if runs else 2.0
    thick = float(np.percentile(runs, 85)) if runs else 4.0
    kernel = max(2, int(round((thin + thick) / 2.0)))
    # Stroke-width adaptive main-line mask: distance transform separates true
    # thick contour lines from thin dimension/extension/hatch strokes so dense
    # multi-view sheets do not weld adjacent views into one sheet-wide box.
    if thick > thin + 0.8:
        dist = cv2.distanceTransform(work, cv2.DIST_L2, 3)
        thick_radius = max(1.15, 0.42 * thick)
        seeds = (dist >= thick_radius).astype(np.uint8)
        main = cv2.dilate(seeds, np.ones((3, 3), np.uint8)) & work
        if int(main.sum()) < int(0.05 * work.sum()):
            main = cv2.morphologyEx(work, cv2.MORPH_OPEN, np.ones((kernel, kernel), np.uint8))
    else:
        main = cv2.morphologyEx(work, cv2.MORPH_OPEN, np.ones((kernel, kernel), np.uint8))
    gap = max(8, int(0.012 * float(np.hypot(height, width))))

    def clusters(mask: Any, min_share: float) -> list[tuple[int, int, int, int]]:
        grouped = cv2.dilate(mask, np.ones((gap, gap), np.uint8))
        count, _labels, stats, _ = cv2.connectedComponentsWithStats(grouped, 8)
        found = []
        for index in range(1, count):
            x, y, w, h, _area = stats[index]
            if w * h >= min_share * width * height and not (
                w >= 0.92 * width and h >= 0.92 * height
            ):
                found.append(
                    (
                        int(x + gap // 2),
                        int(y + gap // 2),
                        int(x + w - gap // 2),
                        int(y + h - gap // 2),
                    )
                )
        return found

    def _merge_collinear(
        items: list[tuple[int, int, int, int]],
    ) -> list[tuple[int, int, int, int]]:
        """Merge collinear fragments of a single broken view along one axis.

        Requires comparable cross-axis spans (<= 1.75x) and strong mutual
        overlap (>= 0.60 * max) so a wide main shaft view never snowballs into
        neighboring sections, detail views, or the title block.
        """
        merged = list(items)
        max_dist = int(2.2 * gap)
        changed = True
        while changed:
            changed = False
            i = 0
            while i < len(merged):
                ax0, ay0, ax1, ay1 = merged[i]
                aw, ah = max(1, ax1 - ax0), max(1, ay1 - ay0)
                j = i + 1
                while j < len(merged):
                    bx0, by0, bx1, by1 = merged[j]
                    bw, bh = max(1, bx1 - bx0), max(1, by1 - by0)
                    ov_y = min(ay1, by1) - max(ay0, by0)
                    ov_x = min(ax1, bx1) - max(ax0, bx0)
                    dx = max(0, max(ax0 - bx1, bx0 - ax1))
                    dy = max(0, max(ay0 - by1, by0 - ay1))
                    horiz_chain = (
                        ov_y >= 0.60 * max(ah, bh)
                        and max(ah, bh) <= 1.75 * min(ah, bh)
                        and dx <= max_dist
                    )
                    vert_chain = (
                        ov_x >= 0.60 * max(aw, bw)
                        and max(aw, bw) <= 1.75 * min(aw, bw)
                        and dy <= max_dist
                    )
                    nx0, ny0 = min(ax0, bx0), min(ay0, by0)
                    nx1, ny1 = max(ax1, bx1), max(ay1, by1)
                    if (horiz_chain or vert_chain) and (nx1 - nx0) * (ny1 - ny0) < (
                        0.70 * width * height
                    ):
                        ax0, ay0, ax1, ay1 = nx0, ny0, nx1, ny1
                        aw, ah = max(1, ax1 - ax0), max(1, ay1 - ay0)
                        merged[i] = (ax0, ay0, ax1, ay1)
                        merged.pop(j)
                        changed = True
                        continue
                    j += 1
                i += 1
        return merged

    pictures = _merge_collinear(clusters(main, 0.002))
    # Decompose oversized multi-view super-clusters (>28% of sheet area) into
    # individual thick-contour views so VLM labels each view separately instead
    # of seeing one giant sheet-spanning box.
    decomposed: list[tuple[int, int, int, int]] = []
    sheet_area = float(width * height)
    sub_gap = max(6, int(0.55 * gap))
    for bx0, by0, bx1, by1 in pictures:
        if (bx1 - bx0) * (by1 - by0) > 0.28 * sheet_area:
            sub_mask = main[by0:by1, bx0:bx1]
            sub_grouped = cv2.dilate(sub_mask, np.ones((sub_gap, sub_gap), np.uint8))
            scnt, slbl, sstats, _ = cv2.connectedComponentsWithStats(sub_grouped, 8)
            sub_boxes: list[tuple[int, int, int, int]] = []
            pad = max(6, sub_gap // 2)
            for idx in range(1, scnt):
                sx, sy, sw, sh, _sa = sstats[idx]
                if sw * sh >= 0.010 * sheet_area and not (
                    sw >= 0.92 * (bx1 - bx0) and sh >= 0.92 * (by1 - by0)
                ):
                    ys, xs = np.nonzero((slbl == idx) & (sub_mask > 0))
                    if len(xs) == 0:
                        continue
                    sub_boxes.append(
                        (
                            max(0, int(bx0 + int(xs.min()) - pad)),
                            max(0, int(by0 + int(ys.min()) - pad)),
                            min(width, int(bx0 + int(xs.max()) + 1 + pad)),
                            min(height, int(by0 + int(ys.max()) + 1 + pad)),
                        )
                    )
            if len(sub_boxes) >= 2:
                decomposed.extend(sub_boxes)
                continue
        decomposed.append((bx0, by0, bx1, by1))
    pictures = decomposed
    rest = work.copy()
    for x0, y0, x1, y1 in pictures:
        rest[max(0, y0 - gap) : y1 + gap, max(0, x0 - gap) : x1 + gap] = 0
    boxes = pictures + clusters(rest, 0.004)
    # Сверху вниз, слева направо — номера читаются как текст.
    band = max(1, height // 12)
    boxes.sort(key=lambda b: (b[1] // band, b[0]))
    return boxes


def marked_overview(gray: Any, boxes: list[tuple[int, int, int, int]], side: int = 1600):
    """Лист с пронумерованными рамками, уменьшенный до ``side`` по большей стороне."""
    import cv2
    import numpy as np
    from PIL import Image

    image = cv2.cvtColor(np.asarray(gray), cv2.COLOR_GRAY2BGR)
    height, width = image.shape[:2]
    scale = min(1.0, side / max(height, width))
    image = cv2.resize(
        image, (int(width * scale), int(height * scale)), interpolation=cv2.INTER_AREA
    )
    thickness = max(2, int(round(side / 500)))
    for number, (x0, y0, x1, y1) in enumerate(boxes, start=1):
        p0 = (int(x0 * scale), int(y0 * scale))
        p1 = (int(x1 * scale), int(y1 * scale))
        cv2.rectangle(image, p0, p1, (0, 0, 255), thickness)
        label = str(number)
        size = 0.6 + side / 2600
        (tw, th), _ = cv2.getTextSize(label, cv2.FONT_HERSHEY_SIMPLEX, size, 2)
        cv2.rectangle(image, p0, (p0[0] + tw + 6, p0[1] + th + 8), (0, 0, 255), -1)
        cv2.putText(
            image,
            label,
            (p0[0] + 3, p0[1] + th + 4),
            cv2.FONT_HERSHEY_SIMPLEX,
            size,
            (255, 255, 255),
            2,
        )
    return Image.fromarray(cv2.cvtColor(image, cv2.COLOR_BGR2RGB))


def parse_reading(answer: dict[str, Any], boxes: list[tuple[int, int, int, int]]) -> SheetReading:
    """Ответ модели → рамки со смыслом; номера вне списка отбрасываются."""
    kind = answer.get("sheet_kind") if answer.get("sheet_kind") in SHEET_KINDS else "other"
    by_number = {}
    for item in answer.get("regions") or []:
        if not isinstance(item, dict) or not isinstance(item.get("n"), int):
            continue
        if not 1 <= item["n"] <= len(boxes):
            continue
        by_number[item["n"]] = item
    regions = []
    for number, box in enumerate(boxes, start=1):
        item = by_number.get(number) or {}
        role = item.get("role") if item.get("role") in ROLES else "other"
        of = (
            item.get("of")
            if isinstance(item.get("of"), int) and 1 <= item["of"] <= len(boxes)
            else None
        )
        regions.append(
            Region(
                n=number,
                box=box,
                role=role,
                name=item.get("name") or None,
                part=item.get("part") or None,
                of=of,
                view_scale=item.get("view_scale") or None,
            )
        )
    main = answer.get("main") if isinstance(answer.get("main"), int) else None
    if main is not None and not 1 <= main <= len(boxes):
        main = None
    # Textbook/manual pages containing an embedded GOST drawing (e.g. title block
    # or view/section regions) must be digitized as a detail sheet, not skipped as text.
    if kind == "text" and any(
        r.role in ("view", "section", "cross_section", "detail_view", "title_block")
        for r in regions
    ):
        kind = "detail"
    pictures_all = {r.n: r for r in regions if r.role in ("view", "section")}
    if not pictures_all and kind in ("detail", "detail_set", "other") and regions:
        # Fallback when VLM labels all proposed boxes as "other" (e.g. a single
        # region or conservative answer): promote the largest non-annotation
        # region outside the bottom-right title-block corner so deterministic
        # builders can validate geometry against sheet labels instead of failing
        # with "0 views".
        non_meta = [
            r
            for r in regions
            if r.role not in ("title_block", "specification", "table", "notes", "label")
        ]
        if non_meta:
            max_x = max(r.box[2] for r in regions)
            max_y = max(r.box[3] for r in regions)
            non_stamp = [
                r
                for r in non_meta
                if not (len(non_meta) > 1 and r.box[0] > 0.55 * max_x and r.box[1] > 0.65 * max_y)
            ]
            pool = non_stamp or non_meta
            best = max(pool, key=lambda r: (r.box[2] - r.box[0]) * (r.box[3] - r.box[1]))
            best.role = "view"
            pictures_all = {best.n: best}
            main = best.n
    if main is not None and main not in pictures_all:
        # Номер не изображения (подпись, штамп): живой лист вала — «main» указал
        # на подпись, а «главный вид» модель назвала у другой рамки.
        main = None
    named = [r.n for r in pictures_all.values() if r.name and "главн" in r.name.lower()]
    if main is None and named:
        main = named[0]
    if main is None and kind == "detail":
        # Чертёж одной детали без названного главного вида (вал и корпус из
        # методичек): по ГОСТ 2.305 главное изображение даёт наибольшее
        # представление о детали — берётся наибольший вид или разрез.
        pictures = [r for r in regions if r.role in ("view", "section")]
        if pictures:
            main = max(pictures, key=lambda r: (r.box[2] - r.box[0]) * (r.box[3] - r.box[1])).n
    archetype = (
        answer.get("part_archetype") if answer.get("part_archetype") in PART_ARCHETYPES else None
    )
    hollow = answer.get("hollow") if isinstance(answer.get("hollow"), bool) else None
    return SheetReading(
        sheet_kind=kind,
        main=main,
        regions=regions,
        raw=answer,
        part_archetype=archetype,
        hollow=hollow,
    )


async def read_sheet(gray: Any, *, router: Any = None, confidential: bool = True) -> SheetReading:
    """Роли областей листа одним вопросом модели по пронумерованным рамкам."""
    from app.ai.cad_recognize.spec_fragments import _ask

    if router is None:
        from app.ai.router import ai_router

        router = ai_router
    boxes = propose_regions(gray)
    overview = marked_overview(gray, boxes)
    answer = await _ask(
        PROMPT,
        overview,
        router=router,
        confidential=confidential,
        num_predict=4096,
        schema=SCHEMA,
        thinking=False,
        timeout_seconds=150.0,
    )
    return parse_reading(answer or {}, boxes)
