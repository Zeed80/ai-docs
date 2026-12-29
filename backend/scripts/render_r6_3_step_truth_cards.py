#!/usr/bin/env python3
"""Generate R6.3.2 owner verification cards for the 4 real holdout STEP ground-truth files.

For each real STEP truth (`4264de9f_p008`, `4264de9f_p081`, `c8d8313e_p006`, `part_03_vtulka_gost`):
- Saves a readable thumbnail of the original drawing sheet (`<id>_sheet.png`).
- Compiles and projects the STEP via `cad-kernel` and renders a 6-panel inspection image
  (3 shaded STL isometrics + FRONT / TOP / SIDE views with hidden lines) (`<id>_panel.png`).
- Writes `docs/audit-2026-12/14-r6-3-real-step-truth-cards.md` with exact B-Rep bounds,
  volume, solid count, printed key dimensions, status «эталон не подтверждён», and
  owner confirmation checkboxes.
"""

from __future__ import annotations

import asyncio
import io
import json
import os
import sys
from pathlib import Path
from typing import Any

from PIL import Image

REPO_ROOT = Path(__file__).resolve().parents[2]
BACKEND_DIR = REPO_ROOT / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.ai.cad_api_constructor.inspection import (  # noqa: E402
    is_z_rotational_part,
    render_model_inspection_panel,
)
from app.services import cad_kernel  # noqa: E402

MANIFEST_PATH = REPO_ROOT / "cad-dataset-out" / "digitization-bench" / "manifest.json"
ASSETS_OUT_DIR = REPO_ROOT / "docs" / "audit-2026-12" / "assets" / "r6_3_step_truth"
CARDS_MD_PATH = REPO_ROOT / "docs" / "audit-2026-12" / "14-r6-3-real-step-truth-cards.md"

REAL_STEP_TITLES: dict[str, str] = {
    "part_03_vtulka_gost": "Втулка (ГОСТ, test-drawings/part_03_vtulka_gost.png)",
    "4264de9f_p008": "Втулка НГМГ.102007.000 (4264de9f_p008)",
    "4264de9f_p081": "Проставина / корпус ступенчатый (4264de9f_p081)",
    "c8d8313e_p006": "Корпус / фланец (c8d8313e_p006)",
}


def _save_sheet_thumbnail(src_path: Path, dst_path: Path, max_side: int = 1280) -> tuple[int, int]:
    img = Image.open(src_path).convert("RGB")
    orig_size = img.size
    if max(img.size) > max_side:
        img.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    img.save(dst_path, format="PNG", optimize=True)
    return orig_size


def _format_bounds(bounds: Any) -> str:
    if isinstance(bounds, dict):
        vals = [
            float(bounds.get("x", 0.0)),
            float(bounds.get("y", 0.0)),
            float(bounds.get("z", 0.0)),
        ]
    elif isinstance(bounds, (list, tuple)) and len(bounds) == 3:
        vals = [float(x) for x in bounds]
    else:
        return "-"
    return f"{vals[0]:.2f} × {vals[1]:.2f} × {vals[2]:.2f} мм (отсорт.: {' × '.join(f'{v:.2f}' for v in sorted(vals))} мм)"


async def _render_card_for_entry(entry: dict[str, Any]) -> dict[str, Any]:
    eid = str(entry["id"])
    sheet_rel = str(entry["path"])
    step_rel = str((entry.get("truth") or {})["step"])
    sheet_path = REPO_ROOT / sheet_rel
    step_path = REPO_ROOT / step_rel

    sheet_out = ASSETS_OUT_DIR / f"{eid}_sheet.png"
    panel_out = ASSETS_OUT_DIR / f"{eid}_panel.png"

    orig_w, orig_h = _save_sheet_thumbnail(sheet_path, sheet_out)

    step_bytes = step_path.read_bytes()
    cand, rep = await cad_kernel.step_to_brep_candidate(step_bytes, label=f"truth_{eid}")
    artifacts = await cad_kernel.compile_candidate(cand, confirm_assumptions=True, metadata={})
    proj = await cad_kernel.project_candidate(
        cand, views=("ortho_xz", "ortho_xy", "ortho_yz", "front", "top", "side")
    )
    if not proj:
        raise RuntimeError(f"cad-kernel /project returned empty views for {eid}")

    bm = rep.get("bounds_mm")
    if isinstance(bm, dict):
        b_list = [float(bm.get("x", 0.0)), float(bm.get("y", 0.0)), float(bm.get("z", 0.0))]
    elif isinstance(bm, (list, tuple)):
        b_list = [float(x) for x in bm[:3]]
    else:
        b_list = []

    brep_summary = {
        "solid_count": int(rep.get("solid_count") or 1),
        "volume_mm3": float(rep.get("volume_mm3") or 0.0),
        "bounds_mm": b_list,
    }
    panel_png = render_model_inspection_panel(
        proj,
        brep_summary,
        stl_bytes=artifacts.stl,
        is_z_rotational=is_z_rotational_part(cand, brep_summary, None),
    )
    img = Image.open(io.BytesIO(panel_png)).convert("RGB")
    if max(img.size) > 1400:
        img.thumbnail((1400, 1400), Image.Resampling.LANCZOS)
    panel_out.parent.mkdir(parents=True, exist_ok=True)
    img.save(panel_out, format="PNG", optimize=True)

    raw_labels = list((entry.get("truth") or {}).get("labels") or [])
    key_dims: list[str] = []
    for item in raw_labels:
        txt = str(item.get("text") if isinstance(item, dict) else item).strip()
        if txt and txt not in key_dims:
            key_dims.append(txt)
    if not key_dims:
        ir_rel = (entry.get("truth") or {}).get("ir_json")
        if ir_rel and (REPO_ROOT / str(ir_rel)).is_file():
            ir_data = json.loads((REPO_ROOT / str(ir_rel)).read_text(encoding="utf-8"))
            for ent in ir_data.get("entities") or []:
                if not isinstance(ent, dict):
                    continue
                if ent.get("kind") in ("dimension", "text"):
                    txt = str(ent.get("text") or ent.get("value_text") or "").strip()
                    if txt and len(txt) <= 24 and txt not in key_dims:
                        key_dims.append(txt)
    if not key_dims:
        # Fallback: extract dimension comments from build_r4_real_holdout_truth.py
        from scripts.build_r4_real_holdout_truth import REAL_3D_FREECAD_SCRIPTS

        info = REAL_3D_FREECAD_SCRIPTS.get(eid) or {}
        for line in str(info.get("script") or "").splitlines():
            s = line.strip()
            if s.startswith("#") and len(s) > 3:
                key_dims.append(s.lstrip("# ").strip())

    return {
        "id": eid,
        "title": REAL_STEP_TITLES.get(eid, eid),
        "class_hint": str(entry.get("class_hint") or ""),
        "source": str(entry.get("source") or ""),
        "sheet_rel": sheet_rel,
        "step_rel": step_rel,
        "sheet_size": f"{orig_w}×{orig_h} px",
        "sheet_img_rel": f"assets/r6_3_step_truth/{eid}_sheet.png",
        "panel_img_rel": f"assets/r6_3_step_truth/{eid}_panel.png",
        "bounds_mm": b_list,
        "manifest_bbox_mm": (entry.get("truth") or {}).get("bbox_mm"),
        "volume_mm3": round(float(rep.get("volume_mm3") or 0.0), 1),
        "solid_count": int(rep.get("solid_count") or 1),
        "key_dims": key_dims,
        "step_confirmed": bool((entry.get("truth") or {}).get("step_confirmed")),
    }


async def main() -> int:
    if os.environ.get("CAD_KERNEL_URL"):
        cad_kernel.settings.cad_kernel_url = os.environ["CAD_KERNEL_URL"]

    manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    real_entries = [
        e
        for e in manifest.get("entries") or []
        if str(e.get("source") or "") in ("test-drawings", "real-web")
        and (e.get("truth") or {}).get("step")
    ]
    real_entries.sort(key=lambda e: str(e.get("id")))

    cards: list[dict[str, Any]] = []
    for entry in real_entries:
        card = await _render_card_for_entry(entry)
        cards.append(card)
        print(
            f"[CARD] {card['id']}: bounds={card['bounds_mm']} vol={card['volume_mm3']} mm³ "
            f"solids={card['solid_count']} dims={len(card['key_dims'])}",
            flush=True,
        )

    lines: list[str] = [
        "# Карточки сверки реальных 3D STEP-эталонов holdout (R6.3.2)",
        "",
        "> **Статус всех 4 эталонов:** `эталон не подтверждён` (до ручной проверки владельцем).",
        ">",
        "> Причина (п. 2.5 [13-cad-agentic-r0-r5-audit.md](./13-cad-agentic-r0-r5-audit.md)): "
        "эти 4 STEP-файла собраны параметрическими FreeCAD-скриптами (`backend/scripts/build_r4_real_holdout_truth.py`) "
        "по печатным размерам чертежей, но не были подтверждены человеком. Во всех отчётах бенчмарка "
        "(`cad_bench.py`, `cad_digitize_bench.py`) их IoU явно помечается как **`(эталон не подтверждён)`** "
        "до выставления `truth.step_confirmed = true` в `cad-dataset-out/digitization-bench/manifest.json`.",
        "",
        "## Сводка 4 реальных STEP-эталонов",
        "",
        "| ID | Класс | Габарит B-Rep (мм) | Объём (мм³) | Тел | Статус подтверждения |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for c in cards:
        st = "подтверждён" if c["step_confirmed"] else "**эталон не подтверждён**"
        lines.append(
            f"| `{c['id']}` | {c['class_hint']} | {_format_bounds(c['bounds_mm'])} "
            f"| {c['volume_mm3']:.1f} | {c['solid_count']} | {st} |"
        )

    for idx, c in enumerate(cards, start=1):
        lines.extend(
            [
                "",
                "---",
                "",
                f"## {idx}. `{c['id']}` — {c['title']}",
                "",
                f"- **Статус:** {'подтверждён' if c['step_confirmed'] else '**эталон не подтверждён**'}",
                f"- **Исходный лист:** `{c['sheet_rel']}` ({c['sheet_size']})",
                f"- **Эталонный STEP:** `{c['step_rel']}` (скрипт построения: `backend/scripts/build_r4_real_holdout_truth.py`)",
                f"- **Габарит STEP (B-Rep):** {_format_bounds(c['bounds_mm'])}",
                f"- **Габарит в манифесте (`bbox_mm`):** `{c['manifest_bbox_mm']}`",
                f"- **Объём / число тел:** `{c['volume_mm3']:.1f} мм³`, `solids = {c['solid_count']}`",
                f"- **Ключевые размеры листа ({len(c['key_dims'])}):** "
                + (", ".join(f"`{d}`" for d in c["key_dims"]) if c["key_dims"] else "—"),
                "",
                "### Исходный чертёж",
                "",
                f"![Исходный лист {c['id']}](./{c['sheet_img_rel']})",
                "",
                "### Эталонное тело (3 изометрии + FRONT / TOP / SIDE со скрытыми линиями)",
                "",
                f"![6-панельный рендер STEP {c['id']}](./{c['panel_img_rel']})",
                "",
                "### Решение владельца",
                "",
                f"- [ ] Подтверждён (`truth.step_confirmed = true` для `{c['id']}`)",
                "- [ ] Требует правки STEP-скрипта (указать расхождение с чертежом)",
            ]
        )

    CARDS_MD_PATH.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"[SAVED] {CARDS_MD_PATH}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
