"""Provider instance resolver — the single place that answers
"which endpoint (and API key) do I call for provider kind X / model Y?".

Multiple nodes per kind are supported (e.g. two Ollama servers on different
machines). Durable storage is the ``provider_instances`` DB table; the hot path
reads a Redis cache (key ``provider_instances``) refreshed by the
``/api/providers`` API and on startup. Resolution order for base_url/api_key:

    DB/Redis instance  →  YAML registry default  →  environment (.env)

so existing deployments work unchanged until a node is added in the UI.
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, field
from enum import Enum

import httpx
import structlog

from app.ai.schemas import ProviderKind
from app.ai.secret_box import decrypt
from app.config import settings

logger = structlog.get_logger()

_REDIS_KEY = "provider_instances"

# Env var that overrides the *default* node base_url for a local kind, so the
# correct Docker-internal hostname wins over whatever a browser session saved.
_ENV_URL_OVERRIDE = {
    ProviderKind.OLLAMA: "OLLAMA_URL",
    ProviderKind.VLLM: "VLLM_URL",
    ProviderKind.LLAMACPP: "LLAMACPP_URL",
    ProviderKind.STRATA: "STRATA_URL",
    ProviderKind.COMFYUI: "COMFYUI_URL",
}


def _strata_default_url() -> str:
    try:
        from app.ai import gpu_runtime

        eng = gpu_runtime.strata_engine()
        if eng == "maya":
            return settings.maya_url
        if eng == "seppia":
            return settings.seppia_url
    except Exception:  # noqa: BLE001
        pass
    return settings.strata_url


# Static fallback base_urls (mirror model_registry.yaml providers section).
_YAML_DEFAULT_URL = {
    ProviderKind.OLLAMA: lambda: settings.ollama_url,
    ProviderKind.LLAMACPP: lambda: settings.llamacpp_url,
    ProviderKind.STRATA: _strata_default_url,
    ProviderKind.VLLM: lambda: os.environ.get("VLLM_URL", "http://localhost:8000"),
    ProviderKind.COMFYUI: lambda: settings.comfyui_url,
    ProviderKind.OPENAI_COMPATIBLE: lambda: "http://localhost:8080",
    ProviderKind.ANTHROPIC: lambda: "https://api.anthropic.com",
    ProviderKind.OPENROUTER: lambda: "https://openrouter.ai/api/v1",
    ProviderKind.DEEPSEEK: lambda: "https://api.deepseek.com/v1",
    ProviderKind.GEMINI: lambda: "https://generativelanguage.googleapis.com/v1beta/openai",
}

_API_KEY_ENV = {
    ProviderKind.ANTHROPIC: "ANTHROPIC_API_KEY",
    ProviderKind.OPENROUTER: "OPENROUTER_API_KEY",
    ProviderKind.DEEPSEEK: "DEEPSEEK_API_KEY",
    ProviderKind.GEMINI: "GOOGLE_API_KEY",
    ProviderKind.STRATA: "STRATA_API_KEY",
}

_LOCAL_KINDS = {
    ProviderKind.OLLAMA,
    ProviderKind.VLLM,
    ProviderKind.LLAMACPP,
    ProviderKind.OPENAI_COMPATIBLE,
    ProviderKind.LMSTUDIO,
    ProviderKind.COMFYUI,
    ProviderKind.STRATA,
}

# Lazily-loaded provider defaults from the YAML registry (base_url + api_key_env).
# Avoids duplicating the long cloud-provider list maintained in
# model_registry.yaml — any provider added there is resolvable here automatically.
_registry_providers_cache: dict | None = None


def invalidate_registry_providers_cache() -> None:
    """Сбросить кэш providers: из YAML — см. task_routing.invalidate_defaults_cache."""
    global _registry_providers_cache
    _registry_providers_cache = None


def _registry_providers() -> dict:
    global _registry_providers_cache
    if _registry_providers_cache is None:
        try:
            from app.ai.model_registry import ModelRegistry

            reg = ModelRegistry.from_yaml("backend/app/ai/config/model_registry.yaml")
            _registry_providers_cache = reg.providers
        except Exception:
            _registry_providers_cache = {}
    return _registry_providers_cache


@dataclass
class ResolvedProvider:
    """A concrete, ready-to-call provider endpoint."""

    kind: ProviderKind
    base_url: str
    is_local: bool
    api_key: str = ""
    instance_id: str | None = None
    name: str = ""
    extra: dict = field(default_factory=dict)

    @property
    def gpu_device_id(self) -> int | None:
        """Return target GPU index for local nodes, or ``None`` for cloud/CPU nodes."""
        if not self.is_local:
            return None
        raw = (self.extra or {}).get("gpu_device")
        if raw is None:
            return 0
        if isinstance(raw, bool):
            raise ValueError(f"Invalid gpu_device value: {raw!r}")
        if isinstance(raw, str):
            norm = raw.strip().lower()
            if norm in ("cpu", "none", "-1"):
                return None
            if norm == "":
                return 0
            val = int(norm)
        else:
            val = int(raw)
            if val == -1:
                return None
        if val < 0:
            raise ValueError(f"Invalid gpu_device value: {val}")
        return val


def _norm_provider_url(url: str | None) -> str:
    return (url or "").strip().lower().rstrip("/").removesuffix("/v1").rstrip("/")


def resolve_gpu_device_for_url(kind: ProviderKind | str, base_url: str | None) -> int | None:
    """Resolve the GPU device index for a provider kind/URL, or ``None`` for CPU/cloud."""
    pk = ProviderKind(kind)
    if pk not in _LOCAL_KINDS:
        return None
    target = _norm_provider_url(base_url)
    instances = list_instances(pk)
    if target:
        for inst in instances:
            if _norm_provider_url(inst.base_url) == target:
                return inst.gpu_device_id
    elif instances:
        return instances[0].gpu_device_id
    return 0 if pk in _LOCAL_KINDS else None


# ── Redis cache ─────────────────────────────────────────────────────────────


def _redis_get_instances() -> list[dict]:
    try:
        from app.utils.redis_client import get_sync_redis

        raw = get_sync_redis().get(_REDIS_KEY)
        return json.loads(raw) if raw else []
    except Exception:
        return []


def set_instances_cache(rows: list[dict]) -> None:
    """Replace the Redis cache. Called by the API/startup after DB writes."""
    try:
        from app.utils.redis_client import get_sync_redis

        get_sync_redis().set(_REDIS_KEY, json.dumps(rows, ensure_ascii=False))
        _availability_cache.clear()
    except Exception as exc:  # noqa: BLE001
        logger.warning("provider_instances_cache_write_failed", error=str(exc))


def _env_key_for(kind: ProviderKind) -> str:
    # Env var name: hardcoded map first, then the registry's api_key_env.
    env = _API_KEY_ENV.get(kind)
    if not env:
        cfg = _registry_providers().get(kind)
        env = getattr(cfg, "api_key_env", None) if cfg else None
    if not env:
        return ""
    # settings carries the typed mirrors for the common cloud providers
    return os.getenv(env, "") or {
        ProviderKind.ANTHROPIC: settings.anthropic_api_key,
        ProviderKind.OPENROUTER: settings.openrouter_api_key,
        ProviderKind.DEEPSEEK: settings.deepseek_api_key,
    }.get(kind, "")


def _default_instance(kind: ProviderKind) -> ResolvedProvider:
    """Synthesise the implicit default node from YAML/env when DB has no rows."""
    base = ""
    env_url = _ENV_URL_OVERRIDE.get(kind)
    if env_url and os.environ.get(env_url, "").strip():
        base = os.environ[env_url].strip()
    else:
        getter = _YAML_DEFAULT_URL.get(kind)
        if getter:
            base = getter()
        else:
            cfg = _registry_providers().get(kind)
            base = str(getattr(cfg, "base_url", "") or "") if cfg else ""
    return ResolvedProvider(
        kind=kind,
        base_url=str(base).rstrip("/"),
        is_local=kind in _LOCAL_KINDS,
        api_key=_env_key_for(kind),
        name=f"{kind.value} (default)",
    )


def _env_override_url(kind: ProviderKind, base_url: str) -> str:
    """Let compose/env fix local default hostnames saved from another runtime.

    A user may deliberately register a remote provider node; do not clobber
    those. We only replace empty/local-default hosts such as ``localhost`` or
    the optional compose service name ``comfyui``.
    """
    env_url = _ENV_URL_OVERRIDE.get(kind)
    override = os.environ.get(env_url or "", "").strip() if env_url else ""
    if not override:
        return base_url
    if not base_url:
        return override
    try:
        from urllib.parse import urlparse

        host = (urlparse(base_url).hostname or "").lower()
    except Exception:
        host = ""
    if host in {"localhost", "127.0.0.1", "0.0.0.0", "host.docker.internal", kind.value}:
        return override
    return base_url


def _row_to_resolved(row: dict) -> ResolvedProvider | None:
    try:
        kind = ProviderKind(row["kind"])
    except Exception:
        return None
    base = (row.get("base_url") or "").strip()
    if not base:
        # Inherit the default base_url (incl. env override) for this kind.
        base = _default_instance(kind).base_url
    else:
        base = _env_override_url(kind, base)
    if row.get("auth_mode") == "oauth":
        return _oauth_row_to_resolved(row, kind)
    api_key = decrypt(row.get("api_key_encrypted")) or _env_key_for(kind)
    return ResolvedProvider(
        kind=kind,
        base_url=str(base).rstrip("/"),
        is_local=bool(row.get("is_local", kind in _LOCAL_KINDS)),
        api_key=api_key,
        instance_id=row.get("id"),
        name=row.get("name") or f"{kind.value}",
        extra=row.get("extra") or {},
    )


def _oauth_row_to_resolved(row: dict, kind: ProviderKind) -> ResolvedProvider | None:
    """A node signed in through the provider's site: a fresh token, its own API.

    ``extra["api"]`` tells the router which protocol the token speaks
    ("openai" / "anthropic" / "responses") and ``extra["headers"]`` carries the
    provider's identity headers. A node whose sign-in can no longer be
    refreshed is dropped from routing (logged with the reason) instead of
    sending requests with a dead token.
    """
    from app.ai import provider_oauth

    try:
        rt = provider_oauth.runtime_credentials(
            str(row.get("id")), kind.value, row.get("oauth_encrypted")
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("provider_oauth_unusable", kind=kind.value, error=str(exc)[:200])
        return None
    extra = dict(row.get("extra") or {})
    extra["headers"] = {**(extra.get("headers") or {}), **rt.headers}
    extra["api"] = rt.api
    extra["oauth"] = True
    return ResolvedProvider(
        kind=kind,
        base_url=rt.base_url,
        is_local=False,
        api_key=rt.token,
        instance_id=row.get("id"),
        name=row.get("name") or f"{kind.value}",
        extra=extra,
    )


def list_instances(kind: ProviderKind) -> list[ResolvedProvider]:
    """Return all enabled nodes for ``kind`` (DB cache → YAML/env default)."""
    rows = [
        r for r in _redis_get_instances() if r.get("kind") == kind.value and r.get("enabled", True)
    ]
    resolved = [r for r in (_row_to_resolved(row) for row in rows) if r and r.base_url]
    if resolved:
        return resolved
    default = _default_instance(kind)
    return [default] if default.base_url else []


# ── Availability check (which node hosts a model) ───────────────────────────

_availability_cache: dict[str, tuple[float, set[str]]] = {}
_AVAIL_TTL = 30.0


def _models_on_node(node: ResolvedProvider) -> set[str]:
    """Return the set of model names served by a local node (cached ~30s)."""
    cache_key = node.base_url
    now = time.monotonic()
    cached = _availability_cache.get(cache_key)
    if cached and now - cached[0] < _AVAIL_TTL:
        return cached[1]
    names: set[str] = set()
    try:
        if node.kind == ProviderKind.OLLAMA:
            resp = httpx.get(f"{node.base_url}/api/tags", timeout=4.0)
            resp.raise_for_status()
            names = {m.get("name", "") for m in resp.json().get("models", [])}
            names |= {n.split(":")[0] for n in names if n}  # bare names too
        else:  # vLLM / llama.cpp / strata / lmstudio / openai-compatible
            from app.ai.providers.openai_compatible import openai_endpoint

            headers: dict[str, str] = {}
            if node.api_key:
                headers["Authorization"] = f"Bearer {node.api_key}"
            extra_headers = (node.extra or {}).get("headers")
            if isinstance(extra_headers, dict):
                headers.update({str(k): str(v) for k, v in extra_headers.items()})
            resp = httpx.get(
                openai_endpoint(node.base_url, "models"),
                headers=headers or None,
                timeout=4.0,
            )
            resp.raise_for_status()
            names = {m.get("id", "") for m in resp.json().get("data", [])}
    except Exception:
        # Treat as "unknown" rather than "empty" so we don't wrongly skip a node.
        return set()
    _availability_cache[cache_key] = (now, names)
    return names


# Local kinds we can actually enumerate. Everything else (cloud gateways) has
# no cheap "is this model here" answer, so it is never called missing.
_ENUMERABLE_KINDS = {
    ProviderKind.OLLAMA,
    ProviderKind.LLAMACPP,
    ProviderKind.VLLM,
    ProviderKind.OPENAI_COMPATIBLE,
    ProviderKind.LMSTUDIO,
    ProviderKind.STRATA,
}


class Availability(str, Enum):
    """Is a catalog model actually servable right now?

    Three states, not two, and the third one is the important one: a node that
    does not answer means we do NOT know whether the model is there. Treating
    "unknown" as "missing" would let one network blip erase a working
    assignment — the exact silent loss this module is meant to prevent.
    """

    AVAILABLE = "available"
    MISSING = "missing"
    UNKNOWN = "unknown"


def _strata_engine_matches(catalog_key: str | None) -> bool:
    if not catalog_key:
        return True
    try:
        from app.ai import gpu_runtime
        from app.ai.model_registry import strata_catalog_key_engine

        active_engine = gpu_runtime.strata_engine() or "strata"
        return strata_catalog_key_engine(catalog_key) == active_engine
    except Exception:  # noqa: BLE001
        return True


def _strata_name_matches(provider_model: str, names: set[str]) -> bool:
    if provider_model in names or provider_model.split(":")[0] in names:
        return True
    pm_low = provider_model.strip().lower()
    if not pm_low:
        return False
    prefix = f"{pm_low.rstrip('-')}-"
    for raw in names:
        low = str(raw or "").strip().lower()
        if low == pm_low or low.startswith(prefix):
            return True
    return False


def model_availability(
    kind: ProviderKind,
    provider_model: str,
    *,
    catalog_key: str | None = None,
) -> Availability:
    """Whether ``provider_model`` is served by any enabled node of ``kind``."""
    if kind not in _ENUMERABLE_KINDS:
        return Availability.UNKNOWN
    instances = list_instances(kind)
    if not instances:
        return Availability.UNKNOWN
    answered = False
    is_strata = kind == ProviderKind.STRATA
    engine_ok = _strata_engine_matches(catalog_key) if is_strata else True
    for node in instances:
        names = _models_on_node(node)
        if not names:
            continue  # unreachable, or genuinely empty — cannot tell them apart
        answered = True
        if is_strata:
            if engine_ok and _strata_name_matches(provider_model, names):
                return Availability.AVAILABLE
        elif provider_model in names or provider_model.split(":")[0] in names:
            return Availability.AVAILABLE
    if is_strata:
        try:
            from app.ai.gpu_auto_switch import resolve_strata_installed_variant

            lookup = catalog_key if catalog_key else provider_model
            if resolve_strata_installed_variant(lookup) is not None:
                return Availability.AVAILABLE
        except Exception:  # noqa: BLE001
            pass
    return Availability.MISSING if answered else Availability.UNKNOWN


def catalog_availability(models: dict) -> dict[str, Availability]:
    """{catalog key: availability} for a ``ModelRegistry.models`` mapping."""
    out: dict[str, Availability] = {}
    for key, cap in models.items():
        try:
            out[key] = model_availability(cap.provider, cap.provider_model, catalog_key=key)
        except Exception as exc:  # noqa: BLE001
            logger.debug("availability_probe_failed", key=key, error=str(exc))
            out[key] = Availability.UNKNOWN
    return out


def _gpu_node_last_while_strata_owns(
    instances: list[ResolvedProvider],
) -> list[ResolvedProvider]:
    try:
        from app.ai import gpu_runtime

        if gpu_runtime.current_owner() != gpu_runtime.STRATA:
            return instances
        return sorted(instances, key=lambda inst: gpu_runtime.is_gpu_ollama(inst.base_url))
    except Exception:  # noqa: BLE001 — node order is an optimisation, never a failure
        return instances


def _embedded_strata_last_while_ollama_owns(
    instances: list[ResolvedProvider],
) -> list[ResolvedProvider]:
    try:
        from app.ai import gpu_runtime

        if gpu_runtime.current_owner() == gpu_runtime.STRATA:
            return instances
        return sorted(instances, key=lambda inst: gpu_runtime.is_embedded_strata(inst.base_url))
    except Exception:  # noqa: BLE001
        return instances


def _maybe_rewrite_maya_url(chosen: ResolvedProvider) -> ResolvedProvider:
    """When embedded Strata runs on Maya or Seppia, route to the active engine URL."""
    if chosen.kind != ProviderKind.STRATA:
        return chosen
    try:
        from dataclasses import replace

        from app.ai import gpu_runtime

        raw_url = chosen.base_url.rstrip("/")
        has_v1 = raw_url.endswith("/v1")
        bare = raw_url.removesuffix("/v1")
        embedded = {
            settings.strata_url.rstrip("/").removesuffix("/v1"),
            settings.maya_url.rstrip("/").removesuffix("/v1"),
            settings.seppia_url.rstrip("/").removesuffix("/v1"),
        }
        embedded.discard("")
        if bare in embedded:
            eng = gpu_runtime.strata_engine()
            target_url = (
                settings.maya_url
                if eng == "maya"
                else settings.seppia_url
                if eng == "seppia"
                else settings.strata_url
            )
            target_base = target_url.rstrip("/").removesuffix("/v1")
            if target_base and target_base != bare:
                return replace(chosen, base_url=f"{target_base}/v1" if has_v1 else target_base)
    except Exception as exc:  # noqa: BLE001
        logger.warning("strata_engine_url_route_failed", error=str(exc)[:200])
    return chosen


def select_instance(
    kind: ProviderKind,
    provider_model: str | None = None,
    preferred_instance: str | None = None,
) -> ResolvedProvider:
    """Pick the node to call for ``kind``/``provider_model``.

    Priority: the model's pinned ``preferred_instance`` → first node that
    actually hosts the model → first enabled node. Cloud kinds (single logical
    endpoint) always return their one instance.
    """
    instances = list_instances(kind)
    if not instances:
        # Last resort: synth default even if base_url empty (provider will error clearly).
        return _maybe_rewrite_maya_url(_default_instance(kind))

    if preferred_instance:
        for inst in instances:
            if inst.name == preferred_instance or inst.instance_id == preferred_instance:
                return _maybe_rewrite_maya_url(inst)

    if kind not in _LOCAL_KINDS or len(instances) == 1 or not provider_model:
        return _maybe_rewrite_maya_url(instances[0])

    # While the GPU is switched to Strata the GPU-Ollama node refuses calls
    # (gpu_runtime); the SAME model on another Ollama node (the CPU node for
    # embeddings) is still fine, so that node is tried first. Not a model
    # substitution — only the order of nodes changes.
    if kind == ProviderKind.OLLAMA:
        instances = _gpu_node_last_while_strata_owns(instances)
    elif kind == ProviderKind.STRATA:
        instances = _embedded_strata_last_while_ollama_owns(instances)

    # Multiple local nodes: prefer one that hosts the model. If at least one
    # node answered with a non-empty model list and none host it, this is a
    # known-missing state, not unknown availability.
    saw_known_inventory = False
    for inst in instances:
        target = _maybe_rewrite_maya_url(inst)
        served = _models_on_node(target)
        if not served:
            continue
        saw_known_inventory = True
        bare = provider_model.split(":")[0]
        if provider_model in served or bare in served:
            return target
    if saw_known_inventory:
        raise RuntimeError(f"Model {provider_model} is not served by any enabled {kind.value} node")
    return _maybe_rewrite_maya_url(instances[0])


# ── DB → Redis sync (called from async API / startup) ───────────────────────


async def refresh_cache_from_db(session) -> list[dict]:
    """Load provider_instances from the DB into the Redis cache. Returns rows."""
    from sqlalchemy import select

    from app.db.models import ProviderInstance

    result = await session.execute(select(ProviderInstance))
    rows: list[dict] = []
    for inst in result.scalars().all():
        rows.append(
            {
                "id": str(inst.id),
                "kind": inst.kind,
                "name": inst.name,
                "base_url": inst.base_url,
                "enabled": inst.enabled,
                "is_local": inst.is_local,
                "api_key_encrypted": inst.api_key_encrypted,
                "auth_mode": inst.auth_mode or "api_key",
                "oauth_encrypted": inst.oauth_encrypted,
                "extra": inst.extra or {},
            }
        )
    set_instances_cache(rows)
    return rows
