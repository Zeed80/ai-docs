from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import structlog
import yaml

from app.ai.schemas import (
    AITask,
    Modality,
    ModelCapability,
    ModelStatus,
    ProviderConfig,
    ProviderKind,
    RegistrySnapshot,
    TaskRoute,
)

logger = structlog.get_logger()

# Redis overlay key for models added at runtime (downloaded/registered via the
# Библиотека UI). Merged on top of the YAML catalog so runtime models become
# selectable in routing without editing the file.
_CATALOG_OVERLAY_KEY = "model_catalog_overlay"
# Per-model thinking toggle overrides ({model_key: bool}). Kept separate from the
# full-model overlay so a YAML model's CoT flag can be flipped from the UI without
# shadowing the rest of its (canonical) YAML definition.
_THINKING_OVERLAY_KEY = "model_thinking_overrides"

# Возможности, ПРОВЕРЕННЫЕ живой пробой. Отдельный оверлей, а не
# `model_catalog_overlay`: тот применяется через `setdefault`, поэтому запись,
# определённую в model_registry.yaml, он исправить не может в принципе — YAML
# всегда выигрывает. Тот же механизм, что у thinking-оверрайдов, по той же
# причине.
_CAPABILITY_OVERLAY_KEY = "model_capability_overrides"


def _load_catalog_overlay() -> dict[str, dict[str, Any]]:
    """Return runtime-added model entries keyed by model name."""
    try:
        from app.utils.redis_client import get_sync_redis

        raw = get_sync_redis().get(_CATALOG_OVERLAY_KEY)
        return json.loads(raw) if raw else {}
    except Exception:
        return {}


def _save_catalog_overlay(overlay: dict[str, dict[str, Any]]) -> None:
    try:
        from app.utils.redis_client import get_sync_redis

        get_sync_redis().set(_CATALOG_OVERLAY_KEY, json.dumps(overlay, ensure_ascii=False))
    except Exception as exc:
        logger.warning("model_catalog_overlay_write_failed", error=str(exc))


def _load_capability_overrides() -> dict[str, dict[str, Any]]:
    """Проверенные пробой возможности моделей.

    Каталог заполняется автоматически и ошибается в обе стороны: на этом стенде
    `ollama_cloud deepseek-v3.1` числился без зрения и при этом прочитал
    чертёж, а `openrouter minimax-m3:free` объявлен пригодным и строгую схему
    не держит. Проба — единственный источник, которому можно верить, поэтому
    её результат хранится отдельно и применяется поверх YAML.
    """
    try:
        from app.utils.redis_client import get_sync_redis

        raw = get_sync_redis().get(_CAPABILITY_OVERLAY_KEY)
        data = json.loads(raw) if raw else {}
    except Exception:
        return {}
    return {key: value for key, value in data.items() if isinstance(value, dict)}


def set_capability_override(
    model_key: str,
    *,
    modalities: list[str] | None = None,
    supports_structured_output: bool | None = None,
    supports_tool_calling: bool | None = None,
    supports_multi_image: bool | None = None,
    loop_supported: bool | None = None,
    loop_enabled: bool | None = None,
    checked_at: str | None = None,
) -> None:
    """Записать результат пробы. ``None`` — «не определяли», а не «не умеет».

    Разница существенная: инфраструктурная икота не должна закешироваться как
    приговор модели.
    """
    try:
        from app.utils.redis_client import get_sync_redis

        overrides = _load_capability_overrides()
        current = dict(overrides.get(model_key) or {})
        if modalities is not None:
            current["modalities"] = sorted(set(modalities))
        if supports_structured_output is not None:
            current["supports_structured_output"] = bool(supports_structured_output)
        if supports_tool_calling is not None:
            current["supports_tool_calling"] = bool(supports_tool_calling)
        if supports_multi_image is not None:
            current["supports_multi_image"] = bool(supports_multi_image)
        if loop_supported is not None:
            current["loop_supported"] = bool(loop_supported)
        if loop_enabled is not None:
            current["loop_enabled"] = bool(loop_enabled)
        if checked_at is not None:
            current["checked_at"] = checked_at
        overrides[model_key] = current
        get_sync_redis().set(_CAPABILITY_OVERLAY_KEY, json.dumps(overrides, ensure_ascii=False))
    except Exception as exc:  # noqa: BLE001
        logger.warning("model_capability_override_write_failed", key=model_key, error=str(exc))


def _load_thinking_overrides() -> dict[str, dict[str, Any]]:
    """Return per-model thinking overrides, normalized to
    ``{enabled, level, levels}``.

    Legacy entries are a plain ``bool`` (pre-level format); mid-generation
    entries are ``{"enabled": bool, "level": str|None}``; current entries
    add ``"levels": list[str]|None`` — the live-probed/manually-determined
    reasoning-effort level LIST (distinct from ``level``, the single
    default-pick). ``levels`` is the mechanism that lets a probe result
    apply to a ``model_registry.yaml``-defined model too (unlike the
    catalog overlay, which YAML always wins over) — see
    ``ModelCapability.thinking_levels_probed`` / the apply-loop below.
    All shapes must keep loading forever — this overlay is rehydrated from
    Postgres on every startup, so old rows never get a backfill pass.
    """
    try:
        from app.utils.redis_client import get_sync_redis

        raw = get_sync_redis().get(_THINKING_OVERLAY_KEY)
        data = json.loads(raw) if raw else {}
    except Exception:
        return {}
    normalized: dict[str, dict[str, Any]] = {}
    for key, value in data.items():
        if isinstance(value, bool):
            normalized[key] = {"enabled": value, "level": None, "levels": None}
        elif isinstance(value, dict):
            normalized[key] = {
                "enabled": value.get("enabled"),
                "level": value.get("level"),
                "levels": value.get("levels"),
            }
    return normalized


def set_thinking_override(
    model_key: str,
    enabled: bool | None = None,
    level: str | None = None,
    levels: list[str] | None = None,
) -> None:
    """Persist per-model thinking-override fields (applied on every registry
    load). Any of ``enabled``/``level``/``levels`` may be omitted (``None``)
    to leave that aspect untouched — e.g. the discovery loop's automatic
    level probe writes only ``levels``, never touching a human's
    enabled/level choice for the same model.
    """
    try:
        from app.utils.redis_client import get_sync_redis

        overrides = _load_thinking_overrides()
        current = overrides.get(model_key, {"enabled": None, "level": None, "levels": None})
        if enabled is not None:
            current["enabled"] = bool(enabled)
        if level is not None:
            current["level"] = level
        if levels is not None:
            current["levels"] = levels
        overrides[model_key] = current
        get_sync_redis().set(_THINKING_OVERLAY_KEY, json.dumps(overrides, ensure_ascii=False))
    except Exception as exc:
        logger.warning("model_thinking_override_write_failed", error=str(exc))


# Per-model pin to a provider node ({model_key: instance_name|""}).
_PREFERRED_INSTANCE_KEY = "model_preferred_instances"


def _load_preferred_instances() -> dict[str, str]:
    try:
        from app.utils.redis_client import get_sync_redis

        raw = get_sync_redis().get(_PREFERRED_INSTANCE_KEY)
        return json.loads(raw) if raw else {}
    except Exception:
        return {}


def set_preferred_instance(model_key: str, instance_name: str | None) -> None:
    """Pin a model to a provider node (instance name), or clear with None/""."""
    try:
        from app.utils.redis_client import get_sync_redis

        prefs = _load_preferred_instances()
        if instance_name:
            prefs[model_key] = instance_name
        else:
            prefs.pop(model_key, None)
        get_sync_redis().set(_PREFERRED_INSTANCE_KEY, json.dumps(prefs, ensure_ascii=False))
    except Exception as exc:
        logger.warning("model_preferred_instance_write_failed", error=str(exc))


_REGISTRY_CACHE_KEY: tuple[str, int, tuple[Any, ...]] | None = None
_REGISTRY_CACHE_VAL: ModelRegistry | None = None


def _redis_overlay_snapshot() -> tuple[Any, ...] | None:
    """Single Redis MGET for all 4 registry overlay keys; None if unavailable."""
    try:
        from app.utils.redis_client import get_sync_redis

        client = get_sync_redis()
        if not hasattr(client, "mget"):
            return None
        vals = client.mget(
            _CATALOG_OVERLAY_KEY,
            _CAPABILITY_OVERLAY_KEY,
            _THINKING_OVERLAY_KEY,
            _PREFERRED_INSTANCE_KEY,
        )
        return tuple(v if isinstance(v, (bytes, str)) else None for v in vals)
    except Exception:
        return None


class ModelRegistry:
    def __init__(
        self,
        providers: dict[ProviderKind, ProviderConfig],
        models: dict[str, ModelCapability],
        routes: dict[AITask, TaskRoute],
    ) -> None:
        self.providers = providers
        self.models = models
        self.routes = routes

    @classmethod
    def from_yaml(cls, path: str | Path) -> ModelRegistry:
        global _REGISTRY_CACHE_KEY, _REGISTRY_CACHE_VAL
        registry_path = Path(path)
        if not registry_path.exists() and str(registry_path).startswith("backend/"):
            registry_path = Path(str(registry_path).removeprefix("backend/"))
        if not registry_path.exists():
            # Путь передают относительным, поэтому он зависел от рабочего
            # каталога процесса: под одним CWD каталог моделей читается, под
            # другим — FileNotFoundError, и вызывающий код молча решает, что
            # моделей нет. Последнее средство — найти файл рядом с модулем.
            beside = Path(__file__).resolve().parent / "config" / registry_path.name
            if beside.exists():
                registry_path = beside
        try:
            mtime_ns = registry_path.stat().st_mtime_ns
        except OSError:
            mtime_ns = -1
        overlay_snap = _redis_overlay_snapshot()
        cache_key = (
            (str(registry_path), mtime_ns, overlay_snap) if overlay_snap is not None else None
        )
        if (
            cache_key is not None
            and _REGISTRY_CACHE_KEY == cache_key
            and _REGISTRY_CACHE_VAL is not None
        ):
            cached = _REGISTRY_CACHE_VAL
            return cls(
                providers=dict(cached.providers),
                models={k: v.model_copy() for k, v in cached.models.items()},
                routes=dict(cached.routes),
            )
        raw = yaml.safe_load(registry_path.read_text(encoding="utf-8"))
        providers = {
            ProviderKind(key): ProviderConfig(kind=ProviderKind(key), **value)
            for key, value in raw.get("providers", {}).items()
        }
        raw_models = dict(raw.get("models", {}))
        # Merge runtime-added models (downloaded/registered via the Библиотека UI)
        # on top of the YAML catalog. YAML stays the canonical defaults source.
        for key, value in _load_catalog_overlay().items():
            raw_models.setdefault(key, value)
        models = {key: ModelCapability(name=key, **value) for key, value in raw_models.items()}
        # Apply per-model thinking toggles/levels from the UI or the
        # discovery loop's live probe (override YAML defaults). This is the
        # ONLY mechanism that can attach a level determination to a
        # model_registry.yaml-defined entry — the catalog overlay above
        # (_load_catalog_overlay) uses setdefault, so it can never touch an
        # already-YAML-defined key; a curated model's levels can only ever
        # be updated through this override path.
        for key, override in _load_thinking_overrides().items():
            if key not in models:
                continue
            update: dict[str, Any] = {}
            if override.get("enabled") is not None:
                update["thinking_enabled"] = bool(override["enabled"])
                update["thinking_supported"] = True
            # levels is not None → a determination (positive or negative)
            # has been made, live-probed or manually curated; None → never
            # determined via this path, defer to the catalog/YAML value.
            effective_levels = (
                override["levels"]
                if override.get("levels") is not None
                else models[key].thinking_levels
            )
            if override.get("levels") is not None:
                update["thinking_levels"] = override["levels"]
                update["thinking_levels_probed"] = True
            # An explicit default-level pick only takes effect if the model
            # actually supports it — be defensive against stale/hand-edited data.
            if override.get("level") and override["level"] in effective_levels:
                update["thinking_level_default"] = override["level"]
            if update:
                models[key] = models[key].model_copy(update=update)
        # Проверенные возможности — поверх YAML, как и thinking-оверрайды.
        for key, override in _load_capability_overrides().items():
            if key not in models:
                continue
            update: dict[str, Any] = {}
            probe_touched = False
            declared = override.get("modalities")
            if isinstance(declared, list) and declared:
                known = {item.value for item in Modality}
                update["modalities"] = {Modality(m) for m in declared if m in known}
                probe_touched = True
            for field in (
                "supports_structured_output",
                "supports_tool_calling",
                "supports_multi_image",
            ):
                if isinstance(override.get(field), bool):
                    update[field] = override[field]
                    probe_touched = True
            for field in ("loop_supported", "loop_enabled"):
                if isinstance(override.get(field), bool):
                    update[field] = override[field]
            if update:
                if probe_touched:
                    checked = override.get("checked_at")
                    update["capability_source"] = "verified"
                    update["capabilities_unknown"] = False
                    if isinstance(checked, str) and checked:
                        update["notes"] = f"Возможности проверены пробным запросом {checked}."
                models[key] = models[key].model_copy(update=update)
        # Apply per-model node pins from the UI.
        for key, inst in _load_preferred_instances().items():
            if key in models:
                models[key] = models[key].model_copy(update={"preferred_instance": inst})
        routes = {
            AITask(key): TaskRoute(task=AITask(key), **value)
            for key, value in raw.get("routes", {}).items()
        }
        built = cls(providers=providers, models=models, routes=routes)
        if cache_key is not None:
            _REGISTRY_CACHE_KEY = cache_key
            _REGISTRY_CACHE_VAL = built
            return cls(
                providers=dict(built.providers),
                models={k: v.model_copy() for k, v in built.models.items()},
                routes=dict(built.routes),
            )
        return built

    def add_model(self, key: str, capability: ModelCapability, *, persist: bool = True) -> None:
        """Register a model in the catalog at runtime and persist it to the overlay.

        Used when a model is downloaded/activated in the Библиотека UI so it
        becomes selectable in task routing without editing the YAML file.
        """
        self.models[key] = capability
        if persist:
            overlay = _load_catalog_overlay()
            overlay[key] = capability.model_dump(mode="json", exclude={"name"})
            _save_catalog_overlay(overlay)

    def snapshot(self) -> RegistrySnapshot:
        return RegistrySnapshot(providers=self.providers, models=self.models, routes=self.routes)

    def get_route(self, task: AITask) -> TaskRoute:
        try:
            return self.routes[task]
        except KeyError as exc:
            raise KeyError(f"No AI route configured for task {task.value}") from exc

    def get_model(self, model_name: str) -> ModelCapability:
        try:
            return self.models[model_name]
        except KeyError as exc:
            raise KeyError(f"Unknown model {model_name}") from exc

    def production_models_for_task(self, task: AITask) -> list[ModelCapability]:
        route = self.get_route(task)
        return [
            self.models[name]
            for name in route.fallback_chain
            if name in self.models and self.models[name].status == ModelStatus.PRODUCTION
        ]

    def promote_model(self, model_name: str, status: ModelStatus) -> None:
        model = self.get_model(model_name)
        self.models[model_name] = model.model_copy(update={"status": status})

    def as_yaml_dict(self) -> dict[str, Any]:
        return {
            "providers": {
                key.value: value.model_dump(mode="json", exclude={"kind"})
                for key, value in self.providers.items()
            },
            "models": {
                key: value.model_dump(mode="json", exclude={"name"})
                for key, value in self.models.items()
            },
            "routes": {
                key.value: value.model_dump(mode="json", exclude={"task"})
                for key, value in self.routes.items()
            },
        }


_MAYA_CATALOG_KEYS_STATIC = frozenset(
    {
        "strata_glm53_flash",
        "strata_deepseek_v4_1_flash",
        "strata_minimax_m31_flash",
    }
)

_SEPPIA_CATALOG_KEYS_STATIC = frozenset(
    {
        "strata_seppia_qwen4_35b_a3b",
        "strata_seppia_nemochonk",
        "strata_seppia_inkling2",
        "strata_seppia_qwen36_35b_a3b",
        "strata_seppia_deepseek_v4_1_flash",
    }
)


def is_seppia_catalog_key(key: str | None) -> bool:
    """Return True when ``key`` refers to a Seppia catalog family."""
    if not key:
        return False
    if key.startswith("strata_seppia_") or key in _SEPPIA_CATALOG_KEYS_STATIC:
        return True
    try:
        from app.ai.providers import strata_manager

        for fam in strata_manager.FAMILIES.values():
            if fam.get("catalog_key") == key:
                return fam.get("engine") == "seppia" or str(
                    fam.get("runtime_profile") or ""
                ).startswith("seppia_")
    except Exception:  # noqa: BLE001
        pass
    return False


def is_maya_catalog_key(key: str | None) -> bool:
    """Return True when ``key`` refers to a Project Maya catalog family."""
    if not key:
        return False
    if key.startswith("strata_maya_") or key in _MAYA_CATALOG_KEYS_STATIC:
        return True
    try:
        from app.ai.providers import strata_manager

        for fam in strata_manager.FAMILIES.values():
            if fam.get("catalog_key") == key:
                return fam.get("engine") == "maya" or str(
                    fam.get("runtime_profile") or ""
                ).startswith("maya_")
    except Exception:  # noqa: BLE001
        pass
    return False


def strata_catalog_key_engine(key: str | None) -> str:
    """Return the engine owning a Strata-family catalog key: ``"seppia"``, ``"maya"``, or ``"strata"``."""
    if is_seppia_catalog_key(key):
        return "seppia"
    if is_maya_catalog_key(key):
        return "maya"
    return "strata"


def _installed_strata_catalog_keys() -> set[str]:
    try:
        from app.ai.providers import strata_manager

        out: set[str] = set()
        for vid in strata_manager.installed_quants():
            cat_key = strata_manager.catalog_key(vid)
            if cat_key:
                out.add(cat_key)
        return out
    except Exception:  # noqa: BLE001
        return set()


def resolve_catalog_key(
    registry: ModelRegistry,
    raw: str | None,
    provider: str | None = None,
    *,
    preferred_key: str | None = None,
) -> str | None:
    """Resolve a catalog key or raw ``provider_model`` deterministically.

    Prefers an explicit consistent ``preferred_key``, then exact catalog key,
    then ranks ``provider_model`` matches by installed Strata variants, active
    Strata engine (official Strata vs Project Maya), curated vs discovered,
    and production status.
    """
    if preferred_key and preferred_key in registry.models:
        pref_cap = registry.models[preferred_key]
        if (not raw or preferred_key == raw or pref_cap.provider_model == raw) and (
            not provider or pref_cap.provider.value == provider
        ):
            return preferred_key
    if not raw:
        return None
    if raw in registry.models:
        return raw

    candidates: list[tuple[str, ModelCapability]] = []
    if provider:
        candidates = [
            (k, cap)
            for k, cap in registry.models.items()
            if cap.provider_model == raw and cap.provider.value == provider
        ]
    if not candidates:
        candidates = [(k, cap) for k, cap in registry.models.items() if cap.provider_model == raw]
    if not candidates:
        return None
    if len(candidates) == 1:
        return candidates[0][0]

    installed_strata = _installed_strata_catalog_keys()
    active_engine = "strata"
    try:
        from app.ai import gpu_runtime

        active_engine = gpu_runtime.strata_engine() or "strata"
    except Exception:  # noqa: BLE001
        active_engine = "strata"

    def _rank(item: tuple[str, ModelCapability]) -> tuple[int, int, int, int]:
        k, cap = item
        is_strata = cap.provider == ProviderKind.STRATA
        installed_score = 1 if (is_strata and k in installed_strata) else 0
        if is_strata:
            engine_score = 1 if (strata_catalog_key_engine(k) == active_engine) else 0
        else:
            engine_score = 1
        curated_score = 1 if cap.capability_source != "discovered" else 0
        prod_score = 1 if cap.status == ModelStatus.PRODUCTION else 0
        return (installed_score, engine_score, curated_score, prod_score)

    return max(candidates, key=_rank)[0]


def resolve_model_capability(
    registry: ModelRegistry,
    raw: str | None,
    provider: str | None = None,
    *,
    preferred_key: str | None = None,
) -> ModelCapability | None:
    """Resolve a catalog key or raw ``provider_model`` to its :class:`ModelCapability`."""
    key = resolve_catalog_key(registry, raw, provider=provider, preferred_key=preferred_key)
    return registry.models.get(key) if key else None
