"""Loader and index for CAD digitization method cards (`aiagent/cad_methods/*.md`)."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

_REPO_METHODS_DIR = Path(__file__).resolve().parents[4] / "aiagent" / "cad_methods"
_CONTAINER_METHODS_DIR = Path("/aiagent/cad_methods")


def resolve_methods_dir(methods_dir: Path | None = None) -> Path:
    if methods_dir is not None:
        return methods_dir
    if _CONTAINER_METHODS_DIR.is_dir():
        return _CONTAINER_METHODS_DIR
    return _REPO_METHODS_DIR


@dataclass(frozen=True)
class MethodMeta:
    name: str
    description: str
    signals: tuple[str, ...]
    path: Path

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "signals": list(self.signals),
        }


def _parse_frontmatter(raw: str) -> tuple[dict[str, Any], str]:
    text = raw.lstrip("\ufeff")
    if not text.startswith("---"):
        return {}, text
    parts = text.split("---", 2)
    if len(parts) < 3:
        return {}, text
    try:
        meta = yaml.safe_load(parts[1]) or {}
    except Exception:  # noqa: BLE001
        meta = {}
    if not isinstance(meta, dict):
        meta = {}
    return meta, parts[2].lstrip("\r\n")


def list_methods(methods_dir: Path | None = None) -> list[MethodMeta]:
    root = resolve_methods_dir(methods_dir)
    if not root.is_dir():
        return []
    out: list[MethodMeta] = []
    for path in sorted(root.glob("*.md")):
        try:
            raw = path.read_text(encoding="utf-8")
        except OSError:
            continue
        meta, _body = _parse_frontmatter(raw)
        name = str(meta.get("name") or path.stem).strip()
        description = str(meta.get("description") or "").strip()
        raw_signals = meta.get("signals") or []
        signals = (
            tuple(str(s).strip() for s in raw_signals if str(s).strip())
            if isinstance(raw_signals, list)
            else ()
        )
        out.append(MethodMeta(name=name, description=description, signals=signals, path=path))
    return out


def read_method(name: str, methods_dir: Path | None = None) -> str | None:
    slug = (name or "").strip().removesuffix(".md")
    if not slug or "/" in slug or "\\" in slug or ".." in slug:
        return None
    for item in list_methods(methods_dir):
        if item.name == slug or item.path.stem == slug:
            return item.path.read_text(encoding="utf-8")
    return None


def format_methods_index(methods_dir: Path | None = None) -> str:
    items = list_methods(methods_dir)
    if not items:
        return "(методик пока нет)"
    lines = [f"- `{m.name}`: {m.description}" if m.description else f"- `{m.name}`" for m in items]
    return "\n".join(lines)
