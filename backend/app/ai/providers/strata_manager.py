"""Strata server manager — container state, quantization, GPU switch.

Strata (https://github.com/Niko1221/Strata) serves one selected official model
at a time. Its dynamic catalog supplies the supported families and variants;
runtime-specific resource and setup policies remain curated by this backend.
Strata runs as the
optional compose service ``strata`` (profile ``strata``) whose entrypoint reads
its setup choices (MODEL, CONTEXT, VISION, ...) from the environment. The
backend never recreates that container: it writes the choices into
``aiw.env`` on the shared ``strata_data`` volume, and the compose command
sources that file before Strata's own entrypoint. Changing the quantization is
therefore "write the file, restart the container"; a quantization that is not
on the volume yet is downloaded by that start (66-84 GB).

The GPU switch lives here too: Strata running ⇔ the GPU belongs to Strata
(``gpu_runtime``). Stopping the container is the "off" — it frees both the
VRAM and the 30-50 GB of experts held in RAM, which an unload through the
server's API would not guarantee for the RAM side.
"""

from __future__ import annotations

import asyncio
import glob
import json
import os
import re
import shutil
import struct
import time
from collections.abc import Iterable, Mapping
from pathlib import Path

import httpx
import structlog

from app.ai import gpu_runtime
from app.config import settings
from app.utils.docker_http import docker_async_client, docker_socket_available

logger = structlog.get_logger()

_DOCKER_SOCK = "/var/run/docker.sock"
ENV_FILE_NAME = "aiw.env"
INSTALL_ENV_FILE_NAME = "aiw-install.env"


_MAPS_CACHE_KEY: tuple[int, str | None, str | None, object, int, int] | None = None
_MAPS_CACHE_VAL: tuple[dict[str, dict], dict[str, dict]] | None = None


class _FamiliesMapping(Mapping[str, dict]):
    def __getitem__(self, key: str) -> dict:
        return _catalog_maps()[0][key]

    def __contains__(self, key: object) -> bool:
        return key in _catalog_maps()[0]

    def get(self, key: str, default=None):
        return _catalog_maps()[0].get(key, default)

    def keys(self):
        return _catalog_maps()[0].keys()

    def values(self):
        return _catalog_maps()[0].values()

    def items(self):
        return _catalog_maps()[0].items()

    def __iter__(self):
        return iter(_catalog_maps()[0])

    def __len__(self) -> int:
        return len(_catalog_maps()[0])


class _VariantsMapping(Mapping[str, dict]):
    def __getitem__(self, key: str) -> dict:
        return _catalog_maps()[1][key]

    def __contains__(self, key: object) -> bool:
        return key in _catalog_maps()[1]

    def get(self, key: str, default=None):
        return _catalog_maps()[1].get(key, default)

    def keys(self):
        return _catalog_maps()[1].keys()

    def values(self):
        return _catalog_maps()[1].values()

    def items(self):
        return _catalog_maps()[1].items()

    def __iter__(self):
        return iter(_catalog_maps()[1])

    def __len__(self) -> int:
        return len(_catalog_maps()[1])


def _catalog_maps() -> tuple[dict[str, dict], dict[str, dict]]:
    global _MAPS_CACHE_KEY, _MAPS_CACHE_VAL
    from app.ai.providers.strata_catalog import family_map, variant_map
    from app.ai.providers.strata_catalog_store import current_catalog

    catalog = current_catalog()
    key = (
        id(catalog),
        getattr(catalog, "source_revision", None),
        getattr(catalog, "feed_revision", None),
        getattr(catalog, "fetched_at", None),
        len(catalog.families),
        len(catalog.variants),
    )
    if _MAPS_CACHE_KEY == key and _MAPS_CACHE_VAL is not None:
        return _MAPS_CACHE_VAL
    maps = (family_map(catalog), variant_map(catalog))
    _MAPS_CACHE_KEY = key
    _MAPS_CACHE_VAL = maps
    return maps


# Live read-only views over the active durable catalog, including retained keys.
FAMILIES: Mapping[str, dict] = _FamiliesMapping()
QUANTS: Mapping[str, dict] = _VariantsMapping()

DEFAULT_FAMILY = "qwen"


def variant_id(family: str, model: str) -> str:
    """Setup's name of a family+size ("IQ3_S", "qwen36-UD-Q4_K_XL"): model folder, pack, config."""
    return FAMILIES[family]["tag"] + model


# IQ2_XS: measured 2026-10-06 on the RTX 3090 + 59 GB, ~1.5x IQ3_S's decode
# speed with the same results on known-answer tasks, half the disk (66 GB).
DEFAULT_QUANT = "IQ2_XS"
# 262144 is the model's trained length (no rope scaling); its KV cache takes
# ~3.6 GB more than 128K, which comes out of the GPU's expert cache.
CONTEXTS = (32768, 65536, 131072, 262144)
DEFAULT_CONTEXT = 65536
# The MTP draft layer (~6 GB) and, with images, the encoder (~1 GB) come on
# top of the model download on the first start.
EXTRA_DOWNLOAD_GB = 7.0
# setup.py: LOW_RAM_HEADROOM_GB (RAM beside the experts for the OS, the
# engine's other buffers and the server) and UNSLOTH_RAM_LEFT_GB (beside an
# Unsloth file's RAM budget, which also feeds the file cache it reads through).
LOW_RAM_HEADROOM_GB = 10
BUDGET_RAM_LEFT_GB = 24


def _resolve_known_variant(
    family: str | None,
    model: str,
    *,
    setup_id: str | None = None,
    variant_id_raw: str | None = None,
) -> str | None:
    if variant_id_raw and variant_id_raw in QUANTS:
        return variant_id_raw
    if family is not None:
        if family not in FAMILIES:
            return None
        cand = variant_id(family, model)
        if cand in QUANTS and QUANTS[cand].get("family") == family:
            return cand
        if model in QUANTS and QUANTS[model].get("family") == family:
            return model
        if setup_id and setup_id in QUANTS and QUANTS[setup_id].get("family") == family:
            return setup_id
        for vid, q in QUANTS.items():
            if q.get("family") != family:
                continue
            if setup_id and q.get("setup_id") == setup_id:
                return vid
            if q.get("model") == model:
                return vid
        return None
    if model in QUANTS:
        return model
    cand = variant_id(DEFAULT_FAMILY, model)
    if cand in QUANTS:
        return cand
    for vid, q in QUANTS.items():
        if q.get("setup_id") == model:
            return vid
    return None


def resolve_variant(family: str | None, model: str) -> str:
    """The variant id for an API's (family, model); a bare id is accepted as is."""
    if family is not None and family not in FAMILIES:
        raise StrataError(f"Неизвестное семейство моделей Strata: {family}")
    found = _resolve_known_variant(family, model)
    if found is None:
        eff_fam = family if family is not None else DEFAULT_FAMILY
        raise StrataError(f"Неизвестное квантование: {model} ({FAMILIES[eff_fam]['title']})")
    return found


def catalog_key(vid: str) -> str:
    return FAMILIES[QUANTS[vid]["family"]]["catalog_key"]


def variant_engine(vid: str) -> str:
    """Which GPU engine serves ``vid``: ``"strata"`` or ``"maya"``."""
    q = QUANTS.get(vid)
    if not q:
        return "strata"
    return q.get("engine") or FAMILIES.get(q["family"], {}).get("engine") or "strata"


def family_supports_vision(family_id: str) -> bool:
    from app.ai.providers.strata_catalog_store import current_catalog

    for fam in current_catalog().families:
        if fam.id == family_id:
            mods = (fam.capability or {}).get("modalities")
            if mods is not None:
                return "vision" in mods
            return fam.engine == "strata"
    return True


def family_supports_loop(family_id: str) -> bool:
    """True when the Strata family supports 2-pass Loop mode (Qwen4-35B-A3B)."""
    if family_id == "qwen4-35b-a3b":
        return True
    from app.ai.providers.strata_catalog_store import current_catalog

    for fam in current_catalog().families:
        if fam.id == family_id:
            return bool((fam.capability or {}).get("loop_supported"))
    return False


def variant_supported(vid: str) -> bool:
    family = FAMILIES[QUANTS[vid]["family"]]
    return all(
        family.get(field) != "unknown"
        for field in ("kind", "runtime_profile", "setup_policy", "disk_layout")
    )


def catalog_keys() -> set[str]:
    return {f["catalog_key"] for f in FAMILIES.values()}


def served_name(vid: str) -> str:
    return FAMILIES[QUANTS[vid]["family"]]["served_name"]


def check_version(vid: str, version: str | None) -> None:
    """Refuse a variant this Strata version cannot set up (setup would fail at its family)."""
    from app.ai.providers.strata_lifecycle import version_tuple

    quant = QUANTS[vid]
    need = quant.get("min_version") or FAMILIES[quant["family"]].get("min_version")
    if need and version and version_tuple(version) < version_tuple(need):
        raise StrataError(
            f"{FAMILIES[quant['family']]['title']} {quant['model']} работает со Strata {need} и новее, "
            f"установлена {version}. Сначала обновите Strata."
        )


_SWITCH_REVISION_KEY = "strata:switch_revision"

# Ollama-like residency: Strata unloads itself after this much idle time (its
# own `idle_unload_s`; the next request loads it again — ~30 s from a warm
# file cache), so ComfyUI can have the card between agent turns. Before a
# reload it asks ComfyUI to free its models (`before_load`) and loads only into
# enough free VRAM (`min_free_vram_mib`), else answers 503 "the GPU is in use
# by another program" instead of starting into a full card.
RUNTIME_FILE_NAME = "aiw-runtime.json"
IDLE_CHOICES = (0, 60, 300, 600, 1800, 3600, 7200, 14400)
# Measured 2026-10-06 (IQ2_XS, 128K, RTX 3090 + 59 GB): "parallel": 2 costs a
# solo request ~0-4% and the GPU ~9% of its expert cache, gives two concurrent
# requests +20% and lets a short request through in 6.6 s instead of waiting
# 24 s behind a 60K-token read. The conversation cache parks up to 4 chats in
# RAM: an agent turn after a foreign request read 0.5 s instead of re-reading
# 60K tokens for 28 s (4 parked chats took 3 GB of the 6 GB budget).
PARALLEL_CHOICES = (1, 2, 4, 8)
INKLING_PARALLEL_CHOICES = (1, 2, 4, 8, 32, 64)
QWEN4_STRATA_PARALLEL_CHOICES = (1, 2, 4, 8, 16, 32, 64)
MAYA_PARALLEL_CHOICES = (1, 2, 4, 8)
SEPPIA_PARALLEL_CHOICES = (1, 2, 4, 8, 16, 32, 64)
STRATA_PARALLEL_MAX = 8
INKLING_PARALLEL_MAX = 64
MAYA_PARALLEL_MAX = 8
SEPPIA_PARALLEL_MAX = 64
SHAPE_RUNTIME_PROFILES = {
    "hy4_shape",
    "inkling_shape",
    "ling32_shape",
    "qwen4_shape",
    "nemochonk_shape",
    "generic_shape",
}
MAYA_RUNTIME_PROFILES = {
    "maya_glm",
    "maya_ds4",
    "maya_mm3",
    "maya_ling",
    "maya_qwen4",
    "maya_qwen",
    "maya_nemochonk",
    "maya_pack",
}
SEPPIA_RUNTIME_PROFILES = {
    "seppia_qwen4",
    "seppia_nemochonk",
    "seppia_inkling2",
    "seppia_qwen36",
    "seppia_deepseek",
}
_MAYA_SINGLE_SLOT_PROFILES = frozenset({"maya_ling", "maya_nemochonk", "maya_qwen"})
_RUNTIME_CONTEXTS = {
    "hy4_shape": (8192, 32768, 65536, 131072),
    "inkling_shape": (8192, 32768, 65536, 131072, 262144),
    "ling32_shape": (8192, 32768, 65536, 131072, 262144),
    "qwen4_shape": (8192, 32768, 65536, 131072, 262144, 524288),
    "nemochonk_shape": (8192, 32768, 65536, 131072, 262144, 524288, 1048576),
    "generic_shape": (8192, 32768, 65536, 131072, 262144),
    "maya_glm": (32768, 65536, 131072, 262144),
    "maya_ds4": (32768, 65536, 131072, 262144),
    "maya_mm3": (32768, 65536, 131072),
    "maya_ling": (32768, 65536, 131072, 262144),
    "maya_qwen4": (32768, 65536, 131072, 262144),
    "maya_qwen": (32768, 65536, 131072, 262144),
    "maya_nemochonk": (8192, 32768, 65536, 131072, 262144, 524288, 1048576),
    "maya_pack": (32768, 65536, 131072),
    "seppia_qwen4": (8192, 32768, 65536, 131072, 262144, 524288, 1048576),
    "seppia_nemochonk": (8192, 32768, 65536, 131072, 262144, 524288, 1048576),
    "seppia_inkling2": (8192, 32768, 65536, 131072, 262144, 524288, 1048576),
    "seppia_qwen36": (8192, 32768, 65536, 131072, 262144),
    "seppia_deepseek": (8192, 32768, 65536, 131072, 262144),
}
LOOP_ADAPTER_FILENAME = "Qwen4-35B-A3B-Loop.safetensors"
QWEN4_GGUF_CONTEXTS = (8192, 32768, 65536, 131072, 262144, 524288, 1048576)
QWEN4_TRAINED_CONTEXT = 262144
QWEN4_EFFORT_CHOICES = ("off", "low", "high", "xhigh")
QWEN4_MTP_CHOICES = ("auto", "on", "off")
LING32_MTP_CHOICES = ("auto", "on", "off")
LING32_VISION_DEVICE_CHOICES = ("auto", "gpu", "cpu")
LING32_VISION_MAX_PIXELS_CHOICES = (4194304, 2097152, 1000000)
LING32_THINKING_CHOICES = ("on", "off")


def _runtime_profile(vid: str) -> str:
    return FAMILIES[QUANTS[vid]["family"]].get("runtime_profile", "unknown")


def _is_qwen4_gguf(vid: str) -> bool:
    q = QUANTS.get(vid) or {}
    return q.get("family") == "qwen4-35b-a3b" and (
        q.get("format") == "gguf" or str(q.get("model") or "").startswith("UD-")
    )


def _supports_generic_strata_cache(vid: str) -> bool:
    """True for models running on the main ``strata`` binary (incl. Qwen4 GGUF)."""
    profile = _runtime_profile(vid)
    if profile == "qwen4_shape":
        return _is_qwen4_gguf(vid)
    if profile == "hy4_shape" and (QUANTS.get(vid) or {}).get("format") == "gguf":
        return True
    return profile not in (SHAPE_RUNTIME_PROFILES | MAYA_RUNTIME_PROFILES | SEPPIA_RUNTIME_PROFILES)


def context_choices(vid: str) -> tuple[int, ...]:
    q = QUANTS.get(vid) or {}
    q_ctxs = q.get("context_choices")
    if isinstance(q_ctxs, (list, tuple)) and q_ctxs:
        return tuple(int(c) for c in q_ctxs)
    profile = _runtime_profile(vid)
    if profile == "qwen4_shape" and _is_qwen4_gguf(vid):
        return QWEN4_GGUF_CONTEXTS
    fam_ctxs = (FAMILIES.get(q.get("family", "")) or {}).get("context_choices")
    if isinstance(fam_ctxs, (list, tuple)) and fam_ctxs:
        return tuple(int(c) for c in fam_ctxs)
    return _RUNTIME_CONTEXTS.get(profile, CONTEXTS)


def _presets_up_to(pmax: int) -> tuple[int, ...]:
    cap = max(1, min(int(pmax), 256))
    if cap == 1:
        return (1,)
    vals = {c for c in (1, 2, 4, 8, 16, 32, 64) if c <= cap}
    vals.add(1)
    vals.add(cap)
    return tuple(sorted(vals))


def parallel_choices(vid: str) -> tuple[int, ...]:
    q = QUANTS.get(vid) or {}
    fam_id = q.get("family", "")
    fam = FAMILIES.get(fam_id) or {}
    q_ch = q.get("parallel_choices")
    if isinstance(q_ch, (list, tuple)) and q_ch:
        return tuple(int(c) for c in q_ch)
    q_max = q.get("parallel_max")
    if isinstance(q_max, int) and not isinstance(q_max, bool) and q_max >= 1:
        return _presets_up_to(q_max)
    f_ch = fam.get("parallel_choices")
    if isinstance(f_ch, (list, tuple)) and f_ch:
        return tuple(int(c) for c in f_ch)
    f_max = fam.get("parallel_max")
    if isinstance(f_max, int) and not isinstance(f_max, bool) and f_max >= 1:
        return _presets_up_to(f_max)
    profile = _runtime_profile(vid)
    if profile in ("hy4_shape", "ling32_shape", "nemochonk_shape", "generic_shape"):
        return (1,)
    if profile == "qwen4_shape":
        return PARALLEL_CHOICES if _is_qwen4_gguf(vid) else QWEN4_STRATA_PARALLEL_CHOICES
    if profile == "inkling_shape":
        return INKLING_PARALLEL_CHOICES
    if profile in _MAYA_SINGLE_SLOT_PROFILES or (profile == "maya_pack" and fam_id == "maya_hy4"):
        return (1,)
    if profile in MAYA_RUNTIME_PROFILES:
        return MAYA_PARALLEL_CHOICES
    if profile in SEPPIA_RUNTIME_PROFILES:
        return SEPPIA_PARALLEL_CHOICES
    return PARALLEL_CHOICES


def parallel_max(vid: str) -> int:
    """Maximum supported concurrent agent slots for ``vid``."""
    q = QUANTS.get(vid) or {}
    q_max = q.get("parallel_max")
    if isinstance(q_max, int) and not isinstance(q_max, bool) and q_max >= 1:
        return q_max
    q_ch = q.get("parallel_choices")
    if isinstance(q_ch, (list, tuple)) and q_ch:
        return max(int(c) for c in q_ch)
    fam = FAMILIES.get(q.get("family", "")) or {}
    f_max = fam.get("parallel_max")
    if isinstance(f_max, int) and not isinstance(f_max, bool) and f_max >= 1:
        return f_max
    return max(parallel_choices(vid))


def _parallel_for(vid: str, runtime: dict, *, loop: bool | None = None) -> int:
    q = QUANTS.get(vid) or {}
    fam = q.get("family", "")
    loop_on = bool(runtime.get("qwen4_loop")) if loop is None else bool(loop)
    if loop_on and family_supports_loop(fam):
        return 1
    pmax = parallel_max(vid)
    if pmax <= 1:
        return 1
    overrides_map = (
        runtime.get("variant_overrides")
        if isinstance(runtime.get("variant_overrides"), dict)
        else {}
    )
    user_ovr = overrides_map.get(vid) if isinstance(overrides_map.get(vid), dict) else {}
    if user_ovr.get("parallel") is not None:
        try:
            ovr_p = int(user_ovr["parallel"])
            if ovr_p >= 1:
                return min(ovr_p, pmax)
        except (TypeError, ValueError):
            pass
    try:
        configured = int(runtime.get("parallel", 2))
    except (TypeError, ValueError):
        configured = 1
    return max(1, min(configured, pmax)) if configured >= 1 else 1


CONVERSATION_CACHE_CHOICES = (0, 2048, 4096, 6144, 8192)
CONVERSATION_CACHE_SLOTS = 8
CONVERSATION_CACHE_MIN_TOKENS = 2048
DEFAULT_RUNTIME = {
    "idle_unload_s": 300,
    "free_comfyui": True,
    "min_free_vram_mib": 12000,
    "parallel": 2,
    "conversation_cache_mib": 6144,
    # GB of RAM Strata must leave to the rest of the server (0: no limit). It
    # becomes the container's memory limit and the expert placement setup is
    # told to use (ram_plan).
    "ram_reserve_gb": 0,
    # Geometric prompt-cache checkpoints (--prompt-cache-spread): resumes near
    # history edits/compaction for coding & chat agents at zero extra RAM.
    "prompt_cache_spread": True,
    # Agent session caching optimizations (env_to_user, effort_position=end,
    # anthropic_thinking=on_request, --conversation-cache-min-tokens 2048,
    # Inkling single-slot parking).
    "agent_cache_optimize": True,
    # Qwen4-35B-A3B specific defaults (effort, MTP draft sidecar, 2-step Loop).
    "qwen4_effort": "high",
    "qwen4_mtp_mode": "auto",
    "qwen4_loop": False,
    # Ling-3.2-Air specific defaults (MTP draft sidecar, Turbo SSD, Vision device/pixels, thinking).
    "ling32_mtp_mode": "auto",
    "ling32_turbo_ssd": True,
    "ling32_vision_device": "gpu",
    "ling32_vision_max_pixels": 4194304,
    "ling32_thinking": "on",
    # Automated maintenance preferences (used by Celery Beat strata_maintenance tasks).
    "auto_refresh_catalog": True,
    "auto_update_engines": False,
    "auto_update_model_files": False,
    "model_refreshed_revision": {},
    # Per-variant user overrides (sampling, thinking, vision_device, vram_reserve_gb, kv_type, drafting, parallel).
    "variant_overrides": {},
}
DRAFTING_CHOICES = (
    "auto",
    "on",
    "off",
    "mtp",
    "dflash2",
    "dspark",
    "lookup",
    "mtp+lookup",
    "dspark+lookup",
)
MAYA_DRAFTING_CHOICES = DRAFTING_CHOICES
KV_TYPE_CHOICES = ("f16", "q8", "q4")
NEMOCHONK_DMTP5_FILE = "NemoChonk-Nano-95B-A7B-DMTP5.strata"
VISION_DEVICE_CHOICES = ("gpu", "cpu", "auto")
THINKING_BUDGET_MIN = 256
THINKING_BUDGET_MAX = 262144
RESERVE_CHOICES = (0, 4, 8, 12, 16, 24, 32)


class StrataError(RuntimeError):
    pass


# ── Desired settings (aiw.env on the shared volume) ─────────────────────────


def data_dir() -> Path:
    return Path(os.environ.get("STRATA_DATA_DIR", settings.strata_data_dir))


def extra_root() -> Path:
    from app.ai.storage_disks import extra_mount_root

    return extra_mount_root() / "strata"


def extra_strata_data_dir() -> Path:
    return extra_root() / STRATA_DATA


def _extra_available() -> bool:
    from app.ai.storage_disks import is_extra_disk_mounted

    return is_extra_disk_mounted(data_dir())


def _allowed_fs_roots() -> list[Path]:
    roots = [data_dir().resolve()]
    er = extra_root()
    if er.exists():
        roots.append(er.resolve())
    return roots


def _is_safe_storage_path(target: Path) -> bool:
    if target.is_symlink():
        return False
    resolved = target.resolve(strict=False)
    return any(resolved.is_relative_to(r) for r in _allowed_fs_roots())


# Strata 0.2 on the volume: models, packs and MTP under Strata-data
# (`strata launch --data-dir`), run configs in install/ (STRATA_INSTALL_DIR).
# The 0.1.x image kept models/packs/mtp in the volume root and run configs in
# config/; the container moves the files on its first 0.2 start (links stay
# behind), and a 0.1 run config counts until 0.2's setup writes its own.
STRATA_DATA = "Strata-data"
INSTALL_DIR = "install"
LEGACY_CONFIG_DIR = "config"
MAYA_CONFIG_DIR = "maya/configs"
MAYA_PACKS_DIR = "maya/packs"
SEPPIA_CONFIG_DIR = "seppia/configs"
CONTAINER_PRIMARY_STRATA_DATA = "/data/Strata-data"
CONTAINER_PRIMARY_MAYA_PACKS = "/data/maya/packs"


def seppia_weights_on_disk(model: str) -> dict | None:
    """Resolve already-downloaded shared or standalone weights for a Seppia variant."""
    if variant_engine(model) != "seppia":
        return None
    from app.ai.providers.seppia_models import resolve_seppia_weights_on_disk

    extra_models = extra_strata_data_dir() / "models"
    llamacpp_dir = Path(os.environ.get("LLAMACPP_MODELS_DIR", "/llamacpp-models"))
    return resolve_seppia_weights_on_disk(
        model,
        primary_models=models_dir(),
        extra_models=extra_models if extra_models.is_dir() else None,
        llamacpp_models=llamacpp_dir if llamacpp_dir.is_dir() else None,
    )


def ensure_seppia_config(
    model: str, *, context: int | None = None, vision: bool | None = None
) -> Path | None:
    """Materialize or refresh ``seppia-<tag>.json`` for an on-disk Seppia variant."""
    if variant_engine(model) != "seppia" or model not in QUANTS:
        return None
    cfg_path = _config_path(model)
    existing: dict = {}
    if cfg_path.is_file():
        try:
            existing = json.loads(cfg_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            existing = {}
    found = seppia_weights_on_disk(model)
    if not found:
        if cfg_path.is_file():
            mp = str(existing.get("model_path") or "").strip()
            bp = _container_to_backend_path(mp) if mp else None
            if bp is not None and bp.exists():
                return cfg_path
        return None
    from app.ai.providers.seppia_models import seppia_variant_spec

    q = QUANTS[model]
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    eff_context = int(
        context
        if context is not None
        else (existing.get("context") or q.get("default_context") or DEFAULT_CONTEXT)
    )
    eff_vision = bool(
        vision
        if vision is not None
        else (
            existing["vision"]
            if isinstance(existing.get("vision"), bool)
            else family_supports_vision(q["family"])
        )
    )
    payload = {
        **existing,
        "engine": "seppia",
        "variant_id": model,
        "setup_id": _setup_id(model),
        "family": q["family"],
        "model_name": served_name(model),
        "context": eff_context,
        "vision": eff_vision,
        "model_path": found["model_path"],
        "mmproj_path": found.get("mmproj_path"),
        "drafter_path": found.get("drafter_path"),
        "spec": seppia_variant_spec(model) or {},
    }
    _atomic_write(cfg_path, json.dumps(payload, indent=2))
    return cfg_path


def models_dir() -> Path:
    return data_dir() / STRATA_DATA / "models"


def _all_models_dirs() -> list[Path]:
    dirs = [models_dir()]
    em = extra_strata_data_dir() / "models"
    if em.is_dir():
        dirs.append(em)
    return dirs


def _setup_id(model: str) -> str:
    return QUANTS.get(model, {}).get("setup_id", model)


def _model_dir(model: str) -> Path:
    setup_id = _setup_id(model)
    new = models_dir() / setup_id
    if new.exists():
        return new
    extra = extra_strata_data_dir() / "models" / setup_id
    if extra.exists():
        return extra
    return data_dir() / "models" / setup_id


def _pack_dir(model: str) -> Path:
    setup_id = _setup_id(model)
    if variant_engine(model) == "maya":
        primary = data_dir() / MAYA_PACKS_DIR / _tag(setup_id)
        if primary.exists():
            return primary
        extra = extra_root() / MAYA_PACKS_DIR / _tag(setup_id)
        if extra.exists():
            return extra
        return primary
    new = data_dir() / STRATA_DATA / "packs" / _tag(setup_id)
    if new.exists():
        return new
    extra = extra_strata_data_dir() / "packs" / _tag(setup_id)
    if extra.exists():
        return extra
    return data_dir() / "packs" / _tag(setup_id)


def _all_variant_model_dirs(model: str) -> list[Path]:
    """All existing non-symlink dedicated model dirs for ``model`` across primary/extra/legacy."""
    setup_id = _setup_id(model)
    candidates = [
        models_dir() / setup_id,
        extra_strata_data_dir() / "models" / setup_id,
        data_dir() / "models" / setup_id,
    ]
    out: list[Path] = []
    seen: set[Path] = set()
    for p in candidates:
        if p.is_dir() and not p.is_symlink():
            res = p.resolve(strict=False)
            if res not in seen:
                seen.add(res)
                out.append(p)
    return out


def _all_variant_pack_dirs(model: str) -> list[Path]:
    """All existing non-symlink pack dirs for ``model`` across primary/extra/legacy."""
    setup_id = _setup_id(model)
    tag = _tag(setup_id)
    if variant_engine(model) == "maya":
        candidates = [
            data_dir() / MAYA_PACKS_DIR / tag,
            extra_root() / MAYA_PACKS_DIR / tag,
        ]
    else:
        candidates = [
            data_dir() / STRATA_DATA / "packs" / tag,
            extra_strata_data_dir() / "packs" / tag,
            data_dir() / "packs" / tag,
        ]
    out: list[Path] = []
    seen: set[Path] = set()
    for p in candidates:
        if p.is_dir() and not p.is_symlink():
            res = p.resolve(strict=False)
            if res not in seen:
                seen.add(res)
                out.append(p)
    return out


def _iter_strings(obj) -> list[str]:
    out: list[str] = []
    if isinstance(obj, str):
        out.append(obj)
    elif isinstance(obj, dict):
        for v in obj.values():
            out.extend(_iter_strings(v))
    elif isinstance(obj, list):
        for item in obj:
            out.extend(_iter_strings(item))
    return out


_UNSET = object()


def _cached_walk_files(
    directory: Path, dir_files_cache: dict[Path, list[tuple[Path, str, int]]] | None
) -> list[tuple[Path, str, int]]:
    if dir_files_cache is not None and directory in dir_files_cache:
        return dir_files_cache[directory]
    entries: list[tuple[Path, str, int]] = []
    if directory.is_dir():
        for root, _dirs, files in os.walk(directory):
            for name in sorted(files):
                full = Path(root) / name
                try:
                    size = full.stat().st_size
                except OSError:
                    size = 0
                entries.append((full, name, size))
    if dir_files_cache is not None:
        dir_files_cache[directory] = entries
    return entries


def quant_storage_disk(
    model: str,
    *,
    installed_set: set[str] | None = None,
    precomputed_size_gb: object = _UNSET,
    protected_refs: set[str] | None = None,
    dir_files_cache: dict[Path, list[tuple[Path, str, int]]] | None = None,
) -> str | None:
    """Return 'primary' or 'extra' for an installed or partially downloaded quant."""
    from app.ai.storage_disks import extra_mount_root

    extra_prefix = str(extra_mount_root()).rstrip("/") + "/"
    extra_prefixes = (extra_prefix, "/mnt/scratch-nvme/")
    if variant_engine(model) == "seppia":
        found_sp = seppia_weights_on_disk(model)
        if found_sp:
            return str(found_sp.get("storage") or "primary")
    is_inst = (
        (model in installed_set) if installed_set is not None else (model in installed_quants())
    )
    if is_inst:
        cfg = _installed_config(model)
        for s in _iter_strings(cfg):
            if any(s.startswith(p) for p in extra_prefixes):
                return "extra"
        return "primary"
    # Partial files on disk (not installed): check extra root first, then primary
    setup_id = _setup_id(model)
    em_dir = extra_strata_data_dir() / "models"
    ep_dir = (
        extra_root() / MAYA_PACKS_DIR / _tag(setup_id)
        if variant_engine(model) == "maya"
        else extra_strata_data_dir() / "packs" / _tag(setup_id)
    )
    if (em_dir / setup_id).exists() or ep_dir.exists():
        return "extra"
    if _runtime_profile(model) in SHAPE_RUNTIME_PROFILES:
        extra_fam = em_dir / QUANTS[model]["family"]
        if extra_fam.is_dir():
            marker = QUANTS[model]["model"].lower()
            for _full, fname, _sz in _cached_walk_files(extra_fam, dir_files_cache):
                if marker in fname.lower():
                    return "extra"
    size_check = (
        _size_on_disk_gb(
            model,
            include_shared=False,
            exclude_installed_refs=True,
            protected_refs=protected_refs,
            dir_files_cache=dir_files_cache,
        )
        if precomputed_size_gb is _UNSET
        else precomputed_size_gb
    )
    if size_check:
        return "primary"
    return None


def _config_path(model: str) -> Path:
    eng = variant_engine(model)
    if eng == "maya":
        return data_dir() / MAYA_CONFIG_DIR / f"maya-{_tag(_setup_id(model))}.json"
    if eng == "seppia":
        return data_dir() / SEPPIA_CONFIG_DIR / f"seppia-{_tag(_setup_id(model))}.json"
    return data_dir() / INSTALL_DIR / f"strata-{_tag(_setup_id(model))}.json"


def _legacy_config_path(model: str) -> Path:
    return data_dir() / LEGACY_CONFIG_DIR / f"strata-{_tag(_setup_id(model))}.json"


def _env_path() -> Path:
    return data_dir() / ENV_FILE_NAME


def _read_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            values[k.strip()] = v.strip().strip('"')
    except OSError:
        pass
    return values


def read_desired() -> dict:
    values = _read_env_file(_env_path())
    family = values.get("FAMILY", DEFAULT_FAMILY)
    model = values.get("MODEL", DEFAULT_QUANT)
    setup_id_val = values.get("SETUP_ID")
    matched = _resolve_known_variant(
        family if family in FAMILIES else None,
        model,
        setup_id=setup_id_val,
        variant_id_raw=values.get("VARIANT_ID"),
    )
    vid = (
        matched
        if matched is not None
        else (variant_id(family, model) if family in FAMILIES else model)
    )
    try:
        context = int(values.get("CONTEXT", DEFAULT_CONTEXT))
    except ValueError:
        context = DEFAULT_CONTEXT
    quant = QUANTS.get(vid)
    valid = bool(
        re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", family)
        and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", model)
    )
    known = quant is not None
    eff_family = quant["family"] if known else family
    supports_loop = family_supports_loop(eff_family)
    if not supports_loop:
        loop_val = False
    elif "QWEN4_LOOP" in values:
        loop_val = values.get("QWEN4_LOOP", "off").lower() in ("on", "true", "1", "yes")
    else:
        loop_val = bool(read_runtime().get("qwen4_loop"))
    return {
        "id": vid,
        "family": eff_family,
        "model": quant["model"] if known else model,
        "context": context,
        "vision": values.get("VISION", "yes") != "no",
        "loop": loop_val,
        "reinstall_pending": values.get("REINSTALL") == "1",
        # The container only downloads/sets up the quant and exits; it does
        # not serve and does not take the GPU from Ollama.
        "install_only": values.get("INSTALL_ONLY") == "1",
        "low_ram": values.get("LOW_RAM", "auto"),
        "known": known,
        "valid": valid,
        "engine": (
            variant_engine(vid) if known else (FAMILIES.get(family, {}).get("engine") or "strata")
        ),
        "origin": quant.get("origin", "official") if known else "unknown",
        "setup_id": quant.get("setup_id", vid) if known else None,
        "catalog_key": catalog_key(vid) if known else None,
    }


def _env_lines(
    vid: str,
    context: int,
    vision: bool,
    ram: dict | None,
    *,
    loop: bool | None = None,
) -> list[str]:
    if vid not in QUANTS:
        raise StrataError(f"Неизвестное квантование: {vid}")
    if not variant_supported(vid):
        raise StrataError(f"Runtime profile {vid} приложением не подтверждён — действие запрещено")
    if context not in context_choices(vid):
        raise StrataError(
            f"Контекст должен быть одним из {', '.join(map(str, context_choices(vid)))}"
        )
    q = QUANTS[vid]
    ram = ram or ram_plan(vid, context)
    runtime = read_runtime()
    parallel = _parallel_for(vid, runtime, loop=loop)
    lines = [
        "# Written by the AI workspace backend (strata_manager). Sourced by the",
        "# strata/maya container before launch.",
        f"FAMILY={q['family']}",
        f"MODEL={q['model']}",
        f"SETUP_ID={_setup_id(vid)}",
        f"CONTEXT={context}",
        f"VISION={'yes' if vision else 'no'}",
        f"PARALLEL={parallel}",
        # setup reads the host's RAM, not the container's limit: with a
        # reserve the mode it must pick is spelled out (see ram_plan); the
        # container passes it to a `strata install` pass before the launch.
        f"LOW_RAM={ram['low_ram']}",
    ]
    if ram.get("resident_budget_gib"):
        lines.append(f"RESIDENT_BUDGET_GIB={ram['resident_budget_gib']}")
    if family_supports_loop(q["family"]):
        eff_loop = bool(runtime.get("qwen4_loop")) if loop is None else bool(loop)
        lines.append(f"QWEN4_LOOP={'on' if eff_loop else 'off'}")
        lines.append(f"QWEN4_MTP_MODE={runtime.get('qwen4_mtp_mode', 'auto')}")
    if _runtime_profile(vid) == "nemochonk_shape":
        ovr_map = (
            runtime.get("variant_overrides")
            if isinstance(runtime.get("variant_overrides"), dict)
            else {}
        )
        dr_ovr = str((ovr_map.get(vid) or {}).get("drafting") or "").strip().lower()
        lines.append(f"NEMOCHONK_MTP={'on' if dr_ovr == 'mtp' else 'off'}")
    if variant_engine(vid) == "seppia":
        from app.ai.providers.seppia_models import seppia_variant_spec

        lines.append(f"VARIANT_ID={vid}")
        lines.append(f"SERVED_NAME={served_name(vid)}")
        spec_obj = dict(seppia_variant_spec(vid) or {})
        found = seppia_weights_on_disk(vid)
        if found:
            spec_obj["model_path"] = found["model_path"]
            if found.get("mmproj_path"):
                spec_obj["mmproj_path"] = found["mmproj_path"]
            if found.get("drafter_path"):
                spec_obj["drafter_path"] = found["drafter_path"]
        lines.append(f"SEPPIA_SPEC_JSON='{json.dumps(spec_obj, separators=(',', ':'))}'")
    return lines


def write_desired(
    *,
    model: str,
    context: int,
    vision: bool,
    reinstall: bool,
    install_only: bool = False,
    family: str | None = None,
    ram: dict | None = None,
    loop: bool | None = None,
) -> None:
    vid = resolve_variant(family, model)
    check_vram_fit(vid, context, vision=vision)
    if variant_engine(vid) == "seppia" and not install_only:
        ensure_seppia_config(vid, context=context, vision=vision)
    lines = _env_lines(vid, context, vision, ram, loop=loop)
    if vid in installed_quants() and quant_storage_disk(vid) == "extra":
        lines.append(f"DATA_DIR={extra_strata_data_dir()}")
    if reinstall:
        # One-shot: the compose command drops this line before starting setup.
        lines.append("REINSTALL=1")
    if install_only:
        lines.append("INSTALL_ONLY=1")
    path = _env_path()
    if not path.parent.is_dir():
        raise StrataError(
            f"Том Strata не подключён к бэкенду ({path.parent}). Пересоберите стек с сервисом strata."
        )
    _atomic_write(path, "\n".join(lines) + "\n")
    _publish_served(vid)
    invalidate_status_cache()


def write_install_env(
    vid: str,
    context: int,
    vision: bool,
    *,
    storage: str = "primary",
    loop: bool | None = None,
    refresh_files: bool = False,
) -> str:
    """The env file of a side download (strata_lifecycle's installer container).

    A separate file, so a download never changes what the server starts with.
    Returns its path inside the container.
    """
    lines = [*_env_lines(vid, context, vision, None, loop=loop), "INSTALL_ONLY=1"]
    if refresh_files:
        runtime = read_runtime()
        lines.append("REFRESH_MODEL_FILES=1")
        fam = QUANTS[vid]["family"]
        if fam == "ling-3.2-air":
            lines.append(f"LING32_MTP_MODE={runtime.get('ling32_mtp_mode', 'auto')}")
        elif fam == "qwen4-35b-a3b" and not any(
            line.startswith("QWEN4_MTP_MODE=") for line in lines
        ):
            lines.append(f"QWEN4_MTP_MODE={runtime.get('qwen4_mtp_mode', 'auto')}")
    if storage == "extra":
        lines.append(f"DATA_DIR={extra_strata_data_dir()}")
    _atomic_write(data_dir() / INSTALL_ENV_FILE_NAME, "\n".join(lines) + "\n")
    invalidate_status_cache()
    return f"/data/{INSTALL_ENV_FILE_NAME}"


def _publish_served(vid: str) -> None:
    """Tell every process (workers too) which model and engine Strata serves."""
    try:
        gpu_runtime.set_strata_model(served_name(vid))
        gpu_runtime.set_strata_engine(variant_engine(vid))
    except Exception as exc:  # noqa: BLE001 — the guard then refuses nothing, as without an owner
        logger.warning("strata_served_model_unpublished", error=str(exc)[:200])


# ── RAM kept for the system ─────────────────────────────────────────────────


def _vram_gb() -> float:
    try:
        return float(os.environ.get("GPU_TOTAL_VRAM_GB") or 24.0)
    except ValueError:
        return 24.0


def ram_plan(
    vid: str,
    context: int,
    *,
    reserve_gb: float | None = None,
    total_gb: float | None = None,
    vram_gb: float | None = None,
) -> dict:
    """How the variant must be set up so Strata stays within RAM − reserve.

    setup.py measures MemTotal (the host's, even in a capped container) and
    sizes the expert placement from it, so a cap alone would get Strata
    OOM-killed at load. With a reserve the placement is decided here with
    setup's own rules (setup.py low_ram_needed / low_ram_resident /
    resident_budget_gib) for the RAM that is left, and the container gets a
    hard memory limit of that size:

    * "off"      — every expert in RAM (the fastest);
    * "resident" — the GPU's cache holds the hottest experts, the rest is
      copied into RAM once (the low-RAM mode);
    * "mmap"     — the rest is read through the OS file cache (slowest:
      measured 2026-10-16, IQ3_XXS 28 tok/s instead of 52);
    * Unsloth files: the RAM budget of experts (--resident-budget-gib);
    * Qwen3.6: no such settings — only a warning when it does not fit.
    """
    q = QUANTS[vid]
    kind = FAMILIES[q["family"]]["kind"]
    total = ram_total_gb() if total_gb is None else total_gb
    reserve = read_runtime()["ram_reserve_gb"] if reserve_gb is None else reserve_gb
    vram = _vram_gb() if vram_gb is None else vram_gb
    limit = round(total - reserve, 1) if (reserve and total) else None
    ram = limit if limit is not None else total
    out = {
        "reserve_gb": reserve,
        "limit_gb": limit,
        "low_ram": "auto",
        "resident_budget_gib": None,
        "mode": "auto",
        "fits": True,
    }
    if ram is None:
        return out
    arena = q.get("experts_gb") or q["ram_gb"]
    if kind == "own":
        out["mode"] = "own"
        out["fits"] = ram >= q["ram_gb"]
        return out
    if kind == "mem_total":
        # Gyro's official ram_gb is VRAM + RAM together, not a RAM-only arena.
        out["mode"] = "mem_total"
        out["fits"] = ram + vram >= q["ram_gb"]
        return out
    if kind == "shape":
        # Hy4/Inkling placement belongs to their official shape engines. Never
        # pass Flash-Next low-RAM or Unsloth budget flags to those installers.
        out["mode"] = "shape"
        # Their official fit is a combined RAM+VRAM residency estimate; the
        # engine may still stream experts from SSD when this is false.
        out["fits"] = ram + vram >= q["ram_gb"]
        return out
    if kind == "maya":
        # Project Maya streams cold experts from NVMe SSD across VRAM -> RAM -> NVMe.
        out["mode"] = "maya"
        out["fits"] = ram + vram >= q["ram_gb"]
        return out
    if kind == "seppia":
        # Seppia spills cold MoE experts via in-graph GPU LRU cache -> pinned host RAM -> NVMe.
        out["mode"] = "seppia"
        out["fits"] = ram + vram >= q["ram_gb"]
        return out
    if kind == "budget":
        out["mode"] = "budget"
        if limit is not None:
            out["resident_budget_gib"] = max(
                8, min(int(ram - BUDGET_RAM_LEFT_GB), int(arena / 1.0737))
            )
            out["fits"] = ram - BUDGET_RAM_LEFT_GB >= 8
        return out
    # setup.py low_ram_gpu_gb: VRAM minus ~5 GB (dense weights, buffers, a 32K
    # KV cache) minus the KV of a longer context (13 layers × 1056 B/token).
    gpu = max(0.0, min(arena, vram - 5 - max(0, context - 32768) * 13 * 1056 / 1e9))
    if ram >= arena + LOW_RAM_HEADROOM_GB:
        mode = "off"
    elif ram >= arena - gpu + LOW_RAM_HEADROOM_GB:
        mode = "resident"
    else:
        mode = "mmap"
        out["fits"] = ram - 6 + max(0.0, vram - 5) >= arena  # setup.py low_ram_fits
    out["mode"] = mode
    if limit is not None:
        out["low_ram"] = mode
    return out


# Qwen3.6's engine keeps fp32 K and V of its 10 attention layers + the MTP
# block per context token (setup.py kv_bytes_per_token) and 0.07 GB of GDN
# state per session — ~40x Flash-Next's 8-bit KV. Measured 2026-10-18 on the
# RTX 3090 (UD-Q4_K_XL, images on): 13.71 GiB free for the sessions after the
# weights, the image encoder and the buffers; 2 sessions at 256K wanted 22.1
# GiB and the engine refused to start — the container exited while the GPU was
# Strata's.
OWN_KV_BYTES_PER_TOKEN = 11 * 2 * 256 * 2 * 4
OWN_STATE_GB = 0.07
OWN_TAKEN_GIB = {True: 10.3, False: 9.1}  # VRAM before the sessions, images on/off


def recommended_context(vid: str, vram_gb: float | None = None) -> int | None:
    """setup.py own_path_context: 32K up to 16 GB, 64K up to 24 GB, 128K above (own path only)."""
    if FAMILIES[QUANTS[vid]["family"]]["kind"] != "own":
        return None
    vram = _vram_gb() if vram_gb is None else vram_gb
    return 32768 if vram <= 16.5 else 65536 if vram <= 24.5 else 131072


_FALLBACK_PROFILE_SAMPLING: dict[str, dict[str, float | int]] = {
    "flash_next_pack": {"temperature": 1.0, "top_p": 0.95, "top_k": 20},
    "unsloth_budget": {"temperature": 1.0, "top_p": 0.95, "top_k": 20},
    "gyro_gguf": {"temperature": 1.0, "top_p": 0.95, "top_k": 20},
    "nvfp4_pack": {"temperature": 1.0, "top_p": 0.95, "top_k": 20},
    "qwen36_own": {"temperature": 1.0, "top_p": 0.95, "top_k": 20},
    "hy4_shape": {"temperature": 0.9, "top_p": 1.0},
    "inkling_shape": {"temperature": 1.0},
    "ling32_shape": {"temperature": 0.6, "top_p": 0.95, "top_k": 20},
    "qwen4_shape": {"temperature": 1.0, "top_p": 0.95, "top_k": 20},
    "nemochonk_shape": {"temperature": 1.0, "top_p": 1.0, "min_p": 0.005},
    "generic_shape": {"temperature": 0.7, "top_p": 0.95},
    "maya_glm": {"temperature": 1.0, "top_p": 0.95},
    "maya_ds4": {"temperature": 1.0, "top_p": 1.0},
    "maya_mm3": {"temperature": 1.0, "top_p": 0.95},
    "maya_ling": {"temperature": 1.0, "top_p": 0.95, "top_k": 20},
    "maya_qwen4": {"temperature": 1.0, "top_p": 0.95, "top_k": 20},
    "maya_qwen": {"temperature": 1.0, "top_p": 0.95, "top_k": 20},
    "maya_nemochonk": {"temperature": 1.0, "top_p": 1.0, "min_p": 0.005},
    "maya_pack": {"temperature": 1.0, "top_p": 0.95},
}


def _family_capability(family_id: str) -> dict:
    from app.ai.providers.strata_catalog_store import current_catalog

    for fam in current_catalog().families:
        if fam.id == family_id:
            return dict(fam.capability or {})
    return {}


def recommended_variant_settings(vid: str) -> dict:
    """Return author-recommended setup, runtime, and sampling settings for ``vid``."""
    meta = QUANTS[vid]
    fam_id = meta["family"]
    profile = _runtime_profile(vid)
    rec_raw = dict(meta.get("recommended_params") or {})
    cap = _family_capability(fam_id)
    choices = context_choices(vid)

    raw_ctx = (
        rec_raw.get("context")
        or meta.get("recommended_context")
        or recommended_context(vid)
        or meta.get("default_context")
        or DEFAULT_CONTEXT
    )
    try:
        ctx = int(raw_ctx)
    except (TypeError, ValueError):
        ctx = DEFAULT_CONTEXT
    own_rec = recommended_context(vid)
    if own_rec and ctx > own_rec:
        ctx = own_rec
    if ctx not in choices:
        ctx = max((c for c in choices if c <= ctx), default=choices[0])

    fam_vision = family_supports_vision(fam_id)
    if "vision" in rec_raw and rec_raw["vision"] is not None:
        vision = bool(rec_raw["vision"]) and fam_vision
    else:
        vision = fam_vision

    loop = bool(rec_raw.get("loop", False)) if family_supports_loop(fam_id) else False

    p_choices = parallel_choices(vid)
    raw_par = rec_raw.get("parallel")
    if isinstance(raw_par, int) and raw_par in p_choices:
        parallel = raw_par
    elif loop or len(p_choices) == 1:
        parallel = 1
    elif (
        FAMILIES[fam_id]["kind"] == "own"
        or profile in ("qwen4_shape", "nemochonk_shape", "ling32_shape")
        or float(meta.get("ram_gb") or 0) >= 28.0
    ):
        parallel = 1
    else:
        parallel = 2 if 2 in p_choices else p_choices[0]

    # Clamp own-path context if VRAM cannot fit even at chosen parallel.
    if FAMILIES[fam_id]["kind"] == "own":
        vram = _vram_gb()
        free = vram - OWN_TAKEN_GIB[bool(vision)]
        fitting = [
            c
            for c in choices
            if parallel * (c * OWN_KV_BYTES_PER_TOKEN / 2**30 + OWN_STATE_GB) <= free
        ]
        if fitting and ctx not in fitting:
            ctx = max((c for c in fitting if c <= ctx), default=fitting[0])

    fam_default_sampling = (FAMILIES.get(fam_id) or {}).get("default_sampling")
    sampling = dict(
        rec_raw.get("sampling")
        or (fam_default_sampling if isinstance(fam_default_sampling, dict) else None)
        or _FALLBACK_PROFILE_SAMPLING.get(profile)
        or {"temperature": 1.0, "top_p": 0.95}
    )
    thinking_enabled = bool(
        rec_raw.get(
            "thinking_enabled",
            cap.get("thinking_enabled", True),
        )
    )
    raw_level = rec_raw.get("thinking_level") or cap.get("thinking_level_default") or "high"
    thinking_level = (
        str(raw_level).strip().lower()
        if str(raw_level).strip().lower() in ("low", "medium", "high", "max", "xhigh")
        else "high"
    )
    reasoning_effort = str(rec_raw.get("reasoning_effort") or thinking_level).strip().lower()
    out: dict = {
        "context": ctx,
        "vision": vision,
        "loop": loop,
        "parallel": parallel,
        "sampling": sampling,
        "thinking_enabled": thinking_enabled,
        "thinking_level": thinking_level,
        "reasoning_effort": reasoning_effort,
        "recommended": bool(rec_raw.get("recommended", False)),
    }
    if rec_raw.get("thinking_budget") is not None:
        out["thinking_budget"] = int(rec_raw["thinking_budget"])
    if rec_raw.get("mtp_mode") is not None:
        out["mtp_mode"] = str(rec_raw["mtp_mode"])
    elif profile in (
        "qwen4_shape",
        "nemochonk_shape",
        "ling32_shape",
        "maya_nemochonk",
        "maya_ling",
        "maya_qwen4",
    ):
        out["mtp_mode"] = "auto"
    if profile == "ling32_shape":
        out["turbo_ssd"] = bool(rec_raw.get("turbo_ssd", True))
        out["vision_device"] = str(rec_raw.get("vision_device") or "gpu")
        out["vision_max_pixels"] = int(rec_raw.get("vision_max_pixels") or 4194304)
    elif profile == "maya_nemochonk":
        vdev = str(rec_raw.get("vision_device") or "gpu")
        out["vision_device"] = vdev
        out["vram_reserve_gb"] = default_nemochonk_vram_reserve_gb(vision, vdev)
        out["kv_type"] = str(rec_raw.get("kv_type") or "f16")
        out["drafting"] = str(
            rec_raw.get("drafting") or ("off" if 0 < _vram_gb() <= 32.5 else "auto")
        )
    elif profile == "nemochonk_shape":
        vdev = str(rec_raw.get("vision_device") or "gpu")
        out["vision_device"] = vdev
        out["vram_reserve_gb"] = default_nemochonk_vram_reserve_gb(
            vision, vdev, profile="nemochonk_shape"
        )
    elif profile in ("maya_ling", "maya_qwen4"):
        out["kv_type"] = str(rec_raw.get("kv_type") or "f16")
        out["drafting"] = str(rec_raw.get("drafting") or "auto")
    return out


def default_nemochonk_vram_reserve_gb(
    vision: bool,
    vision_device: str = "gpu",
    *,
    profile: str = "maya_nemochonk",
) -> float:
    """Free VRAM headroom (GiB) reserved for NemoChonk's GPU vision tower + activations.

    Project Maya loads the vision tower on demand (`2.5 GiB` on <=32.5 GiB cards).
    Strata's `strata-nemochonk` plans `--vram-gib = total - reserve` for trunk/experts/KV
    and loads the `1.68 GiB` GPU vision tower plus `~0.4 GiB` DMTP-5 outside that budget.
    On 24 GiB cards (RTX 3090), `4.0 GiB` reserve (`--vram-gib ~19.6`) keeps total
    resident VRAM around `21.7 GiB`, leaving ~1.9-2.2 GiB free for vision `cudaMalloc`
    activations instead of hitting OOM at `2.5 GiB` (`--vram-gib 21.5`).
    """
    if vision and str(vision_device or "gpu").strip().lower() != "cpu":
        vram = _vram_gb()
        if profile == "nemochonk_shape":
            return 4.0 if (0 < vram <= 32.5) else 2.5
        return 2.5 if (0 < vram <= 32.5) else 1.8
    return 0.4


def _parse_arg_value(args: list[str], *flags: str) -> str | None:
    for flag in flags:
        if flag in args:
            idx = args.index(flag)
            if idx + 1 < len(args):
                val = str(args[idx + 1]).strip()
                if val and not val.startswith("--"):
                    return val
    return None


def _nemochonk_dmtp5_container_path(vid: str) -> str | None:
    """Return the container path to NemoChonk's DMTP5 drafter shard if present on disk."""
    cfg = _installed_config(vid) if vid in QUANTS else {}
    existing = str(cfg.get("nemochonk_dmtp5") or "").strip()
    if existing:
        host_p = _container_to_backend_path(existing)
        if host_p is not None and host_p.is_file():
            return existing
    str_args = [str(a) for a in (cfg.get("args") or [])] if cfg else []
    raw_model = str(cfg.get("model") or _parse_arg_value(str_args, "--model") or "").strip()
    if raw_model:
        cand_container = str(Path(raw_model).parent / NEMOCHONK_DMTP5_FILE)
        host_cand = _container_to_backend_path(cand_container)
        if host_cand is not None and host_cand.is_file():
            return cand_container
    for base, container_root in (
        (models_dir(), f"{CONTAINER_PRIMARY_STRATA_DATA}/models"),
        (extra_strata_data_dir() / "models", f"{extra_strata_data_dir()}/models"),
    ):
        cand = base / "nemochonk" / NEMOCHONK_DMTP5_FILE
        if cand.is_file():
            return f"{container_root}/nemochonk/{NEMOCHONK_DMTP5_FILE}"
    return None


def _maya_reasoning_effort_for(vid: str, eff: dict) -> str:
    fam_id = (QUANTS.get(vid) or {}).get("family", "")
    if not eff.get("thinking_enabled", True):
        return "none"
    lvl = str(eff.get("thinking_level") or eff.get("reasoning_effort") or "high").strip().lower()
    if fam_id == "minimax_m31":
        return lvl if lvl in ("auto", "high", "none") else "auto"
    if fam_id == "maya_hy4":
        return "high" if lvl != "none" else "none"
    if fam_id in ("maya_qwen", "maya_qwen4"):
        return lvl if lvl in ("low", "medium", "high", "xhigh", "none") else "high"
    if fam_id in ("glm53_flash", "maya_ling", "maya_nemochonk"):
        return lvl if lvl in ("low", "medium", "high", "max", "none") else "high"
    return lvl if lvl in ("low", "medium", "high", "max", "xhigh", "none") else "high"


def effective_variant_settings(vid: str, runtime: dict | None = None) -> dict:
    """Effective generation, thinking, vision-device, and engine settings for ``vid``.

    Combines catalog recommended defaults, installed run-config values, and explicit
    per-variant user overrides from ``runtime['variant_overrides'][vid]``.
    """
    rec = recommended_variant_settings(vid)
    rt = runtime if runtime is not None else read_runtime()
    overrides_map = (
        rt.get("variant_overrides") if isinstance(rt.get("variant_overrides"), dict) else {}
    )
    user_ovr = (
        dict(overrides_map.get(vid) or {}) if isinstance(overrides_map.get(vid), dict) else {}
    )
    q = QUANTS.get(vid) or {}
    fam_id = q.get("family", "")
    fam = FAMILIES.get(fam_id) or {}
    cap = fam.get("capability") if isinstance(fam.get("capability"), dict) else {}
    profile = fam.get("runtime_profile", "unknown") if vid in QUANTS else "unknown"
    engine = str(
        rec.get("engine")
        or (variant_engine(vid) if vid in QUANTS and "engine" in fam else "strata")
    )
    cfg = _installed_config(vid) if vid in QUANTS else {}
    str_args = [str(a) for a in (cfg.get("args") or [])] if cfg else []

    supports_min_p = fam_id not in ("ling-3.2-air", "maya_ling")

    # Sampling: recommended -> disk config -> user override
    sampling: dict[str, float | int] = dict(
        rec.get("sampling") or {"temperature": 1.0, "top_p": 0.95}
    )
    if isinstance(cfg.get("sampling"), dict):
        for sk in ("temperature", "top_p", "top_k", "min_p"):
            sv = cfg["sampling"].get(sk)
            if isinstance(sv, (int, float)) and not isinstance(sv, bool):
                sampling[sk] = int(sv) if sk == "top_k" else float(sv)
    for sk in ("temperature", "top_p", "top_k", "min_p"):
        if sk in user_ovr:
            sv = user_ovr[sk]
            if sv is None or (sk in ("top_k", "min_p") and float(sv) <= 0):
                sampling.pop(sk, None)
            elif sk == "top_k":
                sampling[sk] = int(sv)
            else:
                sampling[sk] = float(sv)
    if not supports_min_p:
        sampling.pop("min_p", None)

    # Thinking enabled / level / budget
    thinking_levels = list(cap.get("thinking_levels") or ["low", "medium", "high"])
    thinking_enabled = bool(rec.get("thinking_enabled", True))
    thinking_level: str | None = rec.get("thinking_level") or "high"
    if engine == "maya" and cfg.get("reasoning_effort"):
        re_val = str(cfg["reasoning_effort"]).strip().lower()
        if re_val in ("none", "off"):
            thinking_enabled = False
        elif re_val in ("low", "medium", "high", "max", "xhigh"):
            thinking_enabled = True
            thinking_level = re_val
    elif profile == "qwen4_shape":
        q4_eff = str(rt.get("qwen4_effort") or "high").strip().lower()
        if q4_eff == "off":
            thinking_enabled = False
        elif q4_eff in ("low", "medium", "high", "xhigh"):
            thinking_enabled = True
            thinking_level = q4_eff
    elif profile == "ling32_shape":
        thinking_enabled = str(rt.get("ling32_thinking") or "on").strip().lower() != "off"

    if "thinking_enabled" in user_ovr and user_ovr["thinking_enabled"] is not None:
        thinking_enabled = bool(user_ovr["thinking_enabled"])
    if "thinking_level" in user_ovr and user_ovr["thinking_level"]:
        tl = str(user_ovr["thinking_level"]).strip().lower()
        if tl in ("low", "medium", "high", "max", "xhigh"):
            thinking_level = tl
    if thinking_level and thinking_level not in thinking_levels:
        thinking_levels = [*thinking_levels, thinking_level]

    thinking_budget: int | None = rec.get("thinking_budget")
    if engine == "maya" and isinstance(cfg.get("thinking_budget"), int):
        thinking_budget = int(cfg["thinking_budget"])
    elif engine == "strata" and isinstance(cfg.get("reasoning_budget_tokens"), int):
        thinking_budget = int(cfg["reasoning_budget_tokens"])
    if "thinking_budget" in user_ovr and user_ovr["thinking_budget"] is not None:
        thinking_budget = int(user_ovr["thinking_budget"])

    # Vision enabled & device
    vision = _config_has_vision(cfg, str_args) if cfg else bool(rec.get("vision", True))
    dyn_vdev = q.get("vision_device_choices") or fam.get("vision_device_choices")
    if profile == "maya_nemochonk":
        if "vision_device" in user_ovr and user_ovr["vision_device"] in ("gpu", "cpu"):
            vision_device = str(user_ovr["vision_device"])
        elif "--vision-cpu" in str_args:
            vision_device = "cpu"
        else:
            vision_device = "gpu"
        vision_device_choices = (
            [str(x) for x in dyn_vdev]
            if isinstance(dyn_vdev, (list, tuple)) and dyn_vdev
            else ["gpu", "cpu"]
        )
    elif profile == "nemochonk_shape":
        cfg_vdev = str(cfg.get("nemochonk_vision_device") or "").strip().lower()
        if "vision_device" in user_ovr and user_ovr["vision_device"] in ("gpu", "cpu"):
            vision_device = str(user_ovr["vision_device"])
        elif cfg_vdev in ("gpu", "cpu"):
            vision_device = cfg_vdev
        else:
            vision_device = "gpu"
        vision_device_choices = (
            [str(x) for x in dyn_vdev]
            if isinstance(dyn_vdev, (list, tuple)) and dyn_vdev
            else ["gpu", "cpu"]
        )
    elif profile == "ling32_shape":
        vision_device = (
            str(user_ovr.get("vision_device") or rt.get("ling32_vision_device") or "gpu")
            .strip()
            .lower()
        )
        if vision_device not in VISION_DEVICE_CHOICES:
            vision_device = "gpu"
        vision_device_choices = (
            [str(x) for x in dyn_vdev]
            if isinstance(dyn_vdev, (list, tuple)) and dyn_vdev
            else ["gpu", "cpu", "auto"]
        )
    elif isinstance(dyn_vdev, (list, tuple)) and dyn_vdev:
        vision_device_choices = [str(x) for x in dyn_vdev]
        cand_vdev = str(user_ovr.get("vision_device") or "gpu").strip().lower()
        vision_device = (
            cand_vdev if cand_vdev in vision_device_choices else vision_device_choices[0]
        )
    elif engine == "seppia":
        if "vision_device" in user_ovr and user_ovr["vision_device"] in (
            "auto",
            "dynamic",
            "resident",
        ):
            vision_device = str(user_ovr["vision_device"])
        else:
            vision_device = "auto"
        vision_device_choices = (
            ["auto", "dynamic", "resident"] if family_supports_vision(fam_id) else []
        )
    elif profile == "maya_qwen4":
        vision_device = "cpu"
        vision_device_choices = []
    else:
        vision_device = "gpu"
        vision_device_choices = []

    # VRAM reserve (GiB)
    dyn_vram_res = q.get("supports_vram_reserve")
    if dyn_vram_res is None:
        dyn_vram_res = fam.get("supports_vram_reserve")
    if profile in ("maya_ds4", "maya_mm3") or engine == "seppia":
        supports_vram_reserve = True
    elif isinstance(dyn_vram_res, bool):
        supports_vram_reserve = dyn_vram_res
    else:
        supports_vram_reserve = profile in ("maya_nemochonk", "maya_qwen4") or (
            engine == "strata" and profile != "ling32_shape"
        )
    vram_reserve_gb: float | None = None
    if "vram_reserve_gb" in user_ovr and user_ovr["vram_reserve_gb"] is not None:
        val = float(user_ovr["vram_reserve_gb"])
        vram_reserve_gb = round(val, 2) if val > 0 else None
    elif profile == "maya_nemochonk":
        raw_res = _parse_arg_value(str_args, "--reserve-gb")
        if raw_res is not None:
            try:
                vram_reserve_gb = round(float(raw_res), 2)
            except ValueError:
                vram_reserve_gb = default_nemochonk_vram_reserve_gb(vision, vision_device)
        else:
            vram_reserve_gb = default_nemochonk_vram_reserve_gb(vision, vision_device)
    elif profile in ("maya_qwen4", "maya_mm3", "maya_ling", "maya_pack"):
        raw_res = _parse_arg_value(str_args, "--reserve-gb")
        if raw_res is not None:
            try:
                vram_reserve_gb = round(float(raw_res), 2)
            except ValueError:
                vram_reserve_gb = None
    elif profile in ("maya_ds4", "maya_glm", "maya_qwen"):
        raw_mib = _parse_arg_value(str_args, "--reserve-mib", "--vram-reserve-mib")
        if raw_mib is not None:
            try:
                vram_reserve_gb = round(float(raw_mib) / 1024.0, 2)
            except ValueError:
                vram_reserve_gb = None
    elif profile == "nemochonk_shape":
        key_mib = cfg.get("vram_reserve_mib")
        applied_mib = cfg.get("ui_reserve_applied")
        if (
            key_mib is not None
            and str(key_mib).strip() != ""
            and (applied_mib is None or str(key_mib) != str(applied_mib))
        ):
            try:
                rv = float(key_mib) / 1024.0
                vram_reserve_gb = round(rv, 2) if rv > 0 else None
            except (TypeError, ValueError):
                vram_reserve_gb = default_nemochonk_vram_reserve_gb(
                    vision, vision_device, profile="nemochonk_shape"
                )
        else:
            raw_mib = _parse_arg_value(str_args, "--vram-reserve-mib")
            if raw_mib is not None:
                try:
                    rv = float(raw_mib) / 1024.0
                    vram_reserve_gb = round(rv, 2) if rv > 0 else None
                except ValueError:
                    vram_reserve_gb = default_nemochonk_vram_reserve_gb(
                        vision, vision_device, profile="nemochonk_shape"
                    )
            else:
                vram_reserve_gb = default_nemochonk_vram_reserve_gb(
                    vision, vision_device, profile="nemochonk_shape"
                )
    elif engine == "strata" and profile != "ling32_shape":
        raw_mib = _parse_arg_value(str_args, "--vram-reserve-mib")
        if raw_mib is not None:
            try:
                vram_reserve_gb = round(float(raw_mib) / 1024.0, 2)
            except ValueError:
                vram_reserve_gb = None

    # KV cache format (dynamic catalog metadata first, static profile fallback)
    dyn_kv = q.get("kv_type_choices") or fam.get("kv_type_choices")
    if profile == "maya_ds4":
        # DeepSeek-V4.1-Flash (maya-ds4) uses native compressed MLA FP4 KV cache (~1.1 KB/token).
        kv_type_choices = []
    elif profile in ("seppia_qwen4", "seppia_qwen36", "seppia_nemochonk"):
        kv_type_choices = ["int8", "fp8", "seal4", "seal42", "seal3", "seal2", "bf16"]
    elif profile == "seppia_inkling2":
        kv_type_choices = [
            "k8v4",
            "int8",
            "fp8",
            "seal4",
            "seal42",
            "seal3",
            "seal2",
            "tq4",
            "tq3",
            "bf16",
        ]
    elif profile == "seppia_deepseek":
        kv_type_choices = ["fp8", "bf16"]
    elif profile == "maya_mm3":
        kv_type_choices = ["f16", "q8", "q4"]
    elif isinstance(dyn_kv, (list, tuple)) and dyn_kv:
        kv_type_choices = [str(x) for x in dyn_kv]
    elif profile == "nemochonk_shape":
        kv_type_choices = ["f16", "q8", "q4"]
    elif profile in (
        "maya_nemochonk",
        "maya_qwen4",
        "maya_ling",
        "maya_qwen",
        "flash_next_pack",
        "unsloth_budget",
        "gyro_gguf",
        "nvfp4_pack",
        "qwen4_shape",
    ):
        kv_type_choices = ["f16", "q8"]
    else:
        kv_type_choices = []
    supports_kv_type = bool(kv_type_choices)
    kv_type: str | None = None
    if supports_kv_type:
        if "kv_type" in user_ovr and user_ovr["kv_type"] in kv_type_choices:
            kv_type = str(user_ovr["kv_type"])
        elif engine == "seppia":
            if profile == "seppia_inkling2":
                kv_type = "k8v4"
            elif profile == "seppia_deepseek":
                kv_type = "fp8"
            else:
                ctx_now = int(cfg.get("context") or rec.get("context") or DEFAULT_CONTEXT)
                kv_type = "seal2" if ctx_now >= 262144 else "int8"
        elif profile == "maya_mm3":
            raw_kv = (_parse_arg_value(str_args, "--kv-cache") or "").lower()
            if raw_kv == "fp4":
                kv_type = "q4"
            elif raw_kv in ("bf16", "f16", "fp16"):
                kv_type = "f16"
            else:
                kv_type = "q8"
        else:
            raw_kv = (_parse_arg_value(str_args, "--kv") or "").lower()
            if raw_kv in ("q4", "q4_0") and "q4" in kv_type_choices:
                kv_type = "q4"
            elif raw_kv in ("q8", "q8_0", "int8"):
                kv_type = "q8"
            else:
                kv_type = "f16"

    # Speculative drafting (dynamic catalog metadata first, static profile fallback)
    dyn_dr = q.get("drafting_choices") or fam.get("drafting_choices")
    if profile in ("maya_ds4", "maya_mm3"):
        drafting_choices = ["auto", "dspark", "lookup", "dspark+lookup", "off"]
    elif profile in ("seppia_qwen4", "seppia_nemochonk", "seppia_qwen36"):
        drafting_choices = ["auto", "mtp", "hybrid", "dflash2", "suffix", "none"]
    elif profile == "seppia_inkling2":
        drafting_choices = ["auto", "dspark", "dflash2", "hybrid", "suffix", "none"]
    elif profile == "seppia_deepseek":
        drafting_choices = ["auto", "dspark", "none"]
    elif isinstance(dyn_dr, (list, tuple)) and dyn_dr:
        drafting_choices = [str(x) for x in dyn_dr]
    elif profile in ("maya_nemochonk", "maya_ling"):
        drafting_choices = ["off", "auto", "mtp", "lookup", "mtp+lookup"]
    elif profile == "maya_qwen4":
        drafting_choices = ["off", "auto", "mtp"]
    elif profile == "maya_glm":
        drafting_choices = ["auto", "mtp", "dflash2", "off"]
    elif profile == "maya_qwen":
        drafting_choices = ["mtp", "off"]
    elif profile == "maya_pack":
        if fam_id == "maya_hy4":
            drafting_choices = ["auto", "mtp", "off"]
        elif fam_id == "maya_ik2":
            drafting_choices = ["auto", "on", "off"]
        else:
            drafting_choices = []
    elif profile == "nemochonk_shape":
        drafting_choices = ["off", "mtp"]
    elif profile in (
        "flash_next_pack",
        "unsloth_budget",
        "gyro_gguf",
        "nvfp4_pack",
        "qwen4_shape",
    ):
        drafting_choices = ["auto", "mtp", "dflash2", "off"]
    elif profile in ("ling32_shape", "hy4_shape"):
        drafting_choices = ["auto", "mtp", "off"]
    elif profile == "inkling_shape":
        drafting_choices = ["auto", "dflash2", "off"]
    else:
        drafting_choices = []
    drafting: str | None = None
    if drafting_choices:
        raw_ovr_dr = str(user_ovr.get("drafting") or "").strip().lower()
        if (
            profile in ("maya_ds4", "maya_mm3")
            and raw_ovr_dr in ("mtp", "on")
            and "dspark" in drafting_choices
        ):
            drafting = "dspark"
        elif "drafting" in user_ovr and user_ovr["drafting"] in drafting_choices:
            drafting = str(user_ovr["drafting"])
        elif engine == "seppia":
            if profile == "seppia_inkling2" and q.get("format") == "gguf":
                found_sp = seppia_weights_on_disk(vid)
                drafting = "dflash2" if (found_sp and found_sp.get("drafter_path")) else "none"
            elif profile == "seppia_inkling2":
                drafting = "hybrid"
            else:
                drafting = "auto"
        elif profile in ("maya_ds4", "maya_mm3"):
            raw_ds = (_parse_arg_value(str_args, "--dspark") or "").lower()
            raw_lkp = _parse_arg_value(str_args, "--suffix-draft")
            has_lkp = raw_lkp is not None and raw_lkp != "0"
            if raw_ds == "on" and has_lkp:
                drafting = "dspark+lookup"
            elif raw_ds == "on":
                drafting = "dspark"
            elif has_lkp:
                drafting = "lookup"
            elif raw_ds in ("none", "off"):
                drafting = "off"
            else:
                drafting = "auto"
        elif profile == "nemochonk_shape":
            raw_cfg_dr = str(cfg.get("drafting") or "").strip().lower()
            if cfg.get("nemochonk_dmtp5"):
                drafting = "mtp"
            elif raw_cfg_dr in drafting_choices:
                drafting = raw_cfg_dr
            else:
                drafting = "off"
        elif profile == "maya_qwen":
            drafting = "off" if _parse_arg_value(str_args, "--mtp-max-t") == "1" else "mtp"
        elif engine == "strata":
            raw_cfg_dr = str(cfg.get("drafting") or "").strip().lower()
            if raw_cfg_dr in drafting_choices:
                drafting = raw_cfg_dr
            elif profile == "qwen4_shape":
                q4_mtp = str(rt.get("qwen4_mtp_mode") or "auto").strip().lower()
                drafting = "mtp" if q4_mtp == "on" else ("off" if q4_mtp == "off" else "auto")
            elif profile == "ling32_shape":
                l32_mtp = str(rt.get("ling32_mtp_mode") or "auto").strip().lower()
                drafting = "mtp" if l32_mtp == "on" else ("off" if l32_mtp == "off" else "auto")
            else:
                drafting = "auto" if "auto" in drafting_choices else drafting_choices[0]
        else:
            raw_dr = (_parse_arg_value(str_args, "--drafting") or "").lower()
            if raw_dr in drafting_choices:
                drafting = raw_dr
            else:
                fallback = str(
                    rec.get("drafting") or ("off" if profile == "maya_nemochonk" else "auto")
                )
                drafting = fallback if fallback in drafting_choices else drafting_choices[0]

    return {
        **rec,
        "engine": engine,
        "vision": vision,
        "sampling": sampling,
        "thinking_enabled": thinking_enabled,
        "thinking_level": thinking_level,
        "thinking_levels": thinking_levels,
        "reasoning_effort": (thinking_level or "high") if thinking_enabled else "none",
        "thinking_budget": thinking_budget,
        "vision_device": vision_device,
        "vision_device_choices": vision_device_choices,
        "vram_reserve_gb": vram_reserve_gb,
        "supports_vram_reserve": supports_vram_reserve,
        "kv_type": kv_type,
        "kv_type_choices": kv_type_choices,
        "supports_kv_type": supports_kv_type,
        "drafting": drafting,
        "drafting_choices": drafting_choices,
        "parallel": _parallel_for(vid, rt) if vid in QUANTS else 1,
        "parallel_choices": list(parallel_choices(vid)) if vid in QUANTS else [1],
        "parallel_max": parallel_max(vid) if vid in QUANTS else 1,
        "supports_min_p": supports_min_p,
        "user_temperature_set": "temperature" in user_ovr and user_ovr["temperature"] is not None,
    }


def write_variant_override(
    vid: str,
    *,
    reset: bool = False,
    temperature: float | None = None,
    top_p: float | None = None,
    top_k: int | None = None,
    min_p: float | None = None,
    thinking_enabled: bool | None = None,
    thinking_level: str | None = None,
    thinking_budget: int | None = None,
    vision_device: str | None = None,
    vram_reserve_gb: float | None = None,
    kv_type: str | None = None,
    drafting: str | None = None,
    parallel: int | None = None,
) -> dict:
    """Persist per-variant generation/engine overrides in runtime.json and return effective settings."""
    if vid not in QUANTS:
        raise StrataError(f"Неизвестная модель: {vid}")
    runtime = read_runtime()
    overrides = dict(runtime.get("variant_overrides") or {})
    if reset:
        overrides.pop(vid, None)
        rec = recommended_variant_settings(vid)
        rec_par = int(rec.get("parallel") or 1)
        desired = read_desired()
        if desired.get("known") and desired.get("id") == vid:
            runtime["parallel"] = rec_par
            _set_env_value("PARALLEL", str(rec_par))
        if rec_par != int(runtime.get("parallel") or 1):
            overrides[vid] = {"parallel": rec_par}
        cfg_path = _config_path(vid)
        if cfg_path.is_file():
            try:
                cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
                if isinstance(cfg, dict):
                    rec_keys: dict = {}
                    rec_args: dict = {}
                    if rec.get("sampling"):
                        rec_keys["sampling"] = dict(rec["sampling"])
                    if variant_engine(vid) == "maya":
                        rec_keys["reasoning_effort"] = _maya_reasoning_effort_for(vid, rec)
                        rec_keys["thinking_budget"] = rec.get("thinking_budget")
                        if isinstance(cfg.get("installer"), dict):
                            cfg["installer"].pop("thinking_budget_set", None)
                        if _runtime_profile(vid) == "maya_nemochonk":
                            rec_args["--vision-cpu"] = None
                            rv = default_nemochonk_vram_reserve_gb(
                                bool(rec.get("vision", True)),
                                str(rec.get("vision_device") or "gpu"),
                            )
                            rec_args["--reserve-gb"] = f"{round(rv, 2):g}"
                            rec_args["--kv"] = str(rec.get("kv_type") or "f16")
                            rec_args["--drafting"] = str(rec.get("drafting") or "off")
                        if parallel_max(vid) > 1:
                            rec_par = int(rec.get("parallel") or 1)
                            rec_args["--parallel"] = str(rec_par) if rec_par > 1 else None
                    else:
                        rec_keys["reasoning_budget_tokens"] = rec.get("thinking_budget")
                        rec_par = int(rec.get("parallel") or 1)
                        rec_keys["parallel"] = rec_par if rec_par > 1 else None
                        if _runtime_profile(vid) == "nemochonk_shape":
                            vdev = str(rec.get("vision_device") or "gpu")
                            rv = default_nemochonk_vram_reserve_gb(
                                bool(rec.get("vision", True)), vdev, profile="nemochonk_shape"
                            )
                            rec_keys["nemochonk_vision_device"] = vdev
                            rec_keys["ui_reserve_applied"] = None
                            rec_keys["vram_reserve_mib"] = (
                                int(round(rv * 1024))
                                if (bool(rec.get("vision", True)) and vdev != "cpu" and rv > 0)
                                else None
                            )
                            rec_keys["drafting"] = "off"
                            rec_keys["nemochonk_dmtp5"] = None
                            rec_args["--vram-reserve-mib"] = None
                            rec_args["--kv"] = None
                        elif _runtime_profile(vid) in (
                            "flash_next_pack",
                            "unsloth_budget",
                            "gyro_gguf",
                            "nvfp4_pack",
                            "qwen4_shape",
                            "ling32_shape",
                            "hy4_shape",
                            "inkling_shape",
                        ):
                            rec_keys["drafting"] = "auto"
                            rec_keys["mtp"] = None
                            if _runtime_profile(vid) == "qwen4_shape":
                                runtime["qwen4_mtp_mode"] = "auto"
                                rec_keys["qwen4_mtp_mode"] = "auto"
                            elif _runtime_profile(vid) == "ling32_shape":
                                runtime["ling32_mtp_mode"] = "auto"
                                rec_keys["ling32_mtp_mode"] = "auto"
                    cfg = merge_run_config(cfg, rec_keys, rec_args)
                    _atomic_write(cfg_path, json.dumps(cfg, indent=1))
            except (OSError, ValueError, StrataError):
                pass
    else:
        entry = dict(overrides.get(vid) or {})
        fam_id = QUANTS[vid]["family"]
        if temperature is not None:
            t = float(temperature)
            if not (0.0 <= t <= 2.0):
                raise StrataError("Температура должна быть в диапазоне 0.0–2.0")
            entry["temperature"] = round(t, 4)
        if top_p is not None:
            p = float(top_p)
            if not (0.01 <= p <= 1.0):
                raise StrataError("Top-P должен быть в диапазоне 0.01–1.0")
            entry["top_p"] = round(p, 4)
        if top_k is not None:
            k = int(top_k)
            if not (0 <= k <= 256):
                raise StrataError("Top-K должен быть в диапазоне 0–256 (0 = выкл)")
            entry["top_k"] = k
        if min_p is not None:
            mp = float(min_p)
            if not (0.0 <= mp <= 1.0):
                raise StrataError("Min-P должен быть в диапазоне 0.0–1.0")
            if fam_id not in ("ling-3.2-air", "maya_ling"):
                entry["min_p"] = round(mp, 4)
        if thinking_enabled is not None:
            entry["thinking_enabled"] = bool(thinking_enabled)
        if thinking_level is not None:
            lvl = str(thinking_level).strip().lower()
            if lvl in ("off", "none"):
                entry["thinking_enabled"] = False
            elif lvl in ("low", "medium", "high", "max", "xhigh"):
                entry["thinking_level"] = lvl
                if thinking_enabled is None:
                    entry["thinking_enabled"] = True
            else:
                raise StrataError(f"Недопустимый уровень рассуждений: {thinking_level}")
        if thinking_budget is not None:
            tb = int(thinking_budget)
            if tb != 0 and not (THINKING_BUDGET_MIN <= tb <= THINKING_BUDGET_MAX):
                raise StrataError(
                    f"Бюджет рассуждений должен быть 0 (без лимита) или {THINKING_BUDGET_MIN}–{THINKING_BUDGET_MAX}"
                )
            entry["thinking_budget"] = tb
        if vision_device is not None:
            vd = str(vision_device).strip().lower()
            if vd not in VISION_DEVICE_CHOICES:
                raise StrataError(
                    f"Устройство Vision должно быть одним из: {', '.join(VISION_DEVICE_CHOICES)}"
                )
            entry["vision_device"] = vd
            if fam_id == "ling-3.2-air":
                runtime["ling32_vision_device"] = vd
        if vram_reserve_gb is not None:
            vr = float(vram_reserve_gb)
            if not (0.0 <= vr <= 16.0):
                raise StrataError("Резерв VRAM должен быть в диапазоне 0.0–16.0 ГБ")
            entry["vram_reserve_gb"] = round(vr, 2)
        if kv_type is not None:
            kv = str(kv_type).strip().lower()
            if kv not in KV_TYPE_CHOICES:
                raise StrataError(
                    f"Формат KV-кэша должен быть одним из: {', '.join(KV_TYPE_CHOICES)}"
                )
            entry["kv_type"] = kv
        if drafting is not None:
            dr = str(drafting).strip().lower()
            if dr not in DRAFTING_CHOICES:
                raise StrataError(
                    f"Режим драфтинга должен быть одним из: {', '.join(DRAFTING_CHOICES)}"
                )
            entry["drafting"] = dr
            if fam_id == "qwen4-35b-a3b":
                runtime["qwen4_mtp_mode"] = (
                    "on" if dr == "mtp" else ("off" if dr == "off" else "auto")
                )
            elif fam_id == "ling-3.2-air":
                runtime["ling32_mtp_mode"] = (
                    "on" if dr == "mtp" else ("off" if dr == "off" else "auto")
                )
        if parallel is not None:
            p = int(parallel)
            pmax = parallel_max(vid)
            if pmax <= 1 and p != 1:
                raise StrataError("Этот движок поддерживает только 1 параллельный запрос")
            if not (1 <= p <= pmax):
                raise StrataError(
                    f"Количество параллельных агентов для этой модели должно быть от 1 до {pmax}"
                )
            if _env_path().is_file():
                desired = read_desired()
                if desired.get("known") and desired.get("id") == vid:
                    check_vram_fit(
                        vid,
                        desired["context"],
                        vision=desired["vision"],
                        parallel=p,
                        kv_type_override=entry.get("kv_type"),
                    )
            entry["parallel"] = p
        overrides[vid] = entry
    runtime["variant_overrides"] = overrides
    _save_runtime(runtime)
    invalidate_status_cache()
    return effective_variant_settings(vid, runtime)


def apply_recommended_runtime_for_variant(vid: str, *, loop_override: bool | None = None) -> dict:
    """Apply recommended runtime flags and Maya run-config sampling/effort for ``vid``."""
    rec = recommended_variant_settings(vid)
    runtime = read_runtime()
    fam_id = QUANTS[vid]["family"]
    eff_loop = rec["loop"] if loop_override is None else bool(loop_override)
    pmax = parallel_max(vid)
    overrides_map = (
        runtime.get("variant_overrides")
        if isinstance(runtime.get("variant_overrides"), dict)
        else {}
    )
    user_ovr = overrides_map.get(vid) if isinstance(overrides_map.get(vid), dict) else {}
    if eff_loop and family_supports_loop(fam_id):
        want_parallel = 1
    elif user_ovr.get("parallel") is not None:
        want_parallel = max(1, min(int(user_ovr["parallel"]), pmax))
    else:
        want_parallel = max(1, min(int(rec.get("parallel") or 1), pmax))
    runtime["parallel"] = want_parallel
    if fam_id == "qwen4-35b-a3b":
        eff = rec["thinking_level"]
        runtime["qwen4_effort"] = eff if eff in QWEN4_EFFORT_CHOICES else "high"
        mtp = str(rec.get("mtp_mode") or "auto").lower()
        runtime["qwen4_mtp_mode"] = mtp if mtp in QWEN4_MTP_CHOICES else "auto"
        runtime["qwen4_loop"] = eff_loop
    elif fam_id == "ling-3.2-air":
        mtp = str(rec.get("mtp_mode") or "auto").lower()
        runtime["ling32_mtp_mode"] = mtp if mtp in LING32_MTP_CHOICES else "auto"
        runtime["ling32_turbo_ssd"] = bool(rec.get("turbo_ssd", True))
        vdev = str(rec.get("vision_device") or "gpu").lower()
        runtime["ling32_vision_device"] = vdev if vdev in LING32_VISION_DEVICE_CHOICES else "gpu"
        vpx = int(rec.get("vision_max_pixels") or 4194304)
        runtime["ling32_vision_max_pixels"] = (
            vpx if vpx in LING32_VISION_MAX_PIXELS_CHOICES else 4194304
        )
        runtime["ling32_thinking"] = "on" if rec["thinking_enabled"] else "off"
    try:
        _save_runtime(runtime)
    except StrataError as exc:
        logger.warning("strata_apply_recommended_runtime_failed", model=vid, error=str(exc)[:200])
    _set_env_value("PARALLEL", str(want_parallel))
    if fam_id == "qwen4-35b-a3b":
        _set_env_value("QWEN4_LOOP", "on" if runtime["qwen4_loop"] else "off")
        _set_env_value("QWEN4_MTP_MODE", str(runtime["qwen4_mtp_mode"]))

    # For installed Project Maya configs, ensure sampling / reasoning_effort / thinking_budget exist.
    if variant_engine(vid) == "maya":
        cfg_path = _config_path(vid)
        if cfg_path.is_file():
            try:
                cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
                changed = False
                if isinstance(cfg, dict):
                    if not isinstance(cfg.get("sampling"), dict) and rec.get("sampling"):
                        cfg["sampling"] = dict(rec["sampling"])
                        changed = True
                    if not cfg.get("reasoning_effort") and rec.get("reasoning_effort"):
                        cfg["reasoning_effort"] = rec["reasoning_effort"]
                        changed = True
                    if cfg.get("thinking_budget") is None and rec.get("thinking_budget"):
                        cfg["thinking_budget"] = int(rec["thinking_budget"])
                        changed = True
                    if changed:
                        _atomic_write(cfg_path, json.dumps(cfg, indent=1))
            except (OSError, ValueError, StrataError) as exc:
                logger.warning(
                    "maya_recommended_config_write_failed", model=vid, error=str(exc)[:200]
                )
    invalidate_status_cache()
    return rec


def _qwen4_gguf_ram_need_gib(
    vid: str,
    context: int,
    parallel: int,
    *,
    kv_fmt: str = "q8",
    conv_cache_mib: int = 0,
) -> tuple[float, float]:
    """Estimated host RAM (GiB) for Qwen4 GGUF to keep PLE locked and avoid SSD thrashing.

    Calibrated from Strata 0.2.35 C++ allocator telemetry:
    - Locked PLE n-gram table: 10.73 GiB
    - CPU expert arena: ~0.81 * experts_gb (19.92 GiB for UD-Q4_K_XL)
    - Pinned KV streaming above 32K resident cells: 11264 B/tok (int8) or 22528 B/tok (fp16)
      (491520 * 11264 / 2^30 = 5.16 GiB per slot at 512K int8); --batch N allocates 1 + N buffers.
    - Conversation cache + 8 GiB OS/dense/headroom floor.
    """
    q_meta = QUANTS[vid]
    ple_gib = 10.73
    raw_experts = float(
        q_meta.get("experts_gb") or max(12.0, float(q_meta.get("ram_gb") or 37.0) - 12.3)
    )
    arena_gib = raw_experts * 0.81
    conv_gib = max(0.0, float(conv_cache_mib)) / 1024.0
    kv_bpt = 22528 if kv_fmt == "f16" else 11264
    slot_kv_gib = max(0, int(context) - 32768) * kv_bpt / (2**30)
    kv_buffers = 1 if parallel <= 1 else (1 + int(parallel))
    headroom_gib = 8.0
    return ple_gib + arena_gib + conv_gib + kv_buffers * slot_kv_gib + headroom_gib, slot_kv_gib


def check_vram_fit(
    vid: str,
    context: int,
    *,
    vision: bool = True,
    parallel: int | None = None,
    vram_gb: float | None = None,
    ram_gb: float | None = None,
    kv_type_override: str | None = None,
) -> None:
    """Refuse setups whose sessions cannot fit GPU VRAM (own-path) or host RAM (Qwen4 GGUF PLE)."""
    runtime = read_runtime()
    n = _parallel_for(vid, runtime) if parallel is None else int(parallel)
    if FAMILIES[QUANTS[vid]["family"]]["kind"] == "own":
        vram = _vram_gb() if vram_gb is None else vram_gb
        slot = context * OWN_KV_BYTES_PER_TOKEN / 2**30 + OWN_STATE_GB
        free = vram - OWN_TAKEN_GIB[bool(vision)]
        if n * slot > free:
            fitting = [
                c
                for c in CONTEXTS
                if n * (c * OWN_KV_BYTES_PER_TOKEN / 2**30 + OWN_STATE_GB) <= free
            ]
            hint = (
                f"контекст не больше {max(fitting) // 1024}K" if fitting else "один запрос за раз"
            )
            raise StrataError(
                f"{vid}: {n} × {slot:.1f} ГБ видеопамяти под кэш при контексте {context // 1024}K, "
                f"а свободно ~{free:.1f} ГБ — Strata не запустится. Нужен {hint}"
                + (" или один запрос за раз." if n > 1 and fitting else ".")
            )
        return
    if _is_qwen4_gguf(vid) and (n > 1 or int(context) > QWEN4_TRAINED_CONTEXT):
        if ram_gb is not None:
            usable_ram: float | None = float(ram_gb)
        else:
            total = ram_total_gb()
            reserve = float(runtime.get("ram_reserve_gb") or 0)
            usable_ram = (total - reserve) if (total and reserve) else total
        if usable_ram is None or usable_ram <= 0:
            return
        overrides_map = (
            runtime.get("variant_overrides")
            if isinstance(runtime.get("variant_overrides"), dict)
            else {}
        )
        user_ovr = overrides_map.get(vid) if isinstance(overrides_map.get(vid), dict) else {}
        kv_fmt = str(kv_type_override or user_ovr.get("kv_type") or "").strip().lower()
        if not kv_fmt:
            cfg = _installed_config(vid)
            raw_kv = (
                _parse_arg_value([str(a) for a in (cfg.get("args") or [])], "--kv") or ""
            ).lower()
            kv_fmt = "f16" if raw_kv in ("fp16", "f16") else "q8"
        conv_mib = int(runtime.get("conversation_cache_mib") or 0)
        needed_gib, slot_kv_gib = _qwen4_gguf_ram_need_gib(
            vid, context, n, kv_fmt=kv_fmt, conv_cache_mib=conv_mib
        )
        if needed_gib > usable_ram:
            fitting_ctxs = [
                c
                for c in context_choices(vid)
                if _qwen4_gguf_ram_need_gib(vid, c, n, kv_fmt=kv_fmt, conv_cache_mib=conv_mib)[0]
                <= usable_ram
            ]
            fitting_pars = [
                p_cand
                for p_cand in range(1, parallel_max(vid) + 1)
                if _qwen4_gguf_ram_need_gib(
                    vid, context, p_cand, kv_fmt=kv_fmt, conv_cache_mib=conv_mib
                )[0]
                <= usable_ram
            ]
            hints: list[str] = []
            if fitting_ctxs:
                hints.append(f"контекст не больше {max(fitting_ctxs) // 1024}K")
            if fitting_pars and max(fitting_pars) < n:
                mp = max(fitting_pars)
                hints.append(
                    "1 параллельный агент" if mp == 1 else f"не более {mp} параллельных агентов"
                )
            hint_str = " или ".join(hints) if hints else "меньший контекст или 1 параллельный агент"
            raise StrataError(
                f"{vid}: при контексте {context // 1024}K и параллелизме {n} требуется ~{needed_gib:.1f} ГБ ОЗУ "
                f"(таблица PLE 10.7 ГБ + эксперты + pinned KV-кэш {slot_kv_gib:.1f} ГБ/слот), "
                f"а доступно {usable_ram:.1f} ГБ — таблица PLE будет вытеснена на SSD и чтение промпта замедлится в 8 раз. "
                f"Выберите {hint_str}."
            )


def config_ram_mode(cfg: dict) -> str | None:
    """The expert placement a run config was set up with (None: unknown/none)."""
    args = list(cfg.get("args") or [])
    if "--resident-budget-gib" in args:
        return "budget"
    if "--resident-experts" in args:
        return "resident"
    if "--mmap-experts" in args:
        return "mmap"
    return "off" if args else None


def ram_setup_needed(vid: str, plan: dict) -> bool:
    """Does the installed config place experts differently than ``plan`` wants?

    A setup pass (no new download) rewrites it. Without a reserve setup's own
    "auto" decides; only a config left in a low-RAM mode by an earlier
    reserve, for a model that now fits RAM whole, is set up again.
    """
    cfg = _installed_config(vid)
    current = config_ram_mode(cfg)
    if current is None:
        return False
    if plan["mode"] == "budget":
        want = plan.get("resident_budget_gib")
        if not want:
            return False
        args = list(cfg.get("args") or [])
        try:
            have = float(args[args.index("--resident-budget-gib") + 1])
        except (ValueError, IndexError):
            return True
        return abs(have - want) >= 1
    if plan["mode"] not in ("off", "resident", "mmap"):
        return False
    if plan["low_ram"] == "auto":
        return current in ("resident", "mmap") and plan["mode"] == "off"
    return current != plan["mode"]


def _ds4_pack_has_vision(args: list) -> bool:
    """DeepSeek (maya-ds4) embeds its vision tower in the pack's ds4.txt instead of a --vision flag."""
    if "--pack" not in args:
        return False
    try:
        raw_pack = str(args[args.index("--pack") + 1])
    except IndexError:
        return False
    if raw_pack.startswith("/data/"):
        pack_path = data_dir() / raw_pack.removeprefix("/data/")
    else:
        pack_path = Path(raw_pack)
    ds4_txt = pack_path / "ds4.txt"
    try:
        return any(
            line.startswith("vision.num_hidden_layers ")
            for line in ds4_txt.read_text(encoding="utf-8", errors="replace").splitlines()
        )
    except OSError:
        return False


_VISION_OFF_VALUES = frozenset({"off", "false", "no", "0"})


def _config_explicit_vision_off(cfg: dict, args: list[str]) -> bool:
    """True when an installed run config explicitly disables vision."""
    if "--vision" in args:
        idx = args.index("--vision")
        if idx + 1 < len(args) and args[idx + 1].strip().lower() in _VISION_OFF_VALUES:
            return True
    raw_vision = cfg.get("vision")
    if raw_vision is False:
        return True
    if isinstance(raw_vision, str) and raw_vision.strip().lower() in _VISION_OFF_VALUES:
        return True
    if bool(cfg.get("vision_off")):
        return True
    inst_vision = (cfg.get("installer") or {}).get("vision")
    if isinstance(inst_vision, str) and inst_vision.strip().lower() in _VISION_OFF_VALUES:
        return True
    return False


def _config_has_vision(cfg: dict, args: list[str]) -> bool:
    """True when an installed Strata or Project Maya config enables image input."""
    if _config_explicit_vision_off(cfg, args):
        return False
    if bool(cfg.get("vision")):
        return True
    if "--vision" in args:
        return True
    if "--mmproj" in args:
        idx = args.index("--mmproj")
        if idx + 1 < len(args):
            val = args[idx + 1].strip()
            if val and not val.startswith("--"):
                return True
    return _ds4_pack_has_vision(args)


def installed_settings(vid: str) -> dict:
    """Context, images, Loop, and effective generation/engine settings for an installed variant."""
    cfg = _installed_config(vid)
    args = list(cfg.get("args") or [])
    str_args = [str(a) for a in args]
    context = None
    for flag in ("--max-context", "--ctx"):
        if flag in args:
            try:
                context = int(args[args.index(flag) + 1])
                break
            except (ValueError, IndexError):
                context = None
    vision = None
    loop = None
    if cfg:
        vision = _config_has_vision(cfg, str_args)
        fam_id = (QUANTS.get(vid) or {}).get("family", "")
        if family_supports_loop(fam_id):
            loop = "--loop-adapter" in args or bool(cfg.get("qwen4_loop"))
    out: dict = {"context": context, "vision": vision, "loop": loop}
    if vid in QUANTS:
        eff = effective_variant_settings(vid)
        out.update(
            {
                "sampling": eff["sampling"],
                "thinking_enabled": eff["thinking_enabled"],
                "thinking_level": eff["thinking_level"],
                "thinking_levels": eff["thinking_levels"],
                "thinking_budget": eff["thinking_budget"],
                "vision_device": eff["vision_device"],
                "vision_device_choices": eff["vision_device_choices"],
                "vram_reserve_gb": eff["vram_reserve_gb"],
                "supports_vram_reserve": eff["supports_vram_reserve"],
                "kv_type": eff["kv_type"],
                "kv_type_choices": eff["kv_type_choices"],
                "supports_kv_type": eff["supports_kv_type"],
                "drafting": eff["drafting"],
                "drafting_choices": eff["drafting_choices"],
                "parallel": eff["parallel"],
                "parallel_choices": eff["parallel_choices"],
                "parallel_max": eff["parallel_max"],
                "supports_min_p": eff["supports_min_p"],
            }
        )
    return out


def loop_file_present() -> bool:
    """True if Qwen4-35B-A3B-Loop.safetensors is downloaded on primary or extra disk."""
    for mdir in _all_models_dirs():
        candidate = mdir / "qwen4-35b-a3b" / LOOP_ADAPTER_FILENAME
        try:
            if candidate.is_file() and candidate.stat().st_size > 1_000_000:
                return True
        except OSError:
            continue
    return False


def loop_configured(vid: str | None = None) -> bool:
    """True if the active or given Qwen4 variant's run config has --loop-adapter wired."""
    target = vid
    if target is None:
        desired = read_desired()
        if not desired.get("known"):
            return False
        target = desired["id"]
    q = QUANTS.get(target) or {}
    if q.get("family") != "qwen4-35b-a3b":
        return False
    cfg = _installed_config(target)
    if not cfg:
        return False
    args = [str(a) for a in (cfg.get("args") or [])]
    return "--loop-adapter" in args or bool(cfg.get("qwen4_loop"))


def read_runtime() -> dict:
    try:
        stored = json.loads((data_dir() / RUNTIME_FILE_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        stored = {}
    out = dict(DEFAULT_RUNTIME)
    out["variant_overrides"] = {}
    if isinstance(stored, dict):
        out.update({k: stored[k] for k in DEFAULT_RUNTIME if k in stored})
        if not isinstance(out.get("variant_overrides"), dict):
            out["variant_overrides"] = {}
    return out


def write_runtime(
    *,
    idle_unload_s: int | None = None,
    free_comfyui: bool | None = None,
    parallel: int | None = None,
    conversation_cache_mib: int | None = None,
    ram_reserve_gb: int | None = None,
    prompt_cache_spread: bool | None = None,
    agent_cache_optimize: bool | None = None,
    qwen4_effort: str | None = None,
    qwen4_mtp_mode: str | None = None,
    qwen4_loop: bool | None = None,
    ling32_mtp_mode: str | None = None,
    ling32_turbo_ssd: bool | None = None,
    ling32_vision_device: str | None = None,
    ling32_vision_max_pixels: int | None = None,
    ling32_thinking: str | None = None,
    auto_refresh_catalog: bool | None = None,
    auto_update_engines: bool | None = None,
    auto_update_model_files: bool | None = None,
) -> dict:
    """Change some runtime settings; None leaves a setting as it is."""
    runtime = read_runtime()
    if idle_unload_s is not None:
        if idle_unload_s not in IDLE_CHOICES:
            raise StrataError(f"Простой должен быть одним из {', '.join(map(str, IDLE_CHOICES))} с")
        runtime["idle_unload_s"] = idle_unload_s
    if free_comfyui is not None:
        runtime["free_comfyui"] = bool(free_comfyui)
    if parallel is not None:
        desired = read_desired()
        vid = desired["id"] if desired["known"] else DEFAULT_QUANT
        p = int(parallel)
        pmax = parallel_max(vid)
        if pmax <= 1 and p != 1:
            raise StrataError("Этот движок поддерживает только 1 параллельный запрос")
        if not (1 <= p <= pmax):
            raise StrataError(
                f"Количество параллельных агентов для этой модели должно быть от 1 до {pmax}"
            )
        check_vram_fit(vid, desired["context"], vision=desired["vision"], parallel=p)
        runtime["parallel"] = p
        if desired["known"]:
            overrides = dict(runtime.get("variant_overrides") or {})
            entry = dict(overrides.get(vid) or {})
            entry["parallel"] = p
            overrides[vid] = entry
            runtime["variant_overrides"] = overrides
    if conversation_cache_mib is not None:
        desired = read_desired()
        if desired["known"] and not _supports_generic_strata_cache(desired["id"]):
            raise StrataError("Этот движок не поддерживает общий кэш разговоров")
        if conversation_cache_mib not in CONVERSATION_CACHE_CHOICES:
            raise StrataError(
                "Кэш разговоров: "
                + ", ".join(f"{c // 1024} ГБ" for c in CONVERSATION_CACHE_CHOICES)
            )
        runtime["conversation_cache_mib"] = conversation_cache_mib
    if ram_reserve_gb is not None:
        if ram_reserve_gb not in RESERVE_CHOICES:
            raise StrataError("Запас ОЗУ: " + ", ".join(f"{c} ГБ" for c in RESERVE_CHOICES))
        total = ram_total_gb()
        if ram_reserve_gb and total and total - ram_reserve_gb < 24:
            raise StrataError(
                f"После запаса {ram_reserve_gb} ГБ Strata останется {total - ram_reserve_gb:.0f} ГБ "
                f"из {total:.0f}: меньше 24 ГБ не хватит ни одной модели"
            )
        runtime["ram_reserve_gb"] = ram_reserve_gb
    if prompt_cache_spread is not None:
        runtime["prompt_cache_spread"] = bool(prompt_cache_spread)
    if agent_cache_optimize is not None:
        runtime["agent_cache_optimize"] = bool(agent_cache_optimize)
    if qwen4_effort is not None:
        eff = str(qwen4_effort).strip().lower()
        if eff not in QWEN4_EFFORT_CHOICES:
            raise StrataError(
                f"Уровень рассуждений Qwen4 должен быть одним из {', '.join(QWEN4_EFFORT_CHOICES)}"
            )
        runtime["qwen4_effort"] = eff
    if qwen4_mtp_mode is not None:
        mode = str(qwen4_mtp_mode).strip().lower()
        if mode not in QWEN4_MTP_CHOICES:
            raise StrataError(
                f"Режим MTP Qwen4 должен быть одним из {', '.join(QWEN4_MTP_CHOICES)}"
            )
        runtime["qwen4_mtp_mode"] = mode
    if qwen4_loop is not None:
        runtime["qwen4_loop"] = bool(qwen4_loop)
    if ling32_mtp_mode is not None:
        mode = str(ling32_mtp_mode).strip().lower()
        if mode not in LING32_MTP_CHOICES:
            raise StrataError(
                f"Режим MTP Ling-3.2-Air должен быть одним из {', '.join(LING32_MTP_CHOICES)}"
            )
        runtime["ling32_mtp_mode"] = mode
    if ling32_turbo_ssd is not None:
        runtime["ling32_turbo_ssd"] = bool(ling32_turbo_ssd)
    if ling32_vision_device is not None:
        dev = str(ling32_vision_device).strip().lower()
        if dev not in LING32_VISION_DEVICE_CHOICES:
            raise StrataError(
                "Устройство Vision Ling-3.2-Air должно быть одним из "
                + ", ".join(LING32_VISION_DEVICE_CHOICES)
            )
        runtime["ling32_vision_device"] = dev
    if ling32_vision_max_pixels is not None:
        try:
            max_px = int(ling32_vision_max_pixels)
        except (TypeError, ValueError) as exc:
            raise StrataError("Разрешение Vision должно быть целым числом пикселей") from exc
        if max_px not in LING32_VISION_MAX_PIXELS_CHOICES:
            raise StrataError(
                "Разрешение Vision Ling-3.2-Air должно быть одним из "
                + ", ".join(map(str, LING32_VISION_MAX_PIXELS_CHOICES))
            )
        runtime["ling32_vision_max_pixels"] = max_px
    if ling32_thinking is not None:
        th = str(ling32_thinking).strip().lower()
        if th not in LING32_THINKING_CHOICES:
            raise StrataError(
                f"Рассуждения Ling-3.2-Air должны быть одним из {', '.join(LING32_THINKING_CHOICES)}"
            )
        runtime["ling32_thinking"] = th
    if auto_refresh_catalog is not None:
        runtime["auto_refresh_catalog"] = bool(auto_refresh_catalog)
    if auto_update_engines is not None:
        runtime["auto_update_engines"] = bool(auto_update_engines)
    if auto_update_model_files is not None:
        runtime["auto_update_model_files"] = bool(auto_update_model_files)
    _save_runtime(runtime)
    if parallel is not None:
        _set_env_value("PARALLEL", str(parallel))
    if qwen4_loop is not None:
        desired = read_desired()
        vid = desired["id"] if desired["known"] else DEFAULT_QUANT
        _set_env_value("QWEN4_LOOP", "on" if runtime["qwen4_loop"] else "off")
        _set_env_value("PARALLEL", str(_parallel_for(vid, runtime, loop=runtime["qwen4_loop"])))
    if qwen4_mtp_mode is not None:
        _set_env_value("QWEN4_MTP_MODE", str(runtime["qwen4_mtp_mode"]))
    invalidate_status_cache()
    return runtime


def _set_env_value(key: str, value: str) -> None:
    """Change one line of aiw.env (`strata launch` reads PARALLEL from it at start)."""
    path = _env_path()
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return  # nothing chosen yet: write_desired writes the whole file
    out = [line for line in lines if not line.startswith(f"{key}=")]
    out.append(f"{key}={value}")
    _atomic_write(path, "\n".join(out) + "\n")


def _save_runtime(runtime: dict) -> None:
    """Persist the settings plus the ready-made config keys.

    The container merges ``config_keys`` into the run config on every start
    (see the strata service command), including right after a setup pass that
    rewrote the config — a context change would otherwise drop them.
    """
    path = data_dir() / RUNTIME_FILE_NAME
    if not path.parent.is_dir():
        raise StrataError(f"Том Strata не подключён к бэкенду ({path.parent}).")
    body = {k: runtime[k] for k in DEFAULT_RUNTIME}
    desired = read_desired()
    vid = desired["id"] if desired["known"] else DEFAULT_QUANT
    body["config_keys"] = _config_keys(body, vid)
    body["config_args"] = _config_args(body, vid)
    by_tag: dict[str, dict] = {}
    maya_by_tag: dict[str, dict] = {}
    seppia_by_tag: dict[str, dict] = {}
    for candidate_vid in QUANTS:
        if not variant_supported(candidate_vid):
            continue
        tag = _tag(_setup_id(candidate_vid))
        entry = {
            "config_keys": _config_keys(body, candidate_vid),
            "config_args": _config_args(body, candidate_vid),
        }
        cand_eng = variant_engine(candidate_vid)
        if cand_eng == "maya":
            maya_by_tag[tag] = entry
        elif cand_eng == "seppia":
            seppia_by_tag[tag] = entry
        else:
            by_tag[tag] = entry
    body["by_tag"] = by_tag
    body["maya_by_tag"] = maya_by_tag
    body["seppia_by_tag"] = seppia_by_tag
    body["maya_config_keys"] = _maya_config_keys(body)
    body["free_comfyui_before_load"] = bool(body.get("free_comfyui", True))
    _atomic_write(path, json.dumps(body, indent=1))


def _seppia_config_keys(runtime: dict, vid: str | None = None) -> dict:
    """Run-config keys consumed by ``seppia_lifecycle.SEPPIA_ENTRYPOINT_SCRIPT``."""
    out: dict = {
        "idle_unload_s": int(runtime["idle_unload_s"]) or None,
    }
    if vid and vid in QUANTS:
        eff = effective_variant_settings(vid, runtime)
        clean_sampling = {
            k: v
            for k, v in (eff.get("sampling") or {}).items()
            if v is not None and not (k in ("top_k", "min_p") and float(v) <= 0)
        }
        if clean_sampling:
            out["sampling"] = clean_sampling
        out["reasoning_effort"] = (
            (eff.get("thinking_level") or "high") if eff.get("thinking_enabled", True) else "none"
        )
        if eff.get("thinking_budget") is not None and int(eff["thinking_budget"]) > 0:
            out["thinking_budget"] = int(eff["thinking_budget"])
        if eff.get("kv_type"):
            out["kv_type"] = str(eff["kv_type"])
        if eff.get("drafting"):
            out["drafter"] = str(eff["drafting"])
        if eff.get("vision_device") in ("auto", "dynamic", "resident"):
            out["vision_mode"] = str(eff["vision_device"])
        if eff.get("vram_reserve_gb") is not None and float(eff["vram_reserve_gb"]) > 0:
            out["vram_reserve_gb"] = float(eff["vram_reserve_gb"])
        par = _parallel_for(vid, runtime)
        if par > 0:
            out["parallel"] = par
        desired = read_desired()
        if desired.get("known") and desired.get("id") == vid:
            out["context"] = int(desired["context"])
    return out


def _maya_config_keys(runtime: dict, vid: str | None = None) -> dict:
    """Run-config keys tailored for Project Maya (uses /opt/maya/.venv/bin/python)."""
    idle = int(runtime["idle_unload_s"])
    free_comfy = bool(runtime["free_comfyui"])
    out: dict = {
        "idle_unload_s": idle or None,
        "min_free_vram_mib": int(runtime["min_free_vram_mib"]) if (idle or free_comfy) else None,
        "before_load": _comfyui_free_command("maya") if free_comfy else None,
    }
    if vid and vid in QUANTS:
        eff = effective_variant_settings(vid, runtime)
        overrides_map = (
            runtime.get("variant_overrides")
            if isinstance(runtime.get("variant_overrides"), dict)
            else {}
        )
        user_ovr = overrides_map.get(vid) if isinstance(overrides_map.get(vid), dict) else {}
        clean_sampling = {
            k: v
            for k, v in (eff.get("sampling") or {}).items()
            if v is not None and not (k in ("top_k", "min_p") and float(v) <= 0)
        }
        if clean_sampling:
            out["sampling"] = clean_sampling
        out["reasoning_effort"] = _maya_reasoning_effort_for(vid, eff)
        if "thinking_budget" in user_ovr and user_ovr["thinking_budget"] is not None:
            out["thinking_budget"] = int(user_ovr["thinking_budget"])
        elif eff.get("thinking_budget") is not None and int(eff["thinking_budget"]) > 0:
            out["thinking_budget"] = int(eff["thinking_budget"])
    return out


def _config_keys(runtime: dict, vid: str | None = None) -> dict:
    """Run-config keys for these settings; None means "remove the key"."""
    target = vid or DEFAULT_QUANT
    engine = variant_engine(target)
    if engine == "maya":
        return _maya_config_keys(runtime, target)
    if engine == "seppia":
        return _seppia_config_keys(runtime, target)
    idle = int(runtime["idle_unload_s"])
    free_comfy = bool(runtime["free_comfyui"])
    parallel = _parallel_for(target, runtime)
    profile = _runtime_profile(target)
    out: dict = {
        "idle_unload_s": idle or None,
        "min_free_vram_mib": int(runtime["min_free_vram_mib"]) if (idle or free_comfy) else None,
        "before_load": _comfyui_free_command("strata") if free_comfy else None,
        "parallel": parallel if parallel > 1 else None,
    }
    if runtime.get("agent_cache_optimize", True):
        out["env_to_user"] = True
        out["anthropic_thinking"] = "on_request"
        if profile != "hy4_shape":
            out["effort_position"] = "end"
        if profile == "inkling_shape" and parallel == 1:
            total_ram = ram_total_gb() or 64.0
            out["slot_cache_mib"] = 4096 if total_ram >= 48 else 2048
            out["conversation_cache_gb"] = 8
    else:
        out["env_to_user"] = None
        out["anthropic_thinking"] = None
        out["effort_position"] = None
    if profile == "qwen4_shape":
        out["effort"] = runtime.get("qwen4_effort", "high")
        out["qwen4_mtp_mode"] = runtime.get("qwen4_mtp_mode", "auto")
        out["loop_direct_t1"] = True if runtime.get("qwen4_loop") else None
    else:
        out["qwen4_mtp_mode"] = None
        out["loop_direct_t1"] = None
    if profile == "ling32_shape":
        out["ling32_mtp_mode"] = runtime.get("ling32_mtp_mode", "auto")
        out["thinking"] = runtime.get("ling32_thinking", "on")
    else:
        out["ling32_mtp_mode"] = None
    if profile == "inkling_shape":
        # 0 disables Strata's 0.8 MP CPU picture downscaling cap in serve/inkling_kind.py.
        out["inkling_image_max_mp"] = 0
    if parallel <= 1 and profile != "hy4_shape":
        out["slot_save_path"] = "/data/slot-cache"
    overrides_map = (
        runtime.get("variant_overrides")
        if isinstance(runtime.get("variant_overrides"), dict)
        else {}
    )
    user_ovr = overrides_map.get(target) if isinstance(overrides_map.get(target), dict) else {}
    if profile == "nemochonk_shape":
        eff_nc = effective_variant_settings(target, runtime)
        vdev = str(eff_nc.get("vision_device") or "gpu").strip().lower()
        if vdev not in ("gpu", "cpu"):
            vdev = "gpu"
        v_on = bool(eff_nc.get("vision", True))
        res_gb = eff_nc.get("vram_reserve_gb")
        want_reserve = (v_on and vdev != "cpu") or bool(user_ovr.get("vram_reserve_gb"))
        out["nemochonk_vision_device"] = vdev
        out["ui_reserve_applied"] = None
        out["vram_reserve_mib"] = (
            int(round(float(res_gb) * 1024))
            if (want_reserve and res_gb is not None and float(res_gb) > 0)
            else None
        )
    if user_ovr:
        eff = effective_variant_settings(target, runtime)
        strata_sampling: dict = {}
        for sk, sv in (eff.get("sampling") or {}).items():
            if sv is None:
                continue
            if sk == "top_k":
                iv = int(sv)
                if iv > 0:
                    strata_sampling["top_k"] = max(1, min(64, iv))
            elif sk == "min_p":
                if profile != "ling32_shape" and float(sv) > 0:
                    strata_sampling["min_p"] = float(sv)
            else:
                strata_sampling[sk] = float(sv)
        if strata_sampling:
            out["sampling"] = strata_sampling
        if "thinking_budget" in user_ovr and user_ovr["thinking_budget"] is not None:
            tb = int(user_ovr["thinking_budget"])
            out["reasoning_budget_tokens"] = tb if tb > 0 else None
        if "drafting" in user_ovr and user_ovr["drafting"]:
            dr = str(user_ovr["drafting"]).strip().lower()
            if profile == "nemochonk_shape":
                if dr == "mtp":
                    out["drafting"] = "mtp"
                    dmtp5_path = _nemochonk_dmtp5_container_path(target)
                    if dmtp5_path:
                        out["nemochonk_dmtp5"] = dmtp5_path
                elif dr == "off":
                    out["drafting"] = "off"
                    out["nemochonk_dmtp5"] = None
            elif profile == "qwen4_shape":
                out["drafting"] = dr
                out["qwen4_mtp_mode"] = "on" if dr == "mtp" else ("off" if dr == "off" else "auto")
                out["mtp"] = False if dr == "off" else None
            elif profile == "ling32_shape":
                out["drafting"] = dr
                out["ling32_mtp_mode"] = "on" if dr == "mtp" else ("off" if dr == "off" else "auto")
                out["mtp"] = False if dr == "off" else None
            elif profile in (
                "flash_next_pack",
                "unsloth_budget",
                "gyro_gguf",
                "nvfp4_pack",
                "hy4_shape",
                "inkling_shape",
            ):
                out["drafting"] = dr
                out["mtp"] = False if dr == "off" else None
    return out


def _config_args(runtime: dict, vid: str | None = None) -> dict:
    """Engine flags in the run config's "args"; None removes, True adds bare flag."""
    target = vid or DEFAULT_QUANT
    profile = _runtime_profile(target)
    overrides_map = (
        runtime.get("variant_overrides")
        if isinstance(runtime.get("variant_overrides"), dict)
        else {}
    )
    user_ovr = overrides_map.get(target) if isinstance(overrides_map.get(target), dict) else {}
    if variant_engine(target) == "seppia":
        return {}
    if variant_engine(target) == "maya":
        eff = effective_variant_settings(target, runtime)
        m_args: dict = {}
        if profile == "maya_nemochonk":
            vdev = eff.get("vision_device") or "gpu"
            v_on = bool(eff.get("vision", True))
            res_gb = eff.get("vram_reserve_gb")
            want_reserve = (v_on and vdev != "cpu") or bool(user_ovr.get("vram_reserve_gb"))
            m_args = {
                "--vision-cpu": True if vdev == "cpu" else None,
                "--reserve-gb": (
                    f"{round(float(res_gb), 2):g}"
                    if (want_reserve and res_gb is not None and float(res_gb) > 0)
                    else None
                ),
            }
            if "kv_type" in user_ovr and eff.get("kv_type") in KV_TYPE_CHOICES:
                m_args["--kv"] = eff["kv_type"]
            if "drafting" in user_ovr and eff.get("drafting") in MAYA_DRAFTING_CHOICES:
                m_args["--drafting"] = eff["drafting"]
        elif profile == "maya_qwen4":
            if "vram_reserve_gb" in user_ovr:
                rv = float(user_ovr["vram_reserve_gb"] or 0)
                m_args["--reserve-gb"] = f"{round(rv, 2):g}" if rv > 0 else None
            if "kv_type" in user_ovr and eff.get("kv_type") in KV_TYPE_CHOICES:
                m_args["--kv"] = eff["kv_type"]
            if "drafting" in user_ovr and eff.get("drafting") in ("off", "auto", "mtp"):
                m_args["--drafting"] = eff["drafting"]
        elif profile == "maya_ling":
            if "kv_type" in user_ovr and eff.get("kv_type") in KV_TYPE_CHOICES:
                m_args["--kv"] = "int8" if eff["kv_type"] == "q8" else "fp16"
            if "drafting" in user_ovr and eff.get("drafting") in MAYA_DRAFTING_CHOICES:
                m_args["--drafting"] = eff["drafting"]
        elif profile == "maya_qwen":
            if "kv_type" in user_ovr and eff.get("kv_type") in ("f16", "q8"):
                m_args["--kv"] = "int8" if eff["kv_type"] == "q8" else "fp16"
            if "drafting" in user_ovr and eff.get("drafting") in ("mtp", "off"):
                m_args["--mtp-max-t"] = "1" if eff["drafting"] == "off" else None
        elif profile == "maya_glm":
            if "drafting" in user_ovr and eff.get("drafting") in ("auto", "mtp", "dflash2", "off"):
                m_args["--drafting"] = eff["drafting"]
        elif profile in ("maya_ds4", "maya_mm3"):
            off_dspark = "off" if profile == "maya_mm3" else "none"
            if "drafting" in user_ovr:
                dr = str(user_ovr["drafting"]).strip().lower()
                if dr in ("dspark", "mtp", "on"):
                    m_args["--dspark"] = "on"
                    m_args["--suffix-draft"] = None
                elif dr == "lookup":
                    m_args["--dspark"] = off_dspark
                    m_args["--suffix-draft"] = "3"
                elif dr == "dspark+lookup":
                    m_args["--dspark"] = "on"
                    m_args["--suffix-draft"] = "3"
                elif dr == "off":
                    m_args["--dspark"] = off_dspark
                    m_args["--suffix-draft"] = None
            if "vram_reserve_gb" in user_ovr:
                rv = float(user_ovr["vram_reserve_gb"] or 0)
                if profile == "maya_ds4":
                    m_args["--reserve-mib"] = str(int(round(rv * 1024))) if rv > 0 else None
                else:
                    m_args["--reserve-gb"] = f"{round(rv, 2):g}" if rv > 0 else None
            if profile == "maya_mm3" and "kv_type" in user_ovr:
                mm3_kv = {"f16": "bf16", "q8": "int8", "q4": "fp4"}.get(
                    str(eff.get("kv_type") or "")
                )
                if mm3_kv:
                    m_args["--kv-cache"] = mm3_kv
        elif profile == "maya_pack":
            if "drafting" in user_ovr and eff.get("drafting") in (
                eff.get("drafting_choices") or []
            ):
                m_args["--drafting"] = eff["drafting"]
        if (
            "--reserve-gb" not in m_args
            and "--reserve-mib" not in m_args
            and "--vram-reserve-mib" not in m_args
            and "vram_reserve_gb" in user_ovr
            and eff.get("supports_vram_reserve")
        ):
            rv = float(user_ovr["vram_reserve_gb"] or 0)
            if profile in ("maya_glm", "maya_qwen"):
                m_args["--vram-reserve-mib"] = str(int(round(rv * 1024))) if rv > 0 else None
            else:
                m_args["--reserve-gb"] = f"{round(rv, 2):g}" if rv > 0 else None
        if (
            "--kv" not in m_args
            and "--kv-cache" not in m_args
            and "kv_type" in user_ovr
            and eff.get("supports_kv_type")
        ):
            kv_ovr = eff.get("kv_type")
            if kv_ovr in KV_TYPE_CHOICES:
                if profile in ("maya_nemochonk", "maya_qwen4"):
                    m_args["--kv"] = kv_ovr
                else:
                    m_args["--kv"] = "int8" if kv_ovr == "q8" else "fp16"
        if parallel_max(target) > 1:
            par = _parallel_for(target, runtime)
            if "parallel" in user_ovr or par > 1:
                m_args["--parallel"] = str(par) if par > 1 else None
        if QUANTS.get(target, {}).get("family") != "maya_hy4":
            desired = read_desired()
            if desired.get("known") and desired.get("id") == target:
                cfg_cur = _installed_config(target)
                if "--max-context" in (cfg_cur.get("args") or []):
                    m_args["--max-context"] = str(int(desired["context"]))
        return m_args
    if not _supports_generic_strata_cache(target):
        args: dict = {
            "--conversation-cache-mib": None,
            "--conversation-cache-slots": None,
            "--conversation-cache-min-tokens": None,
            "--prompt-cache-spread": None,
        }
        if profile == "ling32_shape":
            dev = str(user_ovr.get("vision_device") or runtime.get("ling32_vision_device") or "gpu")
            max_px = int(runtime.get("ling32_vision_max_pixels") or 4194304)
            vram = _vram_gb()
            args["--turbo-ssd"] = True if runtime.get("ling32_turbo_ssd", True) else None
            args["--vision-device"] = dev if dev in ("gpu", "cpu") else None
            args["--vision-max-pixels"] = str(max_px)
            # In pool_mode (<= 32.5 GiB), CUDA Graph capture + MTP snapshot ring grow
            # VRAM by ~1.6 GiB after startup, starving the lazy-loaded GPU ViT weights
            # (829 MiB) + 4 MP activations (~900 MiB). Cap --vram-budget-gib so GPU
            # vision never falls back to CPU with cudaMalloc OOM.
            args["--vram-budget-gib"] = (
                f"{round(max(8.0, vram - 4.5), 1):g}"
                if (dev == "gpu" and 0 < vram <= 32.5)
                else None
            )
        else:
            args["--turbo-ssd"] = None
            args["--vision-device"] = None
            args["--vision-max-pixels"] = None
            args["--vram-budget-gib"] = None
            if profile == "nemochonk_shape":
                args["--vram-reserve-mib"] = None
            elif "vram_reserve_gb" in user_ovr:
                rv = float(user_ovr["vram_reserve_gb"] or 0)
                args["--vram-reserve-mib"] = str(int(round(rv * 1024))) if rv > 0 else None
        if "kv_type" in user_ovr:
            kv_ovr = str(user_ovr["kv_type"]).strip().lower()
            if profile == "nemochonk_shape":
                nc_kv_map = {"f16": "bf16", "q8": "q8_0", "q4": "q4_0"}
                if kv_ovr in nc_kv_map:
                    args["--kv"] = nc_kv_map[kv_ovr]
            elif profile in (
                "flash_next_pack",
                "unsloth_budget",
                "gyro_gguf",
                "nvfp4_pack",
                "qwen4_shape",
            ):
                st_kv_map = {"f16": "fp16", "q8": "int8"}
                if kv_ovr in st_kv_map:
                    args["--kv"] = st_kv_map[kv_ovr]
        return args
    mib = int(runtime["conversation_cache_mib"])
    agent_opt = bool(runtime.get("agent_cache_optimize", True))
    spread = bool(runtime.get("prompt_cache_spread", True))
    out_args = {
        "--conversation-cache-mib": str(mib) if mib else None,
        "--conversation-cache-slots": str(CONVERSATION_CACHE_SLOTS) if mib else None,
        "--conversation-cache-min-tokens": (
            str(CONVERSATION_CACHE_MIN_TOKENS) if (mib and agent_opt) else None
        ),
        "--prompt-cache-spread": True if spread else None,
        "--turbo-ssd": None,
        "--vision-device": None,
        "--vision-max-pixels": None,
        "--vram-budget-gib": None,
    }
    if "vram_reserve_gb" in user_ovr:
        rv = float(user_ovr["vram_reserve_gb"] or 0)
        out_args["--vram-reserve-mib"] = str(int(round(rv * 1024))) if rv > 0 else None
    if "kv_type" in user_ovr:
        kv_ovr = str(user_ovr["kv_type"]).strip().lower()
        st_kv_map = {"f16": "fp16", "q8": "int8"}
        if kv_ovr in st_kv_map:
            out_args["--kv"] = st_kv_map[kv_ovr]
    if _is_qwen4_gguf(target):
        desired = read_desired()
        if desired.get("known") and desired.get("id") == target:
            q4_ctx = int(desired.get("context") or 0)
        else:
            q4_ctx = int(installed_settings(target).get("context") or 0)
        if q4_ctx > QWEN4_TRAINED_CONTEXT:
            scale = q4_ctx / QWEN4_TRAINED_CONTEXT
            out_args["--rope-scaling"] = "yarn"
            out_args["--rope-scale"] = f"{scale:g}"
        else:
            out_args["--rope-scaling"] = None
            out_args["--rope-scale"] = None
    return out_args


def merge_run_config(cfg: dict, keys: dict, args: dict) -> dict:
    """The run config with these keys/flags applied (None removes).

    The strata service command applies the same rules from aiw-runtime.json at
    every container start; keep the two in step.
    """
    new = dict(cfg)
    for key, value in keys.items():
        if value is None:
            new.pop(key, None)
        else:
            new[key] = value
    if (
        "thinking_budget" in keys
        and keys["thinking_budget"] is not None
        and isinstance(new.get("installer"), dict)
    ):
        new["installer"] = {**new["installer"], "thinking_budget_set": True}
    if isinstance(new.get("vision"), dict) and "exe" in new["vision"]:
        vt = max(4096, int(new["vision"].get("max_tokens") or 0))
        new["vision"] = {**new["vision"], "max_tokens": vt}
    if "slot_save_path" not in keys and keys.get("parallel"):
        new.pop("slot_save_path", None)
    for field in ("args", "user_args", "args_written", "args_derived"):
        if field in ("args_written", "args_derived") and not isinstance(new.get(field), list):
            continue
        argv = list(new.get(field) or [])
        for flag, value in args.items():
            while flag in argv:
                i = argv.index(flag)
                has_val = i + 1 < len(argv) and not str(argv[i + 1]).startswith("--")
                del argv[i : i + (2 if has_val else 1)]
            # Managed values belong in args (and existing launch snapshots so
            # Strata's arg_layers does not re-capture them as user_args).
            if value is True and field != "user_args":
                argv.append(flag)
            elif value not in (None, False) and field != "user_args":
                argv += [flag, str(value)]
        # Launch moves unknown/generated flags to user_args and merges them back
        # on every start. Removing a flag only from args therefore does not
        # disable it: shape engines kept receiving the generic cache options.
        if field == "user_args" and not argv:
            new.pop(field, None)
        elif field in new or argv:
            new[field] = argv
    return new


# The 0.2 image has no curl: the hook runs the Terminal's own Python.
STRATA_PYTHON = "/opt/strata/terminal/python/bin/python3"
MAYA_PYTHON = "/opt/maya/.venv/bin/python"
_COMFYUI_FREE = (
    "import sys, urllib.request; urllib.request.urlopen(urllib.request.Request("
    'sys.argv[1], data=b\'{"unload_models": true, "free_memory": true}\', '
    "headers={'Content-Type': 'application/json'}, method='POST'), timeout=20)"
)


def _comfyui_free_command(engine: str = "strata") -> list[str]:
    url = settings.comfyui_url.rstrip("/") + "/free"
    python_bin = MAYA_PYTHON if engine == "maya" else STRATA_PYTHON
    return [python_bin, "-c", _COMFYUI_FREE, url]


def apply_runtime_keys() -> list[str]:
    """Write the residency settings into every installed quant's run config.

    Strata reads them at start, so this runs before each container start or
    restart. Returns the quants whose config changed.
    """
    runtime = read_runtime()
    try:
        _save_runtime(runtime)  # the container re-applies these at every start
    except StrataError as exc:
        logger.warning("strata_runtime_file_unwritable", error=str(exc)[:200])
    changed: list[str] = []
    for model in installed_quants():
        if model not in QUANTS:
            continue  # orphan run configs have no confirmed runtime policy
        path = _config_path(model)
        if not path.is_file():
            continue  # a 0.1 config: the container's setup pass writes the 0.2 one, keys included
        try:
            cfg = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            logger.warning("strata_config_unreadable", path=str(path), error=str(exc)[:200])
            continue
        new = merge_run_config(cfg, _config_keys(runtime, model), _config_args(runtime, model))
        if new != cfg:
            try:
                _atomic_write(path, json.dumps(new, indent=1))
            except StrataError as exc:
                logger.warning("strata_config_unwritable", path=str(path), error=str(exc)[:200])
                continue
            changed.append(model)
        if variant_engine(model) != "maya":
            launch_path = (
                data_dir() / "state" / "strata" / "launch" / f"docker-{_tag(_setup_id(model))}.json"
            )
            try:
                if launch_path.is_file():
                    lcfg = json.loads(launch_path.read_text(encoding="utf-8"))
                    lnew = merge_run_config(
                        lcfg, _config_keys(runtime, model), _config_args(runtime, model)
                    )
                    if lnew != lcfg:
                        _atomic_write(launch_path, json.dumps(lnew, indent=1))
            except (OSError, ValueError, StrataError):
                pass  # launch state is owner-only (0700/0600); container startup cleans it as root
    if changed:
        logger.info("strata_runtime_keys_applied", quants=changed, **runtime)
    invalidate_status_cache()
    return changed


def _atomic_write(path: Path, text: str) -> None:
    """Write via a temp file; a permission problem becomes a readable StrataError.

    The volume is created by the strata container as root, the backend runs as
    appuser: without the group grant in the strata service command this was a
    bare PermissionError — a 500 and "could not save settings" in the panel.
    """
    tmp = path.with_name(f".{path.name}.tmp")
    try:
        tmp.write_text(text, encoding="utf-8")
        tmp.replace(path)
    except PermissionError as exc:
        raise StrataError(
            f"Нет прав на запись в том Strata ({path.parent}). Перезапустите контейнер "
            "strata — он выдаёт бэкенду права на том при старте."
        ) from exc


def _tag(model: str) -> str:
    return model.lower()


def _orphan_installs(known: list[str]) -> list[dict]:
    known_tags = {_tag(QUANTS[model].get("setup_id", model)) for model in known}
    found: dict[str, Path] = {}
    for directory in (data_dir() / INSTALL_DIR, data_dir() / LEGACY_CONFIG_DIR):
        if not directory.is_dir():
            continue
        for path in directory.glob("strata-*.json"):
            match = re.fullmatch(r"strata-([a-z0-9][a-z0-9_.-]{0,127})\.json", path.name)
            if match and match.group(1) not in known_tags:
                found.setdefault(match.group(1), path)
    return [
        {
            "id": f"legacy__{tag}",
            "setup_id": None,
            "family": "legacy",
            "model": tag,
            "label": f"Неизвестная локальная установка: {tag}",
            "origin": "orphan",
            "config_path": str(path),
        }
        for tag, path in sorted(found.items())
    ]


def _recover_backup_configs() -> None:
    """Restore missing variant run configs from `.json.bak` when their model files exist on disk."""
    for model in QUANTS:
        cfg_path = _config_path(model)
        if cfg_path.is_file() or _legacy_config_path(model).is_file():
            continue
        bak = Path(f"{cfg_path}.bak")
        if not bak.is_file() or bak.is_symlink():
            continue
        try:
            raw_text = bak.read_text(encoding="utf-8")
            cfg = json.loads(raw_text)
        except (OSError, ValueError):
            continue
        args = cfg.get("args") if isinstance(cfg, dict) else None
        if not isinstance(cfg, dict) or not cfg.get("exe") or not isinstance(args, list):
            continue
        has_artifact = False
        for idx, arg in enumerate(args):
            if arg in ("--model", "--native", "--pack") and idx + 1 < len(args):
                raw_path = args[idx + 1]
                if isinstance(raw_path, str):
                    mapped = _container_to_backend_path(raw_path)
                    if mapped is not None and mapped.exists():
                        has_artifact = True
                        break
        if not has_artifact:
            continue
        try:
            _atomic_write(cfg_path, raw_text)
            logger.info("strata_config_recovered_from_bak", model=model)
        except StrataError as exc:
            logger.warning(
                "strata_config_recover_from_bak_failed", model=model, error=str(exc)[:200]
            )


def installed_quants() -> list[str]:
    """Known completed setups plus safe synthetic ids for unknown local configs."""
    _recover_backup_configs()
    known = [
        model
        for model in QUANTS
        if (
            seppia_weights_on_disk(model) is not None
            if variant_engine(model) == "seppia"
            else (_config_path(model).is_file() or _legacy_config_path(model).is_file())
        )
    ]
    return [*known, *(item["id"] for item in _orphan_installs(known))]


def _installed_config(model: str) -> dict:
    for path in (_config_path(model), _legacy_config_path(model)):
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
    return {}


def _dir_size_gb(path: Path) -> float | None:
    if not path.is_dir():
        return None
    total = 0
    for root, _dirs, files in os.walk(path):
        for f in files:
            try:
                total += os.path.getsize(os.path.join(root, f))
            except OSError:
                pass
    if total == 0:
        return None
    return round(total / 1e9, 1)


def _installed_referenced_names(installed: Iterable[str] | None = None) -> set[str]:
    """Basenames of files explicitly referenced by any installed run config (+ companions)."""
    names: set[str] = set()
    for qid in installed if installed is not None else installed_quants():
        cfg = _installed_config(qid)
        if not isinstance(cfg, dict):
            continue
        refs: list[str] = []
        for field in ("args", "args_written", "user_args"):
            for item in cfg.get(field) or []:
                if isinstance(item, str) and "/" in item and not item.startswith("-"):
                    refs.append(item)
        vision = cfg.get("vision")
        if isinstance(vision, dict):
            for item in vision.values():
                if isinstance(item, str) and "/" in item:
                    refs.append(item)
        ablate = cfg.get("ablate")
        if isinstance(ablate, dict) and isinstance(ablate.get("file"), str) and ablate["file"]:
            refs.append(ablate["file"])
        for key in (
            "qwen4_mtp",
            "qwen4_loop",
            "ling32_mtp",
            "nemochonk_vision",
            "nemochonk_dmtp5",
            "tokenizer",
            "chat_template",
            "model_path",
            "mmproj_path",
            "drafter_path",
        ):
            val = cfg.get(key)
            if isinstance(val, str) and "/" in val:
                refs.append(val)
        for raw in refs:
            if raw.startswith("/opt/"):
                continue
            base = os.path.basename(raw.rstrip("/"))
            if not base:
                continue
            names.add(base)
            names.add(f"{base}.done")
            names.add(f"{base}.nc_eprof")
            if _SHARD_RE.match(base):
                bp = _container_to_backend_path(raw)
                if bp is not None and bp.parent.is_dir():
                    m = _SHARD_RE.match(base)
                    assert m is not None
                    stem, _idx, total, ext = m.groups()
                    for sib in bp.parent.glob(f"{stem}-*-of-{total}{ext}"):
                        names.add(sib.name)
                        names.add(f"{sib.name}.done")
                        names.add(f"{sib.name}.nc_eprof")
    return names


def _is_shared_qwen4_ple_shard_for_other_variant(
    directory: Path,
    meta: dict,
    filename: str,
    dir_entries: list[tuple[Path, str, int]],
) -> bool:
    """Protect shared Qwen4 PLE shard 2 when another Qwen4 GGUF variant owns it."""
    if meta.get("family") != "qwen4-35b-a3b":
        return False
    if filename.lower() != "qwen4-35b-a3b-ud-q4_k_xl-00002-of-00002.gguf":
        return False
    if any(n.lower() == "qwen4-35b-a3b-ud-q4_k_xl-00001-of-00002.gguf" for _, n, _ in dir_entries):
        return False
    return any(
        "trunk40-ud-" in n.lower()
        or ("-00001-of-00002.gguf" in n.lower() and "ud-q4_k_xl" not in n.lower())
        for _, n, _ in dir_entries
    )


def _shape_variant_files(
    model: str,
    *,
    exclude_installed_refs: bool = False,
    protected_refs: set[str] | None = None,
    dir_files_cache: dict[Path, list[tuple[Path, str, int]]] | None = None,
) -> list[Path]:
    """Variant-owned files in the shared family directory used by shape engines."""
    meta = QUANTS[model]
    marker = meta["model"].lower()
    protected = (
        (protected_refs if protected_refs is not None else _installed_referenced_names())
        if exclude_installed_refs
        else set()
    )
    matched: list[Path] = []
    for base in _all_models_dirs():
        directory = base / meta["family"]
        if not directory.is_dir():
            continue
        entries = _cached_walk_files(directory, dir_files_cache)
        for full, name, _sz in entries:
            low = name.lower()
            if marker not in low and not (
                model == "qwen4-35b-a3b-UD-Q4_K_XL" and low.startswith("trunk40.gguf")
            ):
                continue
            if name in protected:
                continue
            if exclude_installed_refs and _is_shared_qwen4_ple_shard_for_other_variant(
                directory, meta, name, entries
            ):
                continue
            matched.append(full)
    return matched


def _shape_variant_size_gb(
    model: str,
    *,
    exclude_installed_refs: bool = False,
    protected_refs: set[str] | None = None,
    dir_files_cache: dict[Path, list[tuple[Path, str, int]]] | None = None,
) -> float | None:
    """Variant-owned files in the shared family directory used by shape engines."""
    meta = QUANTS[model]
    marker = meta["model"].lower()
    protected = (
        (protected_refs if protected_refs is not None else _installed_referenced_names())
        if exclude_installed_refs
        else set()
    )
    total = 0
    for base in _all_models_dirs():
        directory = base / meta["family"]
        if not directory.is_dir():
            continue
        entries = _cached_walk_files(directory, dir_files_cache)
        for _full, name, sz in entries:
            low = name.lower()
            if marker not in low and not (
                model == "qwen4-35b-a3b-UD-Q4_K_XL" and low.startswith("trunk40.gguf")
            ):
                continue
            if name in protected:
                continue
            if exclude_installed_refs and _is_shared_qwen4_ple_shard_for_other_variant(
                directory, meta, name, entries
            ):
                continue
            total += sz
    if total == 0:
        return None
    return round(total / 1e9, 1)


def _shape_companion_files(
    model: str,
    *,
    dir_files_cache: dict[Path, list[tuple[Path, str, int]]] | None = None,
) -> list[tuple[Path, int]]:
    """Companion files in the shared family dir referenced by ``_installed_config(model)``."""
    cfg = _installed_config(model)
    if not isinstance(cfg, dict) or not cfg:
        return []
    refs: list[str] = []
    for item in cfg.get("args") or []:
        if isinstance(item, str) and "/" in item:
            refs.append(item)
    vision = cfg.get("vision")
    if isinstance(vision, dict):
        for item in vision.values():
            if isinstance(item, str) and item:
                refs.append(item)
    elif isinstance(vision, str) and vision:
        refs.append(vision)
    for key in ("ling32_mtp", "qwen4_mtp", "qwen4_loop"):
        val = cfg.get(key)
        if isinstance(val, str) and val:
            refs.append(val)
    if not refs:
        return []
    meta = QUANTS[model]
    ref_paths: list[Path] = []
    ref_names: set[str] = set()
    for raw in refs:
        raw_clean = raw.strip()
        if not raw_clean or raw_clean.startswith("-"):
            continue
        bp = _container_to_backend_path(raw_clean)
        if bp is not None:
            ref_paths.append(bp.resolve(strict=False))
        elif "/" in raw_clean:
            ref_paths.append(Path(raw_clean).resolve(strict=False))
        base_name = os.path.basename(raw_clean.rstrip("/"))
        if base_name:
            ref_names.add(base_name)
    out: list[tuple[Path, int]] = []
    for base in _all_models_dirs():
        directory = base / meta["family"]
        if not directory.is_dir():
            continue
        for full, name, sz in _cached_walk_files(directory, dir_files_cache):
            full_res = full.resolve(strict=False)
            if name in ref_names or any(
                full_res == rp or full_res.is_relative_to(rp) for rp in ref_paths
            ):
                out.append((full, sz))
    return out


_MAYA_OWN_DIRS: dict[str, tuple[str, ...]] = {
    "deepseek-v4.1-flash-maya-xs": ("DeepSeek-V4.1-Flash-1017-GGUF/Maya-XS",),
    "deepseek-v4.1-flash-maya-s": ("DeepSeek-V4.1-Flash-1017-GGUF/Maya-S",),
    "deepseek-v4.1-flash-maya-m": ("DeepSeek-V4.1-Flash-1017-GGUF/Maya-M",),
    "deepseek-1214-maya-xs": (
        "DeepSeek-V4.1-Flash-1214-Maya-GGUF/Maya-XS",
        "DeepSeek-V4.1-Flash-1214-GGUF/Maya-XS",
    ),
    "deepseek-1214-maya-s": (
        "DeepSeek-V4.1-Flash-1214-Maya-GGUF/Maya-S",
        "DeepSeek-V4.1-Flash-1214-GGUF/Maya-S",
    ),
    "deepseek-1214-maya-m": (
        "DeepSeek-V4.1-Flash-1214-Maya-GGUF/Maya-M",
        "DeepSeek-V4.1-Flash-1214-GGUF/Maya-M",
    ),
    "glm-maya-xs": ("Maya-XS", "GLM-5.3-Flash/Maya-XS"),
    "glm-maya-s24": ("Maya-S24", "GLM-5.3-Flash/Maya-S24"),
    "glm-maya-s": ("Maya-S-v2-IQ2_XXS", "GLM-5.3-Flash/Maya-S-v2-IQ2_XXS"),
    "glm-maya-m": ("Maya-M", "GLM-5.3-Flash/Maya-M"),
    "glm-maya-m-derisked": ("Maya-M-derisked", "GLM-5.3-Flash/Maya-M-derisked"),
    "glm-maya-l": ("Maya-L", "GLM-5.3-Flash/Maya-L"),
    "minimax-maya-xs": ("MiniMax-M3.1-Flash-GGUF/Maya-XS", "MiniMax-M3.1-Flash/Maya-XS"),
    "minimax-maya-s": ("MiniMax-M3.1-Flash-GGUF/Maya-S", "MiniMax-M3.1-Flash/Maya-S"),
    "nemochonk-maya-xs": ("NemoChonk-Nano-95B-A7B-Preview/Maya-XS",),
    "nemochonk-maya-s": ("NemoChonk-Nano-95B-A7B-Preview/Maya-S",),
    "nemochonk-maya-m": ("NemoChonk-Nano-95B-A7B-Preview/Maya-M",),
    "nemochonk-maya-l": ("NemoChonk-Nano-95B-A7B-Preview/Maya-L",),
    "hy4-flash-maya-xs": ("Hy4-Flash/Maya-XS", "Hy4-Flash-GGUF/Maya-XS", "Hy4-Flash-Maya-XS"),
    "hy4-flash-maya-s": ("Hy4-Flash/Maya-S", "Hy4-Flash-GGUF/Maya-S", "Hy4-Flash-Maya-S"),
    "hy4-flash-maya-m": ("Hy4-Flash/Maya-M", "Hy4-Flash-GGUF/Maya-M", "Hy4-Flash-Maya-M"),
    "hy4-flash-maya-l": ("Hy4-Flash/Maya-L", "Hy4-Flash-GGUF/Maya-L", "Hy4-Flash-Maya-L"),
    "inkling-2-mini-maya-l": (
        "Inkling-2-Mini/Maya-L",
        "Inkling-2-Mini-GGUF/Maya-L",
        "Inkling-2-Mini-Maya-L",
    ),
    "cyber-frost": ("CYBER-FROST-3.8-PS", "Qwen3.8-Flash-Next-UD-IQ2_XS/CYBER-FROST-3.8-PS"),
    "qwen-ud-iq2_xs": ("Qwen3.8-Flash-Next-UD-IQ2_XS",),
}
_MAYA_SHARED_DIRS: dict[str, tuple[str, ...]] = {
    "deepseek-v4.1-flash-maya-xs": (
        "DeepSeek-V4.1-Flash-1017-GGUF/Engram-Q6_K",
        "DeepSeek-V4.1-Flash-1017-GGUF/vision",
    ),
    "deepseek-v4.1-flash-maya-s": (
        "DeepSeek-V4.1-Flash-1017-GGUF/Engram-Q6_K",
        "DeepSeek-V4.1-Flash-1017-GGUF/vision",
    ),
}


def _sum_rel_dirs_gb(rel_dirs: tuple[str, ...]) -> float | None:
    total = 0
    for base in _all_models_dirs():
        for rel in rel_dirs:
            d = base / rel
            if not d.is_dir():
                continue
            for root, _dirs, files in os.walk(d):
                for f in files:
                    try:
                        total += os.path.getsize(os.path.join(root, f))
                    except OSError:
                        pass
    if total == 0:
        return None
    return round(total / 1e9, 1)


def _maya_matching_files(rel_dir: str, token: str) -> list[Path]:
    if not token:
        return []
    pat = re.compile(rf"(?:^|[-_.]){re.escape(token.lower())}(?:[-_.]|$)")
    matched: list[Path] = []
    for base in _all_models_dirs():
        d = base / rel_dir
        if not d.is_dir():
            continue
        for root, _dirs, files in os.walk(d):
            for fname in files:
                low = fname.lower()
                if "mmproj" in low:
                    continue
                stem = low
                while True:
                    stripped = (
                        stem.removesuffix(".part").removesuffix(".done").removesuffix(".nc_eprof")
                    )
                    if stripped == stem:
                        break
                    stem = stripped
                if not pat.search(stem):
                    continue
                matched.append(Path(root) / fname)
    return matched


def _maya_matching_files_gb(rel_dir: str, token: str) -> float | None:
    total = 0
    for path in _maya_matching_files(rel_dir, token):
        try:
            total += path.stat().st_size
        except OSError:
            pass
    if total <= 0:
        return None
    return round(total / 1e9, 1)


def _maya_variant_rel_dirs_and_match(model: str) -> tuple[tuple[str, ...], tuple[str, str] | None]:
    meta = QUANTS.get(model) or {}
    fam = str(meta.get("family") or "")
    m = str(meta.get("model") or "")
    rel_list: list[str] = list(_MAYA_OWN_DIRS.get(model, ()))
    match: tuple[str, str] | None = None
    if fam == "maya_nemochonk":
        tier = m.removeprefix("maya-").upper()
        rel_list.append(f"NemoChonk-Nano-95B-A7B-Preview/Maya-{tier}")
    elif fam == "maya_ling":
        tier = m.removeprefix("maya-").upper()
        rel_list.append(f"Ling-3.2-air/Maya-{tier}")
        match = ("Ling-3.2-air", f"maya-{tier.lower()}")
    elif fam == "maya_qwen4":
        if m:
            rel_list.extend((f"Qwen4-35B-A3B/{m}", f"Qwen4-35B-A3B/{m.upper()}"))
            match = ("Qwen4-35B-A3B", m)
    elif fam == "maya_hy4":
        tier = m.removeprefix("maya-").upper()
        rel_list.extend(
            (
                f"Hy4-Flash/Maya-{tier}",
                f"Hy4-Flash-GGUF/Maya-{tier}",
                f"Hy4-Flash-Maya-{tier}",
            )
        )
    elif fam == "deepseek41" and model.startswith("deepseek-1214-"):
        if m.startswith("deepseek-1214-maya-"):
            tier = m.removeprefix("deepseek-1214-maya-").upper()
            rel_list.extend(
                (
                    f"DeepSeek-V4.1-Flash-1214-Maya-GGUF/Maya-{tier}",
                    f"DeepSeek-V4.1-Flash-1214-GGUF/Maya-{tier}",
                )
            )
        else:
            match = ("DeepSeek-V4.1-Flash-1214-GGUF", m.removeprefix("unsloth-"))
    deduped = tuple(dict.fromkeys(r for r in rel_list if r))
    return deduped, match


def _maya_dynamic_size_gb(model: str) -> float | None:
    rel_dirs, match = _maya_variant_rel_dirs_and_match(model)
    own_rel = set(_MAYA_OWN_DIRS.get(model, ()))
    dyn_dirs = tuple(r for r in rel_dirs if r not in own_rel)
    if dyn_dirs:
        sz = _sum_rel_dirs_gb(dyn_dirs)
        if sz is not None:
            return sz
    if match is not None:
        return _maya_matching_files_gb(match[0], match[1])
    return None


def _installed_backend_ref_paths(
    exclude_model: str | None = None,
    *,
    installed: Iterable[str] | None = None,
) -> set[Path]:
    """Resolved backend paths directly referenced by other installed configs.

    Flag-agnostic: scans every storage path in ``args``, ``args_written``,
    ``user_args``, ``vision``, ``ablate``, and known top-level asset keys.
    Excludes ``installer.model_dir`` / ``installer.models_dir`` so a shared
    family directory never falsely protects a sibling tier directory.
    """
    refs: set[Path] = set()
    for other in installed if installed is not None else installed_quants():
        if other == exclude_model:
            continue
        cfg = _installed_config(other)
        if not isinstance(cfg, dict):
            continue
        raw_refs: list[str] = []
        for field in ("args", "args_written", "user_args"):
            for item in cfg.get(field) or []:
                if isinstance(item, str) and "/" in item and not item.startswith("-"):
                    raw_refs.append(item)
        vision = cfg.get("vision")
        if isinstance(vision, dict):
            for item in vision.values():
                if isinstance(item, str) and "/" in item:
                    raw_refs.append(item)
        ablate = cfg.get("ablate")
        if isinstance(ablate, dict) and isinstance(ablate.get("file"), str) and ablate["file"]:
            raw_refs.append(ablate["file"])
        for key in (
            "tokenizer",
            "chat_template",
            "qwen4_mtp",
            "qwen4_loop",
            "ling32_mtp",
            "nemochonk_vision",
            "nemochonk_dmtp5",
        ):
            val = cfg.get(key)
            if isinstance(val, str) and "/" in val:
                raw_refs.append(val)
        for raw in raw_refs:
            if raw.startswith("/opt/"):
                continue
            bp = _container_to_backend_path(raw)
            if bp is None:
                continue
            refs.add(bp.resolve(strict=False))
            if bp.is_file():
                for expanded in _expand_move_sources([bp]):
                    refs.add(expanded.resolve(strict=False))
                    eprof = expanded.with_name(expanded.name + ".nc_eprof")
                    if eprof.exists():
                        refs.add(eprof.resolve(strict=False))
    return refs


def _is_path_protected_by_refs(candidate: Path, protected_refs: set[Path]) -> bool:
    if not protected_refs:
        return False
    res = candidate.resolve(strict=False)
    return any(
        res == ref or ref.is_relative_to(res) or res.is_relative_to(ref) for ref in protected_refs
    )


def _dedup_nested_paths(paths: Iterable[Path]) -> list[Path]:
    seen: set[Path] = set()
    unique: list[Path] = []
    for p in paths:
        res = p.resolve(strict=False)
        if res in seen:
            continue
        seen.add(res)
        unique.append(p)
    unique.sort(key=lambda x: len(x.resolve(strict=False).parts))
    kept: list[Path] = []
    kept_dirs: list[Path] = []
    for p in unique:
        res = p.resolve(strict=False)
        if any(res != d and res.is_relative_to(d) for d in kept_dirs):
            continue
        kept.append(p)
        if p.is_dir():
            kept_dirs.append(res)
    return kept


_MAYA_STOP_TOKENS = frozenset(
    {"project", "maya", "gguf", "official", "strata", "preview", "model", "ai"}
)
_OWN_ARG_FLAGS = frozenset({"--model", "--gguf", "--native", "--pack", "--draft", "--dmtp5"})


def _alnum_tokens(text: str) -> list[str]:
    return [t for t in re.split(r"[^a-z0-9]+", text.lower()) if t]


def _maya_generic_future_dirs(model: str) -> list[Path]:
    """Dynamically locate tier subdirectories for future Maya families not in ``_MAYA_OWN_DIRS``."""
    if variant_engine(model) != "maya":
        return []
    meta = QUANTS.get(model) or {}
    fam_id = str(meta.get("family") or "")
    fam = FAMILIES.get(fam_id) or {}
    model_name = str(meta.get("model") or "").strip().lower()
    if not model_name:
        return []
    tier_names = {model_name}
    if model_name.startswith("maya-"):
        tier_names.add(model_name)
    raw_fam_tokens = _alnum_tokens(fam_id.removeprefix("maya_"))
    fam_tokens = [t for t in raw_fam_tokens if t not in _MAYA_STOP_TOKENS]
    title_tokens = [
        t
        for t in _alnum_tokens(str(meta.get("model_group") or fam.get("title") or ""))
        if t not in _MAYA_STOP_TOKENS
    ]
    key_token_sets: list[set[str]] = []
    if fam_tokens:
        key_token_sets.append(set(fam_tokens))
    if title_tokens and set(title_tokens) != set(fam_tokens):
        key_token_sets.append(set(title_tokens))
    if not key_token_sets:
        return []
    found: list[Path] = []
    for base in _all_models_dirs():
        if not base.is_dir():
            continue
        try:
            top_dirs = [d for d in base.iterdir() if d.is_dir() and not d.is_symlink()]
        except OSError:
            continue
        for top in top_dirs:
            dir_tokens = set(_alnum_tokens(top.name))
            dir_compact = "".join(_alnum_tokens(top.name))
            matched_fam = False
            for kt in key_token_sets:
                if kt.issubset(dir_tokens):
                    matched_fam = True
                    break
                joined = "".join(sorted(kt)) if len(kt) == 1 else "".join(kt)
                if len(joined) >= 4 and joined in dir_compact:
                    matched_fam = True
                    break
            if not matched_fam:
                continue
            try:
                children = [c for c in top.iterdir() if c.is_dir() and not c.is_symlink()]
            except OSError:
                continue
            for child in children:
                if child.name.lower() in tier_names:
                    found.append(child)
    return found


def _variant_config_own_targets(
    cfg: dict,
    protected_refs: set[Path] | None = None,
) -> list[Path]:
    """Derive variant-owned files and dedicated tier subdirs directly from a run config."""
    if not isinstance(cfg, dict) or not cfg:
        return []
    raw_paths: list[Path] = []
    args = cfg.get("args") or []
    for idx, item in enumerate(args):
        if not isinstance(item, str) or idx + 1 >= len(args):
            continue
        if item not in _OWN_ARG_FLAGS:
            continue
        raw = str(args[idx + 1])
        if raw.startswith("/opt/"):
            continue
        bp = _container_to_backend_path(raw)
        if bp is not None and bp.exists():
            raw_paths.append(bp)
    dmtp5 = cfg.get("nemochonk_dmtp5")
    if isinstance(dmtp5, str) and dmtp5 and not dmtp5.startswith("/opt/"):
        bp = _container_to_backend_path(dmtp5)
        if bp is not None and bp.exists():
            raw_paths.append(bp)
    candidates: list[Path] = []
    installer_dir_raw = (
        (cfg.get("installer") or {}).get("model_dir")
        if isinstance(cfg.get("installer"), dict)
        else None
    )
    installer_dir = (
        _container_to_backend_path(installer_dir_raw)
        if isinstance(installer_dir_raw, str) and installer_dir_raw
        else None
    )
    installer_res = installer_dir.resolve(strict=False) if installer_dir is not None else None
    for expanded in _expand_move_sources(raw_paths):
        candidates.append(expanded)
        if expanded.is_file():
            for suffix in (".nc_eprof", ".part"):
                comp = expanded.with_name(expanded.name + suffix)
                if comp.exists():
                    candidates.append(comp)
        if installer_res is not None and expanded.parent.is_dir():
            parent_res = expanded.parent.resolve(strict=False)
            if parent_res != installer_res and parent_res.is_relative_to(installer_res):
                if not _is_path_protected_by_refs(expanded.parent, protected_refs or set()):
                    candidates.append(expanded.parent)
    if protected_refs:
        candidates = [c for c in candidates if not _is_path_protected_by_refs(c, protected_refs)]
    return _dedup_nested_paths(candidates)


def _maya_own_targets(
    model: str,
    cfg: dict | None = None,
    *,
    protected_refs: set[Path] | None = None,
) -> list[Path]:
    """Return variant-owned Maya weight dirs/files, excluding protected sibling refs."""
    rel_dirs, match = _maya_variant_rel_dirs_and_match(model)
    candidates: list[Path] = []
    for base in _all_models_dirs():
        for rel in rel_dirs:
            d = base / rel
            if d.exists():
                candidates.append(d)
    if match is not None:
        candidates.extend(_maya_matching_files(match[0], match[1]))
    if isinstance(cfg, dict) and cfg:
        candidates.extend(_variant_config_own_targets(cfg, protected_refs=protected_refs))
    candidates.extend(_all_variant_model_dirs(model))
    if protected_refs:
        candidates = [c for c in candidates if not _is_path_protected_by_refs(c, protected_refs)]
    return _dedup_nested_paths(candidates)


def _variant_leftover_targets(
    model: str,
    *,
    cfg: dict | None = None,
    protected_refs: set[Path] | None = None,
    protected_names: set[str] | None = None,
    dir_files_cache: dict[Path, list[tuple[Path, str, int]]] | None = None,
) -> list[Path]:
    """Single source of truth for variant-owned leftover/weight targets across all disks."""
    eff_refs = protected_refs if protected_refs is not None else _installed_backend_ref_paths()
    eff_names = protected_names if protected_names is not None else _installed_referenced_names()
    candidates: list[Path] = [
        *_all_variant_pack_dirs(model),
        *_all_variant_model_dirs(model),
    ]
    if isinstance(cfg, dict) and cfg:
        candidates.extend(_variant_config_own_targets(cfg, protected_refs=eff_refs))
    if _runtime_profile(model) in SHAPE_RUNTIME_PROFILES:
        candidates.extend(
            _shape_variant_files(
                model,
                exclude_installed_refs=True,
                protected_refs=eff_names,
                dir_files_cache=dir_files_cache,
            )
        )
    if variant_engine(model) == "maya":
        maya_targets = _maya_own_targets(model, cfg=cfg, protected_refs=eff_refs)
        candidates.extend(maya_targets)
        if not maya_targets:
            candidates.extend(_maya_generic_future_dirs(model))
    mroots = {
        *(d.resolve(strict=False) for d in _all_models_dirs()),
        models_dir().resolve(strict=False),
        (extra_strata_data_dir() / "models").resolve(strict=False),
        (data_dir() / "models").resolve(strict=False),
    }
    filtered = [
        c
        for c in candidates
        if c.exists()
        and c.resolve(strict=False) not in mroots
        and not _is_path_protected_by_refs(c, eff_refs)
    ]
    return _dedup_nested_paths(filtered)


def _prune_empty_model_dirs(paths: Iterable[Path]) -> None:
    roots = {
        *(d.resolve(strict=False) for d in _all_models_dirs()),
        models_dir().resolve(strict=False),
        (extra_strata_data_dir() / "models").resolve(strict=False),
        (data_dir() / "models").resolve(strict=False),
    }
    for path in paths:
        parent = path.parent
        while True:
            pres = parent.resolve(strict=False)
            if pres in roots or not any(pres.is_relative_to(r) for r in roots):
                break
            try:
                parent.rmdir()
            except OSError:
                break
            parent = parent.parent


_prune_empty_maya_dirs = _prune_empty_model_dirs


def _maya_dirs_size_gb(model: str, *, include_shared: bool = True) -> float | None:
    cfg = _installed_config(model)
    if isinstance(cfg, dict) and cfg:
        raw_paths: list[Path] = []
        args = cfg.get("args") or []
        for idx, item in enumerate(args):
            if not isinstance(item, str):
                continue
            if item in ("--gguf", "--model", "--pack", "--mmproj", "--cal-file") and idx + 1 < len(
                args
            ):
                if not include_shared and item in ("--mmproj", "--cal-file"):
                    continue
                bp = _container_to_backend_path(str(args[idx + 1]))
                if bp is not None and bp.exists():
                    raw_paths.append(bp)
        if include_shared:
            tok = cfg.get("tokenizer")
            if isinstance(tok, str):
                bp = _container_to_backend_path(tok)
                if bp is not None and bp.exists():
                    raw_paths.append(bp)
        inst_model_dir = (
            (cfg.get("installer") or {}).get("model_dir")
            if isinstance(cfg.get("installer"), dict)
            else None
        )
        if isinstance(inst_model_dir, str) and inst_model_dir:
            bp = _container_to_backend_path(inst_model_dir)
            if bp is not None and bp.is_dir():
                mroots = {
                    *(d.resolve(strict=False) for d in _all_models_dirs()),
                    models_dir().resolve(strict=False),
                    (extra_strata_data_dir() / "models").resolve(strict=False),
                    (data_dir() / "models").resolve(strict=False),
                }
                if bp.parent.resolve(strict=False) not in mroots:
                    raw_paths.append(bp)
        if raw_paths:
            expanded = _expand_move_sources(raw_paths)
            total_bytes = sum(_tree_bytes(p) for p in expanded)
            if total_bytes > 0:
                return round(total_bytes / 1e9, 1)
    own_rel = _MAYA_OWN_DIRS.get(model)
    if not own_rel:
        dyn = _maya_dynamic_size_gb(model)
        if dyn is not None:
            return dyn
        return _dir_size_gb(_model_dir(model))
    own_gb = _sum_rel_dirs_gb(own_rel)
    if own_gb is None:
        dyn = _maya_dynamic_size_gb(model)
        if dyn is not None:
            own_gb = dyn
    if not include_shared or own_gb is None:
        return own_gb
    shared_gb = _sum_rel_dirs_gb(_MAYA_SHARED_DIRS.get(model, ()))
    return round(own_gb + (shared_gb or 0.0), 1)


def _size_on_disk_gb(
    model: str,
    *,
    include_shared: bool = True,
    exclude_installed_refs: bool = False,
    protected_refs: set[str] | None = None,
    protected_path_refs: set[Path] | None = None,
    dir_files_cache: dict[Path, list[tuple[Path, str, int]]] | None = None,
) -> float | None:
    if not include_shared and exclude_installed_refs:
        targets = _variant_leftover_targets(
            model,
            protected_refs=protected_path_refs,
            protected_names=protected_refs,
            dir_files_cache=dir_files_cache,
        )
        total_bytes = sum(_tree_bytes(t) for t in targets)
        return round(total_bytes / 1e9, 1) if total_bytes > 0 else None
    if variant_engine(model) == "seppia":
        found_sp = seppia_weights_on_disk(model)
        if found_sp and found_sp.get("size_gb"):
            return float(found_sp["size_gb"])
        return None
    if variant_engine(model) == "maya":
        parts = [
            _maya_dirs_size_gb(model, include_shared=include_shared),
            _dir_size_gb(_pack_dir(model)),
        ]
    elif _runtime_profile(model) in SHAPE_RUNTIME_PROFILES:
        matched_files = _shape_variant_files(
            model,
            exclude_installed_refs=exclude_installed_refs,
            protected_refs=protected_refs,
            dir_files_cache=dir_files_cache,
        )
        size_by_path: dict[Path, int] = {}
        for base in _all_models_dirs():
            directory = base / QUANTS[model]["family"]
            if directory.is_dir():
                for full, _name, sz in _cached_walk_files(directory, dir_files_cache):
                    size_by_path[full.resolve(strict=False)] = sz
        seen_paths: set[Path] = set()
        total_bytes = 0
        for p in matched_files:
            rp = p.resolve(strict=False)
            if rp in seen_paths:
                continue
            seen_paths.add(rp)
            sz = size_by_path.get(rp)
            if sz is None:
                try:
                    sz = p.stat().st_size
                except OSError:
                    sz = 0
            total_bytes += sz
        if not exclude_installed_refs and include_shared:
            for p, sz in _shape_companion_files(model, dir_files_cache=dir_files_cache):
                rp = p.resolve(strict=False)
                if rp in seen_paths:
                    continue
                seen_paths.add(rp)
                total_bytes += sz
        shape_gb = round(total_bytes / 1e9, 1) if total_bytes > 0 else None
        parts = [shape_gb, _dir_size_gb(_pack_dir(model))]
    else:
        parts = [_dir_size_gb(_model_dir(model)), _dir_size_gb(_pack_dir(model))]
    found = [p for p in parts if p is not None]
    return round(sum(found), 1) if found else None


_INSTALLER_SPEED_STATE: dict[str, dict[str, float | str | None]] = {}


def installer_progress_metrics(
    size_gb: float | None,
    need_gb: float | None,
    started_at: str | None,
    *,
    sample_key: str | None = None,
) -> dict:
    """Compute progress %, rolling resume-safe speed (MB/s), and ETA (s) for an active download."""
    from datetime import UTC, datetime

    pct: float | None = None
    speed_mb_s: float | None = None
    eta_s: int | None = None
    if size_gb is not None and need_gb and need_gb > 0:
        pct = min(99.0, round((size_gb / need_gb) * 100.0, 1))

    elapsed: float | None = None
    if started_at:
        try:
            iso = started_at.replace("Z", "+00:00")
            # Docker timestamps can have 9 fractional digits; trim to 6 for fromisoformat.
            if "." in iso and "+" in iso:
                head, tz = iso.rsplit("+", 1)
                sec, frac = head.split(".", 1)
                iso = f"{sec}.{frac[:6]}+{tz}"
            elapsed = max(1.0, (datetime.now(UTC) - datetime.fromisoformat(iso)).total_seconds())
        except Exception:  # noqa: BLE001
            elapsed = None

    if sample_key is None:
        if size_gb and size_gb > 0 and elapsed is not None:
            speed_mb_s = round((size_gb * 1000.0) / elapsed, 1)
    elif size_gb is not None and size_gb > 0:
        now = time.monotonic()
        prev = _INSTALLER_SPEED_STATE.get(sample_key)
        if (
            prev is None
            or prev.get("started_at") != started_at
            or size_gb < float(prev.get("last_gb") or 0.0)
        ):
            prev = {
                "started_at": started_at,
                "first_gb": size_gb,
                "first_ts": now,
                "last_gb": size_gb,
                "last_ts": now,
                "ema_mb_s": None,
                "ema_ts": None,
            }
            if sample_key not in _INSTALLER_SPEED_STATE and len(_INSTALLER_SPEED_STATE) >= 16:
                _INSTALLER_SPEED_STATE.pop(next(iter(_INSTALLER_SPEED_STATE)))
            _INSTALLER_SPEED_STATE[sample_key] = prev
        else:
            prev_last_gb = float(prev["last_gb"])
            prev_last_ts = float(prev["last_ts"])
            dt = now - prev_last_ts
            if size_gb > prev_last_gb and dt >= 0.5:
                inst = ((size_gb - prev_last_gb) * 1000.0) / dt
                old_ema = prev.get("ema_mb_s")
                ema = inst if old_ema is None else (0.4 * inst + 0.6 * float(old_ema))
                prev["last_gb"] = size_gb
                prev["last_ts"] = now
                prev["ema_mb_s"] = ema
                prev["ema_ts"] = now

        ema = prev.get("ema_mb_s")
        ema_ts = prev.get("ema_ts")
        first_gb = float(prev["first_gb"])
        first_ts = float(prev["first_ts"])
        if ema is not None and ema_ts is not None and (now - float(ema_ts)) <= 60.0:
            speed_mb_s = round(float(ema), 1)
        elif size_gb > first_gb and (now - first_ts) >= 1.0:
            speed_mb_s = round(((size_gb - first_gb) * 1000.0) / (now - first_ts), 1)
        elif first_gb <= 0.5 and elapsed is not None:
            speed_mb_s = round((size_gb * 1000.0) / elapsed, 1)
        else:
            speed_mb_s = None

    if need_gb and need_gb > (size_gb or 0) and speed_mb_s and speed_mb_s > 0.1:
        eta_s = int(((need_gb - (size_gb or 0)) * 1000.0) / speed_mb_s)
    return {"progress_pct": pct, "speed_mb_s": speed_mb_s, "eta_s": eta_s}


def disk_free_gb(storage: str = "primary") -> float | None:
    from app.ai.storage_disks import disk_free_gb_for

    return disk_free_gb_for("extra" if storage == "extra" else "primary", data_dir())


def ram_total_gb() -> float | None:
    try:
        with open("/proc/meminfo", encoding="ascii") as fh:
            for line in fh:
                if line.startswith("MemTotal:"):
                    return round(int(line.split()[1]) / 1024 / 1024, 1)
    except OSError:
        pass
    return None


# ── Docker ──────────────────────────────────────────────────────────────────


def _docker() -> httpx.AsyncClient:
    return docker_async_client(timeout=30.0, default_sock=_DOCKER_SOCK)


async def _find_container() -> dict | None:
    if not docker_socket_available(_DOCKER_SOCK):
        return None
    filters = json.dumps({"label": [f"com.docker.compose.service={settings.strata_service_name}"]})
    async with _docker() as client:
        r = await client.get("/containers/json", params={"filters": filters, "all": "true"})
        r.raise_for_status()
        rows = [
            row for row in r.json() if not any("-retired-" in n for n in row.get("Names") or [])
        ]
        return rows[0] if rows else None


async def _container_action(action: str, timeout: int = 30) -> None:
    c = await _find_container()
    if not c:
        raise StrataError(NOT_INSTALLED)
    async with _docker() as client:
        r = await client.post(f"/containers/{c['Id']}/{action}", params={"t": str(timeout)})
        if r.status_code not in (204, 304):
            raise StrataError(f"docker {action}: HTTP {r.status_code} {r.text[:200]}")


def _demux_docker_logs(raw: bytes) -> str:
    """Docker's non-TTY log stream: 8-byte frame headers before each chunk."""
    out = bytearray()
    i = 0
    while i + 8 <= len(raw):
        size = struct.unpack(">I", raw[i + 4 : i + 8])[0]
        out += raw[i + 8 : i + 8 + size]
        i += 8 + size
    if i == 0 and raw:  # TTY container: plain stream
        return raw.decode("utf-8", "replace")
    return out.decode("utf-8", "replace")


_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


def _collapse_log_text(text: str, lines: int) -> list[str]:
    """Strip ANSI codes and collapse CR-redrawn progress lines strictly per newline."""
    clean = _ANSI.sub("", text).replace("\r\n", "\n")
    out: list[str] = []
    for raw_line in clean.split("\n"):
        if "\r" in raw_line:
            parts = [p for p in raw_line.split("\r") if p.strip()]
            if not parts:
                continue
            chosen = parts[-1]
            # Guard against truncated mid-write CR tail right after a full progress line.
            if len(parts) >= 2 and len(chosen.strip()) * 2 < len(parts[-2].strip()):
                chosen = parts[-2]
            out.append(chosen)
        elif raw_line.strip():
            out.append(raw_line)
    return out[-lines:] if lines > 0 else out


async def log_tail(lines: int = 60, container_id: str | None = None) -> list[str]:
    """The last log lines of the Strata server (or of ``container_id``)."""
    if container_id is None:
        c = await _find_container()
        if not c:
            return []
        container_id = c["Id"]
    async with _docker() as client:
        r = await client.get(
            f"/containers/{container_id}/logs",
            params={"stdout": "1", "stderr": "1", "tail": str(lines)},
        )
        if r.status_code != 200:
            return []
    return _collapse_log_text(_demux_docker_logs(r.content), lines)


# ── Server ──────────────────────────────────────────────────────────────────


def _base_url() -> str:
    from app.ai.provider_registry import select_instance
    from app.ai.schemas import ProviderKind

    try:
        return select_instance(ProviderKind.STRATA).base_url.rstrip("/").removesuffix("/v1")
    except Exception:  # noqa: BLE001
        return settings.strata_url.rstrip("/")


async def health() -> dict | None:
    """Strata's /health (answered before the API-key gate). None while it is down/loading."""
    try:
        async with httpx.AsyncClient(timeout=3.0) as client:
            r = await client.get(f"{_base_url()}/health")
            if r.status_code == 200:
                return r.json()
    except Exception:  # noqa: BLE001
        return None
    return None


def _summarize_engine_telemetry(status_data: dict | None, metrics_data: dict | None) -> dict | None:
    """Normalize live engine telemetry from /v1/status, /v1/stats, and /metrics into a compact dict."""
    if isinstance(status_data, dict) and status_data.get("service") == "seppia":
        clean = {k: v for k, v in status_data.items() if v is not None}
        return clean or None
    if (status_data or {}).get("service") == "maya" or "maya_version" in (
        (metrics_data or {}).get("engine") or {}
    ):
        eng = (metrics_data or {}).get("engine") or {}
        live = (metrics_data or {}).get("live") or {}
        summary = {
            "service": "maya",
            "engine_kind": eng.get("engine_kind"),
            "backend": eng.get("backend"),
            "kv": eng.get("kv"),
            "gpu_experts": eng.get("expert_slots"),
            "ram_experts": eng.get("ram_slots"),
            "total_experts": eng.get("experts"),
            "vision": eng.get("vision"),
            "state": live.get("state"),
            "uptime_s": (status_data or {}).get("uptime_s"),
            "kv_cap": eng.get("kv_cap"),
        }
        clean = {k: v for k, v in summary.items() if v is not None}
        return clean or None
    return status_data if isinstance(status_data, dict) and status_data else None


async def _probe_engine_telemetry() -> dict | None:
    """Best-effort live telemetry probe from local /v1/status and /metrics (0.6s timeout)."""
    from app.ai.provider_registry import select_instance
    from app.ai.schemas import ProviderKind

    headers: dict[str, str] = {}
    try:
        node = select_instance(ProviderKind.STRATA)
        if node.api_key:
            headers["Authorization"] = f"Bearer {node.api_key}"
    except Exception:  # noqa: BLE001
        pass

    async def _get_json(client: httpx.AsyncClient, path: str) -> dict | None:
        try:
            r = await client.get(f"{_base_url()}{path}", headers=headers)
            if r.status_code == 200:
                data = r.json()
                return data if isinstance(data, dict) else None
        except Exception:  # noqa: BLE001
            return None
        return None

    try:
        async with httpx.AsyncClient(timeout=0.6) as client:
            if gpu_runtime.strata_engine() == "seppia":
                stats_data = await _get_json(client, "/v1/stats")
                if isinstance(stats_data, dict) and stats_data:
                    return _summarize_engine_telemetry(
                        {
                            "service": "seppia",
                            "model": stats_data.get("model_id") or stats_data.get("model"),
                            "kv_used_tokens": stats_data.get("used_ctx_tokens"),
                            "kv_max_tokens": stats_data.get("max_ctx_tokens"),
                            "batch_size": stats_data.get("batch_size_current"),
                            "decode_tok_s": stats_data.get("decode_tok_s"),
                            "prefill_tok_s": stats_data.get("prefill_tok_s"),
                        },
                        None,
                    )
                return None
            status_data, metrics_data = await asyncio.gather(
                _get_json(client, "/v1/status"),
                _get_json(client, "/metrics"),
            )
    except Exception:  # noqa: BLE001
        return None
    return _summarize_engine_telemetry(status_data, metrics_data)


async def busy(*, quiet_s: float = 5.0) -> bool:
    """True while Strata serves a request or finished one less than ``quiet_s`` ago.

    A chat turn leaves short gaps between its model calls while tools run; the
    quiet window keeps background work out of them. Unreadable metrics mean
    "not busy": waiting on a down Strata would only delay the caller's own error.
    """
    import time

    from app.ai.provider_registry import select_instance
    from app.ai.schemas import ProviderKind

    headers: dict[str, str] = {}
    try:
        node = select_instance(ProviderKind.STRATA)
        if node.api_key:
            headers["Authorization"] = f"Bearer {node.api_key}"
    except Exception:  # noqa: BLE001
        pass
    try:
        async with httpx.AsyncClient(timeout=3.0) as client:
            if gpu_runtime.strata_engine() == "seppia":
                r = await client.get(f"{_base_url()}/health", headers=headers)
                if r.status_code == 200:
                    hd = r.json()
                    return bool(int(hd.get("running") or 0) > 0 or int(hd.get("waiting") or 0) > 0)
                return False
            r = await client.get(f"{_base_url()}/metrics", headers=headers)
        r.raise_for_status()
        data = r.json()
    except Exception:  # noqa: BLE001
        return False
    live = data.get("live") or {}
    if any(live.get(key) for key in ("running", "waiting", "admitting", "queued")):
        return True
    # ``time`` is when a request started; it ended ``duration_s`` later.
    last = max(
        (
            float(req.get("time") or 0) + float(req.get("duration_s") or 0)
            for req in data.get("requests") or []
        ),
        default=0.0,
    )
    return time.time() - last < quiet_s


async def ensure_loaded(*, timeout_s: float = 300.0, poll_s: float = 3.0) -> bool:
    """Wait until Strata's model is loaded; start the load when it is unloaded.

    After ``idle_unload_s`` Strata reloads on the next request, which took 86 s
    live (39 GB of experts into RAM) — longer than the 45 s turn router, so the
    chat turn ended with "model unavailable" two seconds before the model was
    ready (2026-10-07). True when loaded; False when it did not come up in time.
    """
    import asyncio
    import time

    h = await health()
    if h is not None and h.get("loaded", True):
        return True
    from app.ai.provider_registry import select_instance
    from app.ai.schemas import ProviderKind

    headers: dict[str, str] = {}
    try:
        node = select_instance(ProviderKind.STRATA)
        if node.api_key:
            headers["Authorization"] = f"Bearer {node.api_key}"
    except Exception:  # noqa: BLE001 — the load request is best effort, health decides
        pass

    async def _load() -> None:
        # Blocks until loaded; 409 means a request is already loading it.
        try:
            async with httpx.AsyncClient(timeout=timeout_s) as client:
                await client.post(f"{_base_url()}/v1/load", headers=headers, json={})
        except Exception as exc:  # noqa: BLE001
            logger.info("strata_load_request_failed", error=str(exc)[:200])

    loader = asyncio.create_task(_load())
    deadline = time.monotonic() + timeout_s
    try:
        while time.monotonic() < deadline:
            h = await health()
            if h is not None and h.get("loaded", True):
                return True
            await asyncio.sleep(poll_s)
        return False
    finally:
        if not loader.done():
            loader.cancel()


def _phase(
    container_state: str | None, h: dict | None, logs: list[str], install_only: bool = False
) -> str:
    if container_state is None:
        return "not_created"
    if container_state != "running":
        return "stopped"
    if install_only:
        return "installing"
    if h is not None:
        # Seppia's /health returns HTTP 200 with {"status": "ok"|"loading"|"draining", "ready": bool}
        # and does not include a "loaded" key.
        if "ready" in h and "loaded" not in h:
            if h.get("ready") is True:
                return "ready"
            if h.get("unloaded") is True or str(h.get("model_state") or "").lower() in (
                "unloaded",
                "sleeping",
            ):
                return "unloaded"
            return "loading"
        is_loaded = bool(h.get("loaded", True)) and not bool(h.get("unloaded", False))
        return "ready" if is_loaded else "unloaded"
    tail = "\n".join(logs[-15:]).lower()
    if "download" in tail or "setting up" in tail or "setup step" in tail or "%|" in tail:
        return "installing"
    return "loading"


_INFLIGHT_STATUS_TASK: asyncio.Task | None = None
_STATUS_CACHE_TTL_S = 2.0
_STATUS_CACHE: dict[str, tuple[float, dict]] = {}
_STATUS_CACHE_GEN = 0


def invalidate_status_cache() -> None:
    """Clear the short-lived in-process status cache after mutating operations."""
    global _STATUS_CACHE_GEN
    _STATUS_CACHE_GEN += 1
    _STATUS_CACHE.clear()


def _collect_disk_and_quants_sync(
    *,
    desired: dict,
    maya_installed: bool,
    seppia_installed: bool = False,
    active_dl_vid: str | None,
    strata_ver: str | None = None,
    maya_ver: str | None = None,
    strata_image_ts: float | None = None,
    maya_image_ts: float | None = None,
) -> tuple[list[str], list[dict], float | None, dict, dict, list[dict]]:
    """Run synchronous disk/catalog scanning off the asyncio event loop."""
    families_dict, quants_dict = _catalog_maps()
    installed = installed_quants()
    installed_set = set(installed)
    orphans = _orphan_installs([vid for vid in installed if vid in quants_dict])
    ram = ram_total_gb()
    runtime = read_runtime()
    active_cfg = _installed_config(desired["id"]) if desired["id"] in installed_set else {}
    protected_refs = _installed_referenced_names(installed)
    protected_path_refs = _installed_backend_ref_paths(installed=installed)
    dir_files_cache: dict[Path, list[tuple[Path, str, int]]] = {}
    vision_by_family = {fid: family_supports_vision(fid) for fid in families_dict}
    file_updates = inspect_installed_file_updates(
        strata_ver=strata_ver,
        maya_ver=maya_ver,
        strata_image_ts=strata_image_ts,
        maya_image_ts=maya_image_ts,
        installed=installed,
        runtime=runtime,
    )

    quants = []
    for vid, meta in quants_dict.items():
        supported = variant_supported(vid)
        eng = variant_engine(vid)
        is_installed = vid in installed_set
        rec_settings = recommended_variant_settings(vid) if supported else None
        plan_ctx = (
            desired["context"]
            if (is_installed and vid == desired["id"])
            else (rec_settings["context"] if rec_settings else desired["context"])
        )
        plan = (
            ram_plan(vid, plan_ctx, reserve_gb=runtime["ram_reserve_gb"], total_gb=ram)
            if supported
            else None
        )
        family = families_dict[meta["family"]]
        available = bool(meta.get("available", True) and family.get("available", True))
        engine_ready = (
            maya_installed if eng == "maya" else seppia_installed if eng == "seppia" else True
        )
        seppia_pure_shared = (
            eng == "seppia"
            and is_installed
            and not _config_path(vid).is_file()
            and bool((seppia_weights_on_disk(vid) or {}).get("shared"))
        )
        eng_missing_msg = (
            "Сначала установите движок Project Maya на вкладке «Движки»"
            if eng == "maya"
            else "Сначала установите движок Seppia на вкладке «Движки»"
        )
        downloadable = (
            bool(meta.get("upstream_present", True)) and supported and available and engine_ready
        )
        size_on_disk = (
            _size_on_disk_gb(
                vid,
                dir_files_cache=dir_files_cache,
            )
            if is_installed
            else _size_on_disk_gb(
                vid,
                include_shared=False,
                exclude_installed_refs=True,
                protected_refs=protected_refs,
                protected_path_refs=protected_path_refs,
                dir_files_cache=dir_files_cache,
            )
        )
        partial_gb = (
            size_on_disk
            if (not is_installed and vid != active_dl_vid and size_on_disk and size_on_disk > 0)
            else None
        )
        label_l = str(meta.get("label") or "").lower()
        fam_vision = vision_by_family.get(meta["family"], True)
        if "text only" in label_l:
            var_vision = False
        elif "reads pictures" in label_l:
            var_vision = True
        else:
            var_vision = fam_vision
        model_group = meta.get("model_group")
        quant_source = meta.get("quant_source")
        if model_group is None or quant_source is None:
            from app.ai.providers.strata_catalog_source import (
                _classify_maya_variant_meta,
                _classify_strata_variant_meta,
            )

            if eng == "maya":
                fb_group, fb_source = _classify_maya_variant_meta(
                    meta["family"],
                    str(meta.get("setup_id") or vid),
                    meta["model"],
                    "",
                    "",
                )
            else:
                fb_group, fb_source = _classify_strata_variant_meta(
                    meta["family"],
                    str(family.get("title") or meta["family"]),
                    meta["model"],
                    str(meta.get("label") or ""),
                    meta.get("format"),
                )
            if model_group is None:
                model_group = fb_group
            if quant_source is None:
                quant_source = fb_source
        quants.append(
            {
                "id": vid,
                "family": meta["family"],
                "engine": eng,
                "model": meta["model"],
                "label": meta["label"],
                "model_group": model_group,
                "quant_source": quant_source,
                "download_gb": meta["download_gb"],
                "disk_need_gb": disk_need_gb(vid) if supported else None,
                "experts_gb": meta.get("experts_gb"),
                "ram_gb": meta["ram_gb"],
                "installed": is_installed,
                "storage_disk": quant_storage_disk(
                    vid,
                    installed_set=installed_set,
                    precomputed_size_gb=size_on_disk,
                    protected_refs=protected_refs,
                    dir_files_cache=dir_files_cache,
                ),
                # Model files + the expert pack built from them.
                "size_on_disk_gb": size_on_disk if is_installed else None,
                "partial_on_disk_gb": partial_gb,
                "supports_vision": var_vision,
                "supports_loop": family_supports_loop(meta["family"]),
                # Below setup's own figure the model runs in the low-RAM mode
                # (slower: the GPU holds the hot experts, the rest is in RAM).
                "low_ram_mode": bool(plan and plan["mode"] in ("resident", "mmap")),
                "ram_mode": plan["mode"] if plan else None,
                "fits_ram": plan["fits"] if plan else None,
                "catalog_key": family["catalog_key"],
                "min_version": meta.get("min_version") or family.get("min_version"),
                "context_choices": list(context_choices(vid)),
                "installed_settings": installed_settings(vid) if is_installed else None,
                "recommended_settings": rec_settings,
                "file_update_available": bool((file_updates.get(vid) or {}).get("update_available"))
                if is_installed
                else False,
                "file_update_reason": (file_updates.get(vid) or {}).get("reason")
                if is_installed
                else None,
                "origin": meta.get("origin", "official"),
                "upstream_present": meta.get("upstream_present", True),
                "supported": supported,
                "unsupported_reason": (
                    None
                    if supported
                    else "Runtime profile этого семейства приложением не подтверждён"
                ),
                "downloadable": downloadable,
                "loadable": is_installed and supported and engine_ready,
                "deletable": is_installed and supported and not seppia_pure_shared,
                "download_blocker": (
                    "Runtime profile не подтверждён"
                    if not supported
                    else "Модель более не публикуется Strata"
                    if not meta.get("upstream_present", True)
                    else eng_missing_msg
                    if not engine_ready
                    else meta.get("unavailable_reason")
                    or family.get("unavailable_reason")
                    or "Strata не разрешает скачивание в этой конфигурации"
                    if not available
                    else None
                ),
                "load_blocker": (
                    "Runtime profile не подтверждён"
                    if not supported
                    else eng_missing_msg
                    if not engine_ready
                    else None
                    if is_installed
                    else "Модель ещё не скачана"
                ),
                "delete_blocker": (
                    "Runtime profile не подтверждён"
                    if not supported
                    else "Использует общие веса установленной модели Strata / Project Maya"
                    if seppia_pure_shared
                    else None
                    if is_installed
                    else "Модель ещё не скачана"
                ),
            }
        )
    for orphan in orphans:
        quants.append(
            {
                **{
                    key: None
                    for key in (
                        "download_gb",
                        "disk_need_gb",
                        "experts_gb",
                        "ram_gb",
                        "catalog_key",
                        "min_version",
                        "installed_settings",
                    )
                },
                **orphan,
                "engine": "strata",
                "installed": True,
                "storage_disk": "primary",
                "size_on_disk_gb": None,
                "partial_on_disk_gb": None,
                "supports_vision": False,
                "low_ram_mode": False,
                "ram_mode": None,
                "fits_ram": None,
                "upstream_present": False,
                "supported": False,
                "unsupported_reason": "Локальная конфигурация отсутствует в каталоге Strata",
                "downloadable": False,
                "loadable": False,
                "deletable": False,
                "download_blocker": "Неизвестная локальная конфигурация",
                "load_blocker": "Неизвестная локальная конфигурация",
                "delete_blocker": "Неизвестные установки приложение не удаляет",
            }
        )
    return installed, orphans, ram, runtime, active_cfg, quants


async def status() -> dict:
    global _INFLIGHT_STATUS_TASK
    import time

    cache_key = str(data_dir())
    now = time.monotonic()
    cached = _STATUS_CACHE.get(cache_key)
    if cached is not None:
        ts, payload = cached
        if now - ts < _STATUS_CACHE_TTL_S:
            return payload

    gen = _STATUS_CACHE_GEN
    task = _INFLIGHT_STATUS_TASK
    if task is not None and not task.done():
        return await asyncio.shield(task)
    task = asyncio.create_task(_compute_status())
    _INFLIGHT_STATUS_TASK = task
    try:
        result = await asyncio.shield(task)
        if _STATUS_CACHE_GEN == gen:
            _STATUS_CACHE[cache_key] = (time.monotonic(), result)
        return result
    finally:
        if _INFLIGHT_STATUS_TASK is task:
            _INFLIGHT_STATUS_TASK = None


def _parse_loading_info(logs: list[str], active_engine: str) -> dict:
    """Extract stage label and optional loading percentage from recent container logs."""
    tail = "\n".join(logs[-15:]).lower()
    stage_label = "Загрузка весов в VRAM/ОЗУ…"
    progress_pct: float | None = None

    layer_matches = list(re.finditer(r"(\d+)\s*/\s*(\d+)\s*layers?", tail))
    if layer_matches:
        m = layer_matches[-1]
        done, total = int(m.group(1)), int(m.group(2))
        if total > 0:
            progress_pct = round(min(100.0, (done / total) * 100.0), 1)
    else:
        pct_matches = list(re.finditer(r"loading[^\n%]{0,40}(\d+(?:\.\d+)?)%", tail))
        if pct_matches:
            progress_pct = round(min(100.0, float(pct_matches[-1].group(1))), 1)

    if any(
        tok in tail
        for tok in ("listening", "uvicorn running", "server ready", "http server", "ready to serve")
    ):
        stage_label = "Запуск HTTP API…"
    elif "speed calibration" in tail:
        stage_label = "Калибровка скорости драфтера (первый запуск)…"
    elif "engram" in tail and "sha256" in tail:
        stage_label = "Проверка таблиц Engram (SHA-256)…"
    elif "reading the model's weights" in tail:
        stage_label = "Загрузка весов в VRAM/ОЗУ…"
    elif any(tok in tail for tok in ("kv cache", "warming up", "warmup", "allocat")):
        stage_label = "Подготовка KV-кэша и буферов…"
    elif any(tok in tail for tok in ("vision", "mmproj", "projector", "clip")):
        stage_label = "Инициализация vision-модуля…"

    return {"stage_label": stage_label, "progress_pct": progress_pct, "engine": active_engine}


async def _compute_status() -> dict:
    from app.ai.providers import maya_lifecycle, seppia_lifecycle, strata_lifecycle
    from app.ai.providers.strata_catalog_store import catalog_status

    desired = read_desired()
    active_engine = desired["engine"]

    container_coro = (
        maya_lifecycle.find_container()
        if active_engine == "maya"
        else seppia_lifecycle.find_container()
        if active_engine == "seppia"
        else _find_container()
    )
    container_res, server_res, maya_res, seppia_res, installer_res = await asyncio.gather(
        container_coro,
        strata_lifecycle.update_info(),
        maya_lifecycle.update_info(),
        seppia_lifecycle.update_info(),
        strata_lifecycle.installer_status(),
        return_exceptions=True,
    )

    container = None if isinstance(container_res, BaseException) else container_res
    docker_error = str(container_res)[:200] if isinstance(container_res, BaseException) else None
    server = (
        {"error": str(server_res)[:200]} if isinstance(server_res, BaseException) else server_res
    )
    maya_server = (
        {"installed": False, "error": str(maya_res)[:200]}
        if isinstance(maya_res, BaseException)
        else maya_res
    )
    seppia_server = (
        {"installed": False, "error": str(seppia_res)[:200]}
        if isinstance(seppia_res, BaseException)
        else seppia_res
    )
    if isinstance(installer_res, BaseException):
        installer = {"stage": "failed", "variant": None, "log_tail": [str(installer_res)[:200]]}
    else:
        installer = installer_res
    if installer is None or (
        isinstance(installer, dict) and installer.get("stage") != "downloading"
    ):
        for eng_name, lc_mod in (("maya", maya_lifecycle), ("seppia", seppia_lifecycle)):
            try:
                eng_installer = await lc_mod.installer_status()
            except Exception as exc:  # noqa: BLE001
                eng_installer = {
                    "stage": "failed",
                    "variant": None,
                    "engine": eng_name,
                    "log_tail": [str(exc)[:200]],
                }
            if installer is None or (
                isinstance(eng_installer, dict) and eng_installer.get("stage") == "downloading"
            ):
                installer = eng_installer
                if isinstance(installer, dict) and installer.get("stage") == "downloading":
                    break

    state = container.get("State") if container else None
    h = await health() if state == "running" and not desired["install_only"] else None
    if (
        active_engine == "seppia"
        and isinstance(h, dict)
        and "ready" in h
        and h.get("ready") is False
    ):
        try:
            async with httpx.AsyncClient(timeout=1.0) as client:
                mr = await client.get(f"{_base_url()}/v1/models")
                if mr.status_code == 200:
                    mdata = (mr.json() or {}).get("data") or []
                    if mdata and isinstance(mdata[0], dict) and mdata[0].get("state"):
                        h = {**h, "model_state": mdata[0]["state"]}
        except Exception:  # noqa: BLE001
            pass
    logs: list[str] = []
    # Running but not answering yet (setup, load) — or stopped while the GPU is
    # Strata's: the tail says why (live: "not enough VRAM for 2 slots").
    crashed = state not in (None, "running") and gpu_runtime.current_owner() == gpu_runtime.STRATA
    if (state == "running" and h is None) or crashed:
        try:
            logs = await log_tail(40, container["Id"] if container else None)
        except Exception:  # noqa: BLE001
            logs = []

    maya_installed = bool(maya_server.get("installed"))
    seppia_installed = bool(seppia_server.get("installed"))
    active_dl_vid = (
        installer.get("variant")
        if isinstance(installer, dict) and installer.get("stage") in ("starting", "downloading")
        else None
    )
    phase = _phase(state, h, logs, desired["install_only"])
    disk_task = asyncio.to_thread(
        _collect_disk_and_quants_sync,
        desired=desired,
        maya_installed=maya_installed,
        seppia_installed=seppia_installed,
        active_dl_vid=active_dl_vid,
        strata_ver=(server.get("version") or (server.get("current") or {}).get("version")),
        maya_ver=(maya_server.get("version") or (maya_server.get("current") or {}).get("version")),
        strata_image_ts=_parse_iso_ts((server.get("current") or {}).get("created")),
        maya_image_ts=_parse_iso_ts((maya_server.get("current") or {}).get("created")),
    )
    if phase == "ready":
        (
            (installed, orphans, ram, runtime, active_cfg, quants),
            engine_telemetry,
        ) = await asyncio.gather(disk_task, _probe_engine_telemetry())
    else:
        installed, orphans, ram, runtime, active_cfg, quants = await disk_task
        engine_telemetry = None
    owner = gpu_runtime.current_owner()
    catalog = catalog_status()
    current_image = (server.get("current") or {}).get("image_id")
    maya_image = (maya_server.get("current") or {}).get("image_id")
    source_rev = str(catalog.get("source_revision") or "")
    catalog["stale"] = bool(
        catalog.get("last_error")
        or (
            current_image
            and (catalog.get("source") == "bundled" or current_image not in source_rev)
        )
        or (maya_image and (catalog.get("source") == "bundled" or maya_image not in source_rev))
    )
    served_name_now = (
        str((h or {}).get("model") or (h or {}).get("loaded_model") or "").strip().lower()
    )
    expected_served = {served_name(desired["id"]).lower()} if desired["known"] else set()
    if desired["known"]:
        expected_served.add(f"{served_name(desired['id'])}-{desired['model']}".lower())
        expected_served.add(_setup_id(desired["id"]).lower())
        cfg_model_name = str(active_cfg.get("model_name") or "").strip().lower()
        if cfg_model_name:
            expected_served.add(cfg_model_name)
    is_loaded_now = bool(
        h
        and (
            h.get("ready") is True
            if ("ready" in h and "loaded" not in h)
            else (h.get("loaded", True) and not h.get("unloaded", False))
        )
    )
    active_variant_id = (
        desired["id"]
        if desired["known"] and is_loaded_now and served_name_now in expected_served
        else None
    )
    desired_plan = (
        ram_plan(
            desired["id"], desired["context"], reserve_gb=runtime["ram_reserve_gb"], total_gb=ram
        )
        if desired["known"] and variant_supported(desired["id"])
        else None
    )
    runtime_view = dict(runtime)
    if desired["known"]:
        runtime_view["parallel"] = _parallel_for(desired["id"], runtime)
    runtime_view["loop_file_present"] = loop_file_present()
    runtime_view["loop_active"] = bool(
        runtime.get("qwen4_loop") and desired["known"] and loop_configured(desired["id"])
    )
    contexts = context_choices(desired["id"]) if desired["known"] else CONTEXTS
    parallels = (
        (1,)
        if desired["known"] and desired.get("loop")
        else (parallel_choices(desired["id"]) if desired["known"] else PARALLEL_CHOICES)
    )
    cache_choices = (
        []
        if desired["known"] and not _supports_generic_strata_cache(desired["id"])
        else list(CONVERSATION_CACHE_CHOICES)
    )
    loading_info = _parse_loading_info(logs, active_engine) if phase == "loading" else None
    return {
        "owner": owner,
        "active_engine": active_engine,
        "server": server,
        "maya_server": maya_server,
        "seppia_server": seppia_server,
        "installer": installer,
        "container": state,
        "docker_error": docker_error,
        "phase": phase,
        "loading_info": loading_info,
        # The GPU is Strata's but its container is down (crash, host reboot):
        # nothing serves the moved slots until the operator switches back.
        "down_while_owner": owner == gpu_runtime.STRATA and state != "running",
        "health": h,
        "engine_telemetry": engine_telemetry,
        "desired": desired,
        "installed": installed,
        "installed_context": active_cfg.get("context") or active_cfg.get("max_context"),
        "quants": quants,
        "contexts": list(contexts),
        "disk_free_gb": disk_free_gb(),
        "storage_disks": _list_strata_storage_disks(),
        "ram_total_gb": ram,
        "log_tail": logs[-12:],
        "runtime": runtime_view,
        "families": [
            {
                "family": k,
                "title": v["title"],
                "about": v["about"],
                "catalog_key": v["catalog_key"],
                "engine": v.get("engine", "strata"),
                "supports_vision": family_supports_vision(k),
                "supports_loop": family_supports_loop(k),
            }
            for k, v in FAMILIES.items()
        ],
        "served_catalog_key": catalog_key(desired["id"]) if desired["known"] else None,
        "active_variant_id": active_variant_id,
        "catalog": catalog,
        "ram_plan": desired_plan,
        "reserve_choices": list(RESERVE_CHOICES),
        "idle_choices": list(IDLE_CHOICES),
        "parallel_choices": list(parallels),
        "conversation_cache_choices": cache_choices,
        "external_url": settings.strata_public_url or None,
        "switch_revision": _get_switch_revision() or ("tasks" if get_switch_tasks() else None),
        "bulk_update": bulk_update_status(),
    }


# ── GPU switch ──────────────────────────────────────────────────────────────


def _get_switch_revision() -> str | None:
    try:
        from app.utils.redis_client import get_sync_redis

        raw = get_sync_redis().get(_SWITCH_REVISION_KEY)
        return (raw.decode() if isinstance(raw, bytes) else raw) or None
    except Exception:  # noqa: BLE001
        return None


def set_switch_revision(revision_id: str | None) -> None:
    from app.utils.redis_client import get_sync_redis

    r = get_sync_redis()
    if revision_id:
        r.set(_SWITCH_REVISION_KEY, revision_id)
    else:
        r.delete(_SWITCH_REVISION_KEY)
    invalidate_status_cache()


def disk_need_gb(model: str) -> float:
    """Download + what setup builds next to it.

    "pack": the expert pack (~experts_gb) + MTP/encoder — measured on IQ3_S:
    79 GB of model files, a 49 GB pack, 6.5 GB of MTP. "budget": the GGUF is
    read in place, + MTP/encoder. "own" (Qwen3.6): the file + its encoder.
    """
    meta = QUANTS[model]
    profile = _runtime_profile(model)
    kind = FAMILIES[meta["family"]]["kind"]
    if kind in ("maya", "seppia"):
        return round(meta["download_gb"], 1)
    if profile in SHAPE_RUNTIME_PROFILES:
        # MCP download_gb already includes the native build/GGUF, drafter and
        # vision; GGUF shape builds (e.g. Qwen4 Unsloth) also need prepare_gb.
        return round(meta["download_gb"] + (meta.get("prepare_gb") or 0), 1)
    if profile == "nvfp4_pack":
        # NVFP4 and NVFP4-NVIDIA are ready packs. QAD additionally needs the
        # official prepare workspace, but not a second experts_gb pack.
        return round(meta["download_gb"] + (meta.get("prepare_gb") or 0) + 1.0, 1)
    if kind == "own":
        return round(meta["download_gb"] + 1.0, 1)
    if kind == "budget":
        return round(meta["download_gb"] + EXTRA_DOWNLOAD_GB, 1)
    return round(meta["download_gb"] + (meta["experts_gb"] or 0) + EXTRA_DOWNLOAD_GB, 1)


_SWITCH_TASKS_KEY = "strata:switch_tasks"


def get_switch_tasks() -> dict[str, list[str]]:
    """Original chains of the slot-less tasks the last switch moved to Strata."""
    try:
        from app.utils.redis_client import get_sync_redis

        raw = get_sync_redis().get(_SWITCH_TASKS_KEY)
        value = json.loads(raw) if raw else {}
        return value if isinstance(value, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def set_switch_tasks(chains: dict[str, list[str]]) -> None:
    from app.utils.redis_client import get_sync_redis

    r = get_sync_redis()
    if chains:
        r.set(_SWITCH_TASKS_KEY, json.dumps(chains))
    else:
        r.delete(_SWITCH_TASKS_KEY)
    invalidate_status_cache()


def _list_strata_storage_disks() -> list[dict]:
    from app.ai.storage_disks import list_storage_disks

    return list_storage_disks(data_dir())


def check_quant_fits_disk(model: str, *, storage: str = "primary") -> None:
    if model in installed_quants():
        return
    if storage == "extra":
        from app.ai.storage_disks import require_extra_disk

        try:
            require_extra_disk(data_dir())
        except ValueError as exc:
            raise StrataError(str(exc)) from exc
    need = disk_need_gb(model)
    free = disk_free_gb() if storage == "primary" else disk_free_gb(storage)
    disk_name = "дополнительном диске" if storage == "extra" else "основном диске"
    if free is not None and free < need + 20:
        raise StrataError(
            f"Мало места на {disk_name} для {model}: нужно ~{need:.0f} ГБ (+20 ГБ запаса), свободно {free:.0f} ГБ"
        )


async def start_strata() -> list[str]:
    """Give the GPU to Strata, Project Maya, or Seppia: block GPU-Ollama, unload its models, start the active engine."""
    from app.ai.providers import maya_lifecycle, seppia_lifecycle, strata_lifecycle

    desired = read_desired()
    if not desired["known"] or not desired["valid"]:
        raise StrataError(
            f"В {ENV_FILE_NAME} сохранена неизвестная модель {desired['family']}/{desired['model']}. "
            "Выберите известную модель явно; автоматическая подмена запрещена."
        )
    eng = desired["engine"]
    downloading = (
        await maya_lifecycle.installer_variant()
        if eng == "maya"
        else await seppia_lifecycle.installer_variant()
        if eng == "seppia"
        else await strata_lifecycle.installer_variant()
    )
    if downloading == desired["id"]:
        raise StrataError(
            f"{desired['id']} ещё скачивается. Дождитесь окончания — иначе сервер начнёт "
            "качать те же файлы вторым потоком."
        )
    check_quant_fits_disk(desired["id"])
    container = (
        await maya_lifecycle.find_container()
        if eng == "maya"
        else await seppia_lifecycle.find_container()
        if eng == "seppia"
        else await _find_container()
    )
    if container is None:
        raise StrataError(
            maya_lifecycle.NOT_INSTALLED
            if eng == "maya"
            else seppia_lifecycle.NOT_INSTALLED
            if eng == "seppia"
            else NOT_INSTALLED
        )
    if eng == "seppia":
        ensure_seppia_config(desired["id"], context=desired["context"], vision=desired["vision"])
    if desired["install_only"]:
        if container.get("State") == "running":
            raise StrataError(
                "Идёт скачивание модели. Дождитесь окончания (или остановите его) и переключите снова."
            )
        write_desired(
            family=desired["family"],
            model=desired["model"],
            context=desired["context"],
            vision=desired["vision"],
            reinstall=desired["reinstall_pending"],
        )
    previous = gpu_runtime.current_owner()
    gpu_runtime.set_owner(gpu_runtime.STRATA)
    try:
        from app.ai.gpu_manager import unload_all_ollama_models

        unloaded = await unload_all_ollama_models(exclude_pinned=False)
        apply_runtime_keys()
        _publish_served(desired["id"])
        # Ensure peer engines are stopped before starting the active one (shared GPU + port 8090).
        if eng == "maya":
            sc = await _find_container()
            if sc and sc.get("State") == "running":
                await _container_action("stop", timeout=60)
            await seppia_lifecycle.stop_server()
            await maya_lifecycle.start_server()
        elif eng == "seppia":
            sc = await _find_container()
            if sc and sc.get("State") == "running":
                await _container_action("stop", timeout=60)
            await maya_lifecycle.stop_server()
            await seppia_lifecycle.start_server()
        else:
            await maya_lifecycle.stop_server()
            await seppia_lifecycle.stop_server()
            await strata_lifecycle.start_server()
    except Exception:
        gpu_runtime.set_owner(previous or gpu_runtime.OLLAMA)
        invalidate_status_cache()
        raise
    invalidate_status_cache()
    logger.info("strata_started", model=desired["id"], engine=eng, ollama_unloaded=unloaded)
    return unloaded


NOT_INSTALLED = (
    "Strata не установлена: контейнера нет. Установите её кнопкой «Установить Strata» "
    "в «Модели → Провайдеры»."
)


def _cleanup_orphaned_family_files(
    model: str,
    *,
    active_download: str | None = None,
    cfg: dict | None = None,
    extra_family_dirs: Iterable[Path] = (),
    protected_refs: set[Path] | None = None,
    protected_names: set[str] | None = None,
) -> float:
    """Remove leftover shared family files when no variant of the family remains."""
    fam = (QUANTS.get(model) or {}).get("family")
    if not fam:
        return 0.0
    eff_refs = protected_refs if protected_refs is not None else _installed_backend_ref_paths()
    eff_names = protected_names if protected_names is not None else _installed_referenced_names()
    for other in installed_quants():
        if (QUANTS.get(other) or {}).get("family") == fam:
            return 0.0
    if active_download and (QUANTS.get(active_download) or {}).get("family") == fam:
        return 0.0
    for other, qmeta in QUANTS.items():
        if other == model or qmeta.get("family") != fam:
            continue
        if _variant_leftover_targets(other, protected_refs=eff_refs, protected_names=eff_names):
            return 0.0
    mroots = {
        *(p.resolve(strict=False) for p in _all_models_dirs()),
        models_dir().resolve(strict=False),
        (extra_strata_data_dir() / "models").resolve(strict=False),
        (data_dir() / "models").resolve(strict=False),
    }
    candidates: list[Path] = [base / fam for base in _all_models_dirs()]
    candidates.extend(extra_family_dirs)
    candidates.extend(_all_variant_model_dirs(model))
    candidates.extend(_all_variant_pack_dirs(model))
    if isinstance(cfg, dict) and cfg:
        vision_refs: list[str] = []
        vis_obj = cfg.get("vision")
        if isinstance(vis_obj, dict) and isinstance(vis_obj.get("mmproj"), str):
            vision_refs.append(vis_obj["mmproj"])
        if isinstance(cfg.get("nemochonk_vision"), str):
            vision_refs.append(cfg["nemochonk_vision"])
        args = cfg.get("args") or []
        for idx, item in enumerate(args):
            if item == "--mmproj" and idx + 1 < len(args) and isinstance(args[idx + 1], str):
                vision_refs.append(args[idx + 1])
        vision_paths: list[Path] = []
        for raw in vision_refs:
            if not raw or raw.startswith("/opt/"):
                continue
            bp = _container_to_backend_path(raw)
            if bp is not None and bp.exists():
                vision_paths.append(bp)
        for expanded in _expand_move_sources(vision_paths):
            candidates.append(expanded)
            if expanded.is_file():
                for suffix in (".part", ".part.chunks"):
                    comp = expanded.with_name(expanded.name + suffix)
                    if comp.exists():
                        candidates.append(comp)
    seen: set[Path] = set()
    extra_freed = 0.0
    for target in candidates:
        if not target.exists() or target.is_symlink():
            continue
        resolved = target.resolve(strict=False)
        if resolved in seen or resolved in mroots or not _is_safe_storage_path(target):
            continue
        if _is_path_protected_by_refs(target, eff_refs):
            continue
        seen.add(resolved)
        sz = round(_tree_bytes(target) / 1e9, 1)
        try:
            if target.is_dir():
                shutil.rmtree(target)
            else:
                target.unlink()
            extra_freed += sz
        except OSError as exc:
            logger.warning(
                "strata_orphan_family_cleanup_failed",
                model=model,
                path=str(target),
                error=str(exc)[:200],
            )
    return round(extra_freed, 1)


def _unlink_backup_configs(model: str) -> None:
    """Remove backup/prev/start-script artifacts on explicit delete or partial cleanup."""
    candidates: list[Path] = []
    for cfg_p in (_config_path(model), _legacy_config_path(model)):
        candidates.extend(
            (
                Path(f"{cfg_p}.bak"),
                Path(f"{cfg_p}.prev"),
                cfg_p.with_name(f"{cfg_p.stem}.shared-settings.json"),
                cfg_p.with_name(f"run-{cfg_p.stem}.sh"),
            )
        )
        if cfg_p.parent.is_dir():
            candidates.extend(cfg_p.parent.glob(f"{glob.escape(cfg_p.name)}.bak-*"))
    tags = {_tag(model), _tag(_setup_id(model))}
    for t in tags:
        candidates.append(data_dir() / INSTALL_DIR / f"run-{t}.sh")
        try:
            preset = data_dir() / "config" / "strata" / "launch-presets" / f"docker-{t}.json"
            if preset.exists():
                candidates.append(preset)
        except OSError:
            pass
        for state_dir, pattern in (
            (data_dir() / "state" / "strata" / "launch", f"docker-{glob.escape(t)}.*"),
            (data_dir() / "state" / "strata" / "runtime", f"launch-docker-{glob.escape(t)}*"),
        ):
            try:
                if state_dir.is_dir():
                    candidates.extend(state_dir.glob(pattern))
            except OSError:
                pass
    for path in candidates:
        try:
            if path.exists() and _is_safe_storage_path(path):
                path.unlink(missing_ok=True)
        except OSError:
            pass


async def delete_quant(model: str) -> float:
    """Remove one quant's files from the volume; returns the GB freed."""
    from app.ai.providers import maya_lifecycle, seppia_lifecycle, strata_lifecycle

    if model not in QUANTS:
        raise StrataError(f"Неизвестное квантование: {model}")
    if not variant_supported(model):
        raise StrataError(f"Runtime profile {model} не подтверждён — удаление запрещено")
    desired = read_desired()
    if model == desired["id"]:
        raise StrataError(f"{model} выбрана для запуска. Сначала загрузите другую модель.")
    eng = variant_engine(model)
    running_dl = (
        await maya_lifecycle.installer_variant()
        if eng == "maya"
        else await seppia_lifecycle.installer_variant()
        if eng == "seppia"
        else await strata_lifecycle.installer_variant()
    )
    if running_dl == model:
        raise StrataError(f"{model} сейчас скачивается. Остановите скачивание, затем удаляйте.")
    cfg = _installed_config(model)
    protected_refs = _installed_backend_ref_paths(exclude_model=model)
    if eng == "seppia":
        cfg_path = _config_path(model)
        found = seppia_weights_on_disk(model)
        if not cfg_path.is_file() and found and found.get("shared"):
            raise StrataError(
                f"{model} использует общие веса установленной модели Strata / Project Maya — "
                "удалите основную модель или сначала создайте конфигурацию Seppia."
            )
        if not cfg_path.is_file() and not found:
            raise StrataError(f"{model} не скачана — удалять нечего")
        freed_bytes = 0
        # Only delete weight files that are NOT shared/referenced by any other installed variant.
        if found and not found.get("shared"):
            for bp in found.get("backend_paths") or []:
                if (
                    bp.exists()
                    and _is_safe_storage_path(bp)
                    and not _is_path_protected_by_refs(bp, protected_refs)
                ):
                    freed_bytes += _tree_bytes(bp)
                    if bp.is_dir():
                        shutil.rmtree(bp)
                    else:
                        bp.unlink(missing_ok=True)
            _prune_empty_model_dirs(found.get("backend_paths") or [])
        if cfg_path.exists():
            cfg_path.unlink(missing_ok=True)
        _unlink_backup_configs(model)
        invalidate_status_cache()
        freed = round(freed_bytes / 1e9, 1)
        logger.info("seppia_quant_deleted", model=model, freed_gb=freed)
        return freed
    installer_model_dir = (
        (cfg.get("installer") or {}).get("model_dir") if isinstance(cfg, dict) else None
    )
    installer_family_dir = (
        _container_to_backend_path(installer_model_dir)
        if isinstance(installer_model_dir, str) and installer_model_dir
        else None
    )
    if eng == "maya":
        cfg_path = _config_path(model)
        weight_targets = _variant_leftover_targets(model, cfg=cfg, protected_refs=protected_refs)
        extra_fam_dirs: list[Path] = []
        if installer_family_dir is not None and installer_family_dir.exists():
            extra_fam_dirs.append(installer_family_dir)
        for wt in weight_targets:
            if wt.parent.is_dir():
                extra_fam_dirs.append(wt.parent)
        # Include shared family dir only when no other variant of the family remains.
        other_installed = any(
            other != model and (QUANTS.get(other) or {}).get("family") == QUANTS[model]["family"]
            for other in installed_quants()
        )
        all_targets = list(weight_targets)
        if (
            installer_family_dir is not None
            and installer_family_dir.exists()
            and not other_installed
            and not _is_path_protected_by_refs(installer_family_dir, protected_refs)
            and not any(
                other != model
                and (QUANTS.get(other) or {}).get("family") == QUANTS[model]["family"]
                and _variant_leftover_targets(other, protected_refs=protected_refs)
                for other in QUANTS
            )
        ):
            all_targets.append(installer_family_dir)
        existing_weights = _dedup_nested_paths([t for t in all_targets if t.exists()])
        if not existing_weights and not cfg_path.exists():
            raise StrataError(f"{model} не скачана — удалять нечего")
        for target in (*existing_weights, *([cfg_path] if cfg_path.exists() else [])):
            if not _is_safe_storage_path(target):
                raise StrataError(f"Небезопасный путь установки {model}: {target.name}")
        freed_bytes = sum(_tree_bytes(t) for t in existing_weights)
        freed = (
            round(freed_bytes / 1e9, 1)
            if freed_bytes > 0
            else (_size_on_disk_gb(model, include_shared=False) or 0.0)
        )
        try:
            # Remove weights/packs BEFORE removing config so a PermissionError never
            # strips the config and creates an unremovable ghost entry.
            for target in existing_weights:
                if target.is_dir():
                    shutil.rmtree(target)
                elif target.exists():
                    target.unlink()
            if cfg_path.exists():
                cfg_path.unlink(missing_ok=True)
            _unlink_backup_configs(model)
            _prune_empty_model_dirs(existing_weights)
            # Final sweep ensures zero leftover files remain from this variant.
            post_refs = _installed_backend_ref_paths(exclude_model=None)
            post_names = _installed_referenced_names()
            for leftover in _variant_leftover_targets(
                model, cfg=cfg, protected_refs=post_refs, protected_names=post_names
            ):
                if _is_safe_storage_path(leftover):
                    if leftover.is_dir():
                        shutil.rmtree(leftover, ignore_errors=True)
                    else:
                        leftover.unlink(missing_ok=True)
            _prune_empty_model_dirs(existing_weights)
        except PermissionError as exc:
            raise StrataError(f"Нет прав на удаление файлов {model} в томе Strata.") from exc
        invalidate_status_cache()
        logger.info("maya_quant_deleted", model=model, freed_gb=freed)
        return freed
    current = await strata_lifecycle.server_version()
    has_official_cfg = _config_path(model).is_file()
    if has_official_cfg and strata_lifecycle.version_tuple((current or {}).get("version")) >= (
        0,
        2,
    ):
        from app.ai.providers.strata_catalog_source import (
            StrataCatalogSourceError,
            remove_official_variant,
        )

        result: dict | None = None
        try:
            result = await remove_official_variant(dict(QUANTS[model]))
        except StrataCatalogSourceError as exc:
            if "no installed model" in str(exc).lower() and not _config_path(model).is_file():
                result = None
            else:
                raise StrataError(str(exc)) from exc
        if result is not None:
            legacy_cfg = _legacy_config_path(model)
            if legacy_cfg.exists() and _is_safe_storage_path(legacy_cfg):
                try:
                    legacy_cfg.unlink(missing_ok=True)
                except OSError:
                    pass
            _unlink_backup_configs(model)
            extra_freed = 0.0
            if model not in installed_quants() and running_dl != model:
                post_refs = _installed_backend_ref_paths(exclude_model=None)
                post_names = _installed_referenced_names()
                leftovers = _variant_leftover_targets(
                    model, cfg=cfg, protected_refs=post_refs, protected_names=post_names
                )
                for leftover in leftovers:
                    if not _is_safe_storage_path(leftover):
                        continue
                    extra_freed += _tree_bytes(leftover) / 1e9
                    try:
                        if leftover.is_dir():
                            shutil.rmtree(leftover)
                        else:
                            leftover.unlink(missing_ok=True)
                    except OSError as exc:
                        logger.warning(
                            "strata_post_delete_sweep_failed",
                            model=model,
                            path=str(leftover),
                            error=str(exc)[:200],
                        )
                _prune_empty_model_dirs(leftovers)
                extra_freed = round(
                    extra_freed
                    + _cleanup_orphaned_family_files(
                        model,
                        active_download=running_dl,
                        cfg=cfg,
                        extra_family_dirs=(
                            (installer_family_dir,) if installer_family_dir is not None else ()
                        ),
                        protected_refs=post_refs,
                        protected_names=post_names,
                    ),
                    1,
                )
            freed = round(
                float((result.get("plan") or {}).get("gb") or result.get("freed_gb") or 0.0)
                + extra_freed,
                1,
            )
            logger.info(
                "strata_quant_deleted_official",
                model=model,
                freed_gb=freed,
                extra_freed_gb=extra_freed,
            )
            invalidate_status_cache()
            return float(freed)

    # Legacy 0.1 images, legacy-only /data/config configs, or stopped 0.2 containers.
    # Remove weights/packs before config so PermissionError never creates a ghost.
    weight_targets = _dedup_nested_paths(
        [
            t
            for t in (
                *_all_variant_model_dirs(model),
                *_all_variant_pack_dirs(model),
                *_variant_leftover_targets(model, cfg=cfg, protected_refs=protected_refs),
            )
            if t.exists()
        ]
    )
    cfg_targets = list(
        dict.fromkeys(
            p
            for p in (
                _config_path(model),
                _legacy_config_path(model),
                data_dir() / INSTALL_DIR / f"run-{_tag(model)}.sh",
                data_dir() / INSTALL_DIR / f"run-{_tag(_setup_id(model))}.sh",
            )
            if p.exists()
        )
    )
    if not weight_targets and not cfg_targets:
        raise StrataError(f"{model} не скачана — удалять нечего")
    for target in (*weight_targets, *cfg_targets):
        if not _is_safe_storage_path(target):
            raise StrataError(f"Небезопасный путь установки {model}: {target.name}")
    freed_bytes = sum(_tree_bytes(t) for t in weight_targets)
    freed = round(freed_bytes / 1e9, 1) if freed_bytes > 0 else (_size_on_disk_gb(model) or 0.0)
    try:
        for target in weight_targets:
            if target.is_dir():
                shutil.rmtree(target)
            elif target.exists():
                target.unlink()
        for target in cfg_targets:
            if target.exists():
                target.unlink(missing_ok=True)
        _unlink_backup_configs(model)
        _prune_empty_model_dirs(weight_targets)
        if model not in installed_quants() and running_dl != model:
            post_refs = _installed_backend_ref_paths(exclude_model=None)
            post_names = _installed_referenced_names()
            extra_freed = _cleanup_orphaned_family_files(
                model,
                active_download=running_dl,
                cfg=cfg,
                extra_family_dirs=(
                    (installer_family_dir,) if installer_family_dir is not None else ()
                ),
                protected_refs=post_refs,
                protected_names=post_names,
            )
            freed = round(freed + extra_freed, 1)
    except PermissionError as exc:
        raise StrataError(
            f"Нет прав на удаление файлов {model} в томе Strata. Перезапустите контейнер "
            "strata — он выдаёт бэкенду права на том при старте."
        ) from exc
    logger.info("strata_quant_deleted", model=model, freed_gb=freed)
    invalidate_status_cache()
    return freed


async def cleanup_partial(model: str) -> float:
    """Remove leftover/interrupted files for a variant that has no run config."""
    from app.ai.providers import maya_lifecycle, strata_lifecycle

    if model not in QUANTS:
        raise StrataError(f"Неизвестное квантование: {model}")
    if model in installed_quants():
        raise StrataError(f"{model} установлена полностью — используйте обычное удаление")
    if model in (
        await strata_lifecycle.installer_variant(),
        await maya_lifecycle.installer_variant(),
    ):
        raise StrataError(f"{model} сейчас скачивается. Сначала остановите скачивание.")
    install_env = data_dir() / INSTALL_ENV_FILE_NAME
    protected_refs = _installed_backend_ref_paths(exclude_model=None)
    protected_names = _installed_referenced_names()
    targets = _variant_leftover_targets(
        model, protected_refs=protected_refs, protected_names=protected_names
    )
    if not targets:
        raise StrataError(f"Остаточных файлов {model} на диске не найдено")
    for target in targets:
        if not _is_safe_storage_path(target):
            raise StrataError(f"Небезопасный путь {model}: {target.name}")
    mroots = {
        *(p.resolve(strict=False) for p in _all_models_dirs()),
        models_dir().resolve(strict=False),
        (extra_strata_data_dir() / "models").resolve(strict=False),
        (data_dir() / "models").resolve(strict=False),
    }
    candidate_family_dirs: list[Path] = []
    for target in targets:
        parent = target.parent
        pres = parent.resolve(strict=False)
        if pres not in mroots and any(pres.is_relative_to(r) for r in mroots):
            candidate_family_dirs.append(parent)
    freed = round(sum(_tree_bytes(t) for t in targets) / 1e9, 1)
    try:
        for target in targets:
            if target.is_dir():
                shutil.rmtree(target)
            elif target.exists():
                target.unlink()
        _prune_empty_model_dirs(targets)
        _unlink_backup_configs(model)
        extra_freed = _cleanup_orphaned_family_files(
            model,
            extra_family_dirs=candidate_family_dirs,
            protected_refs=protected_refs,
            protected_names=protected_names,
        )
        freed = round(freed + extra_freed, 1)
        if install_env.is_file() and _read_env_file(install_env).get("SETUP_ID") == _setup_id(
            model
        ):
            install_env.unlink(missing_ok=True)
    except PermissionError as exc:
        raise StrataError(f"Нет прав на очистку остатков {model} в томе Strata.") from exc
    event = "maya_partial_cleaned" if variant_engine(model) == "maya" else "strata_partial_cleaned"
    logger.info(event, model=model, freed_gb=freed)
    invalidate_status_cache()
    return freed


async def install_strata(
    vid: str | None = None,
    *,
    context: int | None = None,
    vision: bool | None = None,
    loop: bool | None = None,
    storage: str = "primary",
) -> str:
    """Download and set up a variant without serving it, beside a running server."""
    from app.ai.providers import maya_lifecycle, seppia_lifecycle, strata_lifecycle

    if storage not in ("primary", "extra"):
        raise StrataError(f"Неизвестный диск хранения: {storage}")
    desired = read_desired()
    vid = vid or desired["id"]
    if vid not in QUANTS:
        raise StrataError(f"Неизвестное квантование: {vid}")
    if not variant_supported(vid):
        raise StrataError(f"Runtime profile {vid} не подтверждён — скачивание запрещено")
    if not QUANTS[vid].get("upstream_present", True):
        raise StrataError(f"{vid} более не публикуется — повторное скачивание недоступно")
    family = FAMILIES[QUANTS[vid]["family"]]
    if not QUANTS[vid].get("available", True) or not family.get("available", True):
        reason = QUANTS[vid].get("unavailable_reason") or family.get("unavailable_reason")
        raise StrataError(reason or f"{vid} недоступна в текущей конфигурации")
    if vid in installed_quants():
        raise StrataError(f"{vid} уже скачана")
    running = (
        (await strata_lifecycle.installer_variant())
        or (await maya_lifecycle.installer_variant())
        or (await seppia_lifecycle.installer_variant())
    )
    if running:
        raise StrataError(f"Уже скачивается {running}. Дождитесь окончания или остановите его.")
    check_quant_fits_disk(vid, storage=storage)
    eng = variant_engine(vid)
    rec_settings = recommended_variant_settings(vid)
    context = rec_settings["context"] if context is None else context
    vision = rec_settings["vision"] if vision is None else vision
    if loop is None and family_supports_loop(QUANTS[vid]["family"]):
        loop = rec_settings["loop"]
    choices = context_choices(vid)
    if context not in choices:
        context = max((choice for choice in choices if choice <= context), default=choices[0])
    if eng == "maya":
        maya_c = await maya_lifecycle.find_container()
        if maya_c is None:
            raise StrataError(maya_lifecycle.NOT_INSTALLED)
        if not family_supports_vision(QUANTS[vid]["family"]):
            vision = False
        env_file = write_install_env(vid, context, vision, storage=storage, loop=loop)
        await maya_lifecycle.run_installer(vid, env_file)
        invalidate_status_cache()
        logger.info(
            "maya_install_started", model=vid, storage=storage, context=context, vision=vision
        )
        return vid
    if eng == "seppia":
        seppia_c = await seppia_lifecycle.find_container()
        if seppia_c is None:
            raise StrataError(seppia_lifecycle.NOT_INSTALLED)
        if not family_supports_vision(QUANTS[vid]["family"]):
            vision = False
        env_file = write_install_env(vid, context, vision, storage=storage, loop=loop)
        await seppia_lifecycle.run_installer(vid, env_file)
        invalidate_status_cache()
        logger.info(
            "seppia_install_started", model=vid, storage=storage, context=context, vision=vision
        )
        return vid
    container = await _find_container()
    current = await strata_lifecycle.server_version(container) if container else None
    check_version(vid, (current or {}).get("version"))
    if container and container.get("State") == "running" and vid == desired["id"]:
        raise StrataError(
            f"Strata запущена с {vid} и скачивает её сама. Дождитесь, пока она загрузится."
        )
    rec = recommended_context(vid)
    if rec and context > rec:
        context = rec
    check_vram_fit(vid, context, vision=vision)
    from app.ai.providers.strata_catalog_source import (
        StrataCatalogSourceError,
        validate_install_plan,
    )

    try:
        await validate_install_plan(dict(QUANTS[vid]))
    except StrataCatalogSourceError as exc:
        raise StrataError(str(exc)) from exc
    env_file = write_install_env(vid, context, vision, storage=storage, loop=loop)
    await strata_lifecycle.run_installer(vid, env_file)
    invalidate_status_cache()
    logger.info("strata_install_started", model=vid, storage=storage)
    return vid


async def update_installed_strata(vid: str) -> str:
    """Refresh model and MTP draft-layer files for an already installed variant."""
    from app.ai.providers import maya_lifecycle, seppia_lifecycle, strata_lifecycle

    if vid not in QUANTS:
        raise StrataError(f"Неизвестное квантование: {vid}")
    if not variant_supported(vid):
        raise StrataError(f"Runtime profile {vid} не подтверждён — обновление запрещено")
    if vid not in installed_quants():
        raise StrataError(f"{vid} не установлена — сначала скачайте её из каталога")
    running = (
        (await strata_lifecycle.installer_variant())
        or (await maya_lifecycle.installer_variant())
        or (await seppia_lifecycle.installer_variant())
    )
    if running:
        raise StrataError(f"Уже скачивается {running}. Дождитесь окончания или остановите его.")
    desired = read_desired()
    rec = installed_settings(vid)
    choices = context_choices(vid)
    context = rec.get("context")
    if context not in choices:
        fallback_ctx = desired["context"]
        context = (
            fallback_ctx
            if fallback_ctx in choices
            else max((c for c in choices if c <= fallback_ctx), default=choices[0])
        )
    vision = desired["vision"] if rec.get("vision") is None else bool(rec["vision"])
    fam_id = QUANTS[vid]["family"]
    if family_supports_loop(fam_id):
        loop = bool(desired.get("loop")) if rec.get("loop") is None else bool(rec["loop"])
    else:
        loop = None
    storage = quant_storage_disk(vid) or "primary"
    eng = variant_engine(vid)
    if eng == "maya":
        if not family_supports_vision(fam_id):
            vision = False
        elif not vision:
            raw_cfg = _installed_config(vid)
            raw_args = [str(a) for a in (raw_cfg.get("args") or [])]
            if not _config_explicit_vision_off(raw_cfg, raw_args):
                vision = True
    env_file = write_install_env(
        vid, context, vision, storage=storage, loop=loop, refresh_files=True
    )
    if eng == "maya":
        await maya_lifecycle.run_installer(vid, env_file)
    elif eng == "seppia":
        await seppia_lifecycle.run_installer(vid, env_file)
    else:
        await strata_lifecycle.run_installer(vid, env_file)
    invalidate_status_cache()
    logger.info("strata_model_update_started", model=vid, storage=storage, engine=eng)
    return vid


# ── Automated maintenance, file-update detection & bulk update queue ────────

_UPDATE_ALL_QUEUE_KEY = "strata:update_all_queue"
_UPDATE_ALL_STATE_KEY = "strata:update_all_state"
_UPDATE_ALL_CANCEL_KEY = "strata:update_all_cancel"


def _parse_iso_ts(raw: str | int | float | None) -> float | None:
    if raw is None:
        return None
    if isinstance(raw, (int, float)):
        return float(raw) if raw > 0 else None
    text = str(raw).strip()
    if not text:
        return None
    try:
        from datetime import datetime

        return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def current_engine_revision(
    vid: str,
    *,
    strata_ver: str | None = None,
    maya_ver: str | None = None,
    seppia_ver: str | None = None,
) -> str:
    eng = variant_engine(vid)
    if eng == "maya":
        return f"maya:{maya_ver or 'unknown'}"
    if eng == "seppia":
        return f"seppia:{seppia_ver or 'unknown'}"
    return f"strata:{strata_ver or 'unknown'}"


def mark_model_files_refreshed(vid: str, revision: str | None = None) -> None:
    """Persist the engine revision against which ``vid``'s auxiliary files were refreshed."""
    runtime = read_runtime()
    rev_map = dict(runtime.get("model_refreshed_revision") or {})
    rev_map[vid] = revision or current_engine_revision(vid)
    runtime["model_refreshed_revision"] = rev_map
    try:
        _save_runtime(runtime)
    except StrataError as exc:
        logger.warning("strata_mark_refreshed_failed", model=vid, error=str(exc)[:200])
    invalidate_status_cache()


def inspect_installed_file_updates(
    *,
    strata_ver: str | None = None,
    maya_ver: str | None = None,
    strata_image_ts: float | None = None,
    maya_image_ts: float | None = None,
    installed: Iterable[str] | None = None,
    runtime: dict | None = None,
) -> dict[str, dict]:
    """Detect installed models needing auxiliary file refresh (zero network)."""
    rt = runtime if runtime is not None else read_runtime()
    rev_map = (
        rt.get("model_refreshed_revision")
        if isinstance(rt.get("model_refreshed_revision"), dict)
        else {}
    )
    overrides_map = (
        rt.get("variant_overrides") if isinstance(rt.get("variant_overrides"), dict) else {}
    )
    out: dict[str, dict] = {}
    for vid in installed if installed is not None else installed_quants():
        if vid not in QUANTS:
            continue
        cfg = _installed_config(vid)
        cfg_path = _config_path(vid)
        if not cfg_path.is_file():
            cfg_path = _legacy_config_path(vid)
        profile = _runtime_profile(vid)
        eng = variant_engine(vid)
        user_ovr = overrides_map.get(vid) if isinstance(overrides_map.get(vid), dict) else {}
        reason: str | None = None

        # 1. Missing requested auxiliary files.
        if profile == "nemochonk_shape" and str(user_ovr.get("drafting") or "").lower() == "mtp":
            if _nemochonk_dmtp5_container_path(vid) is None:
                reason = "Нужно скачать драфтер DMTP-5 (1 ГБ)"
        if (
            reason is None
            and profile == "qwen4_shape"
            and bool(rt.get("qwen4_loop"))
            and not loop_file_present()
        ):
            reason = "Нужно скачать адаптер Loop (~147 МБ)"
        if reason is None and cfg:
            str_args = [str(a) for a in (cfg.get("args") or [])]
            if _config_has_vision(cfg, str_args):
                vis_refs: list[str] = []
                vis_obj = cfg.get("vision")
                if isinstance(vis_obj, dict) and isinstance(vis_obj.get("mmproj"), str):
                    vis_refs.append(vis_obj["mmproj"])
                if isinstance(cfg.get("nemochonk_vision"), str):
                    vis_refs.append(cfg["nemochonk_vision"])
                mmproj_arg = _parse_arg_value(str_args, "--mmproj")
                if mmproj_arg:
                    vis_refs.append(mmproj_arg)
                for ref in vis_refs:
                    bp = _container_to_backend_path(ref)
                    if bp is not None and not bp.exists():
                        reason = "Отсутствует файл Vision (mmproj)"
                        break

        # 2. Engine image strictly newer than config mtime (+5m grace) and not yet refreshed.
        if reason is None:
            ver = maya_ver if eng == "maya" else strata_ver
            img_ts = maya_image_ts if eng == "maya" else strata_image_ts
            cur_rev = current_engine_revision(vid, strata_ver=strata_ver, maya_ver=maya_ver)
            if ver and img_ts and rev_map.get(vid) != cur_rev and cfg_path.is_file():
                try:
                    mtime = cfg_path.stat().st_mtime
                    if img_ts > mtime + 300:
                        reason = (
                            "Обновился движок — рекомендуется обновить вспомогательные файлы "
                            "(драфтер, Vision, шаблон чата)"
                        )
                except OSError:
                    pass

        out[vid] = {"update_available": bool(reason), "reason": reason}
    return out


def cleanup_stale_orphan_backups() -> int:
    """Remove stale .bak/.bak-*/.prev config files for models that are no longer installed."""
    installed_tags = {_tag(_setup_id(v)) for v in installed_quants()}
    installed_tags.update(_tag(v) for v in installed_quants())
    removed = 0
    scan_dirs = [
        (data_dir() / INSTALL_DIR, "strata-"),
        (data_dir() / LEGACY_CONFIG_DIR, "strata-"),
        (data_dir() / MAYA_CONFIG_DIR, "maya-"),
    ]
    for directory, prefix in scan_dirs:
        if not directory.is_dir():
            continue
        for entry in directory.iterdir():
            if not entry.is_file() or entry.is_symlink():
                continue
            name = entry.name
            if not name.startswith(prefix):
                continue
            if ".json.bak" not in name and not name.endswith(".json.prev"):
                continue
            base_json = name.split(".json", 1)[0]
            tag = base_json.removeprefix(prefix)
            if tag in installed_tags:
                continue
            if _is_safe_storage_path(entry):
                try:
                    entry.unlink(missing_ok=True)
                    removed += 1
                except OSError:
                    pass
    if removed:
        logger.info("strata_stale_backups_cleaned", removed=removed)
    return removed


def bulk_update_status() -> dict | None:
    try:
        from app.utils.redis_client import get_sync_redis

        raw = get_sync_redis().get(_UPDATE_ALL_STATE_KEY)
        if not raw:
            return None
        data = json.loads(raw.decode() if isinstance(raw, bytes) else raw)
        return data if isinstance(data, dict) else None
    except Exception:  # noqa: BLE001
        return None


def _save_bulk_update_state(state: dict | None) -> None:
    try:
        from app.utils.redis_client import get_sync_redis

        r = get_sync_redis()
        if state is None:
            r.delete(_UPDATE_ALL_STATE_KEY)
        else:
            r.set(_UPDATE_ALL_STATE_KEY, json.dumps(state, ensure_ascii=False), ex=86400)
    except Exception:  # noqa: BLE001
        pass


async def start_update_all_models(*, only_outdated: bool = False) -> dict:
    """Enqueue installed variants for sequential background file refresh."""
    from app.ai.providers import maya_lifecycle, strata_lifecycle
    from app.utils.redis_client import get_sync_redis

    running = (await strata_lifecycle.installer_variant()) or (
        await maya_lifecycle.installer_variant()
    )
    if running:
        raise StrataError(f"Уже скачивается {running}. Дождитесь окончания или остановите его.")
    cur_state = bulk_update_status()
    if cur_state and cur_state.get("running"):
        raise StrataError("Очередь обновления файлов моделей уже выполняется.")

    installed = [v for v in installed_quants() if v in QUANTS and variant_supported(v)]
    if only_outdated:
        s_ver_info = await strata_lifecycle.server_version()
        m_ver_info = await maya_lifecycle.server_version()
        updates = inspect_installed_file_updates(
            strata_ver=(s_ver_info or {}).get("version"),
            maya_ver=(m_ver_info or {}).get("version"),
            strata_image_ts=_parse_iso_ts((s_ver_info or {}).get("created")),
            maya_image_ts=_parse_iso_ts((m_ver_info or {}).get("created")),
            installed=installed,
        )
        targets = [v for v in installed if (updates.get(v) or {}).get("update_available")]
    else:
        targets = installed
    if not targets:
        raise StrataError("Нет моделей, требующих обновления файлов.")

    r = get_sync_redis()
    r.delete(_UPDATE_ALL_CANCEL_KEY)
    r.delete(_UPDATE_ALL_QUEUE_KEY)
    r.rpush(_UPDATE_ALL_QUEUE_KEY, *targets)
    state = {
        "running": True,
        "current": None,
        "total": len(targets),
        "completed": [],
        "failed": [],
        "remaining": targets,
    }
    _save_bulk_update_state(state)
    from app.tasks.strata_maintenance import run_update_all_queue

    run_update_all_queue.delay()
    invalidate_status_cache()
    return state


async def cancel_update_all_models() -> dict:
    """Cancel the running bulk model-file update queue and stop the active installer."""
    from app.ai.providers import maya_lifecycle, strata_lifecycle
    from app.utils.redis_client import get_sync_redis

    r = get_sync_redis()
    r.set(_UPDATE_ALL_CANCEL_KEY, "1", ex=3600)
    r.delete(_UPDATE_ALL_QUEUE_KEY)
    try:
        await strata_lifecycle.stop_installer()
    except Exception:  # noqa: BLE001
        pass
    try:
        await maya_lifecycle.stop_installer()
    except Exception:  # noqa: BLE001
        pass
    cur = bulk_update_status() or {
        "running": False,
        "current": None,
        "total": 0,
        "completed": [],
        "failed": [],
        "remaining": [],
    }
    cur["running"] = False
    cur["current"] = None
    cur["remaining"] = []
    _save_bulk_update_state(cur)
    invalidate_status_cache()
    return cur


# ── Move installed quant between primary and extra disks ────────────────────

_MOVE_DISK_LOCK_KEY = "strata:move_disk_lock"
_MOVE_DISK_ASYNC_LOCK = None
_SHARD_RE = re.compile(r"^(.*)-(\d{5})-of-(\d{5})(\.gguf)$", re.IGNORECASE)


def _container_to_backend_path(raw: str) -> Path | None:
    """Map a Strata/Maya container path onto the backend's mounted filesystem."""
    if raw.startswith(CONTAINER_PRIMARY_STRATA_DATA + "/"):
        rel = raw.removeprefix(CONTAINER_PRIMARY_STRATA_DATA + "/")
        return data_dir() / STRATA_DATA / rel
    if raw.startswith(CONTAINER_PRIMARY_MAYA_PACKS + "/"):
        rel = raw.removeprefix(CONTAINER_PRIMARY_MAYA_PACKS + "/")
        return data_dir() / MAYA_PACKS_DIR / rel
    for legacy_sub in ("models", "packs", "mtp"):
        prefix = f"/data/{legacy_sub}/"
        if raw.startswith(prefix):
            rel = raw.removeprefix(prefix)
            new_p = data_dir() / STRATA_DATA / legacy_sub / rel
            if new_p.exists() or (data_dir() / STRATA_DATA / legacy_sub).is_dir():
                return new_p
            return data_dir() / legacy_sub / rel
    extra_base = str(extra_root()).rstrip("/")
    if raw.startswith(extra_base + "/"):
        return Path(raw)
    if raw.startswith("/mnt/scratch-nvme/strata/"):
        rel = raw.removeprefix("/mnt/scratch-nvme/strata/")
        return extra_root() / rel
    return None


def _rewrite_strings(obj, replacements: list[tuple[str, str]]):
    if isinstance(obj, str):
        for old, new in replacements:
            if obj == old or obj.startswith(old + "/"):
                return new + obj[len(old) :]
        return obj
    if isinstance(obj, list):
        return [_rewrite_strings(item, replacements) for item in obj]
    if isinstance(obj, dict):
        return {k: _rewrite_strings(v, replacements) for k, v in obj.items()}
    return obj


def _expand_move_sources(paths: list[Path]) -> list[Path]:
    """Expand multi-part GGUF shards and .done companion markers; drop paths inside selected dirs."""
    expanded: set[Path] = set()
    for p in paths:
        if not p.exists():
            continue
        expanded.add(p)
        if p.is_file():
            done = p.with_name(p.name + ".done")
            if done.exists():
                expanded.add(done)
            m = _SHARD_RE.match(p.name)
            if m and p.parent.is_dir():
                stem, _idx, total, ext = m.groups()
                for sib in p.parent.glob(f"{stem}-*-of-{total}{ext}"):
                    expanded.add(sib)
                    sib_done = sib.with_name(sib.name + ".done")
                    if sib_done.exists():
                        expanded.add(sib_done)
    dirs = [p for p in expanded if p.is_dir()]
    final: list[Path] = []
    for p in sorted(expanded, key=lambda x: len(x.parts)):
        if any(p != d and p.is_relative_to(d) for d in dirs):
            continue
        final.append(p)
    return final


def _tree_bytes(path: Path) -> int:
    if path.is_file():
        try:
            return path.stat().st_size
        except OSError:
            return 0
    if not path.is_dir():
        return 0
    total = 0
    for root, _dirs, files in os.walk(path):
        for f in files:
            try:
                total += os.path.getsize(os.path.join(root, f))
            except OSError:
                pass
    return total


def _sync_move_quant_files(
    model: str,
    target_disk: str,
    cfg: dict,
    cfg_path: Path,
    other_refs: set[Path],
) -> dict:
    src_strata_c = (
        CONTAINER_PRIMARY_STRATA_DATA if target_disk == "extra" else str(extra_strata_data_dir())
    )
    dst_strata_c = (
        str(extra_strata_data_dir()) if target_disk == "extra" else CONTAINER_PRIMARY_STRATA_DATA
    )
    src_maya_c = (
        CONTAINER_PRIMARY_MAYA_PACKS
        if target_disk == "extra"
        else str(extra_root() / MAYA_PACKS_DIR)
    )
    dst_maya_c = (
        str(extra_root() / MAYA_PACKS_DIR)
        if target_disk == "extra"
        else CONTAINER_PRIMARY_MAYA_PACKS
    )
    src_strata_fs = data_dir() / STRATA_DATA if target_disk == "extra" else extra_strata_data_dir()
    dst_strata_fs = extra_strata_data_dir() if target_disk == "extra" else data_dir() / STRATA_DATA
    src_maya_fs = (
        data_dir() / MAYA_PACKS_DIR if target_disk == "extra" else extra_root() / MAYA_PACKS_DIR
    )
    dst_maya_fs = (
        extra_root() / MAYA_PACKS_DIR if target_disk == "extra" else data_dir() / MAYA_PACKS_DIR
    )

    raw_paths: list[Path] = []
    for s in _iter_strings(cfg):
        if s.startswith(src_strata_c + "/") or s.startswith(src_maya_c + "/"):
            bp = _container_to_backend_path(s)
            if bp is not None:
                raw_paths.append(bp)
    # Include Maya pack dir if present on source disk
    if variant_engine(model) == "maya":
        pdir = src_maya_fs / _tag(_setup_id(model))
        if pdir.exists():
            raw_paths.append(pdir)
    sources = _expand_move_sources(raw_paths)
    if not sources:
        raise StrataError(f"Не найдены файлы модели {model} на исходном диске")

    pairs: list[tuple[Path, Path]] = []
    bytes_to_copy = 0
    bytes_total = 0
    for src in sources:
        if not _is_safe_storage_path(src):
            raise StrataError(f"Небезопасный путь при переносе {model}: {src.name}")
        if src.is_relative_to(src_strata_fs):
            dst = dst_strata_fs / src.relative_to(src_strata_fs)
        elif src.is_relative_to(src_maya_fs):
            dst = dst_maya_fs / src.relative_to(src_maya_fs)
        else:
            continue
        sz = _tree_bytes(src)
        bytes_total += sz
        if not (dst.exists() and _tree_bytes(dst) == sz):
            bytes_to_copy += sz
        pairs.append((src, dst))

    dst_strata_fs.mkdir(parents=True, exist_ok=True)
    if variant_engine(model) == "maya":
        dst_maya_fs.mkdir(parents=True, exist_ok=True)
    free_bytes = shutil.disk_usage(dst_strata_fs).free
    headroom = 2 * 1024**3
    if free_bytes < bytes_to_copy + headroom:
        raise StrataError(
            f"Недостаточно места на целевом диске для переноса {model}: "
            f"нужно ~{(bytes_to_copy + headroom) / 1e9:.1f} ГБ, свободно {free_bytes / 1e9:.1f} ГБ"
        )

    created_dst: list[Path] = []
    try:
        for src, dst in pairs:
            sz = _tree_bytes(src)
            if dst.exists() and _tree_bytes(dst) == sz:
                continue
            dst.parent.mkdir(parents=True, exist_ok=True)
            if src.is_dir():
                tmp_dst = dst.with_name(f".{dst.name}.moving-{os.getpid()}")
                if tmp_dst.exists():
                    shutil.rmtree(tmp_dst)
                shutil.copytree(src, tmp_dst)
                if dst.exists():
                    shutil.rmtree(dst)
                tmp_dst.replace(dst)
            else:
                tmp_dst = dst.with_name(f".{dst.name}.moving-{os.getpid()}")
                shutil.copy2(src, tmp_dst)
                tmp_dst.replace(dst)
            created_dst.append(dst)
    except Exception as exc:
        for p in reversed(created_dst):
            try:
                if p.is_dir():
                    shutil.rmtree(p)
                else:
                    p.unlink(missing_ok=True)
            except OSError:
                pass
        raise StrataError(f"Ошибка копирования файлов {model}: {exc}") from exc

    replacements = [(src_strata_c, dst_strata_c), (src_maya_c, dst_maya_c)]
    new_cfg = _rewrite_strings(cfg, replacements)
    _atomic_write(cfg_path, json.dumps(new_cfg, indent=1))

    run_sh = data_dir() / INSTALL_DIR / f"run-{_tag(_setup_id(model))}.sh"
    if run_sh.is_file():
        try:
            txt = run_sh.read_text(encoding="utf-8")
            for old, new in replacements:
                txt = txt.replace(old, new)
            _atomic_write(run_sh, txt)
        except (OSError, StrataError):
            pass

    # Delete exclusive source files only AFTER config is atomically updated.
    for src, _dst in pairs:
        src_res = src.resolve(strict=False)
        shared = any(
            src_res == ref
            or src_res.is_relative_to(ref)
            or (src.is_dir() and ref.is_relative_to(src_res))
            for ref in other_refs
        )
        if shared:
            continue
        try:
            if src.is_dir():
                shutil.rmtree(src)
            elif src.exists():
                src.unlink()
        except OSError as exc:
            logger.warning("strata_move_source_cleanup_failed", path=str(src), error=str(exc)[:200])
        # Prune empty parent folders inside models/packs (never removing models/packs root)
        parent = src.parent
        stop_roots = {
            src_strata_fs,
            src_strata_fs / "models",
            src_strata_fs / "packs",
            src_strata_fs / "mtp",
            src_maya_fs,
        }
        while parent not in stop_roots and parent.is_relative_to(src_strata_fs.parent):
            try:
                parent.rmdir()
            except OSError:
                break
            parent = parent.parent

    return {"moved_gb": round(bytes_total / 1e9, 1), "storage_disk": target_disk}


async def move_quant_disk(model: str, target_disk: str) -> dict:
    """Move an installed Strata/Maya quant between primary and extra storage disks."""
    import asyncio

    from app.ai.providers import maya_lifecycle, strata_lifecycle
    from app.ai.storage_disks import require_extra_disk

    global _MOVE_DISK_ASYNC_LOCK
    if _MOVE_DISK_ASYNC_LOCK is None:
        _MOVE_DISK_ASYNC_LOCK = asyncio.Lock()

    if target_disk not in ("primary", "extra"):
        raise StrataError(f"Неизвестный целевой диск: {target_disk}")
    if model not in QUANTS:
        raise StrataError(f"Неизвестное квантование: {model}")
    if not variant_supported(model):
        raise StrataError(f"Runtime profile {model} не подтверждён — перенос запрещён")
    if model not in installed_quants():
        raise StrataError(f"{model} не скачана — переносить нечего")
    if target_disk == "extra":
        try:
            require_extra_disk(data_dir())
        except ValueError as exc:
            raise StrataError(str(exc)) from exc
    current_disk = quant_storage_disk(model)
    if current_disk == target_disk:
        raise StrataError("Модель уже находится на выбранном диске")
    running_dl = (await strata_lifecycle.installer_variant()) or (
        await maya_lifecycle.installer_variant()
    )
    if running_dl:
        raise StrataError(
            f"Сейчас идёт скачивание {running_dl}. Дождитесь окончания или остановите его."
        )

    desired = read_desired()
    if model == desired["id"]:
        eng = variant_engine(model)
        c = await maya_lifecycle.find_container() if eng == "maya" else await _find_container()
        if c and c.get("State") == "running":
            raise StrataError(
                "Модель сейчас запущена. Остановите сервер или переключитесь на другую модель перед переносом."
            )

    cfg_path = _config_path(model)
    if not cfg_path.is_file():
        raise StrataError(f"Конфигурация {model} не найдена ({cfg_path.name})")
    cfg = _installed_config(model)
    if not cfg:
        raise StrataError(f"Не удалось прочитать конфигурацию {model}")

    # Collect normalized paths referenced by all OTHER installed quants
    other_refs: set[Path] = set()
    for other in installed_quants():
        if other == model:
            continue
        ocfg = _installed_config(other)
        for s in _iter_strings(ocfg):
            bp = _container_to_backend_path(s)
            if bp is not None:
                for p in _expand_move_sources([bp]):
                    other_refs.add(p.resolve(strict=False))

    if _MOVE_DISK_ASYNC_LOCK.locked():
        raise StrataError("Перенос модели между дисками уже выполняется")

    redis_locked = False
    try:
        from app.utils.redis_client import get_sync_redis

        redis_locked = bool(get_sync_redis().set(_MOVE_DISK_LOCK_KEY, model, nx=True, ex=3600))
        if not redis_locked:
            raise StrataError("Перенос модели между дисками уже выполняется")
    except StrataError:
        raise
    except Exception:  # noqa: BLE001 — unit tests without Redis still use process lock
        redis_locked = False

    try:
        async with _MOVE_DISK_ASYNC_LOCK:
            result = await asyncio.to_thread(
                _sync_move_quant_files, model, target_disk, cfg, cfg_path, other_refs
            )
            if desired["known"] and desired["id"] == model:
                write_desired(
                    model=model,
                    context=desired["context"],
                    vision=desired["vision"],
                    reinstall=desired["reinstall_pending"],
                )
            logger.info("strata_quant_moved_disk", model=model, **result)
            invalidate_status_cache()
            return result
    finally:
        if redis_locked:
            try:
                from app.utils.redis_client import get_sync_redis

                get_sync_redis().delete(_MOVE_DISK_LOCK_KEY)
            except Exception:  # noqa: BLE001
                pass


async def is_server_running(vid: str | None = None) -> bool:
    """Return True when the active Strata, Project Maya, or Seppia serving container is running."""
    from app.ai.providers import maya_lifecycle, seppia_lifecycle

    desired = read_desired()
    if desired.get("install_only"):
        return False
    eng = variant_engine(vid) if vid and vid in QUANTS else desired.get("engine", "strata")
    try:
        c = (
            await maya_lifecycle.find_container()
            if eng == "maya"
            else await seppia_lifecycle.find_container()
            if eng == "seppia"
            else await _find_container()
        )
    except Exception:  # noqa: BLE001
        return False
    return bool(c and c.get("State") == "running")


async def stop_strata() -> None:
    """Give the GPU back to Ollama: stop Strata, Project Maya, and Seppia containers."""
    from app.ai.providers import maya_lifecycle, seppia_lifecycle

    c = await _find_container()
    if c and c.get("State") == "running":
        await _container_action("stop", timeout=60)
    await maya_lifecycle.stop_server()
    await seppia_lifecycle.stop_server()
    gpu_runtime.set_owner(gpu_runtime.OLLAMA)
    invalidate_status_cache()
    logger.info("strata_stopped")


async def restart_if_running() -> bool:
    """Apply desired model/engine if GPU is currently owned by Strata/Maya/Seppia (or a container runs)."""
    from app.ai.providers import maya_lifecycle, seppia_lifecycle, strata_lifecycle

    desired = read_desired()
    eng = desired["engine"]
    sc = await _find_container()
    mc = await maya_lifecycle.find_container()
    spc = await seppia_lifecycle.find_container()
    strata_running = bool(sc and sc.get("State") == "running")
    maya_running = bool(mc and mc.get("State") == "running")
    seppia_running = bool(spc and spc.get("State") == "running")
    target_exists = (
        (mc is not None)
        if eng == "maya"
        else (spc is not None)
        if eng == "seppia"
        else (sc is not None)
    )
    should_start_owned = (
        gpu_runtime.current_owner() == gpu_runtime.STRATA
        and desired["known"]
        and not desired["install_only"]
        and target_exists
    )
    if not (strata_running or maya_running or seppia_running or should_start_owned):
        return False
    if not desired["install_only"]:
        apply_runtime_keys()
    _publish_served(desired["id"])
    if eng == "maya":
        if strata_running:
            await _container_action("stop", timeout=60)
        if seppia_running:
            await seppia_lifecycle.stop_server()
        if maya_running:
            await maya_lifecycle.restart_server()
        else:
            await maya_lifecycle.start_server()
    elif eng == "seppia":
        if strata_running:
            await _container_action("stop", timeout=60)
        if maya_running:
            await maya_lifecycle.stop_server()
        if seppia_running:
            await seppia_lifecycle.restart_server()
        else:
            await seppia_lifecycle.start_server()
    else:
        if maya_running:
            await maya_lifecycle.stop_server()
        if seppia_running:
            await seppia_lifecycle.stop_server()
        if strata_running:
            await strata_lifecycle.restart_server()
        else:
            await strata_lifecycle.start_server()
    invalidate_status_cache()
    return True


async def reconcile_owner() -> str | None:
    """At startup: the running container (Strata, Project Maya, or Seppia) is the truth about GPU ownership."""
    from app.ai.providers import maya_lifecycle, seppia_lifecycle

    try:
        sc = await _find_container()
        mc = await maya_lifecycle.find_container()
        spc = await seppia_lifecycle.find_container()
    except Exception as exc:  # noqa: BLE001
        logger.warning("strata_reconcile_failed", error=str(exc)[:200])
        return None
    desired = read_desired()
    strata_serving = bool(sc and sc.get("State") == "running" and not desired["install_only"])
    maya_serving = bool(mc and mc.get("State") == "running" and not desired["install_only"])
    seppia_serving = bool(spc and spc.get("State") == "running" and not desired["install_only"])
    serving = strata_serving or maya_serving or seppia_serving
    owner = gpu_runtime.STRATA if serving else gpu_runtime.OLLAMA
    if desired["known"]:
        _publish_served(desired["id"])
    if seppia_serving and not strata_serving and not maya_serving:
        gpu_runtime.set_strata_engine("seppia")
    elif maya_serving and not strata_serving and not seppia_serving:
        gpu_runtime.set_strata_engine("maya")
    elif strata_serving and not maya_serving and not seppia_serving:
        gpu_runtime.set_strata_engine("strata")
    try:
        if gpu_runtime.current_owner() != owner:
            gpu_runtime.set_owner(owner)
    except Exception as exc:  # noqa: BLE001
        logger.warning("strata_reconcile_owner_write_failed", error=str(exc)[:200])
        return None
    return owner
