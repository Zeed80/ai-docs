"""Tests for the classical-CV cleanup/regularization pass (studio "Очистить
чертёж"). Uses small synthetic PIL-drawn images (offline, deterministic).
"""

from __future__ import annotations

import io

import numpy as np
import pytest

pytest.importorskip("cv2")

from PIL import Image, ImageDraw  # noqa: E402

from app.ai.drawing_cleanup import (  # noqa: E402
    _in_any_box,
    _snap_canonical_lines,
    enhance_source_for_diffusion,
    regularize_technical_drawing,
)


def _png_bytes(img: Image.Image) -> bytes:
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _ink_mask(png_bytes: bytes):
    """Binary ink mask (255 = ink) matching regularize_technical_drawing's
    own convention, for measuring the result."""
    import cv2

    img = Image.open(io.BytesIO(png_bytes)).convert("RGB")
    gray = cv2.cvtColor(np.asarray(img), cv2.COLOR_RGB2GRAY)
    _, binary = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    return cv2.bitwise_not(binary)


def test_enhance_source_for_diffusion_returns_valid_same_size_image():
    img = Image.new("RGB", (300, 200), "white")
    ImageDraw.Draw(img).rectangle([50, 50, 250, 150], outline="black", width=2)
    out = enhance_source_for_diffusion(_png_bytes(img))
    out_img = Image.open(io.BytesIO(out))
    assert out_img.size == (300, 200)


def test_regularize_technical_drawing_removes_isolated_speck_noise():
    img = Image.new("RGB", (400, 300), "white")
    d = ImageDraw.Draw(img)
    d.rectangle([50, 50, 350, 250], outline="black", width=2)
    # Scatter isolated 1-2px noise dots (scan dust) far from any real ink.
    rng = np.random.default_rng(0)
    for _ in range(40):
        x, y = rng.integers(100, 300), rng.integers(100, 200)
        d.point((int(x), int(y)), fill="black")

    out = regularize_technical_drawing(_png_bytes(img))
    ink = _ink_mask(out)
    # The rectangle survives; the scattered single-pixel dust should not —
    # check no ink exists far from the rectangle's own border.
    interior = ink[110:190, 110:290]
    assert interior.sum() == 0, "isolated speck noise should have been removed"


def test_regularize_technical_drawing_defaults_to_no_line_snapping():
    """Line-snapping needed three rounds of live-testing fixes before it
    stopped introducing new corruption (see _snap_canonical_lines' own
    docstring) — it must stay opt-in, not silently on for every cleanup run.
    (Vector reconstruction, its replacement, defaults on — but with
    ``vectorize=False`` the older pass must still not sneak in.)"""
    img = Image.new("RGB", (300, 300), "white")
    ImageDraw.Draw(img).ellipse([50, 50, 250, 250], outline="black", width=3)
    default_out = regularize_technical_drawing(_png_bytes(img), vectorize=False)
    explicit_off_out = regularize_technical_drawing(
        _png_bytes(img), snap_lines=False, vectorize=False
    )
    assert default_out == explicit_off_out


def test_regularize_technical_drawing_preserves_a_circle_with_line_snapping_on():
    img = Image.new("RGB", (300, 300), "white")
    d = ImageDraw.Draw(img)
    d.ellipse([50, 50, 250, 250], outline="black", width=3)

    out = regularize_technical_drawing(_png_bytes(img), snap_lines=True, vectorize=False)
    ink = _ink_mask(out)
    # A circle isn't a canonical-angle straight line — it must survive
    # roughly intact (not collapsed to a single bar, not erased). Compare
    # ink pixel count within a generous tolerance of the original stroke.
    original_ink = _ink_mask(_png_bytes(img))
    ratio = ink.sum() / max(1, original_ink.sum())
    assert 0.5 < ratio < 2.0, f"circle ink changed too much (ratio={ratio:.2f})"


def test_regularize_technical_drawing_keeps_title_block_text_readable_with_line_snapping_on():
    """Dense small text in the ГОСТ title block corner (bottom-right) reads
    geometrically like short axis-aligned "lines" — regression test for a
    real corruption found live: without the title-block exclusion, this
    became a solid black blob instead of staying separate character-like
    marks."""
    img = Image.new("RGB", (600, 400), "white")
    d = ImageDraw.Draw(img)
    d.rectangle([50, 50, 550, 350], outline="black", width=2)
    # Simulate dense small text strokes in the bottom-right corner (title
    # block position per drawing_preprocessor.py's own convention).
    rng = np.random.default_rng(1)
    for _ in range(60):
        x = int(rng.integers(430, 590))
        y = int(rng.integers(330, 395))
        d.line([(x, y), (x + 3, y + 2)], fill="black", width=1)

    out = regularize_technical_drawing(_png_bytes(img), snap_lines=True, vectorize=False)
    ink = _ink_mask(out)
    title_block = ink[330:395, 430:590]
    # A single corrupted blob would fill almost the entire region; scattered
    # short strokes leave most of it background (white).
    fill_ratio = title_block.sum() / (255.0 * title_block.size)
    assert fill_ratio < 0.5, f"title block area looks like a solid blob (fill={fill_ratio:.2f})"


def test_snap_canonical_lines_does_not_bridge_unrelated_far_apart_segments():
    """Regression test for a real corruption found live: two distinct
    horizontal lines at the same height but far apart (with unrelated
    content between them) were merged into one giant bar spanning the gap,
    because the original clustering matched purely on angle+offset with no
    contiguity check along the line's own axis."""
    import cv2

    w, h = 500, 100
    ink = np.zeros((h, w), dtype=np.uint8)
    # Two short, unrelated horizontal strokes at the same y, far apart.
    cv2.line(ink, (10, 50), (60, 50), color=255, thickness=2)
    cv2.line(ink, (440, 50), (490, 50), color=255, thickness=2)

    out = _snap_canonical_lines(ink, w, h, text_boxes=[])

    # The middle of the sheet (far from both real strokes) must stay empty —
    # a bridged "line" would fill it.
    middle_band = out[45:55, 150:350]
    assert middle_band.sum() == 0, "unrelated far-apart segments were bridged into one line"


def test_in_any_box_respects_padding():
    boxes = [(10, 10, 20, 20)]
    assert _in_any_box(15, 15, boxes) is True
    assert _in_any_box(11, 11, boxes) is True  # inside
    assert _in_any_box(100, 100, boxes) is False


def test_enhance_source_for_diffusion_applies_exif_orientation():
    """Camera JPEGs with EXIF Orientation=6 (90° CW) must be transposed upright
    before OpenCV runs — otherwise saving to PNG strips EXIF and passes a
    90°-rotated sheet into ComfyUI."""
    img = Image.new("RGB", (200, 300), "white")
    ImageDraw.Draw(img).rectangle([30, 40, 170, 260], outline="black", width=2)
    exif = Image.Exif()
    exif[274] = 6  # Rotate 90 CW -> visual size becomes 300x200
    buf = io.BytesIO()
    img.save(buf, format="JPEG", exif=exif.tobytes())

    out = enhance_source_for_diffusion(buf.getvalue())
    out_img = Image.open(io.BytesIO(out))
    assert out_img.size == (300, 200)


def test_crisp_monochrome_finish_whitens_halos_and_preserves_thin_strokes():
    from app.ai.drawing_cleanup import crisp_monochrome_finish

    # Slightly off-white paper (240) with a 1px dark line (40).
    arr = np.full((200, 300, 3), 240, dtype=np.uint8)
    arr[100, 40:260] = 40
    out = crisp_monochrome_finish(_png_bytes(Image.fromarray(arr)))
    out_arr = np.asarray(Image.open(io.BytesIO(out)).convert("RGB"))
    assert int(out_arr[10, 10, 0]) == 255  # background whitened to pure #FFFFFF
    assert int(out_arr[100, 150, 0]) == 0  # 1px stroke sharpened to pure #000000


def test_dewarp_declines_partial_crop_cutting_yellowed_blueprint_strokes():
    from app.ai.drawing_cleanup import dewarp_sheet_with_transform

    # Left half pale white (S<70), right half yellowed paper (S>70) — both halves
    # contain strong drawing strokes. Dewarp must decline instead of chopping
    # the right half off.
    arr = np.full((600, 800, 3), (220, 185, 110), dtype=np.uint8)
    arr[50:550, 50:420] = (240, 240, 240)  # pale half (~40% area)
    import cv2

    for y in range(100, 500, 40):
        cv2.line(arr, (80, y), (720, y), (30, 20, 20), 3)
    assert dewarp_sheet_with_transform(arr) is None


def test_rectify_flat_drawing_perspective_straightens_2d_and_skips_3d_isometric():
    import cv2

    from app.ai.drawing_cleanup import classify_flat_2d_drawing, rectify_flat_drawing_perspective

    # 1) Synthetic flat 2D technical drawing sheet with ESKD frame + orthogonal grid,
    #    then distorted into a noticeable trapezoid (keystone perspective).
    flat = np.full((700, 960, 3), 245, dtype=np.uint8)
    cv2.rectangle(flat, (80, 60), (880, 640), (20, 20, 20), 3)
    for y in range(140, 600, 80):
        cv2.line(flat, (100, y), (860, y), (25, 25, 25), 2)
    for x in range(180, 840, 120):
        cv2.line(flat, (x, 80), (x, 620), (25, 25, 25), 2)

    src_pts = np.array([[0, 0], [959, 0], [959, 699], [0, 699]], dtype=np.float32)
    dst_pts = np.array([[40, 20], [910, 85], [935, 625], [20, 680]], dtype=np.float32)
    h_skew = cv2.getPerspectiveTransform(src_pts, dst_pts)
    trapezoid = cv2.warpPerspective(
        flat, h_skew, (960, 700), borderMode=cv2.BORDER_CONSTANT, borderValue=(160, 110, 60)
    )
    trap_bytes = _png_bytes(Image.fromarray(trapezoid))

    is_2d, _ = classify_flat_2d_drawing(trapezoid)
    assert is_2d is True

    rect_bytes, rect_is_2d, info = rectify_flat_drawing_perspective(trap_bytes, mode="auto")
    assert rect_is_2d is True
    assert info["applied"] is True
    assert abs(info["h_keystone_deg"]) > 2.0

    # Measure residual keystone after rectification — should drop close to 0°.
    rect_arr = np.asarray(Image.open(io.BytesIO(rect_bytes)).convert("RGB"))
    _, after_info = classify_flat_2d_drawing(rect_arr)
    from app.ai.drawing_cleanup import _fit_keystone_linear

    _, a1_after = _fit_keystone_linear(
        after_info["_horiz"], rect_arr.shape[0] * 0.5, float(rect_arr.shape[0])
    )
    assert abs(a1_after) < 0.025

    # 2) Synthetic 3D isometric drawing (30° / 150° axes + verticals) — must be
    #    classified as non-flat and left untouched in auto mode.
    iso = Image.new("RGB", (900, 700), "white")
    d = ImageDraw.Draw(iso)
    c30, s30 = np.cos(np.radians(30)), np.sin(np.radians(30))

    def _iso(px: float, py: float, pz: float) -> tuple[float, float]:
        return (450.0 + (px - py) * c30, 420.0 - (px + py) * s30 - pz)

    box = [
        (0, 0, 0),
        (240, 0, 0),
        (240, 170, 0),
        (0, 170, 0),
        (0, 0, 150),
        (240, 0, 150),
        (240, 170, 150),
        (0, 170, 150),
    ]
    for i, j in [
        (0, 1),
        (1, 2),
        (2, 3),
        (3, 0),
        (4, 5),
        (5, 6),
        (6, 7),
        (7, 4),
        (0, 4),
        (1, 5),
        (2, 6),
        (3, 7),
    ]:
        d.line([_iso(*box[i]), _iso(*box[j])], fill="black", width=3)
    iso_bytes = _png_bytes(iso)

    out_iso, iso_is_2d, iso_info = rectify_flat_drawing_perspective(iso_bytes, mode="auto")
    assert iso_is_2d is False
    assert iso_info["applied"] is False
    assert out_iso == iso_bytes


def test_condition_flat_drawing_suppresses_bleed_through_and_darkens_thin_text():
    import numpy as np
    from PIL import Image, ImageDraw

    from app.ai.drawing_cleanup import condition_flat_drawing_for_diffusion

    # 1) White-paper sheet with faint 5% backside ghost circle (gray=242) and
    #    mid-gray thin front-side text stroke (gray=140).
    white_sheet = Image.new("RGB", (400, 300), (250, 250, 250))
    d = ImageDraw.Draw(white_sheet)
    d.ellipse([260, 170, 350, 260], outline=(242, 242, 242), width=3)  # reverse-page ghost
    d.line([60, 60, 180, 60], fill=(140, 140, 140), width=2)  # washed-out front-side stroke
    cond_bytes = condition_flat_drawing_for_diffusion(_png_bytes(white_sheet))
    cond_arr = np.asarray(Image.open(io.BytesIO(cond_bytes)).convert("RGB"))

    # Ghost circle contrast drops toward paper white; front-side stroke darkens.
    ghost_ring = cond_arr[170:261, 260:351].mean(axis=2)
    assert float(ghost_ring.min()) >= 246.0
    front_stroke = cond_arr[59:62, 70:170].mean(axis=2)
    assert float(front_stroke.min()) < 130.0

    # 2) Aged yellow diazo blueprint: paper tint must stay preserved (not bleached).
    diazo = Image.new("RGB", (400, 300), (218, 192, 130))
    d2 = ImageDraw.Draw(diazo)
    d2.line([60, 100, 300, 100], fill=(95, 65, 50), width=2)
    cond_diazo = np.asarray(
        Image.open(io.BytesIO(condition_flat_drawing_for_diffusion(_png_bytes(diazo)))).convert(
            "RGB"
        )
    )
    bg_pixel = cond_diazo[20, 20]
    assert abs(int(bg_pixel[0]) - 218) <= 4 and abs(int(bg_pixel[2]) - 130) <= 4
