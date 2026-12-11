"""Read the official model catalog from the installed Strata image."""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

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
    "import json; from tools.strata_mcp import Strata, Tools; "
    "print(json.dumps(Tools(Strata()).strata_models(), ensure_ascii=False, default=str))"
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
    server: dict[str, Any] | None, *, maya_server: dict[str, Any] | None = None
) -> str:
    payload: dict[str, Any] = {
        "version": (server or {}).get("version"),
        "commit": (server or {}).get("commit"),
        "image_id": (server or {}).get("image_id"),
    }
    if maya_server:
        payload["maya_version"] = maya_server.get("version")
        payload["maya_image_id"] = maya_server.get("image_id")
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
    "ling32_shape": 32768,
    "qwen4_shape": 131072,
    "generic_shape": 65536,
}

_MAYA_CATALOG_CODE = (
    "import json, sys\n"
    "from pathlib import Path\n"
    "sys.path.insert(0, '/opt/maya/tools')\n"
    "sys.path.insert(0, '/opt/maya')\n"
    "import maya_quants as mq\n"
    "out = {'families': {}, 'quants': [], 'catalog': []}\n"
    "out['families'] = {f: {'model': mq.MODEL.get(f, f), 'shown': mq.SHOWN.get(f, f)} for f in mq.FAMILIES}\n"
    "out['quants'] = [{'family': f, 'key': k, 'tier': t, 'setup_id': sid} for f, k, t, sid in mq.QUANTS]\n"
    "out['quants'] += [{'family': f, 'key': k, 'tier': t, 'setup_id': sid} for f, k, t, sid in getattr(mq, 'QWEN4_QUANTS', ())]\n"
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
    "    import qwen4moe_setup as _q4s\n"
    "    if _q4s.serves_pictures(maya.qwen4_engine_flags()):\n"
    "        out['vision_families'].append('qwen4moe')\n"
    "except Exception:\n"
    "    pass\n"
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
}

_MAYA_DEFAULT_VISION_FAMILIES = frozenset({"glm", "deepseek", "qwen", "ling", "qwen4moe"})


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
    if any(bool(s.get("mem_total")) for s in valid_sizes):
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
            family_id not in curated_families and family.runtime_profile == "unknown"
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
            updated_cap.setdefault("status", "production")
            if updated_cap.get("status") == "candidate":
                updated_cap["status"] = "production"
            updated_cap["modalities"] = sorted(mods)
            updated_cap["max_context_tokens"] = min(max_ctx, 1_048_576)
            updated_cap["supports_structured_output"] = True
            updated_cap["supports_tool_calling"] = True
            updated_cap["thinking_supported"] = True
            updated_cap.setdefault("thinking_enabled", True)
            updated_cap.setdefault("thinking_levels", ["low", "medium", "high"])
            updated_cap["local_only"] = True
            updated_cap["capabilities_unknown"] = False
            updated_cap["loop_supported"] = loop_supported
            updated_cap["loop_enabled"] = bool(
                prev_cap.get("loop_enabled", updated_cap.get("loop_enabled", False))
            )
            updated_cap.setdefault("vram_gb_estimate", 22.0)
            updated_cap.setdefault("quality_score", 0.9)
            updated_cap.setdefault("speed_score", 0.7)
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
            variant_available = available and size.get("available", True) is not False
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
                    upstream_present=True,
                    origin="official",
                )
            )
    if not families or not variants:
        raise StrataCatalogSourceError("В ответе Strata нет поддерживаемых приложением моделей")
    # Preserve Project Maya families and variants across Strata MCP refreshes:
    # Strata's MCP only knows upstream Strata families and must never retire Maya entries.
    seen_family_ids = {f.id for f in families}
    seen_variant_ids = {v.id for v in variants}
    for source_fam in (*previous.families, *bundled.families):
        if source_fam.engine == "maya" and source_fam.id not in seen_family_ids:
            families.append(source_fam.model_copy(deep=True))
            seen_family_ids.add(source_fam.id)
    maya_family_ids = {f.id for f in families if f.engine == "maya"}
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

    # Index official catalog entries (real download sizes + notes) by setup_id.
    cat_by_id: dict[str, dict[str, Any]] = {}
    for item in raw_catalog:
        cid = str(item.get("id") or "").strip()
        if cid:
            cat_by_id[cid.lower()] = item

    # Combine model_pull.catalog entries with maya_quants entries (deduplicated by setup_id).
    entries: list[dict[str, Any]] = []
    seen_entry_ids: set[str] = set()
    for item in raw_catalog:
        cid = str(item.get("id") or "").strip()
        mfam = str(item.get("family") or "").strip().lower()
        if not cid or mfam not in _MAYA_FAMILY_MAP or cid.lower() in seen_entry_ids:
            continue
        seen_entry_ids.add(cid.lower())
        name = str(item.get("name") or cid)
        tier = name.split("·", 1)[1].strip() if "·" in name else cid
        entries.append(
            {
                "family": mfam,
                "setup_id": cid,
                "tier": tier,
                "name": name,
                "size_gb": item.get("size_gb"),
                "note": str(item.get("note") or ""),
                "by": str(item.get("by") or "Maya"),
            }
        )
    for row in raw_quants:
        mfam = str(row.get("family") or "").strip().lower()
        setup_id = str(row.get("setup_id") or "").strip()
        tier = str(row.get("tier") or "").strip()
        if not setup_id or mfam not in _MAYA_FAMILY_MAP or setup_id.lower() in seen_entry_ids:
            continue
        seen_entry_ids.add(setup_id.lower())
        cmeta = cat_by_id.get(setup_id.lower()) or {}
        entries.append(
            {
                "family": mfam,
                "setup_id": setup_id,
                "tier": tier or setup_id,
                "name": str(cmeta.get("name") or tier or setup_id),
                "size_gb": cmeta.get("size_gb"),
                "note": str(cmeta.get("note") or ""),
                "by": str(cmeta.get("by") or "Maya"),
            }
        )

    # Track vision capability per Maya family from upstream probe + notes.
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
        tier = entry["tier"]
        note = entry["note"]
        fam_id, tag, profile, served, cat_key = _MAYA_FAMILY_MAP[mfam]
        supports_vision = mfam in _MAYA_DEFAULT_VISION_FAMILIES or family_has_vision.get(
            mfam, False
        )
        modalities = (
            ["text", "vision", "tool_calling"] if supports_vision else ["text", "tool_calling"]
        )
        fmeta = (maya_payload.get("families") or {}).get(mfam) or {}
        if fam_id not in family_idx:
            title = str(fmeta.get("shown") or fmeta.get("model") or fam_id)
            if "Project Maya" not in title:
                title = f"{title} (Project Maya)"
            thinking_levels = (
                ["low", "medium", "high", "max"]
                if fam_id == "maya_ling"
                else ["low", "medium", "high"]
            )
            cap = {
                "status": "production",
                "modalities": modalities,
                "max_context_tokens": 131072,
                "supports_structured_output": True,
                "supports_tool_calling": True,
                "thinking_supported": True,
                "thinking_enabled": True,
                "thinking_levels": thinking_levels,
                "local_only": True,
                "capabilities_unknown": False,
                "vram_gb_estimate": 22.0,
                "quality_score": 0.92,
                "speed_score": 0.55,
            }
            if fam_id == "maya_ling":
                cap["thinking_level_default"] = "medium"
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
                upstream_present=True,
                origin="official",
                available=True,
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
            if fam_id == "maya_ling":
                cap["thinking_enabled"] = True
                cap["thinking_levels"] = ["low", "medium", "high", "max"]
                cap.setdefault("thinking_level_default", "medium")
            else:
                cap.setdefault("thinking_enabled", True)
                cap.setdefault("thinking_levels", ["low", "medium", "high"])
            cap["local_only"] = True
            cap["capabilities_unknown"] = False
            families[idx] = existing_fam.model_copy(
                update={"upstream_present": True, "available": True, "capability": cap}
            )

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
        if existing_v_idx is not None:
            # Update real download_gb and availability on existing Maya variant.
            old_v = variants[existing_v_idx]
            updates: dict[str, Any] = {"upstream_present": True, "available": True}
            if isinstance(raw_size, (int, float)) and float(raw_size) > 0:
                updates["download_gb"] = float(raw_size)
            variants[existing_v_idx] = old_v.model_copy(update=updates)
            continue

        import re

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
            default_context=131072,
            engine="maya",
            format="gguf",
            upstream_present=True,
            origin="official",
            available=True,
        )
        variant_by_setup[setup_id.lower()] = len(variants)
        variant_by_id[safe_id.lower()] = len(variants)
        variant_pairs.add((fam_id, model_slug.lower()))
        variants.append(new_v)
    return catalog.model_copy(update={"families": families, "variants": variants})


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

    if strata_payload is None and maya_payload is None:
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
