"""Тесты доработок метода `views`: контакт-лист C1, перепроекция E1, переспрос F1, склейка рамок."""

from __future__ import annotations

import asyncio

import cv2
import numpy as np


def _synthetic_shaft_sheet() -> tuple[np.ndarray, tuple[int, int, int, int]]:
    """Синтетический лист с двухступенчатым валом (100×Ø40 + 150×Ø80) в масштабе 2 px/мм."""
    g = np.full((420, 760), 255, dtype=np.uint8)
    axis = 210
    # 100 мм -> 200 px (x: 120..320), Ø40 -> r=40 px
    cv2.rectangle(g, (120, axis - 40), (320, axis + 40), 0, 5)
    # 150 мм -> 300 px (x: 320..620), Ø80 -> r=80 px
    cv2.rectangle(g, (320, axis - 80), (620, axis + 80), 0, 5)
    return g, (110, 120, 630, 300)


def test_build_span_contact_sheet_and_direct_scale():
    from app.ai.cad_views.dimension_lines import (
        AxialSpan,
        build_span_contact_sheet,
        scale_from_direct_spans,
    )

    g, _box = _synthetic_shaft_sheet()
    spans = [
        AxialSpan(120.0, 320.0, 80.0),
        AxialSpan(121.0, 321.0, 81.0),  # дубликат — должен схлопнуться
        AxialSpan(320.0, 620.0, 80.0),
        AxialSpan(120.0, 620.0, 40.0),
    ]
    sheet, selected = build_span_contact_sheet(g, spans, line=4.0)
    assert len(selected) == 3
    assert sheet.size[0] >= 420 and sheet.size[1] >= 130

    # 3 согласных пары (0.5 мм/px) + 1 ошибочный выброс
    scale, hits = scale_from_direct_spans(
        [
            (120.0, 320.0, 100.0),
            (320.0, 620.0, 150.0),
            (120.0, 620.0, 250.0),
            (120.0, 220.0, 18.0),  # выброс
        ]
    )
    assert hits == 3
    assert scale is not None and abs(scale - 0.5) < 1e-4


def test_read_span_labels_parses_linear_and_skips_null(monkeypatch):
    from app.ai.cad_views.dimension_lines import AxialSpan, read_span_labels

    async def fake_ask(*_args, **_kwargs):
        return {
            "items": [
                {"n": 1, "text": "100"},
                {"n": 2, "text": "Ø40"},
                {"n": 3, "text": None},
            ]
        }

    monkeypatch.setattr("app.ai.cad_recognize.spec_fragments._ask", fake_ask)
    g, _ = _synthetic_shaft_sheet()
    spans = [
        AxialSpan(120.0, 320.0, 80.0),
        AxialSpan(320.0, 620.0, 80.0),
        AxialSpan(120.0, 620.0, 40.0),
    ]
    direct, raw = asyncio.run(read_span_labels(g, spans, line=4.0, router=object()))
    # Сортировка сверху вниз: row=40 (120..620) идёт под номером #1
    assert direct == [(120.0, 620.0, 100.0)]
    assert raw == ["100", "Ø40"]


def test_reprojection_passes_matching_body_and_flags_wrong_step():
    from app.ai.cad_views.pipeline import ViewsResult
    from app.ai.cad_views.reprojection import evaluate_reprojection

    g, box = _synthetic_shaft_sheet()
    good = ViewsResult(
        ok=True,
        profile={
            "outer": [
                {"z": 0.0, "r": 20.0},
                {"z": 100.0, "r": 20.0},
                {"z": 100.0, "r": 40.0},
                {"z": 250.0, "r": 40.0},
            ],
            "bore": [],
            "source_box": list(box),
        },
        scales={"axial_mm_per_px": 0.5, "radial_mm_per_px": 0.5},
    )
    res_good = evaluate_reprojection(g, good)
    assert res_good["ok"] is True
    assert res_good["body_supported"] >= 0.85
    assert res_good["sheet_explained"] >= 0.80
    assert isinstance(res_good["overlay_png"], bytes) and len(res_good["overlay_png"]) > 200

    # Неверное тело: ступень сдвинута и диаметр завышен
    bad = ViewsResult(
        ok=True,
        profile={
            "outer": [
                {"z": 0.0, "r": 55.0},
                {"z": 180.0, "r": 55.0},
                {"z": 180.0, "r": 20.0},
                {"z": 250.0, "r": 20.0},
            ],
            "bore": [],
            "source_box": list(box),
        },
        scales={"axial_mm_per_px": 0.5, "radial_mm_per_px": 0.5},
    )
    res_bad = evaluate_reprojection(g, bad)
    assert res_bad["ok"] is False
    assert res_bad["body_supported"] < res_good["body_supported"] - 0.2


def test_apply_label_edits_cleans_ocr_errors():
    from app.ai.cad_views.pipeline import _apply_label_edits

    cleaned = _apply_label_edits(
        ["Ø35", "699", "95Ø", "182"],
        {"699": None, "95Ø": "Ø56"},
    )
    assert cleaned == ["Ø35", "Ø56", "182"]


def test_small_blurry_sheet_still_triggers_upscale():
    from app.ai.cad_recognize import sheet_upscale

    # Мелкий скан 520 px с раздутой линией 4.8 px >= 4.5 px раньше не увеличивался (0)
    factor = sheet_upscale.upscale_factor(4.8, (400, 520), 4.5)
    assert factor >= 3


def test_propose_regions_merges_broken_collinear_shaft():
    from app.ai.cad_views.sheet_reading import propose_regions

    # Вал из двух кусков с зазором 30 px на одной горизонтальной оси + тонкие выносные
    g = np.full((800, 1200), 255, dtype=np.uint8)
    cv2.rectangle(g, (20, 20), (1180, 780), 0, 4)  # рамка листа
    cv2.rectangle(g, (160, 320), (420, 410), 0, 7)
    cv2.rectangle(g, (450, 320), (760, 410), 0, 7)
    for x in (160, 420, 450, 760):
        cv2.line(g, (x, 220), (x, 310), 0, 2)
    cv2.line(g, (160, 240), (760, 240), 0, 2)
    boxes = propose_regions(g)
    # Должна получиться одна объединённая рамка на весь вал (шириной ~600 px)
    wide = [b for b in boxes if b[2] - b[0] >= 550 and b[1] >= 280]
    assert len(wide) == 1


def test_unbreak_shaft_restores_gost_break_and_keeps_short_steps():
    from app.ai.cad_views.pipeline import _unbreak_shaft

    # Винт 240 мм, нарисован с разрывом на длине 115 мм:
    # головка 35 мм (Ø65), шейка 15 мм (Ø22), длинная резьба нарисована 52 мм (истинно 177 мм, Ø38), хвостовик 13 мм (Ø12)
    outer = [
        {"z": 0.0, "r": 32.5},
        {"z": 35.0, "r": 32.5},
        {"z": 35.0, "r": 11.0},
        {"z": 50.0, "r": 11.0},
        {"z": 50.0, "r": 19.0},
        {"z": 102.0, "r": 19.0},
        {"z": 102.0, "r": 6.0},
        {"z": 115.0, "r": 6.0},
    ]
    res = _unbreak_shaft(outer, [], [13.0, 15.0, 35.0, 177.0, 190.0, 240.0])
    assert res is not None
    new_outer, _new_bore, note = res
    assert abs(new_outer[-1]["z"] - 240.0) < 1e-3
    # Короткая головка 0..35 и шейка 35..50 не растянулись!
    assert abs(new_outer[1]["z"] - 35.0) < 1e-3
    assert abs(new_outer[3]["z"] - 50.0) < 1e-3
    # Разорванная ступень стала 50..227 (длина 177 мм)
    assert abs(new_outer[5]["z"] - 227.0) < 1e-3
    assert "ГОСТ 2.305" in note

    # Обычный вал без разрыва (габарит совпадает с нарисованной длиной) — не трогается
    assert _unbreak_shaft(outer, [], [13.0, 35.0, 115.0]) is None


def test_choose_body_prefers_geometrically_confirmed_hypothesis(monkeypatch):
    from app.ai.cad_views.pipeline import ViewsResult, choose_body
    from app.ai.cad_views.sheet_reading import SheetReading

    g, box = _synthetic_shaft_sheet()
    good_revolve = ViewsResult(
        ok=True,
        profile={
            "outer": [
                {"z": 0.0, "r": 20.0},
                {"z": 100.0, "r": 20.0},
                {"z": 100.0, "r": 40.0},
                {"z": 250.0, "r": 40.0},
            ],
            "bore": [],
            "source_box": list(box),
        },
        scales={"axial_mm_per_px": 0.5, "radial_mm_per_px": 0.5},
    )
    # Конкурирующая «пластина», случайно совпавшая по числам, но не по геометрии листа
    bad_extrude = ViewsResult(
        ok=True,
        profile={
            "kind": "extrude",
            "sketch": [
                {"kind": "line", "to": [250.0, 0.0]},
                {"kind": "line", "to": [250.0, 100.0]},
                {"kind": "line", "to": [0.0, 100.0]},
                {"kind": "line", "to": [0.0, 0.0]},
            ],
            "thickness_mm": 40.0,
            "source_box": list(box),
        },
        scales={"mm_per_px": 0.5},
    )
    monkeypatch.setattr("app.ai.cad_views.pipeline.build_revolve", lambda *a, **kw: good_revolve)
    monkeypatch.setattr("app.ai.cad_views.extrude_body.build_extrude", lambda *a, **kw: bad_extrude)
    monkeypatch.setattr(
        "app.ai.cad_views.prismatic.build_prismatic",
        lambda *a, **kw: ViewsResult(False, "нет трёх видов"),
    )
    reading = SheetReading(sheet_kind="detail", main=1, regions=[])
    labels = ["100", "250", "40", "Ø40", "Ø80"]
    chosen = choose_body(g, reading, labels, {}, labels)
    assert chosen is good_revolve
    assert any("перепроекцией" in n for n in chosen.notes)
