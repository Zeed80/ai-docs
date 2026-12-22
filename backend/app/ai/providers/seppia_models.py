"""Seppia model variant specifications and zero-duplication shared-weight discovery.

Seppia natively reads GGUF (including split shards ``-00001-of-0000N.gguf`` and
``mmproj-*.gguf`` vision projectors) and HuggingFace Safetensors/NVFP4/FP8
checkpoints. This module maps Seppia catalog variants to the canonical shared
directories under ``Strata-data/models/`` so models already downloaded by Strata
or Project Maya are immediately detected as installed and loadable with zero
re-download.
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any

_SHARD_RE = re.compile(r"^(.+)-(\d{5})-of-(\d{5})(\.gguf)$", re.IGNORECASE)

SEPPIA_VARIANT_SPECS: dict[str, dict[str, Any]] = {
    "seppia-qwen4-35b-a3b-UD-Q4_K_XL": {
        "format": "gguf",
        "rel_dir": "qwen4-35b-a3b",
        "gguf_globs": (
            "Qwen4-35B-A3B-UD-Q4_K_XL-00001-of-*.gguf",
            "Qwen4-35B-A3B-UD-Q4_K_XL.gguf",
        ),
        "mmproj_rel": ("qwen4-35b-a3b/mmproj-BF16.gguf", "qwen4-35b-a3b/mmproj*.gguf"),
        "drafter_rel": ("qwen4-35b-a3b/DFlash2",),
        "hf_repo": "unsloth/Qwen4-35B-A3B-GGUF",
        "hf_patterns": ("*UD-Q4_K_XL*.gguf",),
        "mmproj_repo": "unsloth/Qwen4-35B-A3B-GGUF",
        "mmproj_patterns": ("mmproj-BF16.gguf",),
        "mmproj_rel_dir": "qwen4-35b-a3b",
        "shared_with_engines": ("strata", "maya"),
    },
    "seppia-qwen4-35b-a3b-UD-IQ4_XS": {
        "format": "gguf",
        "rel_dir": "qwen4-35b-a3b",
        "gguf_globs": (
            "Qwen4-35B-A3B-UD-IQ4_XS-00001-of-*.gguf",
            "Qwen4-35B-A3B-UD-IQ4_XS.gguf",
        ),
        "mmproj_rel": ("qwen4-35b-a3b/mmproj-BF16.gguf", "qwen4-35b-a3b/mmproj*.gguf"),
        "drafter_rel": ("qwen4-35b-a3b/DFlash2",),
        "hf_repo": "unsloth/Qwen4-35B-A3B-GGUF",
        "hf_patterns": ("*UD-IQ4_XS*.gguf",),
        "mmproj_repo": "unsloth/Qwen4-35B-A3B-GGUF",
        "mmproj_patterns": ("mmproj-BF16.gguf",),
        "mmproj_rel_dir": "qwen4-35b-a3b",
        "shared_with_engines": ("strata", "maya"),
    },
    "seppia-qwen4-35b-a3b-UD-IQ3_XXS": {
        "format": "gguf",
        "rel_dir": "qwen4-35b-a3b",
        "gguf_globs": (
            "Qwen4-35B-A3B-UD-IQ3_XXS-00001-of-*.gguf",
            "Qwen4-35B-A3B-UD-IQ3_XXS.gguf",
        ),
        "mmproj_rel": ("qwen4-35b-a3b/mmproj-BF16.gguf", "qwen4-35b-a3b/mmproj*.gguf"),
        "drafter_rel": ("qwen4-35b-a3b/DFlash2",),
        "hf_repo": "unsloth/Qwen4-35B-A3B-GGUF",
        "hf_patterns": ("*UD-IQ3_XXS*.gguf",),
        "mmproj_repo": "unsloth/Qwen4-35B-A3B-GGUF",
        "mmproj_patterns": ("mmproj-BF16.gguf",),
        "mmproj_rel_dir": "qwen4-35b-a3b",
        "shared_with_engines": ("strata", "maya"),
    },
    "seppia-qwen4-35b-a3b-UD-Q8_K_XL": {
        "format": "gguf",
        "rel_dir": "qwen4-35b-a3b",
        "gguf_globs": (
            "Qwen4-35B-A3B-UD-Q8_K_XL-00001-of-*.gguf",
            "Qwen4-35B-A3B-UD-Q8_K_XL.gguf",
        ),
        "mmproj_rel": ("qwen4-35b-a3b/mmproj-BF16.gguf", "qwen4-35b-a3b/mmproj*.gguf"),
        "drafter_rel": ("qwen4-35b-a3b/DFlash2",),
        "hf_repo": "unsloth/Qwen4-35B-A3B-GGUF",
        "hf_patterns": ("*UD-Q8_K_XL*.gguf",),
        "mmproj_repo": "unsloth/Qwen4-35B-A3B-GGUF",
        "mmproj_patterns": ("mmproj-BF16.gguf",),
        "mmproj_rel_dir": "qwen4-35b-a3b",
        "shared_with_engines": ("strata", "maya"),
    },
    "seppia-qwen4-35b-a3b-NVFP4": {
        "format": "safetensors",
        "rel_dir": "seppia/Qwen4-35B-A3B-NVFP4",
        "drafter_rel": ("qwen4-35b-a3b/DFlash2", "seppia/Qwen4-35B-A3B-NVFP4/DFlash2"),
        "hf_repo": "nvidia/Qwen4-35B-A3B-NVFP4",
        "hf_patterns": (),
        "drafter_repo": "RadixArk/Qwen4-35B-A3B-Dflash2",
        "drafter_rel_dir": "qwen4-35b-a3b/DFlash2",
        "shared_with_engines": (),
    },
    "seppia-qwen4-35b-a3b-FP8": {
        "format": "safetensors",
        "rel_dir": "seppia/Qwen4-35B-A3B-FP8",
        "drafter_rel": ("qwen4-35b-a3b/DFlash2", "seppia/Qwen4-35B-A3B-FP8/DFlash2"),
        "hf_repo": "Qwen/Qwen4-35B-A3B-FP8",
        "hf_patterns": (),
        "drafter_repo": "RadixArk/Qwen4-35B-A3B-Dflash2",
        "drafter_rel_dir": "qwen4-35b-a3b/DFlash2",
        "shared_with_engines": (),
    },
    "seppia-nemochonk-maya-l": {
        "format": "gguf",
        "rel_dir": "NemoChonk-Nano-95B-A7B-Preview/Maya-L",
        "gguf_globs": (
            "NemoChonk-Nano-95B-A7B-Preview-Maya-L*-00001-of-*.gguf",
            "NemoChonk-Nano-95B-A7B-Preview-Maya-L*.gguf",
        ),
        "mmproj_rel": (
            "NemoChonk-Nano-95B-A7B-Preview/vision/mmproj-NemoChonk-Nano-95B-A7B-Preview-BF16.gguf",
            "NemoChonk-Nano-95B-A7B-Preview/vision/mmproj*.gguf",
        ),
        "hf_repo": "mw00/NemoChonk-Nano-95B-A7B-Preview-Maya-GGUF",
        "hf_patterns": ("*Maya-L*.gguf",),
        "mmproj_repo": "mw00/NemoChonk-Nano-95B-A7B-Preview-Maya-GGUF",
        "mmproj_patterns": ("*mmproj*.gguf",),
        "mmproj_rel_dir": "NemoChonk-Nano-95B-A7B-Preview/vision",
        "shared_with_engines": ("maya",),
    },
    "seppia-nemochonk-maya-m": {
        "format": "gguf",
        "rel_dir": "NemoChonk-Nano-95B-A7B-Preview/Maya-M",
        "gguf_globs": (
            "NemoChonk-Nano-95B-A7B-Preview-Maya-M*-00001-of-*.gguf",
            "NemoChonk-Nano-95B-A7B-Preview-Maya-M*.gguf",
        ),
        "mmproj_rel": (
            "NemoChonk-Nano-95B-A7B-Preview/vision/mmproj-NemoChonk-Nano-95B-A7B-Preview-BF16.gguf",
            "NemoChonk-Nano-95B-A7B-Preview/vision/mmproj*.gguf",
        ),
        "hf_repo": "mw00/NemoChonk-Nano-95B-A7B-Preview-Maya-GGUF",
        "hf_patterns": ("*Maya-M*.gguf",),
        "mmproj_repo": "mw00/NemoChonk-Nano-95B-A7B-Preview-Maya-GGUF",
        "mmproj_patterns": ("*mmproj*.gguf",),
        "mmproj_rel_dir": "NemoChonk-Nano-95B-A7B-Preview/vision",
        "shared_with_engines": ("maya",),
    },
    "seppia-inkling-2-mini-UD-IQ4_XS": {
        "format": "gguf",
        "rel_dir": "inkling-2-mini",
        "gguf_globs": (
            "*Inkling-2-Mini*UD-IQ4_XS*-00001-of-*.gguf",
            "*Inkling-2-Mini*UD-IQ4_XS*.gguf",
            "*UD-IQ4_XS*.gguf",
        ),
        "drafter_rel": ("inkling-2-mini/DFlash2", "seppia/Inkling-2-Mini/DFlash2"),
        "hf_repo": "unsloth/Inkling-2-Mini-GGUF",
        "hf_patterns": ("*UD-IQ4_XS*.gguf",),
        "shared_with_engines": ("strata", "maya"),
    },
    "seppia-inkling-2-mini-UD-Q4_K_XL": {
        "format": "gguf",
        "rel_dir": "inkling-2-mini",
        "gguf_globs": (
            "*Inkling-2-Mini*UD-Q4_K_XL*-00001-of-*.gguf",
            "*Inkling-2-Mini*UD-Q4_K_XL*.gguf",
            "*UD-Q4_K_XL*.gguf",
        ),
        "drafter_rel": ("inkling-2-mini/DFlash2", "seppia/Inkling-2-Mini/DFlash2"),
        "hf_repo": "unsloth/Inkling-2-Mini-GGUF",
        "hf_patterns": ("*UD-Q4_K_XL*.gguf",),
        "shared_with_engines": ("strata", "maya"),
    },
    "seppia-inkling-2-mini-NVFP4": {
        "format": "safetensors",
        "rel_dir": "seppia/Inkling-2-Mini",
        "drafter_rel": ("seppia/Inkling-2-Mini/DFlash2", "inkling-2-mini/DFlash2"),
        "hf_repo": "thinkingmachines/Inkling-2-Mini",
        "hf_patterns": (),
        "drafter_repo": "incoai/Inkling-2-Mini-DFlash2",
        "drafter_rel_dir": "seppia/Inkling-2-Mini/DFlash2",
        "shared_with_engines": (),
    },
    "seppia-qwen36-UD-Q4_K_XL": {
        "format": "gguf",
        "rel_dir": "",
        "search_subdirs": ("", "qwen36-35b-a3b", "qwen3.6-35b-a3b"),
        "gguf_globs": (
            "*Qwen3.6*UD-Q4_K_XL*-00001-of-*.gguf",
            "*Qwen3.6*UD-Q4_K_XL*.gguf",
        ),
        "mmproj_rel": ("mmproj-Qwen3.6*BF16*.gguf", "qwen36-35b-a3b/mmproj*.gguf"),
        "hf_repo": "unsloth/Qwen3.6-35B-A3B-GGUF",
        "hf_patterns": ("*UD-Q4_K_XL*.gguf",),
        "mmproj_repo": "unsloth/Qwen3.6-35B-A3B-GGUF",
        "mmproj_patterns": ("mmproj-BF16.gguf",),
        "mmproj_rel_dir": "qwen36-35b-a3b",
        "shared_with_engines": ("strata",),
    },
    "seppia-qwen36-UD-IQ4_XS": {
        "format": "gguf",
        "rel_dir": "",
        "search_subdirs": ("", "qwen36-35b-a3b", "qwen3.6-35b-a3b"),
        "gguf_globs": (
            "*Qwen3.6*UD-IQ4_XS*-00001-of-*.gguf",
            "*Qwen3.6*UD-IQ4_XS*.gguf",
        ),
        "mmproj_rel": ("mmproj-Qwen3.6*BF16*.gguf", "qwen36-35b-a3b/mmproj*.gguf"),
        "hf_repo": "unsloth/Qwen3.6-35B-A3B-GGUF",
        "hf_patterns": ("*UD-IQ4_XS*.gguf",),
        "mmproj_repo": "unsloth/Qwen3.6-35B-A3B-GGUF",
        "mmproj_patterns": ("mmproj-BF16.gguf",),
        "mmproj_rel_dir": "qwen36-35b-a3b",
        "shared_with_engines": ("strata",),
    },
    "seppia-qwen36-UD-IQ3_XXS": {
        "format": "gguf",
        "rel_dir": "",
        "search_subdirs": ("", "qwen36-35b-a3b", "qwen3.6-35b-a3b"),
        "gguf_globs": (
            "*Qwen3.6*UD-IQ3_XXS*-00001-of-*.gguf",
            "*Qwen3.6*UD-IQ3_XXS*.gguf",
        ),
        "mmproj_rel": ("mmproj-Qwen3.6*BF16*.gguf", "qwen36-35b-a3b/mmproj*.gguf"),
        "hf_repo": "unsloth/Qwen3.6-35B-A3B-GGUF",
        "hf_patterns": ("*UD-IQ3_XXS*.gguf",),
        "mmproj_repo": "unsloth/Qwen3.6-35B-A3B-GGUF",
        "mmproj_patterns": ("mmproj-BF16.gguf",),
        "mmproj_rel_dir": "qwen36-35b-a3b",
        "shared_with_engines": ("strata",),
    },
    "seppia-qwen36-FP8": {
        "format": "safetensors",
        "rel_dir": "seppia/Qwen3.6-35B-A3B-FP8",
        "hf_repo": "Qwen/Qwen3.6-35B-A3B-FP8",
        "hf_patterns": (),
        "shared_with_engines": (),
    },
    "seppia-deepseek-1214-maya-xs": {
        "format": "gguf",
        "rel_dir": "DeepSeek-V4.1-Flash-1214-Maya-GGUF/Maya-XS",
        "gguf_globs": (
            "DeepSeek-V4.1-Flash-1214-Maya-XS*-00001-of-*.gguf",
            "DeepSeek-V4.1-Flash-1214-Maya-XS*.gguf",
        ),
        "hf_repo": "mw00/DeepSeek-V4.1-Flash-1214-Maya-GGUF",
        "hf_patterns": ("*Maya-XS*.gguf",),
        "shared_with_engines": ("maya",),
    },
}


def seppia_variant_spec(vid: str) -> dict[str, Any] | None:
    return SEPPIA_VARIANT_SPECS.get(vid)


def _complete_gguf_shards(first: Path) -> list[Path] | None:
    if not first.is_file():
        return None
    if first.with_name(first.name + ".part").exists():
        return None
    try:
        if first.stat().st_size <= 0:
            return None
    except OSError:
        return None
    m = _SHARD_RE.match(first.name)
    if not m:
        return [first]
    stem, _idx, total_s, ext = m.groups()
    total = int(total_s)
    if total <= 1:
        return [first]
    shards: list[Path] = []
    for k in range(1, total + 1):
        cand = first.parent / f"{stem}-{k:05d}-of-{total:05d}{ext}"
        if not cand.is_file() or cand.with_name(cand.name + ".part").exists():
            return None
        try:
            if cand.stat().st_size <= 0:
                return None
        except OSError:
            return None
        shards.append(cand)
    return shards


def _dir_total_bytes(path: Path) -> int:
    total = 0
    for root, _dirs, files in os.walk(path):
        for fn in files:
            try:
                total += os.path.getsize(os.path.join(root, fn))
            except OSError:
                pass
    return total


def _find_first_rel(models_root: Path, patterns: tuple[str, ...]) -> Path | None:
    for pat in patterns:
        if "*" in pat or "?" in pat:
            for hit in sorted(models_root.glob(pat)):
                if hit.exists() and not hit.name.endswith(".part"):
                    return hit
        else:
            cand = models_root / pat
            if cand.exists() and not cand.with_name(cand.name + ".part").exists():
                return cand
    return None


def _to_container_path(path: Path, *, models_root: Path, container_models_root: str) -> str:
    rel = path.relative_to(models_root).as_posix()
    return (
        f"{container_models_root.rstrip('/')}/{rel}"
        if rel and rel != "."
        else container_models_root
    )


def resolve_seppia_weights_on_disk(
    vid: str,
    *,
    primary_models: Path,
    extra_models: Path | None = None,
    llamacpp_models: Path | None = None,
) -> dict[str, Any] | None:
    """Locate complete verified weights for ``vid`` across Strata/Maya/Seppia model roots."""
    spec = SEPPIA_VARIANT_SPECS.get(vid)
    if not spec:
        return None

    roots: list[tuple[str, Path, str]] = [("primary", primary_models, "/data/Strata-data/models")]
    if extra_models is not None:
        roots.append(("extra", extra_models, "/mnt/scratch-nvme/strata/Strata-data/models"))
    if llamacpp_models is not None and spec.get("format") == "gguf":
        roots.append(("primary", llamacpp_models, "/llamacpp-models"))

    fmt = spec.get("format") or "gguf"
    rel_dir = str(spec.get("rel_dir") or "").strip("/")
    subdirs = spec.get("search_subdirs") or (rel_dir,)

    for storage, root, container_root in roots:
        if not root.is_dir():
            continue
        if fmt == "safetensors":
            target = (root / rel_dir) if rel_dir else root
            if (
                target.is_dir()
                and (target / "config.json").is_file()
                and any(target.glob("*.safetensors"))
                and not any(target.glob("*.part"))
            ):
                drafter = _find_first_rel(root, tuple(spec.get("drafter_rel") or ()))
                return {
                    "storage": storage,
                    "model_path": _to_container_path(
                        target, models_root=root, container_models_root=container_root
                    ),
                    "backend_paths": [target],
                    "mmproj_path": None,
                    "drafter_path": (
                        _to_container_path(
                            drafter, models_root=root, container_models_root=container_root
                        )
                        if drafter is not None
                        else None
                    ),
                    "size_gb": round(_dir_total_bytes(target) / 1e9, 1),
                    "shared": bool(spec.get("shared_with_engines")),
                }
            continue

        globs = tuple(spec.get("gguf_globs") or ())
        for sd in subdirs:
            search_dir = (root / sd.strip("/")) if sd else root
            if not search_dir.is_dir():
                continue
            for pat in globs:
                for cand in sorted(search_dir.glob(pat)):
                    if cand.name.lower().startswith("mmproj"):
                        continue
                    shards = _complete_gguf_shards(cand)
                    if not shards:
                        continue
                    mmproj = _find_first_rel(root, tuple(spec.get("mmproj_rel") or ()))
                    drafter = _find_first_rel(root, tuple(spec.get("drafter_rel") or ()))
                    total_bytes = sum(s.stat().st_size for s in shards)
                    if mmproj is not None and mmproj.is_file():
                        total_bytes += mmproj.stat().st_size
                    return {
                        "storage": storage,
                        "model_path": _to_container_path(
                            shards[0], models_root=root, container_models_root=container_root
                        ),
                        "backend_paths": shards,
                        "mmproj_path": (
                            _to_container_path(
                                mmproj, models_root=root, container_models_root=container_root
                            )
                            if mmproj is not None
                            else None
                        ),
                        "drafter_path": (
                            _to_container_path(
                                drafter, models_root=root, container_models_root=container_root
                            )
                            if drafter is not None
                            else None
                        ),
                        "size_gb": round(total_bytes / 1e9, 1),
                        "shared": bool(spec.get("shared_with_engines")),
                    }
    return None
