"""Read the official model catalog from the installed Strata image."""

from __future__ import annotations

import ast
import json
import re
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import httpx
import structlog

from app.ai.providers import strata_lifecycle, strata_manager
from app.ai.providers.strata_catalog import (
    StrataCatalogV1,
    StrataFamily,
    StrataVariant,
    load_bundled_catalog,
)
from app.ai.providers.strata_catalog_store import current_catalog

logger = structlog.get_logger()

_PY = "/opt/strata/terminal/python/bin/python3"
_MCP_CATALOG = (
    "import importlib, json, pathlib, sys; "
    "from tools.strata_mcp import Strata, Tools; "
    "data = Tools(Strata()).strata_models(); "
    "par = {'server_max': None, 'families': {}}; "
    "caps = {'families': {}}; "
    "\ntry:\n"
    " sys.path.insert(0, '/opt/strata/terminal')\n"
    " from serve import server as _srv\n"
    " _pm = getattr(_srv, 'PARALLEL_MAX', None)\n"
    " if isinstance(_pm, int) and not isinstance(_pm, bool) and _pm >= 1:\n"
    "  par['server_max'] = _pm\n"
    "except Exception:\n"
    " pass\n"
    "\ntry:\n"
    " for _fp in sorted(pathlib.Path('/opt/strata/terminal/strata_control').glob('*_family.py')):\n"
    "  try:\n"
    "   _mod = importlib.import_module('strata_control.' + _fp.stem)\n"
    "   _fn = getattr(_mod, 'FAMILY', None)\n"
    "   if not isinstance(_fn, str) or not _fn:\n"
    "    continue\n"
    "   _fmax = getattr(_mod, 'PARALLEL_MAX', None) or getattr(_mod, 'MAX_PARALLEL', None)\n"
    "   _fch = getattr(_mod, 'PARALLEL_CHOICES', None)\n"
    "   _mmax = getattr(_mod, 'MAIN_PARALLEL_MAX', None)\n"
    "   par['families'][_fn] = {\n"
    "    'parallel_max': int(_fmax) if isinstance(_fmax, int) and not isinstance(_fmax, bool) and _fmax >= 1 else None,\n"
    "    'parallel_choices': [int(c) for c in _fch if isinstance(c, int) and not isinstance(c, bool) and c >= 1] if isinstance(_fch, (list, tuple)) else None,\n"
    "    'main_parallel_max': int(_mmax) if isinstance(_mmax, int) and not isinstance(_mmax, bool) and _mmax >= 1 else None,\n"
    "   }\n"
    "   _ctxs = getattr(_mod, 'CONTEXTS', None)\n"
    "   _kvf = getattr(_mod, 'KV_FORMATS', None)\n"
    "   _vdev = getattr(_mod, 'VISION_DEVICES', None)\n"
    "   _drft = getattr(_mod, 'DRAFTERS', None)\n"
    "   _mm = getattr(_mod, 'MTP_MODES', None)\n"
    "   _dsamp = getattr(_mod, 'DEFAULT_SAMPLING', None) or getattr(_mod, 'SAMPLING', None)\n"
    "   caps['families'][_fn] = {\n"
    "    'contexts': [int(c) for c in _ctxs if isinstance(c, int) and not isinstance(c, bool) and c >= 4096] if isinstance(_ctxs, (list, tuple)) else None,\n"
    "    'kv_formats': [str(x) for x in _kvf] if isinstance(_kvf, (list, tuple)) else None,\n"
    "    'has_kv_flag': bool(getattr(_mod, 'STRATA_KV_FLAG', None)),\n"
    "    'vision_devices': [str(x) for x in _vdev] if isinstance(_vdev, (list, tuple)) else None,\n"
    "    'drafters': [str(x) for x in _drft] if isinstance(_drft, (list, tuple)) else None,\n"
    "    'mtp_modes': [str(x) for x in _mm] if isinstance(_mm, (list, tuple)) else None,\n"
    "    'has_dmtp5': bool(getattr(_mod, 'DMTP5_CONFIG_KEY', None)),\n"
    "    'has_dflash2': bool(getattr(_mod, 'DFLASH2_FILE', None) or getattr(_mod, 'STRATA_DFLASH2_FLAGS', None)),\n"
    "    'has_mtp': bool(getattr(_mod, 'MTP_FILE', None) or getattr(_mod, 'MTP_CONFIG_KEY', None)),\n"
    "    'default_sampling': {str(k): v for k, v in _dsamp.items() if isinstance(v, (int, float)) and not isinstance(v, bool)} if isinstance(_dsamp, dict) else None,\n"
    "   }\n"
    "  except Exception:\n"
    "   pass\n"
    "except Exception:\n"
    " pass\n"
    "\nif isinstance(data, dict):\n"
    " data['parallel_info'] = par\n"
    " data['capability_info'] = caps\n"
    "print(json.dumps(data, ensure_ascii=False, default=str))"
)
_MAX_OUTPUT = 8 * 1024 * 1024
_CATALOG_TIMEOUT_S = 120.0


def _strip_docker_stream_headers(raw: bytes) -> bytes:
    """Demultiplex Docker stdout/stderr stream frames into plain UTF-8 bytes."""
    return strata_manager._demux_docker_logs(raw).encode("utf-8")


class StrataCatalogSourceError(RuntimeError):
    pass


@dataclass
class StrataSourceResult:
    catalog: StrataCatalogV1
    warnings: list[str]


def source_revision(
    server: dict[str, Any] | None,
    *,
    maya_server: dict[str, Any] | None = None,
    seppia_server: dict[str, Any] | None = None,
) -> str:
    payload: dict[str, Any] = {
        "version": (server or {}).get("version"),
        "commit": (server or {}).get("commit"),
        "image_id": (server or {}).get("image_id"),
    }
    if maya_server:
        payload["maya_version"] = maya_server.get("version")
        payload["maya_image_id"] = maya_server.get("image_id")
    if seppia_server:
        payload["seppia_version"] = seppia_server.get("version")
        payload["seppia_image_id"] = seppia_server.get("image_id")
    return json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
    )


def _read_only_host_config(info: dict, *, write_data: bool = False) -> dict:
    host = info.get("HostConfig") or {}
    mounts = []
    for original in host.get("Mounts") or []:
        mount = dict(original)
        if mount.get("Target") in ("/data", "/mnt/scratch-nvme"):
            mount["ReadOnly"] = not write_data
            mounts.append(mount)
    config: dict[str, Any] = {
        "ReadonlyRootfs": True,
        "Tmpfs": {"/tmp": "rw,noexec,nosuid,size=67108864"},
        "Memory": 1024**3,
        "NetworkMode": "none",
    }
    if mounts:
        config["Mounts"] = mounts
    else:
        binds = []
        for binding in host.get("Binds") or []:
            parts = binding.split(":")
            if len(parts) >= 2 and parts[1] in ("/data", "/mnt/scratch-nvme"):
                binds.append(":".join([*parts[:2], "rw" if write_data else "ro"]))
        config["Binds"] = binds
    return config


async def _run_python_json(code: str, *, write_data: bool = False) -> tuple[dict, dict]:
    server = await strata_manager._find_container()
    if server is None:
        raise StrataCatalogSourceError(strata_manager.NOT_INSTALLED)
    info = await strata_lifecycle._inspect(server["Id"])
    image = (info.get("Config") or {}).get("Image")
    name = f"aiw-strata-catalog-{uuid.uuid4().hex[:12]}"
    spec = {
        "Image": image,
        "Entrypoint": [_PY],
        "Cmd": ["-c", code],
        "WorkingDir": "/opt/strata/terminal",
        "Env": [
            "PYTHONPATH=/opt/strata/terminal",
            "PYTHONDONTWRITEBYTECODE=1",
            "PYTHONNOUSERSITE=1",
            "STRATA_CONTROL_INSTALL=1",
            "STRATA_INSTALL_DIR=/data/install",
        ],
        "Labels": {"aiw.strata.role": "catalog"},
        "HostConfig": _read_only_host_config(info, write_data=write_data),
    }
    created = strata_lifecycle._ok(
        await strata_lifecycle._post("/containers/create", json_body=spec, name=name),
        "create catalog reader",
    ).json()
    container_id = created["Id"]
    try:
        strata_lifecycle._ok(
            await strata_lifecycle._post(f"/containers/{container_id}/start"),
            "start catalog reader",
            204,
            304,
        )
        async with strata_manager._docker() as client:
            response = await client.post(f"/containers/{container_id}/wait", timeout=120.0)
        if response.status_code != 200:
            raise StrataCatalogSourceError(f"Docker wait: HTTP {response.status_code}")
        state = response.json() or {}
        logs = await strata_manager.log_tail(30, container_id)
        if state.get("StatusCode") != 0:
            raise StrataCatalogSourceError(
                f"Официальный catalog reader завершился с кодом {state.get('StatusCode')}: "
                + " | ".join(logs[-5:])
            )
        payload = None
        for line in reversed(logs):
            if line.startswith("{"):
                try:
                    payload = json.loads(line)
                    break
                except ValueError:
                    continue
        if not isinstance(payload, dict):
            raise StrataCatalogSourceError("Официальный catalog reader не вернул JSON")
        if len(json.dumps(payload, ensure_ascii=False)) > _MAX_OUTPUT:
            raise StrataCatalogSourceError("Каталог Strata превышает допустимый размер")
        current = await strata_lifecycle.server_version(server)
        return payload, current or {}
    finally:
        await strata_lifecycle._remove(container_id)


_DEFAULT_CONTEXT_BY_RUNTIME = {
    "hy4_shape": 131072,
    "inkling_shape": 32768,
    "ling32_shape": 131072,
    "qwen4_shape": 131072,
    "nemochonk_shape": 131072,
    "generic_shape": 65536,
}

_VALID_THINKING_LEVELS = frozenset({"low", "medium", "high", "max", "xhigh"})

_STRATA_PROFILE_DEFAULTS: dict[str, dict[str, Any]] = {
    "flash_next_pack": {
        "sampling": {"temperature": 1.0, "top_p": 0.95, "top_k": 20},
        "thinking_level": "high",
        "context": 131072,
        "parallel": 2,
    },
    "unsloth_budget": {
        "sampling": {"temperature": 1.0, "top_p": 0.95, "top_k": 20},
        "thinking_level": "high",
        "context": 131072,
        "parallel": 2,
    },
    "gyro_gguf": {
        "sampling": {"temperature": 1.0, "top_p": 0.95, "top_k": 20},
        "thinking_level": "high",
        "context": 131072,
        "parallel": 2,
    },
    "nvfp4_pack": {
        "sampling": {"temperature": 1.0, "top_p": 0.95, "top_k": 20},
        "thinking_level": "high",
        "context": 131072,
        "parallel": 2,
    },
    "qwen36_own": {
        "sampling": {"temperature": 1.0, "top_p": 0.95, "top_k": 20},
        "thinking_level": "high",
        "context": 65536,
        "parallel": 1,
    },
    "hy4_shape": {
        "sampling": {"temperature": 0.9, "top_p": 1.0},
        "thinking_level": "high",
        "context": 131072,
        "parallel": 1,
    },
    "inkling_shape": {
        "sampling": {"temperature": 1.0},
        "thinking_level": "high",
        "context": 32768,
        "parallel": 2,
    },
    "ling32_shape": {
        "sampling": {"temperature": 0.6, "top_p": 0.95, "top_k": 20},
        "thinking_level": "high",
        "context": 131072,
        "parallel": 1,
        "mtp_mode": "auto",
        "turbo_ssd": True,
        "vision_device": "gpu",
        "vision_max_pixels": 4194304,
    },
    "qwen4_shape": {
        "sampling": {"temperature": 1.0, "top_p": 0.95, "top_k": 20},
        "thinking_level": "high",
        "context": 131072,
        "parallel": 1,
        "mtp_mode": "auto",
    },
    "nemochonk_shape": {
        "sampling": {"temperature": 1.0, "top_p": 1.0, "min_p": 0.005},
        "thinking_level": "high",
        "context": 131072,
        "parallel": 1,
        "vision_device": "gpu",
    },
    "generic_shape": {
        "sampling": {"temperature": 0.7, "top_p": 0.95},
        "thinking_level": "high",
        "context": 65536,
        "parallel": 1,
    },
}

_MAYA_FALLBACK_MODEL_DEFAULTS: dict[str, dict[str, Any]] = {
    "glm": {"sampling": {"temperature": 1.0, "top_p": 0.95}, "effort": "max"},
    "glm53": {"sampling": {"temperature": 1.0, "top_p": 0.95}, "effort": "max"},
    "deepseek": {"sampling": {"temperature": 1.0, "top_p": 1.0}, "effort": "high"},
    "minimax": {"sampling": {"temperature": 1.0, "top_p": 0.95}, "effort": "auto"},
    "qwen": {"sampling": {"temperature": 1.0, "top_p": 0.95, "top_k": 20}, "effort": "xhigh"},
    "hy4": {"sampling": {"temperature": 0.9, "top_p": 1.0}, "effort": "high"},
    "ik2": {"sampling": {"temperature": 1.0, "top_p": 1.0}, "effort": "high"},
    "ik2-mini": {"sampling": {"temperature": 1.0, "top_p": 1.0}, "effort": "high"},
    "ling": {"sampling": {"temperature": 1.0, "top_p": 0.95, "top_k": 20}, "effort": "high"},
    "qwen4moe": {"sampling": {"temperature": 1.0, "top_p": 0.95, "top_k": 20}, "effort": "high"},
    "nemochonk": {"sampling": {"temperature": 1.0, "top_p": 1.0, "min_p": 0.005}, "effort": "high"},
}

_MAYA_FALLBACK_QUANT_SAMPLING: dict[str, dict[str, float | int]] = {
    "glm::Maya-XS": {"temperature": 0.7, "top_p": 0.95, "min_p": 0.05},
    "qwen::Qwen3.8-Flash-Next-UD-IQ2_XS": {
        "temperature": 1.0,
        "top_p": 0.95,
        "top_k": 20,
        "min_p": 0.0,
    },
    "deepseek::1214-maya-xs": {"temperature": 0.6, "top_p": 0.95, "top_k": 20, "min_p": 0.0},
}

_MAYA_FALLBACK_QUANT_THINK_BUDGET: dict[str, int] = {
    "glm::Maya-XS": 8192,
}

_MAYA_DEFAULT_CONTEXTS: dict[str, int] = {
    "glm": 131072,
    "deepseek": 65536,
    "minimax": 65536,
    "hy4": 65536,
    "ik2": 131072,
    "ling": 131072,
    "qwen4moe": 131072,
    "qwen": 131072,
    "nemochonk": 32768,
}

_MAYA_SINGLE_SLOT_FAMILIES = frozenset({"ling", "nemochonk", "hy4", "qwen"})


def _normalize_parallel_presets(pmax: int, raw_choices: list[int] | None = None) -> list[int]:
    """Normalize discovered parallel slot presets into a clean sorted list up to ``pmax``."""
    cap = max(1, min(int(pmax), 256))
    if cap == 1:
        return [1]
    if raw_choices:
        vals = {
            int(c)
            for c in raw_choices
            if isinstance(c, int) and not isinstance(c, bool) and 1 <= c <= cap
        }
        vals.add(1)
        if cap >= 2:
            vals.add(2)
        vals.add(cap)
        return sorted(vals)
    presets = {c for c in (1, 2, 4, 8, 16, 32, 64) if c <= cap}
    presets.add(1)
    presets.add(cap)
    return sorted(presets)


def _normalize_contexts(raw_contexts: list[int] | None) -> list[int] | None:
    if not raw_contexts:
        return None
    vals = sorted(
        {
            int(c)
            for c in raw_contexts
            if isinstance(c, int) and not isinstance(c, bool) and 8192 <= c <= 1_048_576
        }
    )
    return vals or None


def _normalize_kv_choices(
    raw_formats: list[str] | None,
    has_kv_flag: bool = False,
    *,
    is_main_engine: bool = False,
) -> list[str] | None:
    out: list[str] = []
    for fmt in raw_formats or ():
        norm = str(fmt).strip().lower()
        if norm in ("bf16", "fp16", "f16"):
            mapped = "f16"
        elif norm in ("q8_0", "q8", "int8"):
            mapped = "q8"
        elif norm in ("q4_0", "q4"):
            mapped = "q4"
        else:
            continue
        if mapped not in out:
            out.append(mapped)
    if out:
        return out
    if has_kv_flag or is_main_engine:
        return ["f16", "q8"]
    return None


def _normalize_strata_drafting_choices(
    cinfo: dict[str, Any] | None,
    profile: str,
) -> list[str] | None:
    if not isinstance(cinfo, dict):
        if profile in ("flash_next_pack", "unsloth_budget", "gyro_gguf", "nvfp4_pack"):
            return ["auto", "mtp", "dflash2", "off"]
        return None
    if cinfo.get("has_dmtp5"):
        return ["off", "mtp"]
    has_df2 = bool(cinfo.get("has_dflash2"))
    has_mtp = bool(cinfo.get("has_mtp") or cinfo.get("mtp_modes"))
    if has_df2 and has_mtp:
        return ["auto", "mtp", "dflash2", "off"]
    if has_df2:
        return ["auto", "dflash2", "off"]
    if has_mtp or cinfo.get("drafters"):
        return ["auto", "mtp", "off"]
    return None


def _normalize_vision_devices(
    raw_devices: list[str] | None,
    family_id: str,
) -> list[str] | None:
    if not raw_devices:
        return None
    raw_set = {str(d).strip().lower() for d in raw_devices}
    if family_id == "nemochonk" and "gpu" in raw_set and "cpu" in raw_set:
        return ["gpu", "cpu"]
    ordered = [d for d in ("gpu", "cpu", "auto") if d in raw_set]
    return ordered or None


_MAYA_CATALOG_CODE = (
    "import json, sys\n"
    "from pathlib import Path\n"
    "sys.path.insert(0, '/opt/maya/tools')\n"
    "sys.path.insert(0, '/opt/maya')\n"
    "import maya_quants as mq\n"
    "out = {'families': {}, 'quants': [], 'catalog': [], 'model_defaults': {}, 'quant_sampling': {}, 'quant_think_budget': {}, 'family_default_contexts': {}, 'built_engines': []}\n"
    "out['families'] = {f: {'model': mq.MODEL.get(f, f), 'shown': mq.SHOWN.get(f, f)} for f in mq.FAMILIES}\n"
    "retired_keys = set()\n"
    "for rname in ('DS4_1017_RETIRED', 'DS4_1214_RETIRED', 'DS4_RETIRED'):\n"
    "    rv = getattr(mq, rname, ())\n"
    "    if isinstance(rv, (tuple, list, set, frozenset)):\n"
    "        retired_keys.update(str(x) for x in rv)\n"
    "seen_q = set()\n"
    "def _add_q(seq):\n"
    "    for item in seq or ():\n"
    "        if isinstance(item, (tuple, list)) and len(item) == 4 and all(isinstance(x, str) for x in item):\n"
    "            f, k, t, sid = item\n"
    "            if k in retired_keys or sid.lower() in seen_q:\n"
    "                continue\n"
    "            seen_q.add(sid.lower())\n"
    "            out['quants'].append({'family': f, 'key': k, 'tier': t, 'setup_id': sid})\n"
    "_add_q(getattr(mq, 'QUANTS', ()))\n"
    "_add_q(getattr(mq, 'QWEN4_QUANTS', ()))\n"
    "_add_q(getattr(mq, 'DS4_1214_UD_QUANTS', ()))\n"
    "for attr in sorted(dir(mq)):\n"
    "    if attr.endswith('_QUANTS') and attr not in ('QUANTS', 'QWEN4_QUANTS', 'DS4_1214_UD_QUANTS'):\n"
    "        _add_q(getattr(mq, attr, ()))\n"
    "for k, v in (getattr(mq, 'MODEL_DEFAULTS', None) or {}).items():\n"
    "    if isinstance(v, (tuple, list)) and len(v) >= 2 and isinstance(v[0], dict):\n"
    "        out['model_defaults'][str(k)] = {'sampling': dict(v[0]), 'effort': str(v[1])}\n"
    "for k, v in (getattr(mq, 'QUANT_SAMPLING', None) or {}).items():\n"
    "    if isinstance(k, tuple) and len(k) == 2 and isinstance(v, dict):\n"
    "        out['quant_sampling'][f'{k[0]}::{k[1]}'] = dict(v)\n"
    "for k, v in (getattr(mq, 'QUANT_THINK_BUDGET', None) or {}).items():\n"
    "    if isinstance(k, tuple) and len(k) == 2 and isinstance(v, (int, float)):\n"
    "        out['quant_think_budget'][f'{k[0]}::{k[1]}'] = int(v)\n"
    "out['default_think_budget'] = int(getattr(mq, 'OLD_THINK_BUDGET', 32768))\n"
    "try:\n"
    "    from serve import model_pull\n"
    "    out['catalog'] = model_pull.catalog(Path('/opt/maya'))\n"
    "except Exception:\n"
    "    out['catalog'] = []\n"
    "out['vision_families'] = []\n"
    "try:\n"
    "    import maya\n"
    "    if getattr(maya, 'ling_vision_model', lambda: None)():\n"
    "        out['vision_families'].append('ling')\n"
    "    if getattr(maya, 'qwen_vision_model', lambda: None)():\n"
    "        out['vision_families'].append('qwen')\n"
    "    if getattr(maya, 'nemochonk_vision_model', lambda: None)():\n"
    "        out['vision_families'].append('nemochonk')\n"
    "    if getattr(maya, 'hy4_vision_model', lambda: None)():\n"
    "        out['vision_families'].append('hy4')\n"
    "    nc_ctx = getattr(maya, 'NEMOCHONK_DEFAULT_CONTEXT', None)\n"
    "    if isinstance(nc_ctx, int) and nc_ctx > 0:\n"
    "        out['family_default_contexts']['nemochonk'] = nc_ctx\n"
    "    import qwen4moe_setup as _q4s\n"
    "    if _q4s.serves_pictures(maya.qwen4_engine_flags()):\n"
    "        out['vision_families'].append('qwen4moe')\n"
    "    import types as _types\n"
    "    _dummy = _types.SimpleNamespace(ik2_small=False, model=None, small=False)\n"
    "    _par_fams, _single_fams = [], []\n"
    "    for _f in mq.FAMILIES:\n"
    "        try:\n"
    "            _ok = bool(maya.parallel_ok(_dummy, _f, None))\n"
    "        except Exception:\n"
    "            _ok = _f in getattr(maya, 'PARALLEL_FAMILIES', ())\n"
    "        (_par_fams if _ok else _single_fams).append(str(_f).lower())\n"
    "    out['parallel_families'] = _par_fams\n"
    "    out['single_slot_families'] = _single_fams\n"
    "    out['parallel_max'] = 8\n"
    "except Exception:\n"
    "    pass\n"
    "try:\n"
    "    from serve import models as _sm\n"
    "    _pfx_map = {'glm': 'GLM', 'deepseek': 'DS4', 'minimax': 'MM3', 'hy4': 'HY4', 'ik2': 'IK2', 'ling': 'LING', 'qwen4moe': 'QWEN4MOE', 'nemochonk': 'NEMOCHONK', 'qwen': 'QWEN'}\n"
    "    _fam_caps = {}\n"
    "    for _f in mq.FAMILIES:\n"
    "        _fl = str(_f).lower()\n"
    "        _pfx = _pfx_map.get(_fl, _fl.upper())\n"
    "        _ctxs = getattr(_sm, f'{_pfx}_CONTEXTS', None) or getattr(_sm, 'CONTEXTS', None)\n"
    "        _keys = getattr(_sm, f'{_pfx}_KEYS', None)\n"
    "        _ny = getattr(_sm, f'{_pfx}_NOT_YET', None)\n"
    "        _fam_caps[_fl] = {\n"
    "            'contexts': [int(c) for c in _ctxs if isinstance(c, int) and not isinstance(c, bool) and c >= 4096] if isinstance(_ctxs, (list, tuple)) else None,\n"
    "            'keys': [str(k) for k in _keys] if isinstance(_keys, (list, tuple)) else None,\n"
    "            'not_yet': [str(k) for k in _ny.keys()] if isinstance(_ny, dict) else [],\n"
    "        }\n"
    "    out['family_capabilities'] = _fam_caps\n"
    "except Exception:\n"
    "    pass\n"
    "build_dir = Path('/opt/maya/build')\n"
    "if build_dir.is_dir():\n"
    "    out['built_engines'] = sorted(p.name for p in build_dir.glob('maya*') if p.is_file())\n"
    "print(json.dumps(out, ensure_ascii=False, default=str))\n"
)

_MAYA_FAMILY_MAP = {
    "glm": ("glm53_flash", "glm-", "maya_glm", "glm-5.3-flash", "strata_glm53_flash"),
    "deepseek": (
        "deepseek41",
        "deepseek-v4.1-flash-",
        "maya_ds4",
        "deepseek-v4.1-flash",
        "strata_deepseek_v4_1_flash",
    ),
    "minimax": (
        "minimax_m31",
        "minimax-",
        "maya_mm3",
        "minimax-m3.1-flash",
        "strata_minimax_m31_flash",
    ),
    "hy4": ("maya_hy4", "hy4-flash-", "maya_pack", "hy4-flash", "strata_maya_hy4_flash"),
    "ik2": ("maya_ik2", "inkling-2-", "maya_pack", "inkling-2-mini", "strata_maya_inkling2"),
    "ling": ("maya_ling", "ling-3.2-air-", "maya_ling", "ling-3.2-air", "strata_maya_ling_3_2_air"),
    "qwen4moe": (
        "maya_qwen4",
        "qwen4-",
        "maya_qwen4",
        "qwen4-35b-a3b",
        "strata_maya_qwen4_35b_a3b",
    ),
    "qwen": (
        "maya_qwen",
        "cyber-frost-",
        "maya_qwen",
        "cyber-frost-3.8-ps",
        "strata_maya_cyber_frost",
    ),
    "nemochonk": (
        "maya_nemochonk",
        "nemochonk-",
        "maya_nemochonk",
        "nemochonk-nano-95b",
        "strata_maya_nemochonk",
    ),
}

_MAYA_DEFAULT_SIZES: dict[str, tuple[float, float]] = {
    "glm": (96.0, 64.0),
    "deepseek": (220.0, 96.0),
    "minimax": (150.0, 64.0),
    "hy4": (120.0, 64.0),
    "ik2": (24.0, 24.0),
    "ling": (46.0, 48.0),
    "qwen4moe": (30.0, 32.0),
    "qwen": (80.0, 64.0),
    "nemochonk": (46.0, 48.0),
}

_MAYA_DEFAULT_VISION_FAMILIES = frozenset(
    {"glm", "deepseek", "qwen", "ling", "qwen4moe", "nemochonk"}
)


def _normalize_thinking_level(raw: str | None) -> str:
    lvl = str(raw or "").strip().lower()
    if lvl in _VALID_THINKING_LEVELS:
        return lvl
    return "high"


def _thinking_levels_for(default_level: str, *, base: list[str] | None = None) -> list[str]:
    order = ["low", "medium", "high", "max", "xhigh"]
    levels = set(base or ["low", "medium", "high"])
    if default_level in _VALID_THINKING_LEVELS:
        levels.add(default_level)
    return [lvl for lvl in order if lvl in levels]


def _resolve_maya_family_spec(
    mfam: str, fmeta: dict[str, Any] | None = None
) -> tuple[str, str, str, str, str]:
    """Return (fam_id, tag, runtime_profile, served_name, catalog_key) for any Maya family."""
    key = str(mfam or "").strip().lower()
    if key in _MAYA_FAMILY_MAP:
        return _MAYA_FAMILY_MAP[key]
    safe_key = re.sub(r"[^a-z0-9]+", "_", key).strip("_") or "model"
    safe_slug = re.sub(r"[^a-z0-9._-]+", "-", key).strip("-") or "model"
    raw_model = str((fmeta or {}).get("model") or safe_slug).strip().lower()
    safe_served = re.sub(r"[^a-z0-9._:-]+", "-", raw_model).strip("-.:") or safe_slug
    return (
        f"maya_{safe_key}",
        f"{safe_slug}-",
        "maya_pack",
        safe_served,
        f"strata_maya_{safe_key}",
    )


def _classify_strata_variant_meta(
    family_id: str,
    family_title: str,
    model: str,
    about: str,
    fmt: str | None,
) -> tuple[str | None, str | None]:
    """Derive display ``(model_group, quant_source)`` for an upstream Strata variant."""
    ml = model.lower()
    al = (about or "").lower()
    model_group: str | None = None
    if "abliterated" in ml:
        model_group = f"{family_title} — Abliterated"
    elif "fine-tune" in al:
        m = re.match(r"^([A-Za-z0-9._-]+)'s\s+([A-Za-z0-9._-]+)\s+fine-tune", about or "")
        if m:
            model_group = f"{family_title} — {m.group(1)} {m.group(2)} (fine-tune)"
        else:
            prefix = re.split(r"-(?:GSQ|UD|Q\d|IQ\d)", model, maxsplit=1)[0].strip("-")
            if prefix and prefix.lower() != ml:
                model_group = f"{family_title} — {prefix} (fine-tune)"
            else:
                model_group = f"{family_title} (fine-tune)"

    if "gsq-rco" in ml:
        quant_source = "GSQ-RCO GGUF"
    elif model.upper().startswith("UD-") or "unsloth" in al:
        quant_source = "Unsloth GGUF"
    elif fmt == "gguf":
        quant_source = "GGUF"
    elif "nvfp4" in family_id.lower() or "nvfp4" in ml:
        quant_source = "NVFP4"
    elif "gyro" in family_id.lower() or "gyro" in ml:
        quant_source = "Gyro"
    else:
        quant_source = "Официальные (.strata)"
    return model_group, quant_source


def _classify_maya_variant_meta(
    fam_id: str,
    setup_id: str,
    model: str,
    name: str,
    by: str,
    section: str | None = None,
) -> tuple[str | None, str | None]:
    """Derive display ``(model_group, quant_source)`` for a Project Maya variant."""
    del section
    sid_l = setup_id.lower()
    mod_l = model.lower()
    by_clean = (by or "").strip()
    by_l = by_clean.lower()

    prefix = name.split("·", 1)[0].strip() if "·" in (name or "") else ""
    if "abliterated" in sid_l or "abliterated" in mod_l:
        if fam_id == "deepseek41":
            model_group: str | None = "DeepSeek V4.1 Abliterated"
        else:
            model_group = f"{prefix or fam_id} Abliterated"
    elif prefix:
        model_group = "DeepSeek V4.1 (1017)" if prefix == "DeepSeek V4.1" else prefix
    elif fam_id == "deepseek41":
        if sid_l.startswith("deepseek-1214-"):
            model_group = "DeepSeek V4.1 1214"
        else:
            model_group = "DeepSeek V4.1 (1017)"
    elif fam_id == "glm53_flash":
        model_group = "GLM-5.3 (744B)" if sid_l.startswith("glm-5.3-") else "GLM-5.3-Flash"
    elif fam_id == "maya_ik2":
        model_group = "Inkling 2 Small" if sid_l.startswith("inkling-2-small") else "Inkling 2 Mini"
    elif fam_id == "maya_qwen":
        model_group = (
            "Qwen-3.8-Flash-Next (CYBER-FROST)" if sid_l == "cyber-frost" else "Qwen-3.8-Flash-Next"
        )
    else:
        model_group = None

    if "fitq" in sid_l or "fitq" in mod_l:
        quant_source: str | None = "FITQ"
    elif "exl3" in sid_l or "exl3" in mod_l:
        quant_source = "EXL3"
    elif "gsq-rco" in sid_l or "gsq-rco" in mod_l or by_l == "ista-daslab":
        quant_source = "GSQ-RCO"
    elif "abliterated" in sid_l or "abliterated" in mod_l:
        quant_source = "Abliterated"
    elif by_l == "unsloth" or "ud-" in mod_l or "ud-" in sid_l or "-gguf-" in sid_l:
        quant_source = "Unsloth GGUF"
    elif by_l == "maya" or mod_l.startswith("maya-") or "maya-" in sid_l:
        quant_source = "Maya"
    else:
        quant_source = by_clean or None
    return model_group, quant_source


def _infer_dynamic_strata_family(family_id: str, raw_family: dict) -> StrataFamily | None:
    """Auto-classify a newly discovered official Strata family from MCP metadata.

    Allows future upstream Strata families (like Qwen4/Ling-3.2) to become
    downloadable immediately without waiting for a manual backend JSON patch.
    Returns None when sizes are missing/malformed (fail-closed to read-only unknown).
    """
    import re

    if raw_family.get("available") is False:
        return None
    sizes = [s for s in (raw_family.get("sizes") or []) if isinstance(s, dict) and s.get("model")]
    valid_sizes = [
        s
        for s in sizes
        if isinstance(s.get("download_gb"), (int, float))
        and float(s["download_gb"]) > 0
        and isinstance(s.get("ram_needed_gb"), (int, float))
        and float(s["ram_needed_gb"]) > 0
    ]
    if not valid_sizes:
        return None
    if family_id == "nemochonk":
        kind, profile = "shape", "nemochonk_shape"
    elif any(bool(s.get("mem_total")) for s in valid_sizes):
        kind, profile = "mem_total", "gyro_gguf"
    elif all(s.get("format") == "gguf" for s in valid_sizes):
        kind, profile = "own", "qwen36_own"
    else:
        kind, profile = "shape", "generic_shape"
    max_ctx = 131072
    for s in valid_sizes:
        for sub in s.values():
            if isinstance(sub, dict) and isinstance(sub.get("contexts"), list) and sub["contexts"]:
                try:
                    max_ctx = max(max_ctx, *(int(c) for c in sub["contexts"]))
                except (TypeError, ValueError):
                    pass
    modalities = ["text", "tool_calling"]
    if raw_family.get("images") or any(s.get("images") for s in valid_sizes):
        modalities = ["text", "vision", "tool_calling"]
    safe_key = re.sub(r"[^a-z0-9]+", "_", family_id.lower()).strip("_") or "model"
    return StrataFamily(
        id=family_id,
        title=str(raw_family.get("title") or family_id),
        about=str(raw_family.get("about") or "Динамически обнаружено в каталоге Strata"),
        tag=f"{family_id}-",
        kind=kind,
        catalog_key=f"strata_{safe_key}",
        served_name=family_id,
        runtime_profile=profile,
        setup_policy="default",
        disk_layout="strata_standard",
        min_version=None,
        upstream_present=True,
        origin="official",
        capability={
            "status": "candidate",
            "modalities": modalities,
            "max_context_tokens": min(max_ctx, 1_048_576),
            "supports_structured_output": True,
            "supports_tool_calling": True,
            "thinking_supported": True,
            "thinking_enabled": True,
            "local_only": True,
            "vram_gb_estimate": 22.0,
            "quality_score": 0.88,
            "speed_score": 0.7,
            "notes": f"Dynamically discovered official Strata family ({family_id}).",
        },
    )


def parse_model_table(
    payload: dict,
    *,
    previous: StrataCatalogV1,
    revision: str,
) -> StrataSourceResult:
    """Normalize MCP data using the current code's curated runtime registry.

    The previous snapshot supplies stable IDs and history only. In particular, a
    family saved as ``unknown`` by an older backend must become supported when
    this release ships its curated profile.
    """
    bundled = load_bundled_catalog()
    curated_families = {
        family.id: family for family in bundled.families if family.runtime_profile != "unknown"
    }
    curated_variants = {
        variant.setup_id: variant for variant in bundled.variants if variant.upstream_present
    }
    previous_families = {family.id: family for family in previous.families}
    previous_variants = {variant.setup_id: variant for variant in previous.variants}
    par_info = (
        payload.get("parallel_info") if isinstance(payload.get("parallel_info"), dict) else {}
    )
    raw_server_max = par_info.get("server_max")
    server_max = (
        int(raw_server_max)
        if isinstance(raw_server_max, int)
        and not isinstance(raw_server_max, bool)
        and raw_server_max >= 1
        else None
    )
    fam_par_map = par_info.get("families") if isinstance(par_info.get("families"), dict) else {}
    cap_info = (
        payload.get("capability_info") if isinstance(payload.get("capability_info"), dict) else {}
    )
    fam_cap_map = cap_info.get("families") if isinstance(cap_info.get("families"), dict) else {}
    families = []
    variants = []
    warnings = []
    for raw_family in payload.get("families") or []:
        family_id = raw_family.get("family")
        if not isinstance(family_id, str) or not family_id:
            warnings.append("Семейство без корректного id пропущено")
            continue
        family = curated_families.get(family_id) or previous_families.get(family_id)
        if family is None or (
            family_id not in curated_families
            and (
                family.runtime_profile == "unknown"
                or (family_id == "nemochonk" and family.runtime_profile == "generic_shape")
            )
        ):
            inferred = _infer_dynamic_strata_family(family_id, raw_family)
            if inferred is not None:
                family = inferred
            elif family is None:
                family = StrataFamily(
                    id=family_id,
                    title=str(raw_family.get("title") or family_id),
                    about="Обнаружено в Strata; runtime profile приложения ещё не подтверждён",
                    tag=f"{family_id}-",
                    kind="unknown",
                    catalog_key=f"strata_discovered_{family_id}",
                    served_name=f"unsupported-{family_id}",
                    runtime_profile="unknown",
                    setup_policy="unknown",
                    disk_layout="unknown",
                    min_version=None,
                    upstream_present=True,
                    origin="official",
                    capability={},
                )
                warnings.append(
                    f"Семейство {family_id} показано только для чтения: runtime profile не подтверждён"
                )
        available = raw_family.get("available", True) is not False
        unavailable_reason = raw_family.get("unavailable_reason")
        # Dynamically refresh capabilities & technologies (vision, context, Loop, thinking)
        # from live upstream metadata while preserving operator defaults like loop_enabled.
        raw_sizes = [s for s in (raw_family.get("sizes") or []) if isinstance(s, dict)]
        updated_cap = dict(family.capability or {})
        if family.runtime_profile != "unknown":
            prev_fam = previous_families.get(family_id)
            prev_cap = dict(prev_fam.capability or {}) if prev_fam else {}
            mods = set(updated_cap.get("modalities") or ["text", "tool_calling"])
            mods.add("text")
            mods.add("tool_calling")
            if raw_family.get("images") or any(s.get("images") for s in raw_sizes):
                mods.add("vision")
            max_ctx = int(updated_cap.get("max_context_tokens") or 65536)
            loop_supported = bool(updated_cap.get("loop_supported") or family_id == "qwen4-35b-a3b")
            for s in raw_sizes:
                for sub in s.values():
                    if not isinstance(sub, dict):
                        continue
                    if isinstance(sub.get("contexts"), list) and sub["contexts"]:
                        try:
                            max_ctx = max(max_ctx, *(int(c) for c in sub["contexts"]))
                        except (TypeError, ValueError):
                            pass
                    if sub.get("context"):
                        try:
                            max_ctx = max(max_ctx, int(sub["context"]))
                        except (TypeError, ValueError):
                            pass
                    if sub.get("loop_available") is True:
                        loop_supported = True
            prof_defaults = _STRATA_PROFILE_DEFAULTS.get(
                family.runtime_profile, _STRATA_PROFILE_DEFAULTS["generic_shape"]
            )
            default_effort = _normalize_thinking_level(
                updated_cap.get("thinking_level_default") or prof_defaults.get("thinking_level")
            )
            updated_cap.setdefault("status", "production")
            if updated_cap.get("status") == "candidate":
                updated_cap["status"] = "production"
            updated_cap["modalities"] = sorted(mods)
            updated_cap["max_context_tokens"] = min(max_ctx, 1_048_576)
            updated_cap["supports_structured_output"] = True
            updated_cap["supports_tool_calling"] = True
            updated_cap["thinking_supported"] = True
            updated_cap.setdefault("thinking_enabled", True)
            updated_cap["thinking_level_default"] = default_effort
            updated_cap["thinking_levels"] = _thinking_levels_for(
                default_effort,
                base=list(updated_cap.get("thinking_levels") or ["low", "medium", "high"]),
            )
            updated_cap["local_only"] = True
            updated_cap["capabilities_unknown"] = False
            updated_cap["loop_supported"] = loop_supported
            updated_cap["loop_enabled"] = bool(
                prev_cap.get("loop_enabled", updated_cap.get("loop_enabled", False))
            )
            updated_cap.setdefault("vram_gb_estimate", 22.0)
            updated_cap.setdefault("quality_score", 0.9)
            updated_cap.setdefault("speed_score", 0.7)
        fam_pmax = family.parallel_max
        fam_pchoices = family.parallel_choices
        if family_id in fam_par_map and isinstance(fam_par_map[family_id], dict):
            pinfo = fam_par_map[family_id]
            raw_fmax = pinfo.get("parallel_max")
            if isinstance(raw_fmax, int) and not isinstance(raw_fmax, bool) and raw_fmax >= 1:
                fam_pmax = raw_fmax
                fam_pchoices = _normalize_parallel_presets(fam_pmax, pinfo.get("parallel_choices"))
            else:
                fam_pmax = 1
                fam_pchoices = [1]
        elif (
            family.runtime_profile
            not in ("hy4_shape", "ling32_shape", "nemochonk_shape", "generic_shape", "unknown")
            and server_max is not None
        ):
            fam_pmax = server_max
            fam_pchoices = _normalize_parallel_presets(server_max)
        cinfo = fam_cap_map.get(family_id) if isinstance(fam_cap_map.get(family_id), dict) else None
        is_main_eng = family.runtime_profile in (
            "flash_next_pack",
            "unsloth_budget",
            "gyro_gguf",
            "nvfp4_pack",
        )
        fam_ctxs = (
            _normalize_contexts(cinfo.get("contexts")) if cinfo else None
        ) or family.context_choices
        fam_kv = (
            _normalize_kv_choices(
                cinfo.get("kv_formats") if cinfo else None,
                bool(cinfo.get("has_kv_flag")) if cinfo else False,
                is_main_engine=is_main_eng,
            )
            or family.kv_type_choices
        )
        fam_dr = (
            _normalize_strata_drafting_choices(cinfo, family.runtime_profile)
            or family.drafting_choices
        )
        fam_vdev = (
            _normalize_vision_devices(cinfo.get("vision_devices") if cinfo else None, family_id)
            or family.vision_device_choices
        )
        fam_samp = (
            cinfo.get("default_sampling")
            if cinfo and isinstance(cinfo.get("default_sampling"), dict)
            else family.default_sampling
        )
        fam_vram_res = (
            False
            if family.runtime_profile == "ling32_shape"
            else (True if family.runtime_profile != "unknown" else family.supports_vram_reserve)
        )
        families.append(
            family.model_copy(
                update={
                    "title": str(raw_family.get("title") or family.title),
                    "about": str(raw_family.get("about") or family.about),
                    "upstream_present": True,
                    "origin": "official",
                    "available": available,
                    "unavailable_reason": unavailable_reason,
                    "feed": bool(raw_family.get("feed")),
                    "parallel_max": fam_pmax,
                    "parallel_choices": fam_pchoices,
                    "context_choices": fam_ctxs,
                    "drafting_choices": fam_dr,
                    "kv_type_choices": fam_kv,
                    "vision_device_choices": fam_vdev,
                    "supports_vram_reserve": fam_vram_res,
                    "default_sampling": fam_samp,
                    "capability": updated_cap,
                }
            )
        )
        if not available:
            warnings.append(
                f"Семейство {family_id} недоступно в этой версии Strata: "
                f"{unavailable_reason or 'причина не указана'}"
            )
        for size in raw_family.get("sizes") or []:
            model = size.get("model")
            if not isinstance(model, str):
                warnings.append(f"{family_id}: вариант без корректного model пропущен")
                continue
            setup_id = family.tag + model
            old = previous_variants.get(setup_id)
            curated = curated_variants.get(setup_id)
            previous_family = previous_families.get(family_id)
            profile_promoted = bool(
                previous_family
                and previous_family.runtime_profile == "unknown"
                and family.runtime_profile != "unknown"
            )
            about = size.get("about")
            label = (
                curated.label
                if curated and profile_promoted
                else old.label
                if old
                else f"{model} — {about or 'официальный вариант Strata'}"
            )
            if old is None or profile_promoted:
                default_context = (
                    curated.default_context
                    if curated
                    else _DEFAULT_CONTEXT_BY_RUNTIME.get(family.runtime_profile, 65536)
                )
                recommended_context = curated.recommended_context if curated else None
                min_version = (curated.min_version if curated else None) or family.min_version
            else:
                default_context = old.default_context
                recommended_context = old.recommended_context
                min_version = old.min_version

            # Derive per-variant recommended parameters from live MCP metadata + model-card defaults.
            prof_defaults = _STRATA_PROFILE_DEFAULTS.get(
                family.runtime_profile, _STRATA_PROFILE_DEFAULTS["generic_shape"]
            )
            mcp_sub = next(
                (
                    v
                    for v in size.values()
                    if isinstance(v, dict)
                    and (
                        "context" in v
                        or "contexts" in v
                        or "recommended" in v
                        or "mtp_default" in v
                    )
                ),
                {},
            )
            mcp_ctx = mcp_sub.get("context") if isinstance(mcp_sub, dict) else None
            if isinstance(mcp_ctx, int) and mcp_ctx > 0:
                recommended_context = mcp_ctx
            elif recommended_context is None:
                ram_need = size.get("ram_needed_gb")
                prof_ctx = int(prof_defaults.get("context") or default_context)
                if (
                    family.runtime_profile in ("flash_next_pack", "unsloth_budget", "nvfp4_pack")
                    and isinstance(ram_need, (int, float))
                    and float(ram_need) > 56
                ):
                    prof_ctx = 65536
                recommended_context = prof_ctx
            var_vision = bool(
                size.get("images")
                if size.get("images") is not None
                else ("vision" in (updated_cap.get("modalities") or []))
            )
            var_parallel = int(prof_defaults.get("parallel") or 1)
            if isinstance(mcp_sub, dict) and isinstance(mcp_sub.get("parallel_default"), int):
                var_parallel = max(1, int(mcp_sub["parallel_default"]))
            elif family.runtime_profile == "qwen4_shape" and (
                size.get("format") == "gguf" or model.startswith("UD-")
            ):
                var_parallel = 2
            var_rec_params: dict[str, Any] = {
                "context": int(recommended_context or default_context),
                "vision": var_vision,
                "loop": False,
                "parallel": var_parallel,
                "sampling": dict(prof_defaults["sampling"]),
                "thinking_enabled": bool(updated_cap.get("thinking_enabled", True)),
                "thinking_level": _normalize_thinking_level(
                    updated_cap.get("thinking_level_default") or prof_defaults.get("thinking_level")
                ),
            }
            if prof_defaults.get("mtp_mode") or (
                isinstance(mcp_sub, dict) and mcp_sub.get("mtp_default") is True
            ):
                var_rec_params["mtp_mode"] = str(prof_defaults.get("mtp_mode") or "auto")
            if "turbo_ssd" in prof_defaults:
                var_rec_params["turbo_ssd"] = bool(prof_defaults["turbo_ssd"])
            if "vision_device" in prof_defaults:
                var_rec_params["vision_device"] = str(prof_defaults["vision_device"])
            if "vision_max_pixels" in prof_defaults:
                var_rec_params["vision_max_pixels"] = int(prof_defaults["vision_max_pixels"])
            if isinstance(mcp_sub, dict) and isinstance(mcp_sub.get("recommended"), bool):
                var_rec_params["recommended"] = bool(mcp_sub["recommended"])
            elif model == "IQ2_XS" and family_id == "qwen":
                var_rec_params["recommended"] = True

            variant_available = available and size.get("available", True) is not False
            fam_title = str(raw_family.get("title") or family.title)
            model_group, quant_source = _classify_strata_variant_meta(
                family_id,
                fam_title,
                model,
                str(size.get("about") or label),
                size.get("format"),
            )
            var_pmax: int | None = None
            var_pchoices: list[int] | None = None
            if family.runtime_profile == "qwen4_shape" and (
                size.get("format") == "gguf" or model.startswith("UD-")
            ):
                q4_pinfo = (
                    fam_par_map.get(family_id)
                    if isinstance(fam_par_map.get(family_id), dict)
                    else {}
                )
                raw_main_max = q4_pinfo.get("main_parallel_max") or server_max
                if (
                    isinstance(raw_main_max, int)
                    and not isinstance(raw_main_max, bool)
                    and raw_main_max >= 1
                ):
                    var_pmax = raw_main_max
                    var_pchoices = _normalize_parallel_presets(raw_main_max)
            variants.append(
                StrataVariant(
                    id=old.id if old else setup_id,
                    setup_id=old.setup_id if old else setup_id,
                    family=family_id,
                    model=model,
                    label=label,
                    download_gb=size.get("download_gb"),
                    experts_gb=size.get("experts_gb"),
                    ram_gb=size.get("ram_needed_gb"),
                    prepare_gb=(curated.prepare_gb if curated else old.prepare_gb if old else None),
                    format=size.get("format"),
                    mem_total=bool(size.get("mem_total")),
                    available=variant_available,
                    unavailable_reason=size.get("unavailable_reason") or unavailable_reason,
                    default_context=default_context,
                    recommended_context=recommended_context,
                    min_version=min_version,
                    engine_min=size.get("engine_min"),
                    model_group=model_group,
                    quant_source=quant_source,
                    recommended_params=var_rec_params
                    if family.runtime_profile != "unknown"
                    else None,
                    parallel_max=var_pmax,
                    parallel_choices=var_pchoices,
                    upstream_present=True,
                    origin="official",
                )
            )
    if not families or not variants:
        raise StrataCatalogSourceError("В ответе Strata нет поддерживаемых приложением моделей")
    # Preserve Project Maya and curated Seppia families/variants across Strata MCP refreshes:
    # Strata's MCP only knows upstream Strata families and must never retire Maya/Seppia entries.
    # For Seppia (curated from bundled), bundled is authoritative so retired Seppia variants stay retired.
    seen_family_ids = {f.id for f in families}
    seen_variant_ids = {v.id for v in variants}
    for source_fam in (*bundled.families, *previous.families):
        if source_fam.engine == "seppia":
            if source_fam in bundled.families and source_fam.id not in seen_family_ids:
                families.append(source_fam.model_copy(deep=True))
                seen_family_ids.add(source_fam.id)
        elif source_fam.engine == "maya" and source_fam.id not in seen_family_ids:
            families.append(source_fam.model_copy(deep=True))
            seen_family_ids.add(source_fam.id)
    maya_family_ids = {f.id for f in families if f.engine == "maya"}
    seppia_family_ids = {f.id for f in families if f.engine == "seppia"}
    for source_var in bundled.variants:
        is_seppia_var = source_var.engine == "seppia" or (
            source_var.engine is None and source_var.family in seppia_family_ids
        )
        if (
            is_seppia_var
            and source_var.id not in seen_variant_ids
            and source_var.family in seen_family_ids
        ):
            variants.append(source_var.model_copy(deep=True))
            seen_variant_ids.add(source_var.id)
    for source_var in (*previous.variants, *bundled.variants):
        is_maya_var = source_var.engine == "maya" or (
            source_var.engine is None and source_var.family in maya_family_ids
        )
        if (
            is_maya_var
            and source_var.id not in seen_variant_ids
            and source_var.family in seen_family_ids
        ):
            variants.append(source_var.model_copy(deep=True))
            seen_variant_ids.add(source_var.id)
    catalog = StrataCatalogV1(
        schema_version=1,
        source="official_mcp",
        source_revision=revision,
        fetched_at=datetime.now(UTC).isoformat(),
        feed_revision=None,
        families=families,
        variants=variants,
    )
    return StrataSourceResult(catalog=catalog, warnings=warnings)


async def _run_maya_python_json(code: str) -> dict | None:
    """Best-effort one-shot read-only probe of the installed Project Maya image."""
    from app.ai.providers import maya_lifecycle, strata_lifecycle

    try:
        server = await maya_lifecycle.find_container()
    except Exception:  # noqa: BLE001
        return None
    if server is None:
        return None
    info = await strata_lifecycle._inspect(server["Id"])
    image = (info.get("Config") or {}).get("Image") or server.get("Image")
    if not image:
        return None
    spec = {
        "Image": image,
        "Entrypoint": ["/opt/maya/.venv/bin/python", "-c"],
        "Cmd": [code],
        "Labels": {"aiw.strata.role": "maya-catalog-probe"},
        "HostConfig": {
            "NetworkMode": "none",
            "ReadonlyRootfs": True,
            "Memory": 512 * 1024**2,
            "CapDrop": ["ALL"],
            "SecurityOpt": ["no-new-privileges:true"],
        },
    }
    container_id: str | None = None
    try:
        created = strata_lifecycle._ok(
            await strata_lifecycle._post("/containers/create", json_body=spec),
            "create maya catalog probe",
        ).json()
        container_id = created["Id"]
        strata_lifecycle._ok(
            await strata_lifecycle._post(f"/containers/{container_id}/start"),
            "start maya catalog probe",
            204,
            304,
        )
        wait = await strata_lifecycle._post(
            f"/containers/{container_id}/wait", timeout=_CATALOG_TIMEOUT_S
        )
        if wait.status_code != 200 or wait.json().get("StatusCode") != 0:
            return None
        logs = await strata_lifecycle._get(
            f"/containers/{container_id}/logs", stdout="true", stderr="false"
        )
        raw = _strip_docker_stream_headers(logs.content).decode("utf-8", errors="replace").strip()
        return json.loads(raw) if raw else None
    except Exception:  # noqa: BLE001
        return None
    finally:
        if container_id:
            try:
                await strata_lifecycle._remove(container_id)
            except Exception:  # noqa: BLE001
                pass


def merge_maya_discovery(
    catalog: StrataCatalogV1,
    maya_payload: dict | None,
    *,
    previous: StrataCatalogV1 | None = None,
    min_version: str | None = None,
) -> StrataCatalogV1:
    """Merge dynamically discovered Project Maya families & quants from model_pull + maya_quants."""
    if not isinstance(maya_payload, dict):
        return catalog
    raw_catalog = [r for r in (maya_payload.get("catalog") or []) if isinstance(r, dict)]
    raw_quants = [r for r in (maya_payload.get("quants") or []) if isinstance(r, dict)]
    if not raw_catalog and not raw_quants:
        return catalog

    families = list(catalog.families)
    variants = list(catalog.variants)
    family_idx = {f.id: i for i, f in enumerate(families)}
    variant_by_setup = {v.setup_id.lower(): i for i, v in enumerate(variants)}
    variant_by_id = {v.id.lower(): i for i, v in enumerate(variants)}
    variant_pairs = {(v.family, v.model.lower()) for v in variants}
    if previous is not None:
        variant_pairs.update((v.family, v.model.lower()) for v in previous.variants)

    model_defaults_map: dict[str, dict[str, Any]] = {
        **_MAYA_FALLBACK_MODEL_DEFAULTS,
        **{
            str(k).lower(): v
            for k, v in (maya_payload.get("model_defaults") or {}).items()
            if isinstance(v, dict)
        },
    }
    quant_sampling_map: dict[str, dict[str, Any]] = {
        **_MAYA_FALLBACK_QUANT_SAMPLING,
        **{
            str(k): v
            for k, v in (maya_payload.get("quant_sampling") or {}).items()
            if isinstance(v, dict)
        },
    }
    quant_budget_map: dict[str, int] = {
        **_MAYA_FALLBACK_QUANT_THINK_BUDGET,
        **{
            str(k): int(v)
            for k, v in (maya_payload.get("quant_think_budget") or {}).items()
            if isinstance(v, (int, float))
        },
    }
    family_ctx_map: dict[str, int] = {
        **_MAYA_DEFAULT_CONTEXTS,
        **{
            str(k).lower(): int(v)
            for k, v in (maya_payload.get("family_default_contexts") or {}).items()
            if isinstance(v, int) and v > 0
        },
    }

    # Index official catalog entries (real download sizes + notes) by setup_id.
    cat_by_id: dict[str, dict[str, Any]] = {}
    for item in raw_catalog:
        cid = str(item.get("id") or "").strip()
        if cid:
            cat_by_id[cid.lower()] = item

    # Index maya_quants key/tier by setup_id for exact QUANT_SAMPLING lookup.
    quant_key_by_setup: dict[str, tuple[str, str]] = {}
    for row in raw_quants:
        sid = str(row.get("setup_id") or "").strip().lower()
        if sid:
            quant_key_by_setup[sid] = (str(row.get("key") or ""), str(row.get("tier") or ""))

    # Combine model_pull.catalog entries with maya_quants entries (deduplicated by setup_id).
    entries: list[dict[str, Any]] = []
    seen_entry_ids: set[str] = set()
    for item in raw_catalog:
        cid = str(item.get("id") or "").strip()
        mfam = str(item.get("family") or "").strip().lower()
        if not cid or not mfam or cid.lower() in seen_entry_ids:
            continue
        seen_entry_ids.add(cid.lower())
        name = str(item.get("name") or cid)
        tier = name.split("·", 1)[1].strip() if "·" in name else cid
        qkey, qtier = quant_key_by_setup.get(cid.lower(), ("", tier))
        entries.append(
            {
                "family": mfam,
                "setup_id": cid,
                "key": qkey,
                "tier": qtier or tier,
                "name": name,
                "size_gb": item.get("size_gb"),
                "note": str(item.get("note") or ""),
                "by": str(item.get("by") or "Maya"),
                "section": str(item.get("section") or ""),
                "recommended": bool(item.get("recommended")) if "recommended" in item else False,
            }
        )
    for row in raw_quants:
        mfam = str(row.get("family") or "").strip().lower()
        setup_id = str(row.get("setup_id") or "").strip()
        tier = str(row.get("tier") or "").strip()
        qkey = str(row.get("key") or "").strip()
        if not setup_id or not mfam or setup_id.lower() in seen_entry_ids:
            continue
        seen_entry_ids.add(setup_id.lower())
        cmeta = cat_by_id.get(setup_id.lower()) or {}
        entries.append(
            {
                "family": mfam,
                "setup_id": setup_id,
                "key": qkey,
                "tier": tier or setup_id,
                "name": str(cmeta.get("name") or tier or setup_id),
                "size_gb": cmeta.get("size_gb"),
                "note": str(cmeta.get("note") or ""),
                "by": str(cmeta.get("by") or "Maya"),
                "section": str(cmeta.get("section") or ""),
                "recommended": bool(cmeta.get("recommended")) if "recommended" in cmeta else False,
            }
        )

    # Track vision and parallel capabilities per Maya family from upstream probe + notes.
    has_parallel_probe = (
        "parallel_families" in maya_payload or "single_slot_families" in maya_payload
    )
    probed_par_fams = {
        str(x).strip().lower()
        for x in (maya_payload.get("parallel_families") or [])
        if str(x).strip()
    }
    probed_single_fams = {
        str(x).strip().lower()
        for x in (maya_payload.get("single_slot_families") or [])
        if str(x).strip()
    }
    raw_maya_pmax = maya_payload.get("parallel_max")
    maya_pmax_default = (
        max(1, min(int(raw_maya_pmax), 64))
        if isinstance(raw_maya_pmax, int)
        and not isinstance(raw_maya_pmax, bool)
        and raw_maya_pmax >= 1
        else 8
    )
    has_cap_probe = "family_capabilities" in maya_payload and isinstance(
        maya_payload.get("family_capabilities"), dict
    )
    maya_fam_caps = maya_payload.get("family_capabilities") if has_cap_probe else {}
    family_has_vision: dict[str, bool] = {
        str(f).strip().lower(): True
        for f in (maya_payload.get("vision_families") or [])
        if str(f).strip()
    }
    for entry in entries:
        mfam = entry["family"]
        note_l = entry["note"].lower()
        if "text only" not in note_l and ("reads pictures" in note_l or "vision" in note_l):
            family_has_vision[mfam] = True

    for entry in entries:
        mfam = entry["family"]
        setup_id = entry["setup_id"]
        qkey = entry["key"]
        tier = entry["tier"]
        note = entry["note"]
        note_l = note.lower()
        fmeta = (maya_payload.get("families") or {}).get(mfam) or {}
        fam_id, tag, profile, served, cat_key = _resolve_maya_family_spec(mfam, fmeta)
        supports_vision = mfam in _MAYA_DEFAULT_VISION_FAMILIES or family_has_vision.get(
            mfam, False
        )
        modalities = (
            ["text", "vision", "tool_calling"] if supports_vision else ["text", "tool_calling"]
        )

        # Resolve family & variant recommended sampling, reasoning effort, and thinking budget.
        mdef_key = "glm53" if (mfam == "glm" and setup_id.lower().startswith("glm-5.3-")) else mfam
        fdef = (
            model_defaults_map.get(mdef_key)
            or model_defaults_map.get(mfam)
            or {
                "sampling": {"temperature": 1.0, "top_p": 0.95},
                "effort": "high",
            }
        )
        fam_effort_raw = str(fdef.get("effort") or "high").strip().lower()
        fam_thinking_level = _normalize_thinking_level(fam_effort_raw)
        fam_thinking_levels = _thinking_levels_for(
            fam_thinking_level,
            base=["low", "medium", "high", "max"]
            if fam_id in ("maya_ling", "maya_nemochonk", "glm53_flash")
            else ["low", "medium", "high"],
        )
        var_sampling = dict(
            quant_sampling_map.get(f"{mdef_key}::{qkey}")
            or quant_sampling_map.get(f"{mdef_key}::{tier}")
            or fdef.get("sampling")
            or {"temperature": 1.0, "top_p": 0.95}
        )
        var_think_budget = quant_budget_map.get(f"{mdef_key}::{qkey}") or quant_budget_map.get(
            f"{mdef_key}::{tier}"
        )
        rec_ctx = int(family_ctx_map.get(mfam, 131072))
        var_vision = supports_vision and ("text only" not in note_l)
        if has_parallel_probe and mfam in probed_par_fams:
            fam_pmax_upd: int | None = maya_pmax_default
            fam_pchoices_upd: list[int] | None = _normalize_parallel_presets(maya_pmax_default)
            is_single_slot = mfam == "ik2" and "small" in setup_id.lower()
        elif has_parallel_probe and mfam in probed_single_fams:
            fam_pmax_upd = 1
            fam_pchoices_upd = [1]
            is_single_slot = True
        else:
            fam_pmax_upd = None
            fam_pchoices_upd = None
            is_single_slot = mfam in _MAYA_SINGLE_SLOT_FAMILIES or "one answer at a time" in note_l
        var_parallel = 1 if (is_single_slot or "one answer at a time" in note_l) else 2
        var_pmax_upd: int | None = (
            1 if (has_parallel_probe and mfam == "ik2" and "small" in setup_id.lower()) else None
        )
        var_pchoices_upd: list[int] | None = [1] if var_pmax_upd == 1 else None
        fam_cap_upd: dict[str, Any] = {}
        if has_cap_probe and isinstance(maya_fam_caps.get(mfam), dict):
            mc = maya_fam_caps[mfam]
            mc_ctxs = _normalize_contexts(mc.get("contexts"))
            if mc_ctxs:
                fam_cap_upd["context_choices"] = mc_ctxs
            mc_keys = set(mc.get("keys") or ())
            mc_not_yet = set(mc.get("not_yet") or ())
            if mc_keys:
                if mfam in ("deepseek", "minimax"):
                    fam_cap_upd["supports_vram_reserve"] = True
                else:
                    fam_cap_upd["supports_vram_reserve"] = (
                        "reserve_gb" in mc_keys and "reserve_gb" not in mc_not_yet
                    )
                if mfam == "deepseek":
                    fam_cap_upd["kv_type_choices"] = None
                elif mfam == "minimax":
                    fam_cap_upd["kv_type_choices"] = ["f16", "q8", "q4"]
                elif "kv" in mc_keys and "kv" not in mc_not_yet:
                    fam_cap_upd["kv_type_choices"] = ["f16", "q8"]
                else:
                    fam_cap_upd["kv_type_choices"] = None
                if "draft" in mc_keys and "draft" not in mc_not_yet:
                    if mfam in ("nemochonk", "ling"):
                        fam_cap_upd["drafting_choices"] = [
                            "off",
                            "auto",
                            "mtp",
                            "lookup",
                            "mtp+lookup",
                        ]
                    elif mfam in ("deepseek", "minimax"):
                        fam_cap_upd["drafting_choices"] = [
                            "auto",
                            "dspark",
                            "lookup",
                            "dspark+lookup",
                            "off",
                        ]
                    elif mfam == "glm":
                        fam_cap_upd["drafting_choices"] = ["auto", "mtp", "dflash2", "off"]
                    elif mfam == "qwen":
                        fam_cap_upd["drafting_choices"] = ["mtp", "off"]
                    elif mfam == "ik2":
                        fam_cap_upd["drafting_choices"] = ["auto", "on", "off"]
                    elif mfam in ("qwen4moe", "hy4"):
                        fam_cap_upd["drafting_choices"] = ["off", "auto", "mtp"]
                    else:
                        fam_cap_upd["drafting_choices"] = ["auto", "mtp", "off"]
        var_rec_params: dict[str, Any] = {
            "context": rec_ctx,
            "vision": var_vision,
            "loop": False,
            "parallel": var_parallel,
            "sampling": var_sampling,
            "thinking_enabled": True,
            "thinking_level": fam_thinking_level,
            "reasoning_effort": fam_effort_raw,
        }
        if var_think_budget is not None:
            var_rec_params["thinking_budget"] = int(var_think_budget)
        if mfam in ("nemochonk", "ling", "qwen4moe"):
            var_rec_params["mtp_mode"] = "auto"
        if mfam == "nemochonk":
            var_rec_params["vision_device"] = "gpu"
            var_rec_params["kv_type"] = "f16"
            var_rec_params["drafting"] = "off"
        if entry.get("recommended"):
            var_rec_params["recommended"] = True

        if fam_id not in family_idx:
            title = str(fmeta.get("shown") or fmeta.get("model") or fam_id)
            if "Project Maya" not in title:
                title = f"{title} (Project Maya)"
            max_ctx = (
                1_048_576
                if fam_id == "maya_nemochonk"
                else 262144
                if fam_id in ("maya_ling", "maya_qwen4", "glm53_flash", "deepseek41")
                else 131072
            )
            cap = {
                "status": "production",
                "modalities": modalities,
                "max_context_tokens": max_ctx,
                "supports_structured_output": True,
                "supports_tool_calling": True,
                "thinking_supported": True,
                "thinking_enabled": True,
                "thinking_levels": fam_thinking_levels,
                "thinking_level_default": fam_thinking_level,
                "local_only": True,
                "capabilities_unknown": False,
                "vram_gb_estimate": 22.0,
                "quality_score": 0.92,
                "speed_score": 0.55,
            }
            new_fam = StrataFamily(
                id=fam_id,
                title=title,
                about=f"Официальное семейство Project Maya ({mfam})",
                tag=tag,
                engine="maya",
                kind="maya",
                catalog_key=cat_key,
                served_name=served,
                runtime_profile=profile,  # type: ignore[arg-type]
                setup_policy="default",
                disk_layout="maya_shared",
                min_version=min_version,
                upstream_present=True,
                origin="official",
                available=True,
                parallel_max=fam_pmax_upd,
                parallel_choices=fam_pchoices_upd,
                **fam_cap_upd,
                capability=cap,
            )
            family_idx[fam_id] = len(families)
            families.append(new_fam)
        else:
            idx = family_idx[fam_id]
            existing_fam = families[idx]
            cap = dict(existing_fam.capability or {})
            mods = set(cap.get("modalities") or modalities)
            mods.update({"text", "tool_calling"})
            if supports_vision:
                mods.add("vision")
            cap["modalities"] = sorted(mods)
            cap["status"] = "production"
            cap["supports_structured_output"] = True
            cap["supports_tool_calling"] = True
            cap["thinking_supported"] = True
            cap["thinking_enabled"] = True
            cap["thinking_level_default"] = fam_thinking_level
            cap["thinking_levels"] = _thinking_levels_for(
                fam_thinking_level,
                base=list(cap.get("thinking_levels") or fam_thinking_levels),
            )
            cap["local_only"] = True
            cap["capabilities_unknown"] = False
            fam_update: dict[str, Any] = {
                "upstream_present": True,
                "available": True,
                "capability": cap,
            }
            if fam_pmax_upd is not None:
                fam_update["parallel_max"] = fam_pmax_upd
                fam_update["parallel_choices"] = fam_pchoices_upd
            if fam_cap_upd:
                for ck, cv in fam_cap_upd.items():
                    if cv is not None or ck in ("kv_type_choices", "supports_vram_reserve"):
                        fam_update[ck] = cv
            families[idx] = existing_fam.model_copy(update=fam_update)

        default_dl, default_ram = _MAYA_DEFAULT_SIZES.get(mfam, (100.0, 64.0))
        raw_size = entry.get("size_gb")
        dl_gb = (
            float(raw_size)
            if isinstance(raw_size, (int, float)) and float(raw_size) > 0
            else default_dl
        )
        ram_gb = min(default_ram, max(16.0, round(dl_gb * 0.65, 1)))

        existing_v_idx = variant_by_setup.get(setup_id.lower())
        if existing_v_idx is None:
            existing_v_idx = variant_by_id.get(setup_id.lower())
        model_group, quant_source = _classify_maya_variant_meta(
            fam_id,
            setup_id,
            variants[existing_v_idx].model if existing_v_idx is not None else tier,
            entry["name"],
            entry["by"],
            entry.get("section"),
        )
        if existing_v_idx is not None:
            # Update real download_gb, availability, grouping, and recommended parameters.
            old_v = variants[existing_v_idx]
            updates: dict[str, Any] = {
                "upstream_present": True,
                "available": True,
                "recommended_context": rec_ctx,
                "recommended_params": var_rec_params,
                "model_group": model_group,
                "quant_source": quant_source,
            }
            if isinstance(raw_size, (int, float)) and float(raw_size) > 0:
                updates["download_gb"] = float(raw_size)
            if min_version is None and old_v.min_version is not None:
                updates["min_version"] = None
            if var_pmax_upd is not None:
                updates["parallel_max"] = var_pmax_upd
                updates["parallel_choices"] = var_pchoices_upd
            variants[existing_v_idx] = old_v.model_copy(update=updates)
            continue

        slug_src = setup_id.removeprefix(tag) if tag and setup_id.startswith(tag) else tier
        model_slug = re.sub(r"[^A-Za-z0-9._-]+", "-", slug_src).strip("-") or setup_id
        if (fam_id, model_slug.lower()) in variant_pairs:
            model_slug = re.sub(r"[^A-Za-z0-9._-]+", "-", setup_id).strip("-")
        if (fam_id, model_slug.lower()) in variant_pairs:
            continue
        safe_id = re.sub(r"[^A-Za-z0-9._-]+", "-", setup_id).strip("-")
        if not safe_id or safe_id.lower() in variant_by_id:
            continue
        label_extra = f" · {note}" if note else f" ({entry['by']})"
        new_v = StrataVariant(
            id=safe_id,
            setup_id=setup_id,
            family=fam_id,
            model=model_slug,
            label=f"{tier or setup_id}{label_extra}"[:500],
            download_gb=dl_gb,
            experts_gb=None,
            ram_gb=ram_gb,
            default_context=rec_ctx,
            recommended_context=rec_ctx,
            min_version=min_version,
            engine="maya",
            format="gguf",
            model_group=model_group,
            quant_source=quant_source,
            recommended_params=var_rec_params,
            parallel_max=var_pmax_upd,
            parallel_choices=var_pchoices_upd,
            upstream_present=True,
            origin="official",
            available=True,
        )
        variant_by_setup[setup_id.lower()] = len(variants)
        variant_by_id[safe_id.lower()] = len(variants)
        variant_pairs.add((fam_id, model_slug.lower()))
        variants.append(new_v)

    # Backfill model_group/quant_source on bundled or retired Maya variants too.
    maya_fam_ids = {f.id for f in families if f.engine == "maya"}
    for idx, v in enumerate(variants):
        if (v.engine == "maya" or v.family in maya_fam_ids) and (
            v.model_group is None or v.quant_source is None
        ):
            mg, qs = _classify_maya_variant_meta(v.family, v.setup_id, v.model, "", "")
            if mg != v.model_group or qs != v.quant_source:
                variants[idx] = v.model_copy(
                    update={
                        "model_group": v.model_group if v.model_group is not None else mg,
                        "quant_source": v.quant_source if v.quant_source is not None else qs,
                    }
                )
    return catalog.model_copy(update={"families": families, "variants": variants})


def _ast_eval_simple(node: ast.AST, env: dict[str, Any]) -> Any:
    """Safely evaluate pure Python literals, tuples/lists/dicts, and simple variable refs."""
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, ast.Name):
        if node.id in env:
            return env[node.id]
        raise ValueError(f"unknown name {node.id}")
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
        val = _ast_eval_simple(node.operand, env)
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            return -val if isinstance(node.op, ast.USub) else val
        raise ValueError("unsupported unary op")
    if isinstance(node, (ast.Tuple, ast.List)):
        out = []
        for elt in node.elts:
            if isinstance(elt, ast.Starred):
                starred_val = _ast_eval_simple(elt.value, env)
                if isinstance(starred_val, (tuple, list)):
                    out.extend(starred_val)
            else:
                out.append(_ast_eval_simple(elt, env))
        return tuple(out) if isinstance(node, ast.Tuple) else out
    if isinstance(node, ast.Dict):
        res: dict[Any, Any] = {}
        for k_node, v_node in zip(node.keys, node.values, strict=False):
            if k_node is None:
                continue
            res[_ast_eval_simple(k_node, env)] = _ast_eval_simple(v_node, env)
        return res
    raise ValueError(f"unsupported AST node {type(node).__name__}")


def parse_maya_quants_source(source_text: str) -> dict[str, Any] | None:
    """Safely parse tools/maya_quants.py via AST (zero code execution) into a maya_payload dict."""
    try:
        tree = ast.parse(source_text)
    except SyntaxError:
        return None
    env: dict[str, Any] = {}
    for stmt in tree.body:
        if (
            isinstance(stmt, ast.Assign)
            and len(stmt.targets) == 1
            and isinstance(stmt.targets[0], ast.Name)
        ):
            name = stmt.targets[0].id
            try:
                env[name] = _ast_eval_simple(stmt.value, env)
            except Exception:  # noqa: BLE001
                continue
    raw_fams = env.get("FAMILIES")
    if not isinstance(raw_fams, (tuple, list)) or not raw_fams:
        return None
    model_map = env.get("MODEL") if isinstance(env.get("MODEL"), dict) else {}
    shown_map = env.get("SHOWN") if isinstance(env.get("SHOWN"), dict) else {}
    retired_keys: set[str] = set()
    for rname in ("DS4_1017_RETIRED", "DS4_1214_RETIRED", "DS4_RETIRED"):
        rv = env.get(rname)
        if isinstance(rv, (tuple, list, set)):
            retired_keys.update(str(x) for x in rv)

    quants: list[dict[str, str]] = []
    seen: set[str] = set()
    for attr in (
        "QUANTS",
        "QWEN4_QUANTS",
        "DS4_1214_UD_QUANTS",
        *[k for k in sorted(env) if k.endswith("_QUANTS")],
    ):
        seq = env.get(attr)
        if not isinstance(seq, (tuple, list)):
            continue
        for item in seq:
            if (
                isinstance(item, (tuple, list))
                and len(item) == 4
                and all(isinstance(x, str) for x in item)
            ):
                f, k, t, sid = item
                if k in retired_keys or sid.lower() in seen:
                    continue
                seen.add(sid.lower())
                quants.append({"family": f, "key": k, "tier": t, "setup_id": sid})

    model_defaults: dict[str, Any] = {}
    for k, v in (
        (env.get("MODEL_DEFAULTS") or {}).items()
        if isinstance(env.get("MODEL_DEFAULTS"), dict)
        else []
    ):
        if isinstance(v, (tuple, list)) and len(v) >= 2 and isinstance(v[0], dict):
            model_defaults[str(k)] = {"sampling": dict(v[0]), "effort": str(v[1])}
    quant_sampling: dict[str, Any] = {}
    for k, v in (
        (env.get("QUANT_SAMPLING") or {}).items()
        if isinstance(env.get("QUANT_SAMPLING"), dict)
        else []
    ):
        if isinstance(k, tuple) and len(k) == 2 and isinstance(v, dict):
            quant_sampling[f"{k[0]}::{k[1]}"] = dict(v)
    quant_think_budget: dict[str, int] = {}
    for k, v in (
        (env.get("QUANT_THINK_BUDGET") or {}).items()
        if isinstance(env.get("QUANT_THINK_BUDGET"), dict)
        else []
    ):
        if isinstance(k, tuple) and len(k) == 2 and isinstance(v, (int, float)):
            quant_think_budget[f"{k[0]}::{k[1]}"] = int(v)

    return {
        "families": {
            str(f): {"model": str(model_map.get(f, f)), "shown": str(shown_map.get(f, f))}
            for f in raw_fams
            if isinstance(f, str)
        },
        "quants": quants,
        "catalog": [],
        "model_defaults": model_defaults,
        "quant_sampling": quant_sampling,
        "quant_think_budget": quant_think_budget,
    }


async def _fetch_upstream_maya_quants_best_effort(
    installed_maya_version: str | None,
) -> tuple[dict[str, Any] | None, str | None]:
    """Best-effort fetch of latest upstream Project Maya tools/maya_quants.py when newer or uninstalled."""
    from app.ai.providers import maya_lifecycle

    try:
        latest = await maya_lifecycle.latest_release(force=False)
        tag = latest.get("tag")
        version = latest.get("version")
        if not tag or not version:
            return None, None
        if installed_maya_version and strata_lifecycle.version_tuple(
            installed_maya_version
        ) >= strata_lifecycle.version_tuple(version):
            return None, None
        url = f"https://raw.githubusercontent.com/{maya_lifecycle.REPO}/{tag}/tools/maya_quants.py"
        async with httpx.AsyncClient(timeout=6.0) as client:
            r = await client.get(url)
            if r.status_code != 200 or len(r.text) > 512_000:
                return None, None
        parsed = parse_maya_quants_source(r.text)
        return parsed, version
    except Exception:  # noqa: BLE001
        return None, None


STRATA_FEED_URL = (
    f"https://github.com/{strata_lifecycle.REPO}/releases/latest/download/strata-feed.json"
)
_SHAPE_TO_FAMILY_ID: dict[str, str] = {
    "hy4": "hy4-flash",
    "inkling2": "inkling-2-mini",
    "ling32": "ling-3.2-air",
    "q4_lite": "qwen4-35b-a3b",
    "nemochonk": "nemochonk",
}
_SHAPE_TO_PROFILE: dict[str, str] = {
    "hy4": "hy4_shape",
    "inkling2": "inkling_shape",
    "ling32": "ling32_shape",
    "q4_lite": "qwen4_shape",
    "nemochonk": "nemochonk_shape",
}
_PREVIEW_SIZE_RE = re.compile(
    r"\*\*([A-Za-z0-9._-]+)\*\*\s*\(\s*([0-9]+(?:\.[0-9]+)?)\s*GiB\b|\b(Ultra|Compact|Balanced|Small|Medium|Large)\s*\(\s*([0-9]+(?:\.[0-9]+)?)\s*GiB\b",
    re.IGNORECASE,
)


def _version_tuple(v: str | None) -> tuple[int, ...]:
    if not v or not isinstance(v, str):
        return ()
    cleaned = v.strip().lstrip("vV")
    parts: list[int] = []
    for tok in cleaned.split("."):
        m = re.match(r"(\d+)", tok)
        if not m:
            break
        parts.append(int(m.group(1)))
    return tuple(parts)


def _version_gt(a: str | None, b: str | None) -> bool:
    ta, tb = _version_tuple(a), _version_tuple(b)
    if not ta or not tb:
        return False
    width = max(len(ta), len(tb))
    return ta + (0,) * (width - len(ta)) > tb + (0,) * (width - len(tb))


def _extract_preview_sizes_from_notes(notes: str) -> list[tuple[str, float]]:
    found: list[tuple[str, float]] = []
    seen: set[str] = set()
    for m in _PREVIEW_SIZE_RE.finditer(notes or ""):
        name = (m.group(1) or m.group(3) or "").strip()
        raw_num = m.group(2) or m.group(4)
        if not name or not raw_num or name.lower() in seen:
            continue
        gb = round(float(raw_num) * 1.07374, 1)
        if 0.5 <= gb <= 1000.0:
            seen.add(name.lower())
            found.append((name, gb))
    return found


def parse_strata_feed_models(
    feed: dict[str, Any], *, installed_version: str | None = None
) -> dict[str, Any]:
    app = feed.get("app") if isinstance(feed.get("app"), dict) else {}
    control = feed.get("control") if isinstance(feed.get("control"), dict) else {}
    app_version = str(app.get("version")).strip() if app.get("version") else None
    control_version = str(control.get("version")).strip() if control.get("version") else None
    sequence = feed.get("sequence")
    app_notes = str(app.get("notes") or "")
    if sequence is not None and app_version:
        feed_revision: str | None = f"seq:{sequence}:v{app_version}"
    elif app_version:
        feed_revision = f"v{app_version}"
    elif sequence is not None:
        feed_revision = f"seq:{sequence}"
    else:
        feed_revision = None

    feed_families: list[StrataFamily] = []
    feed_variants: list[StrataVariant] = []
    for item in feed.get("models") or []:
        if not isinstance(item, dict):
            continue
        fam_id = str(item.get("id") or "").strip()
        if not fam_id:
            continue
        raw_fam = str(item.get("family") or "").strip()
        profile = _SHAPE_TO_PROFILE.get(raw_fam) or _SHAPE_TO_PROFILE.get(fam_id) or "generic_shape"
        title = str(item.get("title") or fam_id)
        about = str(item.get("about") or "Модель из подписанного фида обновлений Strata")
        min_eng = str(item.get("min_engine")).strip() if item.get("min_engine") else None
        min_ver = (
            app_version
            if (min_eng and control_version and _version_gt(min_eng, control_version))
            else min_eng
            if (min_eng and _version_tuple(min_eng))
            else None
        )
        safe_key = re.sub(r"[^a-z0-9]+", "_", fam_id.lower()).strip("_") or "model"
        modalities = ["text", "tool_calling"]
        if item.get("pictures"):
            modalities = ["text", "vision", "tool_calling"]
        ctx = int(item.get("context") or 131072)
        feed_families.append(
            StrataFamily(
                id=fam_id,
                title=title,
                about=about,
                tag=f"{fam_id}-",
                kind="shape",
                catalog_key=f"strata_{safe_key}",
                served_name=fam_id,
                runtime_profile=profile,  # type: ignore[arg-type]
                setup_policy="default",
                disk_layout="strata_standard",
                min_version=min_ver,
                upstream_present=True,
                origin="official",
                available=True,
                feed=True,
                capability={
                    "status": "candidate",
                    "modalities": modalities,
                    "max_context_tokens": min(max(ctx, 8192), 1_048_576),
                    "supports_structured_output": True,
                    "supports_tool_calling": True,
                    "thinking_supported": True,
                    "thinking_enabled": True,
                    "local_only": True,
                    "vram_gb_estimate": 22.0,
                    "quality_score": 0.88,
                    "speed_score": 0.7,
                    "notes": f"Discovered from signed Strata update feed ({fam_id}).",
                },
            )
        )
        for q in item.get("quants") or []:
            if not isinstance(q, dict):
                continue
            model = str(q.get("id") or q.get("model") or q.get("name") or "").strip()
            if not model:
                continue
            raw_gb = q.get("download_gb")
            if isinstance(raw_gb, (int, float)) and float(raw_gb) > 0:
                download_gb = round(float(raw_gb), 1)
            else:
                raw_bytes = q.get("bytes") or q.get("size") or 0
                download_gb = (
                    round(float(raw_bytes) / 1e9, 1)
                    if isinstance(raw_bytes, (int, float)) and float(raw_bytes) > 0
                    else 1.0
                )
            raw_ram = q.get("ram_gb")
            ram_gb = (
                round(float(raw_ram), 1)
                if isinstance(raw_ram, (int, float)) and float(raw_ram) > 0
                else max(8.0, round(download_gb * 0.7, 1))
            )
            vid = f"{fam_id}-{model}"
            feed_variants.append(
                StrataVariant(
                    id=vid,
                    setup_id=vid,
                    family=fam_id,
                    model=model,
                    label=str(q.get("label") or model),
                    download_gb=download_gb,
                    ram_gb=ram_gb,
                    min_version=min_ver,
                    upstream_present=True,
                    origin="official",
                    available=True,
                )
            )

    shape_pkgs = (
        (feed.get("shape_engines") or {}).get("packages")
        if isinstance(feed.get("shape_engines"), dict)
        else []
    ) or []
    cuda_shapes = {
        str(p.get("shape")).strip()
        for p in shape_pkgs
        if isinstance(p, dict)
        and p.get("shape")
        and p.get("platform") == "linux-x86_64"
        and p.get("backend") == "cuda"
    }
    if not cuda_shapes:
        cuda_shapes = {
            str(p.get("shape")).strip()
            for p in shape_pkgs
            if isinstance(p, dict) and p.get("shape")
        }
    return {
        "app_version": app_version,
        "control_version": control_version,
        "sequence": sequence,
        "feed_revision": feed_revision,
        "app_notes": app_notes,
        "feed_families": feed_families,
        "feed_variants": feed_variants,
        "shapes": sorted(cuda_shapes),
    }


def merge_strata_feed_discovery(
    catalog: StrataCatalogV1,
    feed: dict[str, Any],
    *,
    installed_version: str | None = None,
    previous: StrataCatalogV1 | None = None,
) -> tuple[StrataCatalogV1, list[str]]:
    del previous
    parsed = parse_strata_feed_models(feed, installed_version=installed_version)
    families = list(catalog.families)
    variants = list(catalog.variants)
    warnings: list[str] = []
    existing_fam_ids = {f.id for f in families}
    existing_var_ids = {v.id for v in variants}

    for fam in parsed["feed_families"]:
        if fam.id not in existing_fam_ids:
            families.append(fam)
            existing_fam_ids.add(fam.id)
    for var in parsed["feed_variants"]:
        if var.id not in existing_var_ids and var.family in existing_fam_ids:
            variants.append(var)
            existing_var_ids.add(var.id)

    app_version = parsed["app_version"]
    is_newer = bool(
        app_version and (not installed_version or _version_gt(app_version, installed_version))
    )
    if is_newer and app_version:
        preview_names: list[str] = []
        preview_sizes = _extract_preview_sizes_from_notes(parsed["app_notes"]) or [
            ("Default", 40.0)
        ]
        for shape in parsed["shapes"]:
            fam_id = _SHAPE_TO_FAMILY_ID.get(shape, shape)
            if fam_id in existing_fam_ids:
                continue
            profile = _SHAPE_TO_PROFILE.get(shape, "generic_shape")
            safe_key = re.sub(r"[^a-z0-9]+", "_", fam_id.lower()).strip("_") or "model"
            families.append(
                StrataFamily(
                    id=fam_id,
                    title=f"{shape} (Strata {app_version})",
                    about=f"Новое семейство в релизе Strata v{app_version}. Обновите движок на вкладке «Движки».",
                    tag=f"{fam_id}-",
                    kind="shape",
                    catalog_key=f"strata_{safe_key}",
                    served_name=fam_id,
                    runtime_profile=profile,  # type: ignore[arg-type]
                    setup_policy="default",
                    disk_layout="strata_standard",
                    min_version=app_version,
                    upstream_present=True,
                    origin="official",
                    available=True,
                    feed=True,
                    capability={
                        "status": "candidate",
                        "modalities": ["text", "tool_calling"],
                        "max_context_tokens": 131072,
                        "supports_structured_output": True,
                        "supports_tool_calling": True,
                        "thinking_supported": True,
                        "thinking_enabled": True,
                        "local_only": True,
                        "vram_gb_estimate": 22.0,
                        "quality_score": 0.88,
                        "speed_score": 0.7,
                        "notes": f"Preview from Strata v{app_version} update feed ({shape}).",
                    },
                )
            )
            existing_fam_ids.add(fam_id)
            preview_names.append(fam_id)
            for model, gb in preview_sizes:
                vid = f"{fam_id}-{model}"
                if vid in existing_var_ids:
                    continue
                variants.append(
                    StrataVariant(
                        id=vid,
                        setup_id=vid,
                        family=fam_id,
                        model=model,
                        label=f"{model} (требуется Strata {app_version}+)",
                        download_gb=gb,
                        ram_gb=max(8.0, round(gb * 0.7, 1)),
                        min_version=app_version,
                        upstream_present=True,
                        origin="official",
                        available=True,
                    )
                )
                existing_var_ids.add(vid)
        if preview_names:
            warnings.append(
                f"В Strata v{app_version} появились новые модели ({', '.join(preview_names)}) — "
                "обновите движок на вкладке «Движки»"
            )
        else:
            warnings.append(
                f"Доступен релиз Strata v{app_version} (установлен {installed_version}) — "
                "обновите движок на вкладке «Движки»"
            )

    updated = catalog.model_copy(
        update={
            "families": families,
            "variants": variants,
            "feed_revision": parsed["feed_revision"] or catalog.feed_revision,
        }
    )
    return updated, warnings


async def _fetch_upstream_strata_feed_best_effort() -> dict[str, Any] | None:
    try:
        async with httpx.AsyncClient(timeout=6.0, follow_redirects=True) as client:
            r = await client.get(STRATA_FEED_URL)
            if r.status_code != 200 or len(r.text) > 2_000_000:
                return None
            data = r.json()
            return data if isinstance(data, dict) else None
    except Exception:  # noqa: BLE001
        return None


async def load_official_catalog() -> StrataSourceResult:
    from app.ai.providers import maya_lifecycle

    warnings: list[str] = []
    strata_err: Exception | None = None
    strata_payload: dict | None = None
    strata_server: dict | None = None
    try:
        strata_payload, strata_server = await _run_python_json(_MCP_CATALOG)
    except Exception as exc:  # noqa: BLE001
        strata_err = exc
        warnings.append(f"Strata недоступна при чтении каталога: {str(exc)[:200]}")

    maya_server: dict | None = None
    try:
        maya_server = await maya_lifecycle.server_version()
    except Exception:  # noqa: BLE001
        maya_server = None
    maya_payload = await _run_maya_python_json(_MAYA_CATALOG_CODE)
    strata_feed = await _fetch_upstream_strata_feed_best_effort()

    upstream_maya_payload: dict | None = None
    upstream_maya_version: str | None = None
    if strata_payload is not None or maya_payload is not None:
        installed_maya_ver = (maya_server or {}).get("version") if maya_payload else None
        (
            upstream_maya_payload,
            upstream_maya_version,
        ) = await _fetch_upstream_maya_quants_best_effort(installed_maya_ver)

    if strata_payload is None and maya_payload is None and strata_feed is None:
        if isinstance(strata_err, StrataCatalogSourceError):
            raise strata_err
        raise StrataCatalogSourceError(
            str(strata_err)
            if strata_err
            else "Не найдены установленные образы Strata или Project Maya"
        )

    revision = source_revision(strata_server, maya_server=maya_server)
    if strata_payload is not None:
        result = parse_model_table(
            strata_payload,
            previous=current_catalog(),
            revision=revision,
        )
        warnings.extend(result.warnings)
        catalog = result.catalog
    else:
        catalog = current_catalog().model_copy(
            update={
                "source": "official_mcp",
                "source_revision": revision,
                "fetched_at": datetime.now(UTC),
            }
        )

    if maya_payload:
        catalog = merge_maya_discovery(catalog, maya_payload, previous=current_catalog())
    if upstream_maya_payload and upstream_maya_version:
        catalog = merge_maya_discovery(
            catalog,
            upstream_maya_payload,
            previous=current_catalog(),
            min_version=upstream_maya_version,
        )
    if strata_feed:
        catalog, feed_warnings = merge_strata_feed_discovery(
            catalog,
            strata_feed,
            installed_version=(strata_server or {}).get("version"),
            previous=current_catalog(),
        )
        warnings.extend(feed_warnings)
    return StrataSourceResult(catalog=catalog, warnings=warnings)


async def refresh_catalog_best_effort() -> None:
    """Refresh and persist the dynamic Strata + Project Maya catalog if possible."""
    from app.ai.providers import strata_catalog_store
    from app.db.session import _get_session_factory

    try:
        async with _get_session_factory()() as db:
            await strata_catalog_store.refresh_strata_catalog(db, load_official_catalog)
    except Exception:  # noqa: BLE001
        pass


def _remove_code(setup_id: str, *, confirm: bool) -> str:
    # Values come only from the validated local catalog, never directly from HTTP/upstream.
    # Docker keeps run configs in /data/install; the MCP default root is the source tree.
    # Upstream Strata 0.2.x omits --engram (63 GiB Hy4-Flash-Engram) from FILE_FLAGS.
    return (
        "import json, pathlib; from tools.strata_mcp import Strata, Tools; "
        "Strata.FILE_FLAGS = tuple(dict.fromkeys((*Strata.FILE_FLAGS, '--engram', '--drafter-file'))); "
        "_orig_ar = Strata.allowed_roots; "
        "Strata.allowed_roots = lambda self: [*_orig_ar(self), pathlib.Path('/mnt/scratch-nvme/strata/Strata-data').resolve()]; "
        "print(json.dumps(Tools(Strata(root='/data/install', src='/opt/strata/terminal'))"
        f".strata_remove(model={setup_id!r}, confirm={confirm!r}), ensure_ascii=False, default=str))"
    )


async def validate_install_plan(variant: dict) -> dict:
    """Ask the installed release to validate a newly discovered variant without starting it."""
    args = [
        "strata",
        "launch",
        "--plan",
        "--family",
        variant["family"],
        "--model",
        variant["model"],
        "--output",
        "json",
    ]
    code = (
        "import json, subprocess; "
        f"r=subprocess.run({args!r}, capture_output=True, text=True, timeout=110); "
        "print(json.dumps({'returncode': r.returncode, 'stdout': r.stdout, 'stderr': r.stderr}))"
    )
    result, _server = await _run_python_json(code)
    if result.get("returncode") != 0:
        raise StrataCatalogSourceError(
            f"Strata не подтвердила установку {variant['id']}: {result.get('stderr') or result.get('stdout')}"
        )
    try:
        plan = json.loads(result.get("stdout") or "{}")
    except ValueError as exc:
        raise StrataCatalogSourceError("Strata launch --plan вернул невалидный JSON") from exc
    if not isinstance(plan, dict) or plan.get("error"):
        raise StrataCatalogSourceError(f"Strata отклонила установку {variant['id']}: {plan}")
    return plan


async def remove_official_variant(variant: dict) -> dict:
    """Run Strata's own plan/apply removal; never interpret or execute returned paths."""
    setup_id = variant.get("setup_id") or variant["id"]
    plan_result, _server = await _run_python_json(_remove_code(setup_id, confirm=False))
    plan = plan_result.get("plan") or {}
    if plan_result.get("error") or plan.get("model") != setup_id.lower():
        raise StrataCatalogSourceError(f"Strata запретила удаление {variant['id']}: {plan_result}")
    result, _server = await _run_python_json(_remove_code(setup_id, confirm=True), write_data=True)
    if result.get("error") or result.get("failed"):
        raise StrataCatalogSourceError(f"Strata не удалила {variant['id']} полностью: {result}")
    return result
