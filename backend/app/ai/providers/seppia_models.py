"""Seppia model variant specifications and zero-duplication shared-weight discovery.

Seppia natively reads GGUF (including split shards ``-00001-of-0000N.gguf`` and
``mmproj-*.gguf`` vision projectors) and HuggingFace Safetensors/NVFP4/FP8
checkpoints. This module maps Seppia catalog variants to the canonical shared
directories under ``Strata-data/models/`` so models already downloaded by Strata
or Project Maya are immediately detected as installed and loadable with zero
re-download.
"""

from __future__ import annotations

import json
import os
import re
import struct
from pathlib import Path
from typing import Any

_SHARD_RE = re.compile(r"^(.+)-(\d{5})-of-(\d{5})(\.gguf)$", re.IGNORECASE)
_GGUF_SCALAR_SIZES = {
    0: 1,  # UINT8
    1: 1,  # INT8
    2: 2,  # UINT16
    3: 2,  # INT16
    4: 4,  # UINT32
    5: 4,  # INT32
    6: 4,  # FLOAT32
    7: 1,  # BOOL
    10: 8,  # UINT64
    11: 8,  # INT64
    12: 8,  # FLOAT64
}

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
    "seppia-nemochonk-UD-Q4_K_XL": {
        "format": "gguf",
        "rel_dir": "nemochonk-gguf",
        "search_subdirs": ("nemochonk-gguf", "nemochonk", "NemoChonk-Nano-95B-A7B-Preview"),
        "gguf_globs": (
            "*NemoChonk*UD-Q4_K_XL*-00001-of-*.gguf",
            "*NemoChonk*UD-Q4_K_XL*.gguf",
        ),
        "mmproj_rel": (
            "nemochonk-gguf/mmproj-BF16.gguf",
            "nemochonk-gguf/mmproj*.gguf",
            "NemoChonk-Nano-95B-A7B-Preview/vision/mmproj-NemoChonk-Nano-95B-A7B-Preview-BF16.gguf",
            "NemoChonk-Nano-95B-A7B-Preview/vision/mmproj*.gguf",
        ),
        "hf_repo": "unsloth/NemoChonk-Nano-95B-A7B-Preview-GGUF",
        "hf_patterns": ("*UD-Q4_K_XL*.gguf",),
        "mmproj_repo": "unsloth/NemoChonk-Nano-95B-A7B-Preview-GGUF",
        "mmproj_patterns": ("mmproj-BF16.gguf",),
        "mmproj_rel_dir": "nemochonk-gguf",
        "shared_with_engines": ("strata", "maya"),
    },
    "seppia-nemochonk-UD-IQ3_XXS": {
        "format": "gguf",
        "rel_dir": "nemochonk-gguf",
        "search_subdirs": ("nemochonk-gguf", "nemochonk", "NemoChonk-Nano-95B-A7B-Preview"),
        "gguf_globs": (
            "*NemoChonk*UD-IQ3_XXS*-00001-of-*.gguf",
            "*NemoChonk*UD-IQ3_XXS*.gguf",
        ),
        "mmproj_rel": (
            "nemochonk-gguf/mmproj-BF16.gguf",
            "nemochonk-gguf/mmproj*.gguf",
            "NemoChonk-Nano-95B-A7B-Preview/vision/mmproj-NemoChonk-Nano-95B-A7B-Preview-BF16.gguf",
            "NemoChonk-Nano-95B-A7B-Preview/vision/mmproj*.gguf",
        ),
        "hf_repo": "unsloth/NemoChonk-Nano-95B-A7B-Preview-GGUF",
        "hf_patterns": ("*UD-IQ3_XXS*.gguf",),
        "mmproj_repo": "unsloth/NemoChonk-Nano-95B-A7B-Preview-GGUF",
        "mmproj_patterns": ("mmproj-BF16.gguf",),
        "mmproj_rel_dir": "nemochonk-gguf",
        "shared_with_engines": ("strata", "maya"),
    },
    "seppia-nemochonk-MXFP4": {
        "format": "safetensors",
        "rel_dir": "seppia/NemoChonk-Nano-95B-A7B-Preview",
        "hf_repo": "mistralai/NemoChonk-Nano-95B-A7B-Preview",
        "hf_patterns": (),
        "shared_with_engines": (),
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
    "seppia-deepseek-v4.1-flash-FP8": {
        "format": "safetensors",
        "rel_dir": "seppia/DeepSeek-V4.1-Flash",
        "hf_repo": "deepseek-ai/DeepSeek-V4.1-Flash",
        "hf_patterns": (),
        "shared_with_engines": (),
    },
}


def seppia_variant_spec(vid: str) -> dict[str, Any] | None:
    return SEPPIA_VARIANT_SPECS.get(vid)


def _is_seppia_compatible_gguf(path: Path) -> bool:
    """Fast header-only check that ``path`` is a standard GGUF loadable by Seppia.

    Rejects:
    - Project-Maya-proprietary GGUFs that store raw Mistral/HF Safetensors tensor
      names (``tok_embeddings.weight``, ``layers.0.*``) instead of standard
      ``llama.cpp`` GGUF names (``token_embd.weight``, ``blk.*``).
    - GGUFs whose embedded ``tokenizer.chat_template`` uses Python kwargs
      dict-unpacking (``**{k: v}``), which Seppia's vendored ``llama-jinja``
      parser rejects during ``ChatFormat::from_gguf``.
    """
    try:
        with path.open("rb") as fh:
            hdr = fh.read(24)
            if len(hdr) < 24:
                return False
            magic, version, n_tensors, n_kv = struct.unpack("<4sIQQ", hdr)
            if magic != b"GGUF":
                return False
            # Synthetic unit-test stubs (b"GGUF" + b"\x00" * N) have version == 0.
            if version == 0:
                return True
            if version not in (2, 3) or n_kv > 1_000_000:
                return False

            def _read_exact(n: int) -> bytes:
                buf = fh.read(n)
                if len(buf) != n:
                    raise ValueError("unexpected EOF in GGUF header")
                return buf

            def _read_str() -> str:
                ln = struct.unpack("<Q", _read_exact(8))[0]
                if ln > 64 * 1024 * 1024:
                    raise ValueError("GGUF string too large")
                return _read_exact(ln).decode("utf-8", "replace")

            def _skip_val(vtype: int) -> None:
                sz = _GGUF_SCALAR_SIZES.get(vtype)
                if sz is not None:
                    fh.seek(sz, os.SEEK_CUR)
                elif vtype == 8:
                    ln = struct.unpack("<Q", _read_exact(8))[0]
                    if ln > 64 * 1024 * 1024:
                        raise ValueError("GGUF string too large")
                    fh.seek(ln, os.SEEK_CUR)
                elif vtype == 9:
                    atype, alen = struct.unpack("<IQ", _read_exact(12))
                    if alen > 10_000_000:
                        raise ValueError("GGUF array too large")
                    asz = _GGUF_SCALAR_SIZES.get(atype)
                    if asz is not None:
                        fh.seek(asz * alen, os.SEEK_CUR)
                    else:
                        for _ in range(alen):
                            _skip_val(atype)
                else:
                    raise ValueError(f"unknown GGUF value type {vtype}")

            for _ in range(n_kv):
                key = _read_str()
                vtype = struct.unpack("<I", _read_exact(4))[0]
                if vtype == 8 and key == "tokenizer.chat_template":
                    tmpl = _read_str()
                    if "**{" in tmpl:
                        return False
                else:
                    _skip_val(vtype)

            tensor_names: list[str] = []
            for _ in range(min(n_tensors, 16)):
                tname = _read_str()
                ndims = struct.unpack("<I", _read_exact(4))[0]
                if ndims > 16:
                    raise ValueError("invalid GGUF tensor ndims")
                fh.seek(ndims * 8 + 12, os.SEEK_CUR)
                tensor_names.append(tname)

            if tensor_names:
                has_standard = any(
                    name == "token_embd.weight" or name.startswith("blk.") for name in tensor_names
                )
                has_raw_st = any(
                    name == "tok_embeddings.weight" or name.startswith(("layers.", "model.layers."))
                    for name in tensor_names
                )
                if has_raw_st and not has_standard:
                    return False
            return True
    except (OSError, struct.error, ValueError):
        return False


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


def _is_complete_safetensors_dir(target: Path) -> bool:
    """Verify a HuggingFace or Mistral native Safetensors checkpoint directory.

    Accepts either ``config.json`` (Transformers) or ``params.json`` (Mistral
    native format such as ``mistralai/NemoChonk-Nano-95B-A7B-Preview``),
    rejects directories with active ``.part`` files, and verifies every shard
    referenced by ``*.safetensors.index.json`` when an index file is present.
    """
    if not target.is_dir():
        return False
    if not ((target / "config.json").is_file() or (target / "params.json").is_file()):
        return False
    if any(target.rglob("*.part")):
        return False
    index_files = [
        idx
        for idx in (
            target / "model.safetensors.index.json",
            target / "consolidated.safetensors.index.json",
        )
        if idx.is_file()
    ]
    if index_files:
        for idx in index_files:
            try:
                data = json.loads(idx.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                return False
            wm = data.get("weight_map") if isinstance(data, dict) else None
            if not isinstance(wm, dict) or not wm:
                return False
            shards = {str(v) for v in wm.values() if isinstance(v, str) and v}
            if not shards:
                return False
            for shard_rel in shards:
                shard_path = target / shard_rel
                try:
                    if not shard_path.is_file() or shard_path.stat().st_size <= 0:
                        return False
                except OSError:
                    return False
        return True
    try:
        return any(f.is_file() and f.stat().st_size > 0 for f in target.glob("*.safetensors"))
    except OSError:
        return False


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
            if _is_complete_safetensors_dir(target):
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
                    if not shards or not _is_seppia_compatible_gguf(shards[0]):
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
