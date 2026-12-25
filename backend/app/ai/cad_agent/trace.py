"""Step tracing and MinIO thumbnail upload for the CAD digitization agent."""

from __future__ import annotations

import base64
import io
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from PIL import Image

RecordFn = Callable[[str, str, str, dict[str, Any] | None], Awaitable[None]]
UploadFn = Callable[[bytes, str, str], Any]

_TOOL_LABELS_RU: dict[str, str] = {
    "sheet.overview": "Обзор чертежа",
    "sheet.zoom": "Увеличение фрагмента листа",
    "views.detect": "Поиск видов и разрезов",
    "views.set": "Уточнение роли вида",
    "labels.read": "Чтение размеров на фрагменте",
    "labels.list": "Просмотр реестра надписей",
    "labels.bind": "Привязка размера к линиям",
    "measure.scale": "Определение масштаба вида",
    "measure.distance": "Замер расстояния на листе",
    "measure.revolve_profile": "Замер полупрофиля вращения",
    "measure.contour": "Замер замкнутого контура",
    "measure.nominals": "Привязка замеров к номиналам",
    "methods.list": "Список методик",
    "methods.read": "Чтение методики",
    "note.assumption": "Запись допущения",
    "ask.operator": "Вопрос оператору",
    "build.run": "Сборка 3D-модели",
    "build.exec": "Шаг построения в FreeCAD",
    "build.objects": "Список объектов сессии FreeCAD",
    "build.boolean": "Булева операция FreeCAD",
    "build.undo": "Откат шага построения",
    "build.render": "Рендер проекций модели",
    "build.inspect": "Инспекция B-Rep",
    "build.api_help": "Справка по API построения",
    "verify.labels": "Проверка покрытия надписей",
    "verify.reproject": "Проверка перепроекции на лист",
    "verify.envelope": "Проверка габаритов",
    "verify.mass": "Проверка массы",
    "finalize": "Завершение построения",
    "refuse": "Честный отказ от построения",
}


def human_tool_label(tool_name: str) -> str:
    return _TOOL_LABELS_RU.get(tool_name, f"Инструмент {tool_name}")


def _make_thumbnail_png(image_b64: str, max_side: int = 1024) -> bytes | None:
    raw_str = image_b64.split(",", 1)[1] if ";base64," in image_b64 else image_b64
    try:
        raw_bytes = base64.b64decode(raw_str)
        img = Image.open(io.BytesIO(raw_bytes)).convert("RGB")
    except Exception:  # noqa: BLE001
        return None
    if max(img.size) > max_side:
        img.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


@dataclass
class CadAgentTracer:
    """Collects JSON-safe step traces and forwards live progress to ``cad_process_log``."""

    generation_id: str
    owner_sub: str | None = None
    record_fn: RecordFn | None = None
    upload_fn: UploadFn | None = None
    entries: list[dict[str, Any]] = field(default_factory=list)

    async def record_step(
        self,
        *,
        step_index: int,
        tool_name: str,
        arguments: dict[str, Any],
        ok: bool,
        summary: str,
        warnings: list[str] | None = None,
        image_b64: str | None = None,
        elapsed_s: float = 0.0,
    ) -> dict[str, Any]:
        thumb_ref: str | None = None
        if image_b64 and self.upload_fn is not None:
            thumb_bytes = _make_thumbnail_png(image_b64)
            if thumb_bytes:
                thumb_path = (
                    f"image-gen/{self.owner_sub or 'shared'}/"
                    f"{self.generation_id}_agent_step_{step_index:03d}.png"
                )
                try:
                    self.upload_fn(thumb_bytes, thumb_path, "image/png")
                    thumb_ref = thumb_path
                except Exception:  # noqa: BLE001
                    thumb_ref = None

        entry: dict[str, Any] = {
            "step": int(step_index),
            "tool": tool_name,
            "label": human_tool_label(tool_name),
            "ok": bool(ok),
            "summary": summary[:400],
            "warnings": list(warnings or [])[:6],
            "thumbnail_ref": thumb_ref,
            "elapsed_s": round(float(elapsed_s), 2),
            "args_preview": {k: str(v)[:120] for k, v in (arguments or {}).items()},
        }
        self.entries.append(entry)

        if self.record_fn is not None:
            await self.record_fn(
                f"cad_agent.step_{step_index:03d}",
                "completed" if ok else "warning",
                f"Шаг {step_index}: {entry['label']} — {entry['summary'][:160]}",
                {
                    "tool": tool_name,
                    "ok": ok,
                    "thumbnail_ref": thumb_ref,
                    "elapsed_s": entry["elapsed_s"],
                },
            )
        return entry
