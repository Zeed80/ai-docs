"""Tests for the OCR-anchored text-preservation hybrid (diffusion edit/cleanup).

Uses small synthetic PIL-drawn images (not the external real-drawing test set
in test-drawings/, which is gitignored and network-fetched — see
test-drawings/SOURCES.md) so these run offline and deterministically in CI.
"""

from __future__ import annotations

import io

import pytest

pytest.importorskip("pytesseract")
pytest.importorskip("cv2")

from PIL import Image, ImageDraw, ImageFont  # noqa: E402

from app.ai.text_preserve import (  # noqa: E402
    _looks_like_text,
    composite_text_regions,
    detect_text_regions,
    text_fidelity_score,
)


def _png_bytes(img: Image.Image) -> bytes:
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _drawing_with_text(text: str = "45h6", size=(400, 300)) -> Image.Image:
    img = Image.new("RGB", size, "white")
    d = ImageDraw.Draw(img)
    # A couple of geometry lines (simulating a drawing) + one text label.
    d.rectangle([50, 50, 350, 250], outline="black", width=3)
    d.line([50, 150, 350, 150], fill="black", width=1)
    try:
        font = ImageFont.truetype("DejaVuSans-Bold.ttf", 28)
    except Exception:
        font = ImageFont.load_default()
    d.text((150, 20), text, fill="black", font=font)
    return img


def test_detect_text_regions_finds_the_label():
    img = _drawing_with_text("45h6")
    regions = detect_text_regions(_png_bytes(img))
    assert regions, "expected at least one detected text region"
    # The label was drawn near (150, 20) — some region should overlap that area.
    assert any(r.x < 250 and r.y < 60 for r in regions)


def test_detect_text_regions_empty_for_blank_image():
    img = Image.new("RGB", (200, 200), "white")
    regions = detect_text_regions(_png_bytes(img))
    assert regions == []


def test_looks_like_text_accepts_real_text_crop():
    img = _drawing_with_text("h6")
    crop = img.crop((140, 15, 260, 55))
    assert _looks_like_text(crop) is True


def test_looks_like_text_rejects_solid_dark_crop():
    crop = Image.new("RGB", (60, 60), (10, 10, 10))
    assert _looks_like_text(crop) is False


def test_looks_like_text_rejects_saturated_colored_crop():
    crop = Image.new("RGB", (60, 60), (220, 20, 20))  # solid red
    assert _looks_like_text(crop) is False


def test_composite_text_regions_restores_label_closer_to_source():
    source = _drawing_with_text("45h6")
    source_bytes = _png_bytes(source)
    regions = detect_text_regions(source_bytes)
    assert regions

    # Simulate a "diffusion pass" that garbled the label (drew something else
    # in roughly the same place) but kept the rest of the geometry.
    garbled = source.copy()
    d = ImageDraw.Draw(garbled)
    d.rectangle([140, 10, 300, 60], fill="white")
    d.text((150, 20), "??g@", fill="black")
    garbled_bytes = _png_bytes(garbled)

    fixed_bytes = composite_text_regions(garbled_bytes, source_bytes, regions, *source.size)

    score_before = text_fidelity_score(source_bytes, garbled_bytes, regions=regions)
    score_after = text_fidelity_score(source_bytes, fixed_bytes, regions=regions)
    assert score_after["mean_abs_diff"] < score_before["mean_abs_diff"]


def test_composite_text_regions_is_resolution_independent():
    source = _drawing_with_text("30h7")
    source_bytes = _png_bytes(source)
    regions = detect_text_regions(source_bytes)
    assert regions

    # "Diffusion output" at a different resolution than the source.
    upscaled = source.resize((source.width * 2, source.height * 2))
    upscaled_bytes = _png_bytes(upscaled)

    fixed_bytes = composite_text_regions(upscaled_bytes, source_bytes, regions, *source.size)
    out = Image.open(io.BytesIO(fixed_bytes))
    assert out.size == upscaled.size  # output resolution preserved, not forced back to source size


def test_text_fidelity_score_identical_images_near_zero():
    source = _drawing_with_text("40h7")
    source_bytes = _png_bytes(source)
    score = text_fidelity_score(source_bytes, source_bytes)
    assert score["mean_abs_diff"] < 1.0


def test_text_fidelity_score_none_when_no_regions():
    blank = Image.new("RGB", (100, 100), "white")
    b = _png_bytes(blank)
    score = text_fidelity_score(b, b)
    assert score["mean_abs_diff"] is None
    assert score["region_count"] == 0


def test_already_drawn_skips_matching_structure():
    """Redundant-paste filter: a window frame the model already redrew must
    not be pasted again (double exposure), while genuine text over the
    model's pseudo-glyph mush must still be pasted."""
    from PIL import Image, ImageDraw

    from app.ai.text_preserve import _already_drawn

    # Output canvas with a thin rectangle (the model's clean redraw).
    out = Image.new("RGBA", (200, 120), (255, 255, 255, 255))
    d = ImageDraw.Draw(out)
    d.rectangle([40, 30, 160, 90], outline=(0, 0, 0), width=2)

    # Crop = the same rectangle as photographed (thicker, slightly shifted).
    crop_match = Image.new("RGB", (130, 70), "white")
    ImageDraw.Draw(crop_match).rectangle([5, 5, 125, 65], outline="black", width=4)
    assert _already_drawn(out, (35, 25), crop_match) is True

    # Crop = real text; the canvas has unrelated mush there → must paste.
    crop_text = Image.new("RGB", (130, 70), "white")
    ImageDraw.Draw(crop_text).text((10, 25), "Ra 6.3 ГОСТ", fill="black")
    assert _already_drawn(out, (35, 25), crop_text) is False


def test_isolate_glyphs_keeps_lettering_and_drops_linework():
    """The linework is what defeats OCR on a technical sheet, not the glyphs.

    Handed a full drawing, tesseract returned boxes over hatching and strings
    like 'AL SS'; on a rendered sheet with 15 legible labels it found 2, both
    nonsense. Stripping the long components first is what made the labels
    readable, so the filter has to keep small ink and drop long ink.
    """
    import cv2
    import numpy as np
    from PIL import Image

    from app.ai.text_preserve import isolate_glyphs

    canvas = np.full((800, 1200), 255, dtype=np.uint8)
    cv2.line(canvas, (50, 400), (1150, 400), 0, 3)  # a contour
    cv2.line(canvas, (600, 50), (600, 750), 0, 2)  # a dimension line
    cv2.putText(canvas, "8100", (200, 200), cv2.FONT_HERSHEY_SIMPLEX, 0.8, 0, 2)

    kept = np.asarray(isolate_glyphs(Image.fromarray(canvas)).convert("L"))

    assert (kept[150:220, 190:320] < 128).any(), "the lettering was dropped"
    assert not (kept[395:405, 100:500] < 128).any(), "the contour survived"
    assert not (kept[100:300, 595:605] < 128).any(), "the dimension line survived"


def test_rotated_pass_does_not_duplicate_horizontal_text():
    """The 90° pass sees horizontal text too. Shipping it twice was harmless
    while only the box was used, and wrong once the string becomes a CAD
    entity — every label appeared on the sheet twice."""
    from app.ai.text_preserve import TextRegion, _overlaps

    upright = TextRegion(text="8100", x=100, y=100, w=60, h=20, conf=90.0)
    same_again = TextRegion(text="8100", x=103, y=101, w=58, h=19, conf=70.0)
    elsewhere = TextRegion(text="8000", x=400, y=100, w=60, h=20, conf=90.0)

    assert _overlaps(same_again, upright)
    assert not _overlaps(elsewhere, upright)


def test_looks_like_text_accepts_aged_yellowed_blueprint_crop():
    """Aged diazo/sepia blueprints have yellow paper (HSV saturation 70-130)
    with dark sepia/violet lettering — _looks_like_text must accept them
    instead of silently dropping 99% of text regions."""
    crop = Image.new("RGB", (180, 50), (215, 185, 125))
    d = ImageDraw.Draw(crop)
    try:
        font = ImageFont.truetype("DejaVuSans-Bold.ttf", 22)
    except Exception:
        font = ImageFont.load_default()
    d.text((15, 10), "К-13033", fill=(90, 50, 45), font=font)
    assert _looks_like_text(crop) is True


def test_rescue_missing_text_regions_restores_erased_heading_and_skips_present():
    import numpy as np

    from app.ai.text_preserve import rescue_missing_text_regions

    # Synthetic drawing with a CAD frame line and a free-standing Russian heading.
    src = Image.new("RGB", (900, 600), "white")
    d = ImageDraw.Draw(src)
    d.rectangle([40, 40, 860, 560], outline="black", width=3)
    d.line([100, 210, 800, 210], fill="black", width=3)
    try:
        font = ImageFont.truetype("DejaVuSans-Bold.ttf", 24)
    except Exception:
        font = ImageFont.load_default()
    d.text((220, 140), "План на отм. 0.000", fill="black", font=font)
    src_bytes = _png_bytes(src)

    # 1) When diffusion already preserved the heading, rescue must be a no-op (0 rescued).
    untouched, count_same = rescue_missing_text_regions(src_bytes, src_bytes)
    assert count_same == 0
    assert untouched == src_bytes

    # 2) When diffusion erased the heading to white paper, rescue restores it
    #    without clipping the adjacent CAD frame line at y=210.
    erased = src.copy()
    ImageDraw.Draw(erased).rectangle([200, 125, 620, 185], fill="white")
    erased_bytes = _png_bytes(erased)

    fixed_bytes, count_fixed = rescue_missing_text_regions(erased_bytes, src_bytes)
    assert count_fixed >= 1
    fixed_arr = np.asarray(Image.open(io.BytesIO(fixed_bytes)).convert("L"))
    # Heading ink is back inside [135:175, 215:520].
    assert int((fixed_arr[135:175, 215:520] < 100).sum()) > 150
    # Adjacent horizontal CAD line at y=210 remains completely intact.
    assert float((fixed_arr[209:212, 150:750] < 80).mean()) > 0.90

    # 3) Unaligned output with mismatched aspect ratio must safely decline.
    diff_aspect = _png_bytes(erased.resize((900, 800)))
    declined, count_declined = rescue_missing_text_regions(
        diff_aspect, src_bytes, source_to_result=None
    )
    assert count_declined == 0
    assert declined == diff_aspect
