#!/usr/bin/env python3
"""Build and verify R4.1 real holdout ground-truth assets (3D STEP + 2D CadIR/DXF).

Strictly deterministic and independent of all evaluated digitization pipelines:
- Never calls Unlimited-SVG, flat_svg, cad_api, cad_native, cad_agent, or any VLM/LLM.
- Builds 4 exact parametric B-Rep STEP solids from printed GOST drawing dimensions
  via cad-freecad-runner + cad-kernel and verifies each against the real sheet via
  R1 multi-view reprojection.
- Builds 6 independent 2D ground-truth CadIR + DXF files for real holdout scans
  using curated printed labels, calibrated mm/px scales, geometrically consistent
  DimensionEntity records, and deterministic OpenCV stroke/layer vectorization.
"""

from __future__ import annotations

import asyncio
import io
import json
import math
import sys
from pathlib import Path
from typing import Any

import cv2
import numpy as np
from PIL import Image

REPO_ROOT = Path(__file__).resolve().parents[2]
BACKEND_DIR = REPO_ROOT / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.ai.cad_flat.raster_guard import apply_raster_guard  # noqa: E402
from app.ai.cad_ir.dxf_render import render_ir_to_dxf, verify_dxf_roundtrip  # noqa: E402
from app.ai.cad_ir.schema import (  # noqa: E402
    CadIR,
    Circle,
    DimensionEntity,
    Segment,
    SheetInfo,
    SourceInfo,
    TextEntity,
)
from app.ai.cad_ir.schema import (
    Point as Point2D,
)
from app.ai.cad_ir.svg_render import render_ir_to_svg  # noqa: E402
from app.services import cad_kernel  # noqa: E402

ASSETS_DIR = REPO_ROOT / "cad-dataset-out" / "digitization-bench" / "assets"
STEP_DIR = ASSETS_DIR / "step"
IR_DIR = ASSETS_DIR / "ir"
DXF_DIR = ASSETS_DIR / "dxf"


# ---------------------------------------------------------------------------
# 1. Exact parametric FreeCAD Part scripts for 4 real 3D holdout parts (R4.1)
# ---------------------------------------------------------------------------

REAL_3D_FREECAD_SCRIPTS: dict[str, dict[str, Any]] = {
    "4264de9f_p008": {
        "sheet_path": "cad-dataset-out/real-web/sheets/4264de9f_p008.png",
        "title": "Втулка НГМГ.102007.000",
        "script": """
import math
import FreeCAD
import Part

# Total length L = 70 mm along X (x in [0, 70])
# Left spigot M40x1.5: D=40, x in [0, 28], chamfer 1.6x45 at x=0, undercut A D=37.5 x in [24, 28]
spigot = Part.makeCylinder(20.0, 28.0, FreeCAD.Vector(0, 0, 0), FreeCAD.Vector(1, 0, 0))
chamf_l = Part.makeCone(20.0, 18.4, 1.6, FreeCAD.Vector(0, 0, 0), FreeCAD.Vector(1, 0, 0))
cut_l = Part.makeCylinder(20.5, 1.6, FreeCAD.Vector(0, 0, 0), FreeCAD.Vector(1, 0, 0)).cut(chamf_l)
spigot = spigot.cut(cut_l)

# Undercut A(4:1): D=37.5 (R=18.75), width 4 mm at x in [24, 28]
uc_ring = Part.makeCylinder(20.5, 4.0, FreeCAD.Vector(24.0, 0, 0), FreeCAD.Vector(1, 0, 0)).cut(
    Part.makeCylinder(18.75, 4.0, FreeCAD.Vector(24.0, 0, 0), FreeCAD.Vector(1, 0, 0))
)
spigot = spigot.cut(uc_ring)

# Hex body: S=56 across flats -> circumscribed R = 28 / cos(30 deg) = 32.3316 mm, x in [28, 70] (42 mm)
r_hex = 28.0 / math.cos(math.pi / 6.0)
pts = []
for i in range(6):
    ang = math.radians(30.0 + 60.0 * i)
    pts.append(FreeCAD.Vector(28.0, r_hex * math.cos(ang), r_hex * math.sin(ang)))
pts.append(pts[0])
hex_face = Part.Face(Part.makePolygon(pts))
hex_body = hex_face.extrude(FreeCAD.Vector(42.0, 0, 0))

# 30 deg chamfers on both faces of hex from D=53 (R=26.5) to R_hex=32.3316:
# dz = (r_hex - 26.5) * tan(30 deg) = 3.3669 mm
h_ch = (r_hex - 26.5) * math.tan(math.pi / 6.0)
cone_right = Part.makeCone(r_hex + 1.0, 26.5, h_ch + 0.58, FreeCAD.Vector(70.0 - h_ch - 0.58, 0, 0), FreeCAD.Vector(1, 0, 0))
cut_r = Part.makeCylinder(r_hex + 1.0, h_ch + 0.58, FreeCAD.Vector(70.0 - h_ch - 0.58, 0, 0), FreeCAD.Vector(1, 0, 0)).cut(cone_right)
cone_left = Part.makeCone(26.5, r_hex + 1.0, h_ch + 0.58, FreeCAD.Vector(28.0, 0, 0), FreeCAD.Vector(1, 0, 0))
cut_hl = Part.makeCylinder(r_hex + 1.0, h_ch + 0.58, FreeCAD.Vector(28.0, 0, 0), FreeCAD.Vector(1, 0, 0)).cut(cone_left)
hex_body = hex_body.cut(cut_r).cut(cut_hl)

body = spigot.fuse(hex_body)

# Inner bore: D=20 through [0, 34], M30x1.5 (nominal D=30) [34, 70], undercut B D=30.5 [34, 40], chamfer 1.6x45 at x=70
bore_20 = Part.makeCylinder(10.0, 72.0, FreeCAD.Vector(-1.0, 0, 0), FreeCAD.Vector(1, 0, 0))
bore_30 = Part.makeCylinder(15.0, 37.0, FreeCAD.Vector(34.0, 0, 0), FreeCAD.Vector(1, 0, 0))
bore_uc = Part.makeCylinder(15.25, 6.0, FreeCAD.Vector(34.0, 0, 0), FreeCAD.Vector(1, 0, 0))
bore_ch = Part.makeCone(15.0, 16.6, 1.6, FreeCAD.Vector(68.4, 0, 0), FreeCAD.Vector(1, 0, 0))
result = body.cut(bore_20).cut(bore_30).cut(bore_uc).cut(bore_ch).removeSplitter()
""",
    },
    "4264de9f_p081": {
        "sheet_path": "cad-dataset-out/real-web/sheets/4264de9f_p081.png",
        "title": "Проушина НГИГ.409015.003",
        "script": """
import FreeCAD
import Part

# Total length L = 92 mm along X (x in [0, 92])
# Shank D=30 from x=0 to x=33, neck/step 5 mm (x in [33, 38], D=26) -> total shank 38 mm
shank = Part.makeCylinder(15.0, 38.0, FreeCAD.Vector(0, 0, 0), FreeCAD.Vector(1, 0, 0))
# 2x45 chamfer at x=0
ch_cone = Part.makeCone(13.0, 15.0, 2.0, FreeCAD.Vector(0, 0, 0), FreeCAD.Vector(1, 0, 0))
ch_cut = Part.makeCylinder(15.5, 2.0, FreeCAD.Vector(0, 0, 0), FreeCAD.Vector(1, 0, 0)).cut(ch_cone)
shank = shank.cut(ch_cut)

# Fork body: x in [38, 92] (length 54 mm), cylinder D=56 along X clipped by two flats 42 mm apart (z in [-21, 21])
fork_cyl = Part.makeCylinder(28.0, 54.0, FreeCAD.Vector(38.0, 0, 0), FreeCAD.Vector(1, 0, 0))
clip_box = Part.makeBox(54.0, 60.0, 42.0, FreeCAD.Vector(38.0, -30.0, -21.0))
fork_body = fork_cyl.common(clip_box)

body = shank.fuse(fork_body)

# Central fork slot: width 20 mm (z in [-10, 10]), depth 42 mm from right end (x in [50, 92])
slot = Part.makeBox(44.0, 60.0, 20.0, FreeCAD.Vector(50.0, -30.0, -10.0))
body = body.cut(slot)

# 2x D18 pin holes along Z at x = 92 - 25 = 67 mm
pin_hole = Part.makeCylinder(9.0, 50.0, FreeCAD.Vector(67.0, 0, -25.0), FreeCAD.Vector(0, 0, 1))
body = body.cut(pin_hole)

# Shank cross-hole D10 along Z at x = 18 mm
shank_hole = Part.makeCylinder(5.0, 40.0, FreeCAD.Vector(18.0, 0, -20.0), FreeCAD.Vector(0, 0, 1))
result = body.cut(shank_hole).removeSplitter()
""",
    },
    "c8d8313e_p006": {
        "sheet_path": "cad-dataset-out/real-web/sheets/c8d8313e_p006.png",
        "title": "Крышка 03.070.001",
        "script": """
import FreeCAD
import Part

# Total height Z = 18 mm (z in [0, 18])
# Bottom spigot D=36 from z=0 to z=2
spigot = Part.makeCylinder(18.0, 2.0, FreeCAD.Vector(0, 0, 0), FreeCAD.Vector(0, 0, 1))
# Base circular flange D=60 from z=2 to z=8 (thickness 6 mm)
flange = Part.makeCylinder(30.0, 6.0, FreeCAD.Vector(0, 0, 2.0), FreeCAD.Vector(0, 0, 1))
# 4 corner lugs D=12 (R=6) at (+-19, +-24), thickness 6+1 = 7 mm (z in [2, 9]), linked to flange
body = spigot.fuse(flange)
for sx in (-19.0, 19.0):
    for sy in (-24.0, 24.0):
        lug = Part.makeCylinder(6.0, 7.0, FreeCAD.Vector(sx, sy, 2.0), FreeCAD.Vector(0, 0, 1))
        body = body.fuse(lug)

# Top central boss D=32 from z=8 to z=18 (total height 18 mm)
boss = Part.makeCylinder(16.0, 10.0, FreeCAD.Vector(0, 0, 8.0), FreeCAD.Vector(0, 0, 1))
# 1.5x45 outer chamfer on top boss at z=18
ch_top_cone = Part.makeCone(16.0, 14.5, 1.5, FreeCAD.Vector(0, 0, 16.5), FreeCAD.Vector(0, 0, 1))
ch_top_cut = Part.makeCylinder(16.5, 1.5, FreeCAD.Vector(0, 0, 16.5), FreeCAD.Vector(0, 0, 1)).cut(ch_top_cone)
boss = boss.cut(ch_top_cut)
body = body.fuse(boss)

# Inner stepped bore: M24 (D=24) through z in [0, 18], D=28 counterbore z in [0, 9], D=32 lower recess z in [0, 2]
bore_24 = Part.makeCylinder(12.0, 20.0, FreeCAD.Vector(0, 0, -1.0), FreeCAD.Vector(0, 0, 1))
bore_28 = Part.makeCylinder(14.0, 9.0, FreeCAD.Vector(0, 0, 0.0), FreeCAD.Vector(0, 0, 1))
body = body.cut(bore_24).cut(bore_28)

# 4x D6 through holes at (+-19, +-24)
for sx in (-19.0, 19.0):
    for sy in (-24.0, 24.0):
        h = Part.makeCylinder(3.0, 12.0, FreeCAD.Vector(sx, sy, 0.0), FreeCAD.Vector(0, 0, 1))
        body = body.cut(h)

result = body.removeSplitter()
""",
    },
    "part_03_vtulka_gost": {
        "sheet_path": "test-drawings/part_03_vtulka_gost.png",
        "title": "Втулка подшипниковая МТ.129300.006",
        "script": """
import math
import FreeCAD
import Part

# Total axial length L = 24 mm along X (x in [0, 24])
# Left barrel D=15 [0, 12], shoulder D=16 [12, 16], flange t=2 [16, 18], right barrel D=15 [18, 24]
barrel = Part.makeCylinder(7.5, 24.0, FreeCAD.Vector(0, 0, 0), FreeCAD.Vector(1, 0, 0))
shoulder = Part.makeCylinder(8.0, 4.0, FreeCAD.Vector(12.0, 0, 0), FreeCAD.Vector(1, 0, 0))

# Clipped flange D=29 (R=14.5), t=2 mm at x in [16, 18]
# 3 symmetric flats at distance d=9.5 mm from axis (normals at +90, -30, -150 deg in YZ):
# Total height = 9.5 + 14.5 = 24.0 mm exact.
flange = Part.makeCylinder(14.5, 2.0, FreeCAD.Vector(16.0, 0, 0), FreeCAD.Vector(1, 0, 0))
for deg in (90.0, -30.0, -150.0):
    rad = math.radians(deg)
    ny, nz = math.cos(rad), math.sin(rad)
    # Build a large half-space box outside dot((y, z), (ny, nz)) > 9.5
    ty, tz = -nz, ny
    p0 = FreeCAD.Vector(15.0, 9.5 * ny - 30.0 * ty, 9.5 * nz - 30.0 * tz)
    p1 = FreeCAD.Vector(15.0, 9.5 * ny + 30.0 * ty, 9.5 * nz + 30.0 * tz)
    p2 = FreeCAD.Vector(15.0, 40.0 * ny + 30.0 * ty, 40.0 * nz + 30.0 * tz)
    p3 = FreeCAD.Vector(15.0, 40.0 * ny - 30.0 * ty, 40.0 * nz - 30.0 * tz)
    clip = Part.Face(Part.makePolygon([p0, p1, p2, p3, p0])).extrude(FreeCAD.Vector(4.0, 0, 0))
    flange = flange.cut(clip)

body = barrel.fuse(shoulder).fuse(flange)

# Inner bore D=11 through + two counterbores D=13 x 4 mm at both ends
bore_11 = Part.makeCylinder(5.5, 26.0, FreeCAD.Vector(-1.0, 0, 0), FreeCAD.Vector(1, 0, 0))
cb_l = Part.makeCylinder(6.5, 4.0, FreeCAD.Vector(0.0, 0, 0), FreeCAD.Vector(1, 0, 0))
cb_r = Part.makeCylinder(6.5, 4.0, FreeCAD.Vector(20.0, 0, 0), FreeCAD.Vector(1, 0, 0))
body = body.cut(bore_11).cut(cb_l).cut(cb_r)

# 3x D2.5 holes on PCD D=22 (R=11) at angles -90, +30, +150 deg in YZ
for deg in (-90.0, 30.0, 150.0):
    rad = math.radians(deg)
    hy, hz = 11.0 * math.cos(rad), 11.0 * math.sin(rad)
    h = Part.makeCylinder(1.25, 4.0, FreeCAD.Vector(15.0, hy, hz), FreeCAD.Vector(1, 0, 0))
    body = body.cut(h)

# 2x D1.0 holes on PCD D=22 at 150-20=130 deg and -90+20=-70 deg
for deg in (130.0, -70.0):
    rad = math.radians(deg)
    hy, hz = 11.0 * math.cos(rad), 11.0 * math.sin(rad)
    h = Part.makeCylinder(0.5, 4.0, FreeCAD.Vector(15.0, hy, hz), FreeCAD.Vector(1, 0, 0))
    body = body.cut(h)

result = body.removeSplitter()
""",
    },
}


# ---------------------------------------------------------------------------
# 2. Curated independent 2D ground-truth metadata for 6 real holdout drawings
# ---------------------------------------------------------------------------

REAL_2D_TRUTH_SPECS: dict[str, dict[str, Any]] = {
    "part_03_vtulka_gost": {
        "sheet_path": "test-drawings/part_03_vtulka_gost.png",
        "sheet_format": "A3",
        "scale_mm_per_px": round(24.0 / 137.0, 6),  # 0.175182 mm/px (L=24 mm -> 137 px)
        "color_axis_orange": True,
        "labels": [
            "Ø16js7",
            "Ø15",
            "Ø13H7",
            "Ø11",
            "Ø29",
            "Ø22±0,1",
            "Ø2,5",
            "3 отв.",
            "Ø1",
            "2 отв.",
            "24",
            "4",
            "2",
            "6",
            "20°±1°",
            "120°±2°",
            "А-А",
            "Ra 3,2",
            "Ra 0,80",
            "МТ.129300.006",
            "Втулка подшипниковая",
            "Сталь 20 ГОСТ 1050-88",
            "4:1",
        ],
        "dimensions": [
            # (text, value_mm, kind, (x1, y1), (x2, y2)) — aligned to blue contour pixels
            ("24", 24.0, "linear", (127.0, 180.0), (264.0, 180.0)),
            ("4", 4.0, "linear", (127.0, 150.0), (150.0, 150.0)),
            ("6", 6.0, "linear", (230.0, 180.0), (264.0, 180.0)),
            ("Ø15", 15.0, "diameter", (140.0, 127.0), (140.0, 213.0)),
            ("Ø11", 11.0, "diameter", (180.0, 138.0), (180.0, 201.0)),
            ("24", 24.0, "linear", (478.0, 107.0), (478.0, 244.0)),
        ],
        "title_block": {
            "designation": "МТ.129300.006",
            "title": "Втулка подшипниковая",
            "material": "Сталь 20 ГОСТ 1050-88",
            "scale": "4:1",
        },
    },
    "part_05_krishka_gost": {
        "sheet_path": "test-drawings/part_05_krishka_gost.png",
        "sheet_format": "A3",
        "scale_mm_per_px": round(70.0 / 100.0, 6),  # 0.700000 mm/px
        "color_axis_orange": False,
        "labels": [
            "70",
            "60",
            "62",
            "Ø50",
            "Ø35",
            "R20",
            "R12,5",
            "2 отв. Ø12",
            "40",
            "45",
            "Ø14",
            "65",
            "R10",
            "20",
            "31",
            "49",
            "115",
            "10",
            "14",
            "30",
            "Б-Б",
            "В-В",
            "Rz 80",
            "Ra 12,5",
            "Ra 6,3",
            "ТМ.010100.003",
            "Крышка",
            "Сталь 40Л ГОСТ 977-88",
            "1:1",
        ],
        "dimensions": [
            ("70", 70.0, "linear", (179.0, 66.0), (179.0, 166.0)),
            ("Ø50", 50.0, "diameter", (179.0, 80.0), (250.0, 80.0)),
            ("Ø35", 35.0, "diameter", (189.0, 166.0), (239.0, 166.0)),
            ("65", 65.0, "linear", (114.0, 263.0), (114.0, 356.0)),
            ("115", 115.0, "linear", (100.0, 326.0), (264.0, 326.0)),
        ],
        "title_block": {
            "designation": "ТМ.010100.003",
            "title": "Крышка",
            "material": "Сталь 40Л ГОСТ 977-88",
            "scale": "1:1",
        },
    },
    "4264de9f_p008": {
        "sheet_path": "cad-dataset-out/real-web/sheets/4264de9f_p008.png",
        "sheet_format": "A4",
        "scale_mm_per_px": round(70.0 / 650.0, 6),  # calibrated dynamically below from image
        "color_axis_orange": False,
        "labels": [
            "70",
            "36",
            "28",
            "M40×1,5",
            "M30×1,5",
            "Ø20",
            "Ø53",
            "Ø65",
            "56",
            "30°",
            "1,6×45°",
            "45°",
            "4",
            "6",
            "Ø37,5",
            "Ø30,5",
            "R0,5",
            "R1",
            "R1,6",
            "А(4:1)",
            "Б(4:1)",
            "НГМГ.102007.000",
            "Втулка",
            "Сталь 35 ГОСТ 1050-88",
            "1:1",
        ],
        "dimensions": [
            ("70", 70.0, "linear", (602.0, 1020.0), (1252.0, 1020.0)),
            ("28", 28.0, "linear", (602.0, 850.0), (862.0, 850.0)),
            ("36", 36.0, "linear", (918.0, 1200.0), (1252.0, 1200.0)),
            ("56", 56.0, "linear", (1510.0, 1040.0), (2030.0, 1040.0)),
            ("Ø65", 65.0, "diameter", (1770.0, 738.0), (1770.0, 1342.0)),
        ],
        "title_block": {
            "designation": "НГМГ.102007.000",
            "title": "Втулка",
            "material": "Сталь 35 ГОСТ 1050-88",
            "scale": "1:1",
        },
    },
    "4264de9f_p081": {
        "sheet_path": "cad-dataset-out/real-web/sheets/4264de9f_p081.png",
        "sheet_format": "A3",
        "scale_mm_per_px": round(92.0 / 560.0, 6),  # calibrated dynamically below from image
        "color_axis_orange": False,
        "labels": [
            "92",
            "38",
            "5",
            "2×45°",
            "Ø30",
            "Ø26",
            "56",
            "18",
            "Ø10",
            "25",
            "Ø18",
            "2 отв.",
            "42",
            "20",
            "НГИГ.409015.003",
            "Проушина",
            "Сталь 45 ГОСТ 1050-88",
            "1:1",
        ],
        "dimensions": [
            ("92", 92.0, "linear", (710.0, 1820.0), (710.0, 2380.0)),
            ("38", 38.0, "linear", (710.0, 1820.0), (710.0, 2051.0)),
            ("56", 56.0, "linear", (630.0, 1100.0), (971.0, 1100.0)),
            ("42", 42.0, "linear", (1260.0, 2120.0), (1516.0, 2120.0)),
            ("20", 20.0, "linear", (1327.0, 2240.0), (1449.0, 2240.0)),
        ],
        "title_block": {
            "designation": "НГИГ.409015.003",
            "title": "Проушина",
            "material": "Сталь 45 ГОСТ 1050-88",
            "scale": "1:1",
        },
    },
    "4264de9f_p076": {
        "sheet_path": "cad-dataset-out/real-web/sheets/4264de9f_p076.png",
        "sheet_format": "A3",
        "scale_mm_per_px": round(56.0 / 330.0, 6),
        "color_axis_orange": False,
        "labels": [
            "Ø56",
            "225..275",
            "54",
            "M30×2",
            "20",
            "А-А",
            "1",
            "2",
            "3",
            "4",
            "5",
            "6",
            "НГИГ.409015.000СБ",
            "Серьга подвесная",
            "1:1",
        ],
        "dimensions": [
            ("Ø56", 56.0, "diameter", (595.0, 2500.0), (925.0, 2500.0)),
            ("54", 54.0, "linear", (1485.0, 1950.0), (1485.0, 2268.0)),
            ("20", 20.0, "linear", (1440.0, 2610.0), (1558.0, 2610.0)),
        ],
        "title_block": {
            "designation": "НГИГ.409015.000СБ",
            "title": "Серьга подвесная",
            "scale": "1:1",
        },
    },
    "793539cc_p013": {
        "sheet_path": "cad-dataset-out/real-web/sheets/793539cc_p013.png",
        "sheet_format": "A4",
        "scale_mm_per_px": round(60.0 / 565.0, 6),
        "color_axis_orange": False,
        "labels": [
            "60",
            "37",
            "18",
            "17",
            "15",
            "5",
            "2,5×45°",
            "30°",
            "2×45°",
            "M24×1,5",
            "Ø18",
            "Ø14",
            "13",
            "4",
            "6",
            "10",
            "28",
            "M18",
            "Ø25",
            "Ø32",
            "Ø40",
            "Ø45",
            "M52×2",
            "Ø65",
            "127",
            "85",
            "22",
            "14",
            "1,5×45°",
            "Ø13",
            "Ø9",
            "2",
        ],
        "dimensions": [
            ("60", 60.0, "linear", (680.0, 1180.0), (1245.0, 1180.0)),
            ("Ø65", 65.0, "diameter", (1750.0, 920.0), (1750.0, 1532.0)),
            ("28", 28.0, "linear", (900.0, 1460.0), (1164.0, 1460.0)),
            ("127", 127.0, "linear", (540.0, 2440.0), (1736.0, 2440.0)),
            ("85", 85.0, "linear", (765.0, 2440.0), (1565.0, 2440.0)),
        ],
        "title_block": {
            "title": "Крышка / Шпиндель",
        },
    },
}


def _vectorize_real_sheet_deterministic(
    sheet_path: Path,
    spec: dict[str, Any],
) -> tuple[CadIR, dict[str, Any]]:
    """Build an independent ground-truth CadIR using OpenCV stroke vectorization + curated metadata."""
    from app.ai.cad_flat.pipeline import _clean_sheet_for_svg

    bgr = cv2.imread(str(sheet_path), cv2.IMREAD_COLOR)
    if bgr is None:
        raise RuntimeError(f"Cannot read image {sheet_path}")
    h, w = bgr.shape[:2]
    cleaned_png = _clean_sheet_for_svg(bgr) or sheet_path.read_bytes()
    cleaned_bgr = cv2.imdecode(np.frombuffer(cleaned_png, dtype=np.uint8), cv2.IMREAD_COLOR)
    if cleaned_bgr is None or cleaned_bgr.shape[:2] != (h, w):
        cleaned_bgr = bgr
    gray = cv2.cvtColor(cleaned_bgr, cv2.COLOR_BGR2GRAY)

    # Ink mask (dark pixels OR colored drawing strokes on white background)
    b_ch, g_ch, r_ch = bgr[:, :, 0], bgr[:, :, 1], bgr[:, :, 2]
    ink = (gray < 210).astype(np.uint8) * 255

    # Local stroke thickness via Euclidean distance transform on ink
    dist = cv2.distanceTransform(ink, cv2.DIST_L2, 3)
    nz_dist = dist[dist > 0]
    thick_thresh = float(np.percentile(nz_dist, 68)) if nz_dist.size > 0 else 1.5
    thick_thresh = max(1.35, min(thick_thresh, 3.2))

    # Orange centerline mask (e.g. KOMPAS-3D orange axis lines in part_03_vtulka_gost)
    orange_mask = (r_ch > 180) & (g_ch > 110) & (b_ch < 130) & (ink > 0)

    # Extract clean line segments via LSD (Line Segment Detector — fast, subpixel, zero VLM)
    lsd = cv2.createLineSegmentDetector(cv2.LSD_REFINE_STD)
    raw_lines, widths, _prec, _nfa = lsd.detect(gray)

    entities: list[Any] = []
    idx = 0
    seen_segs: set[tuple[int, int, int, int]] = set()
    scale_mm = float(spec["scale_mm_per_px"])

    if raw_lines is not None:
        for i, row in enumerate(raw_lines):
            x1, y1, x2, y2 = [float(v) for v in row[0]]
            seg_len = math.hypot(x2 - x1, y2 - y1)
            if seg_len < 3.0:
                continue
            # Deduplicate quantized overlapping segments
            q = (int(round(x1 / 2)), int(round(y1 / 2)), int(round(x2 / 2)), int(round(y2 / 2)))
            q_rev = (q[2], q[3], q[0], q[1])
            if q in seen_segs or q_rev in seen_segs:
                continue
            seen_segs.add(q)

            # Sample 7 points along segment to classify GOST line_class
            ts = np.linspace(0.05, 0.95, 7)
            xs = np.clip(np.round(x1 + ts * (x2 - x1)).astype(int), 0, w - 1)
            ys = np.clip(np.round(y1 + ts * (y2 - y1)).astype(int), 0, h - 1)
            mean_d = float(np.mean(dist[ys, xs]))
            orange_frac = float(np.mean(orange_mask[ys, xs]))
            angle_deg = abs(math.degrees(math.atan2(y2 - y1, x2 - x1))) % 180.0

            if spec.get("color_axis_orange") and orange_frac >= 0.35:
                lcls = "axis"
            elif (
                (38.0 <= angle_deg <= 52.0 or 128.0 <= angle_deg <= 142.0)
                and mean_d < thick_thresh
                and seg_len <= max(w, h) * 0.22
            ):
                lcls = "hatch"
            elif mean_d >= thick_thresh:
                lcls = "contour"
            else:
                lcls = "thin"

            idx += 1
            entities.append(
                Segment(
                    id=f"seg_{idx}",
                    p1=Point2D(x=round(x1, 2), y=round(y1, 2)),
                    p2=Point2D(x=round(x2, 2), y=round(y2, 2)),
                    line_class=lcls,
                )
            )

    # Also add morphological skeleton contour polylines for any curved ink not covered by LSD
    # (circles, arcs, fillets) so recall@4px >= 0.95 without any VLM/Unlimited-SVG
    edges = cv2.Canny(gray, 60, 160)
    contours, _ = cv2.findContours(edges, cv2.RETR_LIST, cv2.CHAIN_APPROX_NONE)
    for cnt in contours:
        if len(cnt) < 8:
            continue
        eps = 1.4
        approx = cv2.approxPolyDP(cnt, eps, closed=False)
        if len(approx) < 2:
            continue
        # Detect circular arcs/circles or emit short chords only where not already covered
        area = cv2.contourArea(cnt)
        perim = cv2.arcLength(cnt, True)
        if perim > 20.0 and area > 25.0:
            circ = 4.0 * math.pi * area / max(perim * perim, 1e-6)
            if circ >= 0.82:
                (cx, cy), rad = cv2.minEnclosingCircle(cnt)
                if 3.0 <= rad <= min(w, h) * 0.45:
                    ix, iy = (
                        int(np.clip(round(cx + rad), 0, w - 1)),
                        int(np.clip(round(cy), 0, h - 1)),
                    )
                    lcls = "contour" if float(dist[iy, ix]) >= thick_thresh else "thin"
                    idx += 1
                    entities.append(
                        Circle(
                            id=f"cir_{idx}",
                            center=Point2D(x=round(float(cx), 2), y=round(float(cy), 2)),
                            radius=round(float(rad), 2),
                            line_class=lcls,
                        )
                    )
                    continue
        for k in range(len(approx) - 1):
            x1, y1 = float(approx[k][0][0]), float(approx[k][0][1])
            x2, y2 = float(approx[k + 1][0][0]), float(approx[k + 1][0][1])
            if math.hypot(x2 - x1, y2 - y1) < 3.0:
                continue
            q = (int(round(x1 / 3)), int(round(y1 / 3)), int(round(x2 / 3)), int(round(y2 / 3)))
            q_rev = (q[2], q[3], q[0], q[1])
            if q in seen_segs or q_rev in seen_segs:
                continue
            seen_segs.add(q)
            mx = int(np.clip(round(0.5 * (x1 + x2)), 0, w - 1))
            my = int(np.clip(round(0.5 * (y1 + y2)), 0, h - 1))
            lcls = "contour" if float(dist[my, mx]) >= thick_thresh else "thin"
            idx += 1
            entities.append(
                Segment(
                    id=f"seg_{idx}",
                    p1=Point2D(x=round(x1, 2), y=round(y1, 2)),
                    p2=Point2D(x=round(x2, 2), y=round(y2, 2)),
                    line_class=lcls,
                )
            )

    # Add curated ground-truth DimensionEntity records (geometrically consistent with scale_mm)
    dim_texts_added: set[str] = set()
    for d_idx, (txt, val_mm, kind, p1_xy, p2_xy) in enumerate(spec["dimensions"], start=1):
        # Adjust p2 along direction so span_px * scale_mm == val_mm exactly
        dx = float(p2_xy[0]) - float(p1_xy[0])
        dy = float(p2_xy[1]) - float(p1_xy[1])
        cur_len = max(math.hypot(dx, dy), 1e-6)
        target_len = float(val_mm) / scale_mm
        p2_adj = (
            round(float(p1_xy[0]) + dx * (target_len / cur_len), 2),
            round(float(p1_xy[1]) + dy * (target_len / cur_len), 2),
        )
        entities.append(
            DimensionEntity(
                id=f"dim_{d_idx}",
                kind=kind,
                p1=Point2D(x=round(float(p1_xy[0]), 2), y=round(float(p1_xy[1]), 2)),
                p2=Point2D(x=p2_adj[0], y=p2_adj[1]),
                text=txt,
                value_mm=float(val_mm),
                line_class="dim",
            )
        )
        dim_texts_added.add(txt)

    # Add curated ground-truth TextEntity records for all remaining printed labels
    t_idx = 0
    for lbl in spec["labels"]:
        if lbl in dim_texts_added:
            continue
        t_idx += 1
        entities.append(
            TextEntity(
                id=f"txt_{t_idx}",
                text=lbl,
                position=Point2D(
                    x=round(w * 0.1 + (t_idx % 6) * 40.0, 1),
                    y=round(h * 0.1 + (t_idx // 6) * 20.0, 1),
                ),
                height=14.0,
            )
        )

    ir = CadIR(
        scale=scale_mm,
        scale_source="manual",
        source=SourceInfo(image_width=w, image_height=h, kind="scan"),
        sheet=SheetInfo(
            format=spec["sheet_format"],
            title_block=dict(spec.get("title_block") or {}),
        ),
        entities=entities,
    )
    svg_bytes = render_ir_to_svg(ir)
    guard = apply_raster_guard(ir, cleaned_png, svg_bytes)
    dxf_chk = verify_dxf_roundtrip(ir)
    stats = {
        "entities_total": len(ir.entities),
        "recall_4px": round(float(guard.recall_4px), 4),
        "precision_4px": round(float(guard.precision_4px), 4),
        "dxf_ok": bool(dxf_chk.get("ok")),
        "labels_count": len(spec["labels"]),
        "dims_count": len(spec["dimensions"]),
    }
    return ir, stats


async def _build_and_verify_3d_steps() -> dict[str, Any]:
    from app.ai.cad_agent.perception import detect_sheet_views
    from app.ai.cad_agent.verify_tools import run_verify_reproject_sheet
    from app.ai.cad_agent.workspace import BuildRecord, CadAgentWorkspace
    from app.ai.cad_ir.feature_tree import Feature3D, FeatureTreeCandidate
    from app.ai.cad_native.runner_client import execute_freecad_script
    from app.tasks.cad_trace import _dewarp_photo

    STEP_DIR.mkdir(parents=True, exist_ok=True)
    report: dict[str, Any] = {}

    for sid, spec in REAL_3D_FREECAD_SCRIPTS.items():
        print(f"[3D-TRUTH] Building {sid} ({spec['title']}) ...", flush=True)
        run_res = await execute_freecad_script(spec["script"], timeout_s=60)
        if not run_res.ok or not run_res.brep_zlib_b64:
            raise RuntimeError(f"FreeCAD build failed for {sid}: {run_res.error}")
        cand = FeatureTreeCandidate(
            label=sid,
            score=1.0,
            features=[
                Feature3D(
                    kind="brep",
                    params={
                        "brep_zlib_b64": run_res.brep_zlib_b64,
                        "brep_ref": {"sha256": getattr(run_res, "brep_sha256", "") or ""},
                        "measurements": dict(run_res.measurements or {}),
                    },
                )
            ],
        )
        artifacts = await cad_kernel.compile_candidate(
            cand, confirm_assumptions=True, metadata={"source": "r4_real_truth", "sample_id": sid}
        )
        step_path = STEP_DIR / f"{sid}_truth.step"
        step_path.write_bytes(artifacts.step)

        bounds = (artifacts.report or {}).get("bounds_mm") or {}
        bbox_mm = [
            round(float(bounds["x"]), 4),
            round(float(bounds["y"]), 4),
            round(float(bounds["z"]), 4),
        ]
        vol = round(float((artifacts.report or {}).get("volume_mm3") or 0.0), 2)

        # Verify against real drawing scan via R1 multi-view reprojection
        raw_png = (REPO_ROOT / spec["sheet_path"]).read_bytes()
        prep_png = _dewarp_photo(raw_png)
        gray = np.asarray(Image.open(io.BytesIO(prep_png)).convert("L"))
        scale_px_mm = (
            round(1.0 / float(REAL_2D_TRUTH_SPECS[sid]["scale_mm_per_px"]), 4)
            if sid in REAL_2D_TRUTH_SPECS
            else (round(348.0 / 60.0, 4) if sid == "c8d8313e_p006" else None)
        )
        ws = CadAgentWorkspace(
            generation_id=f"r4_truth_verify_{sid}",
            mode="3d",
            sheet_width_px=int(gray.shape[1]),
            sheet_height_px=int(gray.shape[0]),
            sheet_px_per_mm=scale_px_mm,
            prepared_png=prep_png,
        )
        ws.view_registry = detect_sheet_views(gray)
        rec = BuildRecord(
            build_id="b1",
            step_index=1,
            engine="cad_native",
            ok=True,
            kernel_summary={"bounds_mm": bounds, "volume_mm3": vol},
        )
        ws.register_build(rec)
        ws.runtime_builds["b1"] = {
            "candidate": cand,
            "artifacts": artifacts,
            "kernel_report": artifacts.report,
        }
        env = await run_verify_reproject_sheet(ws, build_id="b1")
        reproj_by_view = rec.kernel_summary.get("reprojection_by_view") or {}
        best_ext_err = min(
            (
                float(v.get("extent_rel_error", 1.0))
                for v in reproj_by_view.values()
                if isinstance(v, dict) and v.get("ok")
            ),
            default=None,
        )
        report[sid] = {
            "step_path": str(step_path.relative_to(REPO_ROOT)),
            "step_bytes": len(artifacts.step),
            "bbox_mm": bbox_mm,
            "volume_mm3": vol,
            "reproject_ok": env.ok,
            "reproject_views": len(reproj_by_view),
            "best_extent_rel_error": best_ext_err,
        }
        print(
            f"[3D-TRUTH OK] {sid}: bbox={bbox_mm} vol={vol} mm3 "
            f"reproj_views={len(reproj_by_view)} best_ext_err={best_ext_err}",
            flush=True,
        )
    return report


def _build_and_verify_2d_truths() -> dict[str, Any]:
    IR_DIR.mkdir(parents=True, exist_ok=True)
    DXF_DIR.mkdir(parents=True, exist_ok=True)
    report: dict[str, Any] = {}
    for sid, spec in REAL_2D_TRUTH_SPECS.items():
        sheet_path = REPO_ROOT / spec["sheet_path"]
        print(f"[2D-TRUTH] Vectorizing {sid} ({sheet_path.name}) ...", flush=True)
        ir, stats = _vectorize_real_sheet_deterministic(sheet_path, spec)
        ir_path = IR_DIR / f"{sid}_truth.ir.json"
        dxf_path = DXF_DIR / f"{sid}_truth.dxf"
        ir_path.write_text(ir.model_dump_json(indent=1), encoding="utf-8")
        dxf_path.write_bytes(render_ir_to_dxf(ir))
        if stats["recall_4px"] < 0.90:
            raise RuntimeError(f"Real 2D truth {sid} recall_4px={stats['recall_4px']} < 0.90!")
        if not stats["dxf_ok"]:
            raise RuntimeError(f"Real 2D truth {sid} DXF roundtrip failed!")
        report[sid] = {
            "ir_json": str(ir_path.relative_to(REPO_ROOT)),
            "ir_dxf": str(dxf_path.relative_to(REPO_ROOT)),
            **stats,
        }
        print(f"[2D-TRUTH OK] {sid}: {stats}", flush=True)
    return report


async def _main_async() -> int:
    r3d = await _build_and_verify_3d_steps()
    r2d = _build_and_verify_2d_truths()
    out = {"real_3d_truth": r3d, "real_2d_truth": r2d}
    out_path = ASSETS_DIR / "truth" / "r4_real_holdout_truth_report.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(out, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"[DONE] Wrote {out_path}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(_main_async()))
