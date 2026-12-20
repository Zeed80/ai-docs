"""Provider instances API — manage AI provider nodes and cloud API keys.

One UI surface for both local nodes (multiple Ollama/vLLM/llama.cpp endpoints on
different machines) and cloud providers (Anthropic/OpenRouter/…). API keys are
encrypted at rest (see app.ai.secret_box) and never returned in clear — only a
mask and an ``api_key_set`` flag.

Endpoints (prefix /api/providers):
  GET    /                       — list instances grouped by kind + known kinds
  POST   /                       — add an instance (node)
  PUT    /{instance_id}          — update base_url / name / enabled / api_key
  DELETE /{instance_id}          — remove an instance
  POST   /{instance_id}/test     — health/connection check
  POST   /{instance_id}/refresh-models — pull available models (cloud) / sync (local)
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from decimal import Decimal
from functools import cache
from typing import Any, Literal

import httpx
import structlog
from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, field_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai import model_runtime_store, provider_oauth, provider_registry
from app.ai.model_registry import ModelRegistry
from app.ai.schemas import AITask, ModelCapability, ModelStatus, ProviderKind
from app.ai.secret_box import decrypt, encrypt, key_state, mask
from app.ai.thinking_params import effective_thinking_levels
from app.auth.jwt import get_current_user, require_role
from app.auth.models import UserInfo, UserRole
from app.db.models import ProviderInstance
from app.db.session import get_db

router = APIRouter()
logger = structlog.get_logger()

_LOCAL_KINDS = {
    ProviderKind.OLLAMA,
    ProviderKind.VLLM,
    ProviderKind.LLAMACPP,
    ProviderKind.OPENAI_COMPATIBLE,
    ProviderKind.LMSTUDIO,
    ProviderKind.COMFYUI,
    ProviderKind.STRATA,
}

_admin = [Depends(require_role(UserRole.admin))]


# ── Schemas ─────────────────────────────────────────────────────────────────


class ProviderInstanceOut(BaseModel):
    id: str
    kind: str
    name: str
    base_url: str | None  # effective URL (stored override or default)
    default_base_url: str  # the kind's default from the registry
    enabled: bool
    is_local: bool
    api_key_set: bool
    api_key_mask: str
    # "unset" | "set" | "corrupt". Испорченный ключ (например после смены
    # app_secret_key) раньше был неотличим от отсутствующего: api_key_set
    # приходил False, и человек вводил ключ заново с тем же результатом.
    api_key_state: str
    extra: dict  # {headers: {...}, body: {...}} — provider-specific params
    last_check_at: datetime | None
    last_check_ok: bool | None
    last_error: str | None
    # "api_key" or "oauth" (signed in through the provider's site).
    auth_mode: str = "api_key"
    # Signed-in account info (account, expires_at, region) — never the tokens.
    oauth: dict = {}


class OAuthKindOut(BaseModel):
    label: str
    note: str
    flow: str  # "redirect" (OpenRouter) | "device"
    regions: list[str] = []


class KnownKind(BaseModel):
    kind: str
    is_local: bool
    default_base_url: str
    requires_api_key: bool
    # Present when the provider also offers sign-in through its site.
    oauth: OAuthKindOut | None = None


class ProvidersListOut(BaseModel):
    instances: list[ProviderInstanceOut]
    known_kinds: list[KnownKind]


def _normalize_api_key(value: str | None) -> str | None:
    """Trim a pasted key and refuse one with inner whitespace.

    A key copied together with its label ("sk-… my key") used to be stored
    verbatim and every request then failed with an opaque 401.
    """
    if value is None:
        return None
    key = value.strip()
    if any(ch.isspace() for ch in key):
        raise ValueError(
            "API-ключ содержит пробел или перенос строки — похоже, вместе с ключом "
            "скопирован лишний текст. Вставьте только сам ключ."
        )
    return key


class ProviderInstanceCreate(BaseModel):
    kind: str
    name: str
    base_url: str | None = None
    enabled: bool = True
    is_local: bool | None = None
    api_key: str | None = None
    extra: dict | None = None

    _check_api_key = field_validator("api_key")(_normalize_api_key)


class ProviderInstanceUpdate(BaseModel):
    name: str | None = None
    base_url: str | None = None
    enabled: bool | None = None
    is_local: bool | None = None
    api_key: str | None = None  # "" clears the key; None leaves it unchanged
    extra: dict | None = None  # {headers: {...}, body: {...}}; replaces if provided

    _check_api_key = field_validator("api_key")(_normalize_api_key)


# ── Helpers ─────────────────────────────────────────────────────────────────


def _registry() -> ModelRegistry:
    return ModelRegistry.from_yaml("backend/app/ai/config/model_registry.yaml")


def _default_base_url(kind: str) -> str:
    """Effective default endpoint for a kind (registry YAML + env overrides)."""
    try:
        return provider_registry._default_instance(ProviderKind(kind)).base_url  # noqa: SLF001
    except Exception:
        return ""


def _to_out(inst: ProviderInstance) -> ProviderInstanceOut:
    key = decrypt(inst.api_key_encrypted)
    default_url = _default_base_url(inst.kind)
    return ProviderInstanceOut(
        id=str(inst.id),
        kind=inst.kind,
        name=inst.name,
        base_url=inst.base_url or default_url,
        default_base_url=default_url,
        enabled=inst.enabled,
        is_local=inst.is_local,
        extra=inst.extra or {},
        api_key_set=bool(key),
        api_key_mask=mask(key),
        api_key_state=key_state(inst.api_key_encrypted),
        last_check_at=inst.last_check_at,
        last_check_ok=inst.last_check_ok,
        last_error=inst.last_error,
        auth_mode=inst.auth_mode or "api_key",
        oauth=provider_oauth.public_info(
            inst.kind, provider_oauth.decode_state(inst.oauth_encrypted)
        )
        if inst.auth_mode == "oauth"
        else {},
    )


def _oauth_kind_out(kind: str) -> OAuthKindOut | None:
    spec = provider_oauth.spec_for(kind)
    if spec is None:
        return None
    return OAuthKindOut(
        label=spec.label,
        note=spec.note,
        flow="redirect" if spec.flow == "pkce_key" else "device",
        regions=list(spec.regions),
    )


async def _sync_cache(db: AsyncSession) -> None:
    await provider_registry.refresh_cache_from_db(db)


# ── List + known kinds ──────────────────────────────────────────────────────


@router.get("", response_model=ProvidersListOut, dependencies=_admin)
@router.get("/", response_model=ProvidersListOut, dependencies=_admin)
async def list_providers(db: AsyncSession = Depends(get_db)) -> ProvidersListOut:
    result = await db.execute(
        select(ProviderInstance).order_by(ProviderInstance.kind, ProviderInstance.name)
    )
    instances = [_to_out(i) for i in result.scalars().all()]

    registry = _registry()
    known: list[KnownKind] = []
    for kind, cfg in registry.providers.items():
        known.append(
            KnownKind(
                kind=kind.value,
                is_local=cfg.is_local,
                default_base_url=str(cfg.base_url),
                requires_api_key=bool(cfg.api_key_env) or not cfg.is_local,
                oauth=_oauth_kind_out(kind.value),
            )
        )
    return ProvidersListOut(instances=instances, known_kinds=known)


# ── Sign-in through the provider's site (OAuth) ─────────────────────────────


class OAuthStartIn(BaseModel):
    # window.location.origin of the page: OpenRouter returns the browser here.
    origin: str
    region: str | None = None


@router.post("/{instance_id}/oauth/start", dependencies=_admin)
async def oauth_start(
    instance_id: str, payload: OAuthStartIn, db: AsyncSession = Depends(get_db)
) -> dict:
    inst = await _get_or_404(db, instance_id)
    try:
        return await provider_oauth.start(
            inst.kind, str(inst.id), origin=payload.origin, region=payload.region
        )
    except provider_oauth.OAuthError as exc:
        raise HTTPException(409, str(exc)) from exc
    except httpx.HTTPError as exc:
        raise HTTPException(502, f"Провайдер недоступен: {_http_error_text(exc)}") from exc


@router.post("/oauth/flows/{flow_id}/poll", dependencies=_admin)
async def oauth_poll(
    flow_id: str,
    db: AsyncSession = Depends(get_db),
    user: UserInfo = Depends(get_current_user),
) -> dict:
    flow = provider_oauth.load_flow(flow_id)
    try:
        status, state, message = await provider_oauth.poll(flow_id)
    except httpx.HTTPError as exc:
        # A network blip is not the end of the sign-in: the page polls again.
        return {"status": "pending", "message": f"сеть: {_http_error_text(exc)}"}
    if status != "success" or state is None or flow is None:
        if status == "error":
            provider_oauth.drop_flow(flow_id)
        return {"status": status, "message": message}
    inst = await _get_or_404(db, flow["instance_id"])
    inst.auth_mode = "oauth"
    inst.oauth_encrypted = provider_oauth.encode_state(state)
    inst.is_local = False
    inst.last_check_at = datetime.now(UTC)
    inst.last_check_ok = True
    inst.last_error = None
    await db.commit()
    provider_oauth.remember_state(str(inst.id), state)
    provider_oauth.drop_flow(flow_id)
    await _sync_cache(db)
    logger.info("provider_oauth_signed_in", kind=inst.kind, instance=str(inst.id), by=user.sub)
    return {"status": "success", "message": message, "instance": _to_out(inst).model_dump()}


@router.get("/oauth/openrouter/callback", dependencies=_admin)
async def oauth_openrouter_callback(
    state: str, code: str = "", db: AsyncSession = Depends(get_db)
) -> RedirectResponse:
    """OpenRouter sends the browser back here; the code becomes the node's API key."""
    flow = provider_oauth.load_flow(state)
    if flow is None:
        raise HTTPException(400, "Вход в OpenRouter устарел — начните заново")
    origin = flow.get("origin", "").rstrip("/")
    target = f"{origin}/settings/models?tab=overview"
    if not code:
        provider_oauth.drop_flow(state)
        return RedirectResponse(f"{target}&oauth=openrouter&oauth_error=cancelled", status_code=302)
    try:
        key = await provider_oauth.exchange_openrouter_code(flow, code)
    except (provider_oauth.OAuthError, httpx.HTTPError) as exc:
        provider_oauth.drop_flow(state)
        logger.warning("provider_oauth_openrouter_failed", error=str(exc)[:200])
        return RedirectResponse(f"{target}&oauth=openrouter&oauth_error=exchange", status_code=302)
    inst = await _get_or_404(db, flow["instance_id"])
    inst.api_key_encrypted = encrypt(key)
    inst.auth_mode = "api_key"
    inst.oauth_encrypted = None
    inst.extra = {**(inst.extra or {}), "key_source": "openrouter_oauth"}
    await db.commit()
    provider_oauth.drop_flow(state)
    await _sync_cache(db)
    logger.info("provider_oauth_openrouter_key_saved", instance=str(inst.id))
    return RedirectResponse(f"{target}&oauth=openrouter&oauth_ok=1", status_code=302)


@router.post("/{instance_id}/oauth/logout", response_model=ProviderInstanceOut, dependencies=_admin)
async def oauth_logout(instance_id: str, db: AsyncSession = Depends(get_db)) -> ProviderInstanceOut:
    inst = await _get_or_404(db, instance_id)
    inst.auth_mode = "api_key"
    inst.oauth_encrypted = None
    await db.commit()
    provider_oauth.remember_state(str(inst.id), None)
    await _sync_cache(db)
    return _to_out(inst)


def _oauth_runtime(inst: ProviderInstance) -> provider_oauth.Runtime:
    try:
        return provider_oauth.runtime_credentials(str(inst.id), inst.kind, inst.oauth_encrypted)
    except provider_oauth.OAuthError as exc:
        raise HTTPException(409, str(exc)) from exc


# ── Create ──────────────────────────────────────────────────────────────────


@router.post("", response_model=ProviderInstanceOut, dependencies=_admin)
@router.post("/", response_model=ProviderInstanceOut, dependencies=_admin)
async def create_provider(
    payload: ProviderInstanceCreate, db: AsyncSession = Depends(get_db)
) -> ProviderInstanceOut:
    try:
        kind = ProviderKind(payload.kind)
    except ValueError:
        raise HTTPException(400, f"Unknown provider kind: {payload.kind}")

    name = (payload.name or "").strip()
    if not name:
        raise HTTPException(400, "name is required")
    dup = await db.scalar(select(ProviderInstance).where(ProviderInstance.name == name))
    if dup:
        raise HTTPException(409, f"Provider node '{name}' already exists")

    is_local = payload.is_local if payload.is_local is not None else (kind in _LOCAL_KINDS)
    inst = ProviderInstance(
        kind=kind.value,
        name=name,
        base_url=(payload.base_url or "").strip() or None,
        enabled=payload.enabled,
        is_local=is_local,
        api_key_encrypted=encrypt(payload.api_key) if payload.api_key else None,
        extra=payload.extra or None,
    )
    db.add(inst)
    await db.commit()
    await db.refresh(inst)
    await _sync_cache(db)
    logger.info("provider_instance_created", kind=kind.value, name=name)
    return _to_out(inst)


# ── Update ──────────────────────────────────────────────────────────────────


async def _get_or_404(db: AsyncSession, instance_id: str) -> ProviderInstance:
    inst = await db.get(ProviderInstance, instance_id)
    if not inst:
        raise HTTPException(404, "Provider instance not found")
    return inst


@router.put("/{instance_id}", response_model=ProviderInstanceOut, dependencies=_admin)
async def update_provider(
    instance_id: str, payload: ProviderInstanceUpdate, db: AsyncSession = Depends(get_db)
) -> ProviderInstanceOut:
    inst = await _get_or_404(db, instance_id)
    old_name = inst.name
    if payload.name is not None:
        inst.name = payload.name.strip() or inst.name
    if payload.base_url is not None:
        new_url = payload.base_url.strip()
        # Storing the default URL → keep it as inherited (None) so future default
        # changes propagate and the row stays clean.
        inst.base_url = (
            None if (not new_url or new_url == _default_base_url(inst.kind)) else new_url
        )
    if payload.enabled is not None:
        inst.enabled = payload.enabled
    if payload.is_local is not None:
        inst.is_local = bool(payload.is_local)
    if payload.api_key is not None:
        # "" clears the stored key; non-empty replaces it.
        inst.api_key_encrypted = encrypt(payload.api_key) if payload.api_key else None
    if payload.extra is not None:
        inst.extra = payload.extra or None
    await db.commit()
    await db.refresh(inst)
    if inst.name != old_name:
        _repin_models_after_rename(old_name, inst.name)
    await _sync_cache(db)
    return _to_out(inst)


def _repin_models_after_rename(old_name: str, new_name: str) -> None:
    """Перенести пины моделей на переименованный узел.

    Пин хранится строкой и матчится по имени ИЛИ id, но записывается всегда
    имя. После переименования узла ни одно из сравнений не срабатывало, и
    select_instance молча уходил на первый попавшийся узел — модель, прибитая
    к конкретной машине, начинала считаться на другой, без единого сообщения.
    """
    try:
        from app.ai.model_registry import _load_preferred_instances, set_preferred_instance

        moved = [k for k, v in _load_preferred_instances().items() if v == old_name]
        for model_key in moved:
            set_preferred_instance(model_key, new_name)
        if moved:
            logger.info(
                "model_pins_followed_node_rename",
                old_name=old_name,
                new_name=new_name,
                models=moved,
            )
    except Exception as exc:  # noqa: BLE001 — переименование уже сохранено
        logger.warning("model_pin_repin_failed", error=str(exc))


# ── Delete ──────────────────────────────────────────────────────────────────


@router.delete("/{instance_id}", dependencies=_admin)
async def delete_provider(instance_id: str, db: AsyncSession = Depends(get_db)) -> dict:
    inst = await _get_or_404(db, instance_id)
    await db.delete(inst)
    await db.commit()
    await _sync_cache(db)
    return {"ok": True}


# ── Test connection ─────────────────────────────────────────────────────────


@router.post("/{instance_id}/test", dependencies=_admin)
async def test_provider(instance_id: str, db: AsyncSession = Depends(get_db)) -> dict:
    inst = await _get_or_404(db, instance_id)
    kind = ProviderKind(inst.kind)
    if inst.auth_mode == "oauth":
        ok, error, model_count = False, None, 0
        try:
            model_count = len(await provider_oauth.list_models(inst.kind, _oauth_runtime(inst)))
            ok = True
        except (provider_oauth.OAuthError, HTTPException, httpx.HTTPError) as exc:
            error = str(getattr(exc, "detail", None) or exc)
        inst.last_check_at = datetime.now(UTC)
        inst.last_check_ok = ok
        inst.last_error = error
        await db.commit()
        await _sync_cache(db)
        return {"ok": ok, "error": error, "model_count": model_count}
    resolved = provider_registry.select_instance(kind)
    # Force the URL/key of THIS row (select_instance picks first enabled node).
    base = (inst.base_url or resolved.base_url or "").rstrip("/")
    api_key = decrypt(inst.api_key_encrypted) or resolved.api_key

    from app.ai import gpu_runtime
    from app.ai.providers.openai_compatible import openai_endpoint

    extra_headers = (inst.extra or {}).get("headers") if isinstance(inst.extra, dict) else None
    req_headers: dict[str, str] = {}
    if api_key:
        req_headers["Authorization"] = f"Bearer {api_key}"
    if isinstance(extra_headers, dict):
        req_headers.update({str(k): str(v) for k, v in extra_headers.items()})

    ok = False
    error: str | None = None
    model_count = 0
    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            if kind == ProviderKind.OLLAMA:
                resp = await client.get(f"{base}/api/tags", headers=req_headers or None)
                resp.raise_for_status()
                model_count = len(resp.json().get("models", []))
            elif kind == ProviderKind.COMFYUI:
                # ComfyUI exposes no /models; /system_stats confirms it's alive.
                resp = await client.get(f"{base}/system_stats", headers=req_headers or None)
                resp.raise_for_status()
            else:
                resp = await client.get(
                    openai_endpoint(base, "models"),
                    headers=req_headers or None,
                )
                resp.raise_for_status()
                model_count = len(resp.json().get("data", []))
        ok = True
    except Exception as exc:  # noqa: BLE001
        if kind == ProviderKind.STRATA and gpu_runtime.is_embedded_strata(base):
            error = (
                "Встроенный сервер Strata/Maya сейчас не отвечает (возможно, остановлен или "
                f"видеокарта отдана Ollama): {_http_error_text(exc)}"
            )
        else:
            error = _http_error_text(exc)

    inst.last_check_at = datetime.now(UTC)
    inst.last_check_ok = ok
    inst.last_error = error
    await db.commit()
    await _sync_cache(db)
    return {"ok": ok, "error": error, "model_count": model_count}


# ── Refresh models (cloud auto-fetch / local sync) ──────────────────────────


async def _enrich_ollama_cloud_capability(
    kind: ProviderKind,
    base_url: str,
    api_key: str | None,
    provider_model: str,
    cap: ModelCapability,
) -> ModelCapability:
    """Спросить у Ollama Cloud то, чего нет в её OpenAI-совместимом листинге.

    ``/v1/models`` у неё отдаёт один ``id``, поэтому модель попадала в каталог
    как «возможности неизвестны» — а по факту `deepseek-v3.1:671b` числился без
    зрения и при этом читал чертёж. Ровно этот случай и чинится: тот же узел
    отвечает на ``/api/show``, откуда возможности берутся из метаданных GGUF,
    а не угадываются по имени.

    Молчание узла оставляет запись как есть: «не удалось спросить» — не то же
    самое, что «не умеет».
    """
    if kind is not ProviderKind.OLLAMA_CLOUD:
        return cap
    native = base_url[: -len("/v1")] if base_url.endswith("/v1") else base_url
    real_caps = await _ollama_show_capabilities(native, provider_model, api_key=api_key)
    if not real_caps:
        return cap

    from app.ai.schemas import Modality

    modalities: set[Modality] = {Modality.TEXT}
    if "vision" in real_caps:
        modalities.add(Modality.VISION)
    if "tools" in real_caps:
        modalities.add(Modality.TOOL_CALLING)
    if "embedding" in real_caps:
        modalities.add(Modality.EMBEDDING)
    return cap.model_copy(
        update={
            "modalities": modalities,
            "supports_tool_calling": "tools" in real_caps,
            "thinking_supported": "thinking" in real_caps,
            "capabilities_unknown": False,
            "notes": f"{cap.notes} Возможности прочитаны из /api/show.".strip(),
        }
    )


async def _gemini_native_models(client: httpx.AsyncClient, base: str, api_key: str) -> dict:
    """Родной список Gemini ``/v1beta/models``: {"models/…": запись}."""
    root = base.split("/v1beta")[0] if "/v1beta" in base else base.rstrip("/")
    models: dict[str, dict] = {}
    token = None
    for _page in range(10):
        params = {"key": api_key, "pageSize": 100, **({"pageToken": token} if token else {})}
        resp = await client.get(f"{root}/v1beta/models", params=params)
        resp.raise_for_status()
        body = resp.json()
        for model in body.get("models") or []:
            models[str(model.get("name") or "")] = model
        token = body.get("nextPageToken")
        if not token:
            break
    return models


def _http_error_text(exc: Exception) -> str:
    """Текст ошибки провайдера, а не только код: «квота исчерпана», «модель
    недоступна новым пользователям» пропадали за «Server error 429»."""
    response = getattr(exc, "response", None)
    if response is not None:
        try:
            body = response.json()
            if isinstance(body, list) and body:
                body = body[0]
            message = (body.get("error") or {}).get("message") if isinstance(body, dict) else None
            if message:
                return f"{response.status_code}: {message}"
        except Exception:  # noqa: BLE001
            pass
        return f"{response.status_code}: {response.text[:300]}"
    return str(exc)


@router.post("/{instance_id}/refresh-models", dependencies=_admin)
async def refresh_models(instance_id: str, db: AsyncSession = Depends(get_db)) -> dict:
    from app.ai import gpu_runtime
    from app.ai.providers.openai_compatible import openai_endpoint
    from app.ai.schemas import Modality, ModelCapability, ModelStatus

    inst = await _get_or_404(db, instance_id)
    kind = ProviderKind(inst.kind)
    resolved = provider_registry.select_instance(kind)
    base = (inst.base_url or resolved.base_url or "").rstrip("/")
    api_key = decrypt(inst.api_key_encrypted) or resolved.api_key
    extra_headers = (inst.extra or {}).get("headers") if isinstance(inst.extra, dict) else None
    req_headers: dict[str, str] = {}
    if api_key:
        req_headers["Authorization"] = f"Bearer {api_key}"
    if isinstance(extra_headers, dict):
        req_headers.update({str(k): str(v) for k, v in extra_headers.items()})

    # 1) Embedded Strata / Project Maya: refresh official catalog + capabilities from both images.
    if kind == ProviderKind.STRATA and gpu_runtime.is_embedded_strata(base):
        from app.ai.providers import maya_lifecycle, strata_lifecycle, strata_manager
        from app.ai.providers.strata_catalog_source import load_official_catalog
        from app.ai.providers.strata_catalog_store import refresh_strata_catalog

        for probe in (strata_lifecycle.latest_release, maya_lifecycle.latest_release):
            try:
                await probe(force=True)
            except Exception:  # noqa: BLE001 — offline or rate-limited; local catalog still refreshes
                pass
        try:
            catalog, counts = await refresh_strata_catalog(db, load_official_catalog)
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(502, f"Не удалось обновить каталог Strata/Maya: {exc}") from exc
        strata_manager.invalidate_status_cache()
        keys = [f.catalog_key for f in catalog.families]
        return {
            "ok": True,
            "added": keys,
            "count": len(keys),
            "counts": counts,
            "source": catalog.source,
            "source_revision": catalog.source_revision,
        }

    # 2) Ollama (local or remote node): enumerate /api/tags + enrich from /api/show.
    if kind == ProviderKind.OLLAMA:
        if not base:
            raise HTTPException(400, "URL узла Ollama не задан")
        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                resp = await client.get(f"{base}/api/tags", headers=req_headers or None)
                resp.raise_for_status()
                models_raw = resp.json().get("models", [])
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(
                502, f"Не удалось получить список моделей Ollama: {_http_error_text(exc)}"
            ) from exc

        registry = _registry()
        added: list[str] = []
        for item in models_raw:
            pm = str(item.get("name") or "").strip()
            if not pm:
                continue
            key = _synth_key(kind.value, pm)
            real_caps = await _ollama_show_capabilities(base, pm, api_key=api_key)
            if real_caps:
                mods = {Modality.TEXT}
                if "vision" in real_caps:
                    mods.add(Modality.VISION)
                if "tools" in real_caps:
                    mods.add(Modality.TOOL_CALLING)
                if "embedding" in real_caps:
                    mods.add(Modality.EMBEDDING)
                thinking = "thinking" in real_caps
                cap_source = "verified"
            else:
                mods = {Modality(m) for m in _infer_modalities(pm)}
                thinking = _infer_thinking(pm)
                cap_source = "discovered"
            cap = ModelCapability(
                name=key,
                provider=kind,
                provider_model=pm,
                status=ModelStatus.PRODUCTION,
                modalities=mods,
                supports_tool_calling=Modality.TOOL_CALLING in mods,
                supports_structured_output=True,
                local_only=bool(inst.is_local),
                thinking_supported=thinking,
                thinking_levels=_infer_thinking_levels(pm, kind.value),
                capability_source=cap_source,
                capabilities_unknown=False,
            )
            registry.add_model(key, cap, persist=True)
            await model_runtime_store.persist_catalog_entry(
                db,
                model_key=key,
                provider=kind.value,
                provider_model=pm,
                capability=cap.model_dump(mode="json", exclude={"name"}),
                source="local_refresh",
                verification_status=cap_source,
            )
            added.append(key)
        await db.commit()
        await model_runtime_store.hydrate_runtime_cache(db)
        provider_registry._availability_cache.pop(base, None)
        return {"ok": True, "added": added, "count": len(added)}

    # 3) External Strata / vLLM / llama.cpp / LM Studio / OpenAI-compatible (API key optional).
    if kind in _LOCAL_KINDS:
        if not base:
            raise HTTPException(400, f"URL провайдера {kind.value} не задан")
        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                resp = await client.get(
                    openai_endpoint(base, "models"),
                    headers=req_headers or None,
                )
                resp.raise_for_status()
                data = resp.json().get("data", [])
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(
                502, f"Не удалось получить список моделей {kind.value}: {_http_error_text(exc)}"
            ) from exc

        registry = _registry()
        added = []
        for item in data:
            pm = str(item.get("id") or "").strip()
            if not pm:
                continue
            key = _synth_key(kind.value, pm)
            mods = {Modality(m) for m in _infer_modalities(pm)}
            thinking = _infer_thinking(pm) or (kind == ProviderKind.STRATA)
            loop_supported = kind == ProviderKind.STRATA and "qwen4" in pm.lower()
            cap = ModelCapability(
                name=key,
                provider=kind,
                provider_model=pm,
                status=ModelStatus.PRODUCTION,
                modalities=mods,
                supports_tool_calling=Modality.TOOL_CALLING in mods,
                supports_structured_output=True,
                local_only=bool(inst.is_local),
                thinking_supported=thinking,
                thinking_levels=_infer_thinking_levels(pm, kind.value),
                loop_supported=loop_supported,
                loop_enabled=False,
                capability_source="discovered",
                capabilities_unknown=False,
            )
            registry.add_model(key, cap, persist=True)
            await model_runtime_store.persist_catalog_entry(
                db,
                model_key=key,
                provider=kind.value,
                provider_model=pm,
                capability=cap.model_dump(mode="json", exclude={"name"}),
                source="provider_refresh",
                verification_status="discovered",
            )
            added.append(key)
        await db.commit()
        await model_runtime_store.hydrate_runtime_cache(db)
        provider_registry._availability_cache.pop(base, None)
        return {"ok": True, "added": added, "count": len(added)}

    if inst.auth_mode == "oauth":
        return await _refresh_oauth_models(inst, kind, db)

    if not api_key:
        raise HTTPException(400, "API key is not set for this provider")

    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.get(
                openai_endpoint(base, "models"),
                headers=req_headers or {"Authorization": f"Bearer {api_key}"},
            )
            resp.raise_for_status()
            data = resp.json().get("data", [])
            if kind == ProviderKind.GEMINI:
                # Совместимый список отдаёт одно имя; окно контекста, рассуждение
                # и методы генерации есть только в родном списке Gemini.
                native = await _gemini_native_models(client, base, api_key)
                for item in data:
                    item["native"] = native.get(str(item.get("id") or ""), {})
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(502, f"Failed to fetch models: {_http_error_text(exc)}")

    from app.ai.provider_catalog_probes import capability_from_listing

    registry = _registry()
    added: list[str] = []
    for item in data:
        provider_model = item.get("id")
        if not provider_model:
            continue
        key = f"{kind.value}_{provider_model}".replace("/", "_").replace(":", "_").replace(".", "_")
        cap = capability_from_listing(key, kind, item)
        cap = await _enrich_ollama_cloud_capability(kind, base, api_key, provider_model, cap)
        registry.add_model(key, cap, persist=True)
        await model_runtime_store.persist_catalog_entry(
            db,
            model_key=key,
            provider=kind.value,
            provider_model=provider_model,
            capability=cap.model_dump(mode="json", exclude={"name"}),
            source="cloud_refresh",
            verification_status="discovered",
        )
        added.append(key)

    await db.commit()
    await model_runtime_store.hydrate_runtime_cache(db)
    return {"ok": True, "added": added, "count": len(added)}


async def _refresh_oauth_models(
    inst: ProviderInstance, kind: ProviderKind, db: AsyncSession
) -> dict:
    """Catalog entries for the models a signed-in account can use."""
    from app.ai.provider_catalog_probes import capability_from_listing

    try:
        ids = await provider_oauth.list_models(inst.kind, _oauth_runtime(inst))
    except provider_oauth.OAuthError as exc:
        raise HTTPException(409, str(exc)) from exc
    except httpx.HTTPError as exc:
        raise HTTPException(502, f"Failed to fetch models: {_http_error_text(exc)}") from exc
    registry = _registry()
    added: list[str] = []
    for provider_model in ids:
        key = f"{kind.value}_{provider_model}".replace("/", "_").replace(":", "_").replace(".", "_")
        cap = capability_from_listing(key, kind, {"id": provider_model})
        registry.add_model(key, cap, persist=True)
        await model_runtime_store.persist_catalog_entry(
            db,
            model_key=key,
            provider=kind.value,
            provider_model=provider_model,
            capability=cap.model_dump(mode="json", exclude={"name"}),
            source="cloud_oauth_refresh",
            verification_status="discovered",
        )
        added.append(key)
    await db.commit()
    await model_runtime_store.hydrate_runtime_cache(db)
    return {"ok": True, "added": added, "count": len(added)}


# ── Model catalog (for assignment UI + thinking toggle) ─────────────────────


class CatalogModelOut(BaseModel):
    key: str
    provider: str
    provider_model: str
    status: str
    modalities: list[str]
    local_only: bool
    thinking_supported: bool
    thinking_enabled: bool
    thinking_levels: list[str] = []
    thinking_level_default: str | None = None
    loop_supported: bool = False
    loop_enabled: bool = False
    preferred_instance: str | None
    quality_score: float
    speed_score: float
    vram_gb_estimate: float | None
    # available / missing / unknown — см. provider_registry.Availability.
    # Каталог помечал «production» модели, которых давно нет ни на одном узле
    # (gemma4 после перехода на qwen3.8), и они спокойно назначались из GUI.
    availability: str = "unknown"
    # Всё нижеследующее лежит в ModelCapability с самого начала и просто не
    # доходило до интерфейса: при выборе модели не было видно ни размера
    # контекста, ни умеет ли она вызывать инструменты, ни сколько стоит.
    max_context_tokens: int | None = None
    supports_tool_calling: bool = False
    supports_structured_output: bool = False
    cost_per_1k_input: float | None = None
    cost_per_1k_output: float | None = None
    notes: str | None = None


@router.get("/models", response_model=list[CatalogModelOut], dependencies=_admin)
async def list_models(
    include_disabled: bool = True,
    check_availability: bool = True,
    db: AsyncSession = Depends(get_db),
) -> list[CatalogModelOut]:
    """Catalog models with status + thinking flags. The UI filters by ``status``
    to declutter (production by default, ``include all`` reveals candidates).

    ``availability`` says whether the model is actually served by any enabled
    node right now — статус в каталоге этого не знает и знать не может.
    """
    registry = _registry()
    avail: dict[str, str] = {}
    if check_availability:
        from app.ai.provider_registry import catalog_availability

        try:
            avail = {
                k: v.value
                for k, v in (await asyncio.to_thread(catalog_availability, registry.models)).items()
            }
        except Exception as exc:  # noqa: BLE001
            logger.warning("catalog_availability_failed", error=str(exc))
    out: list[CatalogModelOut] = []
    from app.ai.gpu_auto_switch import resolve_strata_installed_variant

    for key, cap in registry.models.items():
        if not include_disabled and cap.status.value == "disabled":
            continue
        model_avail = avail.get(key, "unknown")
        if cap.provider == ProviderKind.STRATA and resolve_strata_installed_variant(key):
            model_avail = "available"
        out.append(
            CatalogModelOut(
                key=key,
                provider=cap.provider.value,
                provider_model=cap.provider_model,
                status=cap.status.value,
                modalities=sorted(m.value for m in cap.modalities),
                local_only=cap.local_only,
                thinking_supported=cap.thinking_supported,
                thinking_enabled=cap.thinking_enabled,
                thinking_levels=effective_thinking_levels(
                    cap.thinking_supported, cap.provider.value, cap.thinking_levels
                ),
                thinking_level_default=cap.thinking_level_default,
                loop_supported=cap.loop_supported,
                loop_enabled=cap.loop_enabled,
                preferred_instance=_pin_display_name(cap.preferred_instance),
                quality_score=cap.quality_score,
                speed_score=cap.speed_score,
                vram_gb_estimate=cap.vram_gb_estimate,
                availability=model_avail,
                max_context_tokens=cap.max_context_tokens,
                supports_tool_calling=cap.supports_tool_calling,
                supports_structured_output=cap.supports_structured_output,
                cost_per_1k_input=cap.cost_per_1k_input,
                cost_per_1k_output=cap.cost_per_1k_output,
                notes=cap.notes,
            )
        )
    return out


class RoutingChainEntry(BaseModel):
    key: str
    provider_model: str | None = None
    provider: str | None = None
    availability: str  # available | missing | unknown | not_in_catalog
    is_primary: bool = False


class RoutingChainOut(BaseModel):
    task: str
    models: list[RoutingChainEntry]
    dead: int = 0


@router.get("/routing-health", response_model=list[RoutingChainOut], dependencies=_admin)
async def routing_health() -> list[RoutingChainOut]:
    """Полная цепочка моделей каждой задачи, а не только её голова.

    Экран моделей показывает по задаче одну — назначенную — модель, поэтому
    остальная часть цепочки невидима, и мусор в ней может лежать годами. Так и
    вышло: после перехода gemma4 → qwen3.8 менялась голова, а хвост сохранялся
    целиком, и ссылки на несуществующие модели остались у большинства задач.
    """
    from app.ai.provider_registry import Availability, model_availability
    from app.ai.task_routing import get_task_routing

    registry = _registry()

    def _entry(key: str, primary: bool) -> RoutingChainEntry:
        cap = registry.models.get(key)
        if cap is None:
            return RoutingChainEntry(key=key, availability="not_in_catalog", is_primary=primary)
        try:
            state = model_availability(cap.provider, cap.provider_model, catalog_key=key).value
        except Exception:  # noqa: BLE001
            state = Availability.UNKNOWN.value
        return RoutingChainEntry(
            key=key,
            provider_model=cap.provider_model,
            provider=cap.provider.value,
            availability=state,
            is_primary=primary,
        )

    def _build() -> list[RoutingChainOut]:
        out: list[RoutingChainOut] = []
        for task, cfg in get_task_routing().items():
            entries = [_entry(k, i == 0) for i, k in enumerate(cfg.models or [])]
            out.append(
                RoutingChainOut(
                    task=str(task).split(".")[-1].lower(),
                    models=entries,
                    dead=sum(1 for e in entries if e.availability in ("missing", "not_in_catalog")),
                )
            )
        return sorted(out, key=lambda r: r.task)

    return await asyncio.to_thread(_build)


class RoutingPruneOut(BaseModel):
    pruned: dict[str, list[str]] = {}
    total: int = 0
    skipped_head: dict[str, str] = {}
    # Задача, чью цепочку не удалось сохранить (например в YAML-дефолте у
    # конфиденциальной задачи прописана облачная модель). Это не наша поломка
    # и молча её глотать нельзя — цепочка так и останется с мусором.
    failed: dict[str, str] = {}


@router.post("/routing-health/prune", response_model=RoutingPruneOut, dependencies=_admin)
async def prune_routing(db: AsyncSession = Depends(get_db)) -> RoutingPruneOut:
    """Убрать из цепочек ссылки на модели, которых заведомо нет.

    Голову цепочки не трогаем никогда, даже мёртвую: это осознанное назначение
    человека, и молча его снять — то же самое, что назначить другую модель за
    него. Такую задачу возвращаем в ``skipped_head``, чтобы её было видно.
    """
    from app.ai.assignment_groups import prune_dead_keys
    from app.ai.task_routing import get_task_routing, save_task_routing

    def _run() -> RoutingPruneOut:
        result = RoutingPruneOut()
        for task, cfg in get_task_routing().items():
            models = list(cfg.models or [])
            if not models:
                continue
            head, tail = models[0], models[1:]
            kept, dropped = prune_dead_keys(tail)
            head_alive, head_dead = prune_dead_keys([head])
            name = str(task).split(".")[-1].lower()
            if head_dead:
                result.skipped_head[name] = head
            if not dropped:
                continue
            try:
                save_task_routing(task, cfg.model_copy(update={"models": [head, *kept]}))
            except Exception as exc:  # noqa: BLE001
                # Одна невалидная цепочка не должна отменять чистку остальных.
                result.failed[name] = str(exc)
                continue
            result.pruned[name] = dropped
            result.total += len(dropped)
        return result

    out = await asyncio.to_thread(_run)

    # Redis — только кэш: назначения durable лежат в Postgres и при старте
    # оттуда же восстанавливаются поверх Redis. Без записи в Postgres чистка
    # жила бы до первого рестарта и молча откатывалась — ровно тот случай,
    # ради которого durable-хранилище и заводили.
    if out.pruned:
        from app.ai import model_runtime_store
        from app.ai.task_routing import get_routing_for

        for name in out.pruned:
            try:
                task = AITask(name)
            except ValueError:
                continue
            await model_runtime_store.persist_task_routing(
                db,
                task=task.value,
                routing=get_routing_for(task).model_dump(mode="json"),
            )
        await db.commit()
        await model_runtime_store.hydrate_runtime_cache(db)

    logger.info("task_routing_pruned", total=out.total, tasks=list(out.pruned))
    return out


class LiveModelOut(BaseModel):
    key: str
    provider: str
    provider_model: str
    status: str  # production/candidate/loaded/…
    modalities: list[str]
    local_only: bool
    thinking_supported: bool
    thinking_enabled: bool
    thinking_levels: list[str] = []
    loop_supported: bool = False
    loop_enabled: bool = False
    loaded: bool  # actually present on a node right now
    node: str | None  # which node hosts it (local multi-node)
    # Node this model is pinned to, if any (None = the router picks). Lets the
    # UI offer "run this model on the GPU node / on the CPU node".
    preferred_instance: str | None = None
    vram_gb_estimate: float | None
    # Те же факты, что и в CatalogModelOut: вкладка «Назначение» читает
    # /live-models, а не /models, и потому не видела ни размера контекста, ни
    # умеет ли модель вызывать инструменты, ни цены облачной.
    max_context_tokens: int | None = None
    supports_tool_calling: bool = False
    supports_structured_output: bool = False
    cost_per_1k_input: float | None = None
    cost_per_1k_output: float | None = None
    notes: str | None = None


def _pin_display_name(pin: str | None) -> str | None:
    """Показать пин узла человеку.

    Хранится id: имя — редактируемое поле, и пин по нему рвался при
    переименовании узла. В интерфейсе нужно имя — UUID ничего не говорит о
    том, на какой машине считается модель. Пины, записанные до перехода на id,
    хранят имя; такое значение возвращаем как есть.
    """
    if not pin:
        return None
    try:
        from app.ai.provider_registry import _redis_get_instances

        for row in _redis_get_instances():
            if str(row.get("id")) == pin:
                return str(row.get("name") or pin)
    except Exception as exc:  # noqa: BLE001 — кэш узлов недоступен
        logger.debug("pin_display_lookup_failed", pin=pin, error=str(exc))
    return pin


def _capability_facts(cap) -> dict:
    """Поля модели, одинаковые для всех трёх мест сборки LiveModelOut."""
    return {
        "max_context_tokens": cap.max_context_tokens,
        "supports_tool_calling": cap.supports_tool_calling,
        "supports_structured_output": cap.supports_structured_output,
        "cost_per_1k_input": cap.cost_per_1k_input,
        "cost_per_1k_output": cap.cost_per_1k_output,
        "notes": cap.notes,
        "loop_supported": bool(getattr(cap, "loop_supported", False)),
        "loop_enabled": bool(getattr(cap, "loop_enabled", False)),
    }


_VISION_HINTS = (
    "vl",
    "vision",
    "llava",
    "gemma3",
    "gemma4",
    "minicpm-v",
    "moondream",
    "internvl",
    "glm-4v",
    "glm4v",
    "pixtral",
    "llama3.2-vision",
    "qwen2.5vl",
    "qwen3-vl",
    "qwen3.5",
    "qwen3.6",
)
_THINK_HINTS = (
    "qwen3",
    "deepseek-r1",
    "deepseek_r1",
    "qwq",
    "reasoner",
    "thinking",
    "gpt-oss",
    "magistral",
    "r1",
    "marco-o1",
    "skywork-o1",
)


def _infer_modalities(name: str) -> set[str]:
    n = name.lower()
    if "embed" in n:
        return {"embedding"}
    if "rerank" in n:
        return {"rerank"}
    mods = {"text", "tool_calling"}
    if any(h in n for h in _VISION_HINTS):
        mods.add("vision")
    return mods


def _infer_thinking(name: str) -> bool:
    n = name.lower()
    return any(h in n for h in _THINK_HINTS)


def _infer_thinking_levels(name: str, provider_kind: str) -> list[str]:
    """Best-effort guess at which reasoning-effort levels a discovered model
    accepts — conservative on purpose. Unlike ``_infer_thinking`` (a plain
    on/off guess later corrected by Ollama's real ``/api/show`` capabilities
    when available), no provider API reports qualitative-level support
    anywhere — Ollama's ``capabilities`` list only ever contains the flat
    string ``"thinking"``, never a level. So this stays a name-hint guess
    forever, and every family except the one documented as 3-level (gpt-oss)
    defaults to ``[]`` (on/off only) until a human verifies it and curates
    ``thinking_levels`` directly in model_registry.yaml — the same
    "Verified ... against ..." convention already used for
    ``thinking_supported``.
    """
    n = name.lower()
    from app.ai.thinking_params import REASONING_EFFORT_PROVIDERS

    if "gpt-oss" in n and (
        provider_kind in REASONING_EFFORT_PROVIDERS or provider_kind in ("ollama", "ollama_cloud")
    ):
        return ["low", "medium", "high"]
    return []


def _synth_key(provider: str, provider_model: str) -> str:
    raw = f"{provider}_{provider_model}"
    return "".join(c if c.isalnum() else "_" for c in raw).strip("_")


async def _ollama_show_capabilities(
    base_url: str, provider_model: str, *, api_key: str | None = None
) -> set[str] | None:
    """Ollama's own ``/api/show`` reports a ``capabilities`` list (e.g.
    ``["completion","vision","tools","thinking"]``) straight from the GGUF
    metadata — ground truth, unlike guessing from the model tag. Name-based
    hints (``_VISION_HINTS``/``_THINK_HINTS`` below) are a fallback for
    non-Ollama providers and for Ollama versions predating this field; a tag
    that doesn't match any hint (a new model family, e.g. "qwen3.8") must not
    silently lose a capability the runtime actually has. Returns ``None`` (not
    an empty set) on any failure so callers know to fall back, rather than
    treating "couldn't ask" as "has nothing".
    """
    base = base_url.rstrip("/")
    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            # Ollama Cloud требует ключ там, где локальный узел его не спрашивает.
            headers = {"Authorization": f"Bearer {api_key}"} if api_key else None
            resp = await client.post(
                f"{base}/api/show", json={"model": provider_model}, headers=headers
            )
            resp.raise_for_status()
            caps = resp.json().get("capabilities")
    except Exception:
        return None
    if not isinstance(caps, list):
        return None
    return {str(c) for c in caps}


# Fixed prompt/seed/temperature for the level-support probe below — every
# call must be bit-for-bit reproducible so a difference between levels is
# only ever attributable to the level itself, never sampling noise.
_LEVEL_PROBE_PROMPT = "Explain briefly why the sky is blue."
# Sentinel: the server answered, and its chat template refused the level.
_LEVEL_REJECTED = "\x00level-rejected"


def _template_rejects_level(body: str) -> bool:
    text = (body or "").lower()
    return "reasoning effort" in text or "raise_exception" in text or "think value" in text


_LEVEL_PROBE_OPTIONS = {"temperature": 0, "seed": 42, "num_predict": 200}


async def _ollama_probe_thinking_levels(base_url: str, provider_model: str) -> bool | None:
    """Live deterministic differential probe: does this model's ``think``
    level string cause a REAL behavioural difference, or does Ollama just
    accept-and-ignore it?

    Ollama never rejects an unrecognised ``think`` level (lenient parsing),
    so "the request didn't error" is not evidence of real support — this was
    the original (wrong) assumption behind treating Ollama levels as
    unverifiable. Confirmed empirically 2026-08-17: with DEFAULT (non-zero)
    sampling temperature, ``think=low/medium/high`` on qwen3.8:27b produced
    410/430/216 chars of reasoning with no consistent trend across repeats —
    pure sampling noise, indistinguishable from no effect. Pinning
    ``temperature=0`` + a fixed ``seed`` removes that noise entirely:
    repeated calls at the SAME level then return byte-identical output, so
    ANY difference BETWEEN two levels at temp=0 is a real, reproducible
    signal. Re-verified with exactly this method on two different prompts —
    qwen3.8:27b: 404 vs 208 chars (low/high), and separately 152 vs 307
    chars — each pair individually reproduced identically twice. This *is*
    a reliable, universal support test; it costs two short real generations
    (including a possible cold model load — a large model can take well
    over a minute the first time), so callers must run it once per model
    and cache the result (see the ``existing is None or stale`` gate at the
    call site), not on every poll.

    Returns ``None`` (not ``False``) when the probe itself failed to
    complete (timeout/network/HTTP error) — a transient infra hiccup must
    never get cached as a permanent "unsupported" verdict; the caller is
    expected to leave the model unprobed and retry on a later poll.
    """
    base = base_url.rstrip("/")

    async def _call(level: str) -> str | None:
        try:
            async with httpx.AsyncClient(timeout=90.0) as client:
                resp = await client.post(
                    f"{base}/api/chat",
                    json={
                        "model": provider_model,
                        "messages": [{"role": "user", "content": _LEVEL_PROBE_PROMPT}],
                        "think": level,
                        "stream": False,
                        "options": _LEVEL_PROBE_OPTIONS,
                    },
                )
                if resp.status_code >= 400 and _template_rejects_level(resp.text):
                    return _LEVEL_REJECTED
                resp.raise_for_status()
                return (resp.json().get("message") or {}).get("thinking") or ""
        except Exception:
            return None

    low = await _call("low")
    if low is None:
        return None  # infra failure — retry later, don't cache a verdict
    if low is _LEVEL_REJECTED:
        return False
    high = await _call("high")
    if high is None:
        return None
    if high is _LEVEL_REJECTED:
        # The chat template itself refuses the level ("Unexpected reasoning
        # effort ..."): a deterministic answer, not an outage. Treated as an
        # outage it was never cached, and every open of the Assignment tab
        # re-ran two 27B generations per node — 130 s (live, 2026-10-06).
        return False
    if not low and not high:
        return False  # thinking didn't engage at all — nothing to differentiate
    return low != high


# The level probe costs two real generations (a cold 27B load included), so it
# never runs inside a page request: live-models only schedules it. One probe per
# model at a time; a failed one waits out a cooldown instead of re-running on
# every poll; none runs on the GPU node while the GPU belongs to Strata.
_LEVEL_PROBE_TASKS: dict[str, asyncio.Task] = {}
_LEVEL_PROBE_COOLDOWN_S = 6 * 3600
_LEVEL_PROBE_COOLDOWN_KEY = "thinking_level_probe:cooldown:{}"


def _level_probe_cooling_down(key: str) -> bool:
    try:
        from app.utils.redis_client import get_sync_redis

        return bool(get_sync_redis().exists(_LEVEL_PROBE_COOLDOWN_KEY.format(key)))
    except Exception:  # noqa: BLE001 — unknown: do not hammer the GPU
        return True


async def _run_level_probe(key: str, base_url: str, provider_model: str) -> None:
    from app.ai.model_registry import set_thinking_override
    from app.db.session import _get_session_factory

    try:
        result = await _ollama_probe_thinking_levels(base_url, provider_model)
        if result is None:
            from app.utils.redis_client import get_sync_redis

            get_sync_redis().set(
                _LEVEL_PROBE_COOLDOWN_KEY.format(key), "1", ex=_LEVEL_PROBE_COOLDOWN_S
            )
            logger.info("thinking_level_probe_deferred", model=key)
            return
        levels = ["low", "medium", "high"] if result else []
        set_thinking_override(key, levels=levels)
        async with _get_session_factory()() as db:
            await model_runtime_store.persist_model_override(
                db, model_key=key, thinking_levels=levels
            )
            await db.commit()
            await model_runtime_store.hydrate_runtime_cache(db)
        logger.info("thinking_level_probe_done", model=key, levels=levels)
    except Exception as exc:  # noqa: BLE001
        logger.warning("thinking_level_probe_failed", model=key, error=str(exc)[:200])
    finally:
        _LEVEL_PROBE_TASKS.pop(key, None)


def _schedule_level_probe(key: str, base_url: str, provider_model: str) -> bool:
    from app.ai import gpu_runtime

    task = _LEVEL_PROBE_TASKS.get(key)
    if task is not None and not task.done():
        return False
    if _level_probe_cooling_down(key):
        return False
    if gpu_runtime.current_owner() == gpu_runtime.STRATA and gpu_runtime.is_gpu_ollama(base_url):
        return False
    _LEVEL_PROBE_TASKS[key] = asyncio.create_task(_run_level_probe(key, base_url, provider_model))
    return True


async def _node_loaded_models(resolved) -> list[tuple[str, float | None]]:
    """Return (provider_model, vram_gb|None) for models loaded on a node."""
    base = resolved.base_url.rstrip("/")
    out: list[tuple[str, float | None]] = []
    try:
        async with httpx.AsyncClient(timeout=6.0) as client:
            if resolved.kind == ProviderKind.OLLAMA:
                r = await client.get(f"{base}/api/tags")
                r.raise_for_status()
                for m in r.json().get("models", []):
                    size = m.get("size")
                    out.append((m.get("name", ""), round(size / 1e9, 1) if size else None))
            else:
                url = base if base.endswith("/v1") else f"{base}/v1"
                headers = (
                    {"Authorization": f"Bearer {resolved.api_key}"} if resolved.api_key else {}
                )
                r = await client.get(f"{url}/models", headers=headers)
                r.raise_for_status()
                for m in r.json().get("data", []):
                    out.append((m.get("id", ""), None))
    except Exception:
        return []
    return [(n, v) for n, v in out if n]


def _installed_strata_catalog_info() -> tuple[set[str], dict[str, str], set[str]]:
    """Return installed Strata catalog keys, variant aliases, and all known variant aliases."""
    installed_catalog_keys: set[str] = set()
    variant_alias_to_catalog_key: dict[str, str] = {}
    all_known_variant_aliases: set[str] = set()
    try:
        from app.ai.providers import strata_manager

        quants = strata_manager.QUANTS
        families = strata_manager.FAMILIES
        installed_cfg_cache: dict[str, dict] = {}

        def _cfg_model_name(vid: str) -> str:
            if vid not in installed_cfg_cache:
                try:
                    cfg = strata_manager._installed_config(vid)
                    installed_cfg_cache[vid] = cfg if isinstance(cfg, dict) else {}
                except Exception:  # noqa: BLE001
                    installed_cfg_cache[vid] = {}
            return str(installed_cfg_cache[vid].get("model_name") or "").strip().lower()

        for vid in strata_manager.installed_quants():
            meta = quants.get(vid) or {}
            fam_id = meta.get("family")
            cat_key = (families.get(fam_id) or {}).get("catalog_key") if fam_id else None
            if not cat_key:
                continue
            installed_catalog_keys.add(cat_key)
            variant_alias_to_catalog_key[vid.lower()] = cat_key
            setup_id = str(meta.get("setup_id") or "").strip().lower()
            if setup_id:
                variant_alias_to_catalog_key[setup_id] = cat_key
            model_name = _cfg_model_name(vid)
            if model_name:
                variant_alias_to_catalog_key[model_name] = cat_key
            fam_alias = str(fam_id or "").strip().lower()
            if fam_alias:
                variant_alias_to_catalog_key.setdefault(fam_alias, cat_key)
            try:
                served_alias = str(strata_manager.served_name(vid) or "").strip().lower()
            except Exception:  # noqa: BLE001
                served_alias = ""
            if served_alias:
                variant_alias_to_catalog_key.setdefault(served_alias, cat_key)

        for vid, meta in quants.items():
            all_known_variant_aliases.add(vid.lower())
            setup_id = str((meta or {}).get("setup_id") or "").strip().lower()
            if setup_id:
                all_known_variant_aliases.add(setup_id)
            model_name = _cfg_model_name(vid)
            if model_name:
                all_known_variant_aliases.add(model_name)
    except Exception:  # noqa: BLE001
        return set(), {}, set()
    return installed_catalog_keys, variant_alias_to_catalog_key, all_known_variant_aliases


async def _downloaded_local_keys_and_configured_cloud(
    registry,
    seen_keys: set[str],
    installed_strata_keys: set[str],
) -> tuple[set[str], set[ProviderKind]]:
    """Determine which local catalog keys are downloaded/served and which cloud kinds are configured."""
    ggufs: list[Any] = []
    try:
        from app.ai.providers import llamacpp_manager

        ggufs = list(await llamacpp_manager.list_gguf_models() or [])
    except Exception:  # noqa: BLE001
        ggufs = []

    vllm_local: list[dict[str, Any]] = []
    try:
        from app.ai.providers import vllm_manager

        vllm_local = list(vllm_manager.list_local_models() or [])
    except Exception:  # noqa: BLE001
        vllm_local = []
    vllm_names = {
        str(item.get("name") or "")
        for item in vllm_local
        if isinstance(item, dict) and item.get("name")
    }

    downloaded_local_keys: set[str] = set()
    for key, cap in registry.models.items():
        if cap.provider not in _LOCAL_KINDS and not cap.local_only:
            continue
        if cap.provider == ProviderKind.OLLAMA:
            if key in seen_keys:
                downloaded_local_keys.add(key)
        elif cap.provider == ProviderKind.STRATA:
            if key in seen_keys or key in installed_strata_keys:
                downloaded_local_keys.add(key)
        elif cap.provider == ProviderKind.LLAMACPP:
            if key in seen_keys or len(ggufs) > 0:
                downloaded_local_keys.add(key)
        elif cap.provider == ProviderKind.VLLM:
            if key in seen_keys or (
                len(vllm_local) > 0
                and (cap.provider_model == "local" or cap.provider_model in vllm_names)
            ):
                downloaded_local_keys.add(key)
        else:
            if key in seen_keys:
                downloaded_local_keys.add(key)

    configured_cloud_kinds: set[ProviderKind] = set()
    for kind in ProviderKind:
        if kind in _LOCAL_KINDS:
            continue
        try:
            for inst in provider_registry.list_instances(kind):
                extra = getattr(inst, "extra", None) or {}
                if bool(getattr(inst, "api_key", None)) or bool(extra.get("oauth")):
                    configured_cloud_kinds.add(kind)
                    break
        except Exception:  # noqa: BLE001
            continue

    return downloaded_local_keys, configured_cloud_kinds


def _currently_assigned_model_keys(registry=None) -> set[str]:
    """Return model keys currently assigned to any slot so active choices are never orphaned."""
    assigned: set[str] = set()
    try:
        reg = registry if registry is not None else _registry()
        for slot, *_ in _SLOTS:
            try:
                key = _slot_current_model(slot, reg)
                if key:
                    assigned.add(key)
            except Exception:  # noqa: BLE001
                continue
    except Exception:  # noqa: BLE001
        pass
    return assigned


@router.get("/live-models", response_model=list[LiveModelOut], dependencies=_admin)
async def live_models(db: AsyncSession = Depends(get_db)) -> list[LiveModelOut]:
    """All selectable models: every model actually loaded on every configured
    provider node, merged with catalog metadata. Discovered models are registered
    into the catalog overlay so they get a stable key (assignable + thinking)."""
    from app.ai.schemas import Modality, ModelCapability, ModelStatus

    registry = _registry()
    installed_strata_keys, variant_alias_to_catalog_key, all_known_variant_aliases = (
        _installed_strata_catalog_info()
    )
    # catalog: provider_model (per provider) → (key, cap)
    by_pm: dict[tuple[str, str], tuple[str, object]] = {}
    for key, cap in registry.models.items():
        pm_key = (cap.provider.value, cap.provider_model)
        existing = by_pm.get(pm_key)
        if existing is None:
            by_pm[pm_key] = (key, cap)
            continue
        _existing_key, existing_cap = existing
        existing_is_weaker = (
            existing_cap.capability_source == "discovered" and cap.capability_source != "discovered"
        ) or (
            existing_cap.status != ModelStatus.PRODUCTION and cap.status == ModelStatus.PRODUCTION
        )
        if existing_is_weaker:
            by_pm[pm_key] = (key, cap)
    for alias, cat_key in variant_alias_to_catalog_key.items():
        if cat_key in registry.models:
            by_pm[(ProviderKind.STRATA.value, alias)] = (cat_key, registry.models[cat_key])

    out: dict[str, LiveModelOut] = {}
    seen_keys: set[str] = set()
    # Discovered models to persist once after the scan (race-safe upsert, single
    # commit) — never write/commit per-iteration inside this GET.
    discovered_to_persist: list[dict] = []
    # key → nodes that serve it, for the background thinking-level probe.
    probe_nodes: dict[str, list[tuple[str, str]]] = {}

    # 1) Live local nodes.
    local_kinds = [
        ProviderKind.OLLAMA,
        ProviderKind.STRATA,
        ProviderKind.VLLM,
        ProviderKind.LLAMACPP,
        ProviderKind.LMSTUDIO,
        ProviderKind.OPENAI_COMPATIBLE,
    ]
    # Узлы опрашиваются параллельно. Последовательный обход упирался в таймаут
    # каждого недоступного или залипшего узла по очереди: при 6 с на запрос и
    # четырёх видах провайдеров экран назначения ждал десятки секунд, а причина
    # выглядела как «медленный интерфейс». Теперь общее время равно времени
    # самого медленного узла, а не сумме.
    node_pairs = [
        (kind, inst) for kind in local_kinds for inst in provider_registry.list_instances(kind)
    ]
    loaded_per_node = await asyncio.gather(
        *(_node_loaded_models(inst) for _kind, inst in node_pairs),
        return_exceptions=True,
    )
    for (kind, inst), loaded in zip(node_pairs, loaded_per_node, strict=True):
        if isinstance(loaded, BaseException):
            logger.warning("live_models_node_unreachable", kind=kind.value, node=inst.name)
            loaded = []
        for pm, vram in loaded:
            bare = pm.split(":")[0]
            hit = (
                by_pm.get((kind.value, pm))
                or by_pm.get((kind.value, bare))
                or by_pm.get((kind.value, pm.lower()))
                or by_pm.get((kind.value, bare.lower()))
            )
            existing = hit[1] if hit else registry.models.get(_synth_key(kind.value, pm))
            # Ollama reports real capabilities (GGUF metadata) — ground truth
            # over the name-hint guess in `_infer_modalities`/`_infer_thinking`.
            # A tag that predates every entry in _VISION_HINTS/_THINK_HINTS (a
            # new model family, e.g. "qwen3.8") would otherwise silently lose
            # "vision"/"thinking" and never be picked by _first_vision_model()
            # for any vision task, no matter how it's assigned in Settings. A
            # manually-curated/verified entry is never touched here — only a
            # capability_source=="discovered" entry (itself just a guess, or
            # not yet registered at all) gets corrected/created.
            if kind == ProviderKind.OLLAMA and (
                existing is None or existing.capability_source == "discovered"
            ):
                mods = _infer_modalities(pm)
                thinking = _infer_thinking(pm)
                real_caps = await _ollama_show_capabilities(inst.base_url, pm)
                if real_caps is not None:
                    mods = {"text"}
                    if "tools" in real_caps:
                        mods.add("tool_calling")
                    if "vision" in real_caps:
                        mods.add("vision")
                    if "embedding" in real_caps:
                        mods = {"embedding"}
                    thinking = "thinking" in real_caps
                stale = existing is not None and (
                    existing.modalities != {Modality(m) for m in mods}
                    or existing.thinking_supported != thinking
                )
                if existing is None or stale:
                    key = hit[0] if hit else _synth_key(kind.value, pm)
                    # Level support: a manually curated non-empty
                    # thinking_levels always survives a discovery pass.
                    # A never-curated entry tries the (conservative,
                    # zero-cost) name-hint guess (gpt-oss) here; the live
                    # differential probe — real per-model evidence,
                    # verified 2026-08-17 to actually detect it — runs
                    # once uniformly for ANY thinking-capable Ollama
                    # model (curated or discovered) in the unified
                    # `if hit:` check below, not duplicated here.
                    levels = existing.thinking_levels if existing else []
                    levels_probed = bool(existing and existing.thinking_levels_probed)
                    if not levels and not levels_probed:
                        levels = _infer_thinking_levels(pm, kind.value)
                        levels_probed = bool(levels)
                    cap = ModelCapability(
                        name=key,
                        provider=kind,
                        provider_model=pm,
                        status=existing.status if existing else ModelStatus.CANDIDATE,
                        modalities={Modality(m) for m in mods},
                        supports_tool_calling="tool_calling" in mods,
                        supports_structured_output=True,
                        local_only=bool(getattr(inst, "is_local", True)),
                        thinking_supported=thinking,
                        loop_supported=(kind == ProviderKind.STRATA and "qwen4" in pm.lower()),
                        capability_source="discovered",
                        thinking_levels=levels,
                        thinking_levels_probed=levels_probed,
                        vram_gb_estimate=vram,
                        # A correction to modalities/thinking_supported must not
                        # reset a UI-set toggle/pin that lives on this same
                        # capability row — `_load_thinking_overrides()` reapplies
                        # its own source of truth on every registry load anyway,
                        # but the persisted overlay row should stay consistent
                        # with it rather than silently reverting in between.
                        thinking_enabled=existing.thinking_enabled if existing else False,
                        thinking_level_default=existing.thinking_level_default
                        if existing
                        else None,
                        preferred_instance=existing.preferred_instance if existing else None,
                    )
                    registry.add_model(key, cap, persist=True)
                    by_pm[(kind.value, pm)] = (key, cap)
                    discovered_to_persist.append(
                        {
                            "model_key": key,
                            "provider": kind.value,
                            "provider_model": pm,
                            "capability": cap.model_dump(mode="json", exclude={"name"}),
                            "source": "local_live_discovery",
                            "verification_status": "discovered",
                        }
                    )
                    hit = (key, cap)
            if hit:
                key, cap = hit
                seen_keys.add(key)
                if (
                    kind == ProviderKind.OLLAMA
                    and cap.thinking_supported
                    and not cap.thinking_levels_probed
                ):
                    # Unified probe point: runs for ANY thinking-capable
                    # Ollama model that hasn't been determined yet —
                    # curated (model_registry.yaml) or discovered alike.
                    # Writes through the thinking-override path (not the
                    # catalog overlay above), which is the only one that
                    # can attach a result to a YAML-defined entry (the
                    # catalog overlay uses setdefault, so YAML always
                    # wins there and a plain overlay write would be
                    # silently ignored for an already-YAML-defined key).
                    # Collected, not awaited: the probe runs in the background
                    # after the scan (see _schedule_level_probe).
                    probe_nodes.setdefault(key, []).append((inst.base_url, cap.provider_model))
                out[key] = LiveModelOut(
                    key=key,
                    provider=kind.value,
                    provider_model=cap.provider_model,
                    status=cap.status.value,
                    modalities=sorted(m.value for m in cap.modalities),
                    local_only=cap.local_only,
                    thinking_supported=cap.thinking_supported,
                    thinking_enabled=cap.thinking_enabled,
                    thinking_levels=effective_thinking_levels(
                        cap.thinking_supported, kind.value, cap.thinking_levels
                    ),
                    loaded=True,
                    node=inst.name,
                    preferred_instance=_pin_display_name(cap.preferred_instance),
                    vram_gb_estimate=cap.vram_gb_estimate or vram,
                    **_capability_facts(cap),
                )
            else:
                # Discovered model on a non-Ollama provider — register into
                # the catalog overlay using the name-heuristic guess only
                # (no real-capability endpoint to ask, unlike Ollama above).
                key = _synth_key(kind.value, pm)
                mods = _infer_modalities(pm)
                thinking = _infer_thinking(pm)
                if key not in registry.models:
                    cap = ModelCapability(
                        name=key,
                        provider=kind,
                        provider_model=pm,
                        status=ModelStatus.CANDIDATE,
                        modalities={Modality(m) for m in mods},
                        supports_tool_calling="tool_calling" in mods,
                        supports_structured_output=True,
                        local_only=bool(getattr(inst, "is_local", True)),
                        thinking_supported=thinking,
                        loop_supported=(kind == ProviderKind.STRATA and "qwen4" in pm.lower()),
                        capability_source="discovered",
                        vram_gb_estimate=vram,
                        thinking_levels=_infer_thinking_levels(pm, kind.value),
                    )
                    registry.add_model(key, cap, persist=True)
                    discovered_to_persist.append(
                        {
                            "model_key": key,
                            "provider": kind.value,
                            "provider_model": pm,
                            "capability": cap.model_dump(mode="json", exclude={"name"}),
                            "source": "local_live_discovery",
                            "verification_status": "discovered",
                        }
                    )
                seen_keys.add(key)
                th = registry.models[key]
                out[key] = LiveModelOut(
                    key=key,
                    provider=kind.value,
                    provider_model=pm,
                    status="loaded",
                    modalities=sorted(mods),
                    local_only=True,
                    thinking_supported=th.thinking_supported,
                    thinking_enabled=th.thinking_enabled,
                    thinking_levels=effective_thinking_levels(
                        th.thinking_supported, kind.value, th.thinking_levels
                    ),
                    loaded=True,
                    node=inst.name,
                    preferred_instance=_pin_display_name(th.preferred_instance),
                    vram_gb_estimate=vram,
                    **_capability_facts(th),
                )

    # 2) Non-loaded catalog models that are still selectable:
    #    • configured cloud models (API key or OAuth present);
    #    • downloaded local models (installed Strata families, GGUFs for llama.cpp,
    #      local vLLM models on disk); and
    #    • any model currently assigned to a slot (never orphan active assignments).
    (
        downloaded_local_keys,
        configured_cloud_kinds,
    ) = await _downloaded_local_keys_and_configured_cloud(
        registry, seen_keys, installed_strata_keys
    )
    assigned_keys = _currently_assigned_model_keys(registry)

    for key, cap in registry.models.items():
        if key in seen_keys or cap.status == ModelStatus.DISABLED:
            continue
        if (
            cap.provider == ProviderKind.STRATA
            and cap.capability_source == "discovered"
            and cap.provider_model.lower() in all_known_variant_aliases
        ):
            continue
        if cap.provider in _LOCAL_KINDS or cap.local_only:
            if key not in downloaded_local_keys and key not in assigned_keys:
                continue
        else:
            if cap.provider not in configured_cloud_kinds and key not in assigned_keys:
                continue
        out[key] = LiveModelOut(
            key=key,
            provider=cap.provider.value,
            provider_model=cap.provider_model,
            status=cap.status.value,
            modalities=sorted(m.value for m in cap.modalities),
            local_only=cap.local_only,
            thinking_supported=cap.thinking_supported,
            thinking_enabled=cap.thinking_enabled,
            thinking_levels=effective_thinking_levels(
                cap.thinking_supported, cap.provider.value, cap.thinking_levels
            ),
            loaded=False,
            node=None,
            preferred_instance=_pin_display_name(cap.preferred_instance),
            vram_gb_estimate=cap.vram_gb_estimate,
            **_capability_facts(cap),
        )

    # One background probe per model, on the GPU node when it has the model
    # (an 18 GB load on the CPU node's RAM is the expensive way to ask).
    from app.ai import gpu_runtime

    for key, nodes in probe_nodes.items():
        gpu_nodes = [n for n in nodes if gpu_runtime.is_gpu_ollama(n[0])]
        base_url, provider_model = (gpu_nodes or nodes)[0]
        _schedule_level_probe(key, base_url, provider_model)

    # Persist newly-discovered models once (race-safe upsert + single commit).
    # Best-effort: a GET must still return the list even if the write fails.
    if discovered_to_persist:
        try:
            for entry in discovered_to_persist:
                await model_runtime_store.persist_catalog_entry(db, **entry)
            await db.commit()
            await model_runtime_store.hydrate_runtime_cache(db)
        except Exception as exc:  # noqa: BLE001
            await db.rollback()
            logger.warning("live_models_discovery_persist_failed", error=str(exc))

    return list(out.values())


class ThinkingUpdate(BaseModel):
    enabled: bool
    level: str | None = None  # reasoning-effort level; only valid for the model's thinking_levels


class ModelVerifyOut(BaseModel):
    model_key: str
    vision: bool | None = None
    structured_output: bool | None = None
    multi_image: bool | None = None
    checked_at: str
    details: dict[str, Any] = {}


@router.post("/models/{model_key}/verify", response_model=ModelVerifyOut, dependencies=_admin)
async def verify_model_capabilities(
    model_key: str,
    db: AsyncSession = Depends(get_db),
) -> ModelVerifyOut:
    """Спросить у модели, что она умеет, вместо того чтобы верить каталогу.

    Кнопка «Проверить» существовала как контракт данных — `fix_action` со
    значением `verify_model` порождался в вердикте кандидата, — но обработчика
    у неё не было ни на одной стороне. Без пробы гейт модальности не может быть
    строгим: запретить модель по недостоверным метаданным значит запретить
    работающую.

    ``None`` в ответе означает «не установили»: сетевой сбой не должен
    закешироваться как приговор модели.
    """
    from app.ai.capability_probe import apply_probe, probe_model

    registry = _registry()
    cap = registry.models.get(model_key)
    if cap is None:
        raise HTTPException(404, f"Unknown model: {model_key}")

    checks = {"structured"}
    # Зрение проверяем у всех, кроме embedding/rerank: у них картинки не бывает,
    # и проба стоила бы вызова впустую.
    if not ({"embedding", "rerank"} & {m.value for m in cap.modalities}):
        checks.add("vision")
        # Сколько кадров модель читает — не косметика: чтение чертежа режет
        # плотный лист на тайлы, и модель, смотрящая только на первый, молча
        # теряет остальные, отвечая правдоподобно по четверти листа. Каталог
        # почти всегда наследует этот флаг дефолтом, то есть не знает.
        checks.add("multi_image")

    result = await probe_model(model_key, checks=frozenset(checks))
    apply_probe(model_key, result, current_modalities={m.value for m in cap.modalities})

    overrides = {}
    if result.vision is not None or result.structured is not None or result.multi_image is not None:
        from app.ai.model_registry import _load_capability_overrides

        overrides = _load_capability_overrides().get(model_key) or {}
        await model_runtime_store.persist_model_override(
            db,
            model_key=model_key,
            capabilities=overrides,
            verification_status="verified",
        )
        await db.commit()
        await model_runtime_store.hydrate_runtime_cache(db)

    return ModelVerifyOut(
        model_key=model_key,
        vision=result.vision,
        structured_output=result.structured,
        multi_image=result.multi_image,
        checked_at=result.checked_at,
        details=result.details or {},
    )


@router.patch("/models/{model_key}/thinking", dependencies=_admin)
async def set_model_thinking(
    model_key: str,
    payload: ThinkingUpdate,
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Toggle the per-model reasoning (CoT) flag — the local-model checkbox."""
    from app.ai.model_registry import set_thinking_override

    registry = _registry()
    if model_key not in registry.models:
        raise HTTPException(404, f"Unknown model: {model_key}")
    cap = registry.models[model_key]
    allowed_levels = effective_thinking_levels(
        cap.thinking_supported, cap.provider.value, cap.thinking_levels
    )
    if payload.level is not None and payload.level not in allowed_levels:
        raise HTTPException(
            400,
            f"Model '{model_key}' does not support thinking level '{payload.level}' "
            f"(supported: {allowed_levels or 'none — on/off only'})",
        )
    set_thinking_override(model_key, payload.enabled, level=payload.level)
    await model_runtime_store.persist_model_override(
        db,
        model_key=model_key,
        thinking_enabled=payload.enabled,
        thinking_level=payload.level,
    )
    await db.commit()
    await model_runtime_store.hydrate_runtime_cache(db)
    return {"ok": True, "model": model_key, "thinking_enabled": payload.enabled}


class LoopUpdate(BaseModel):
    enabled: bool


@router.patch("/models/{model_key}/loop", dependencies=_admin)
async def set_model_loop(
    model_key: str,
    payload: LoopUpdate,
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Toggle Strata 2-pass Loop default for a supported model."""
    from app.ai.model_registry import set_capability_override
    from app.db.models import ModelRuntimeOverride

    registry = _registry()
    if model_key not in registry.models:
        raise HTTPException(404, f"Unknown model: {model_key}")
    cap = registry.models[model_key]
    if not cap.loop_supported:
        raise HTTPException(400, f"Модель '{model_key}' не поддерживает технологию Strata Loop")

    set_capability_override(model_key, loop_supported=True, loop_enabled=payload.enabled)
    existing_row = await db.scalar(
        select(ModelRuntimeOverride).where(ModelRuntimeOverride.model_key == model_key)
    )
    caps_blob = dict((existing_row.capabilities or {}) if existing_row else {})
    caps_blob["loop_supported"] = True
    caps_blob["loop_enabled"] = bool(payload.enabled)
    await model_runtime_store.persist_model_override(
        db,
        model_key=model_key,
        capabilities=caps_blob,
    )
    await db.commit()
    await model_runtime_store.hydrate_runtime_cache(db)

    restart_required = False
    if model_key == "strata_qwen4_35b_a3b":
        try:
            from app.ai.providers import strata_manager

            strata_manager.write_runtime(qwen4_loop=bool(payload.enabled))
            strata_manager.apply_runtime_keys()
            restart_required = bool(payload.enabled and not strata_manager.loop_configured())
        except Exception as exc:  # noqa: BLE001
            logger.warning("strata_loop_runtime_sync_failed", error=str(exc)[:200])

    return {
        "ok": True,
        "model": model_key,
        "loop_enabled": bool(payload.enabled),
        "restart_required": restart_required,
    }


class PreferredInstanceUpdate(BaseModel):
    instance_name: str | None = None  # None/"" clears the pin


@router.patch("/models/{model_key}/preferred-instance", dependencies=_admin)
async def set_model_preferred_instance(
    model_key: str,
    payload: PreferredInstanceUpdate,
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Pin a model to a specific provider node (multi-machine routing).

    Пин сохраняется как id узла, а не как имя. Имя — редактируемое поле:
    храня его, пин рвался при переименовании узла, и select_instance молча
    уходил на первый попавшийся узел — модель, прибитая к конкретной машине,
    начинала считаться на другой. На вход принимаем и то, и другое: интерфейс
    и старые записи оперируют именами.
    """
    from app.ai.model_registry import set_preferred_instance

    registry = _registry()
    if model_key not in registry.models:
        raise HTTPException(404, f"Unknown model: {model_key}")

    pin = await _instance_id_for_pin(db, payload.instance_name)
    set_preferred_instance(model_key, pin)
    await model_runtime_store.persist_model_override(
        db,
        model_key=model_key,
        preferred_instance=pin or "",
    )
    await db.commit()
    await model_runtime_store.hydrate_runtime_cache(db)
    return {"ok": True, "model": model_key, "preferred_instance": pin}


async def _instance_id_for_pin(db: AsyncSession, value: str | None) -> str | None:
    """Привести пин к id узла: на вход может прийти имя, id или пустая строка."""
    if not value:
        return None
    rows = (await db.execute(select(ProviderInstance))).scalars().all()
    for inst in rows:
        if str(inst.id) == value:
            return str(inst.id)
    for inst in rows:
        if inst.name == value:
            return str(inst.id)
    # Узла с таким именем нет — сохранять нечего: пин, который ни на что не
    # указывает, тише всего ломает маршрутизацию.
    raise HTTPException(404, f"Unknown provider node: {value}")


# ── Simplified assignment slots ─────────────────────────────────────────────
# Practical slots fan out to task_routing + agent_config + ai_config mirror.
# The UI uses assignment-draft endpoints; PUT /slots/{slot} remains for
# backward compatibility and tests.


class SlotOut(BaseModel):
    slot: str
    group: str
    label: str
    hint: str
    model: str | None  # catalog key currently shown by this response (current or draft)
    current_model: str | None = None  # catalog key actually applied right now
    local_only: bool  # EFFECTIVE: cloud forbidden for this slot right now
    cloud_optionable: bool = False  # a confidential slot that CAN be opened to cloud
    cloud_allowed: bool = False  # admin opted this slot into cloud models
    # Наружу уходит САМО содержимое документов и чертежей, а не производная
    # от него: у таких слотов предупреждение при выборе облака должно быть
    # другим, чем у planner'а или генерации письма.
    document_content: bool = False
    required_modality: str | None = None  # capability the slot needs (UI ⚠ source)
    thinking_capable: bool = False  # compatibility alias: slot + selected model support reasoning
    thinking_enabled: bool | None = None  # compatibility alias: per-assignment override
    thinking_supported_by_slot: bool = False
    thinking_supported_by_model: bool = False
    thinking_model_default: bool | None = None
    thinking_override: bool | None = None
    thinking_effective: bool | None = None
    thinking_source: str = "unsupported"  # slot | model | unsupported
    thinking_disable_supported: bool = True
    # Поля за одним переключателем разошлись — переключатель показывает
    # состояние первого, и это надо назвать вслух.
    thinking_mixed: bool = False
    thinking_warning: str | None = None
    # Reasoning-effort level for the selected model, if it declares any.
    thinking_levels: list[str] = []  # levels the SELECTED model supports (empty = none)
    thinking_level_override: str | None = None  # this slot's explicit level override
    thinking_level_effective: str | None = None  # resolved level actually in effect
    # Strata 2-pass Loop state for the selected model in this slot.
    loop_supported_by_model: bool = False
    loop_model_default: bool = False
    loop_override: bool | None = None
    loop_effective: bool = False
    # Слот, без которого конвейер работает: его можно выключить целиком.
    optional: bool = False
    # Оператор выключил слот — стадия не выполняется, модель не выбирается.
    disabled: bool = False
    # «Использовать основную модель»: слот берёт модель из общей настройки
    # вверху экрана. Эмбеддинг и реранк — другие по природе модели.
    can_follow_main: bool = False
    follows_main: bool = False


# Слоты, которые можно выключить целиком. Список короткий намеренно: выключать
# можно только то, без чего конвейер работает.
#
# `cad_text_ocr` — отдельный проход, который транскрибирует надписи листа.
# Модель чтения чертежа со зрением делает это сама, и тогда второй проход стоит
# времени и денег, не добавляя ничего. Слот чтения чертежа (`cad_spec_read`) в
# этот список не входит и входить не должен: без него метода «по описанию» нет.
#
# Агентские слоты сжатия и аудитора здесь не нужны — у них уже есть
# «не задано → та же модель, что у оркестратора».
_OPTIONAL_SLOTS = frozenset({"cad_text_ocr"})

# Slots of the turn router and builder turns, gone with one employee
# (2026-10-20). Older revisions still name them; a rollback skips them.
_RETIRED_SLOTS = frozenset({"agent_fast", "agent_large"})


# local_only=True → слот видит содержимое документов и потому локален по
# умолчанию. Это не запрет: облако включается отдельным защищённым действием
# (PATCH /slots/{slot}/allow-cloud), после чего _slot_effective_local_only
# перестаёт держать слот локальным.
_SLOTS = [
    (
        "ocr_fast",
        "Документы",
        "Быстрая (OCR/VLM)",
        "OCR счётов и классификация документов",
        True,
    ),
    (
        "drawing_vlm",
        "Документы",
        "Чертежи и ТП (VLM)",
        "Анализ чертежей ЕСКД, размеров, ТТ и техпроцессов (автопереключение GPU на точную модель)",
        True,
    ),
    (
        "structured_extraction",
        "Документы",
        "Извлечение полей",
        "Структурированное извлечение и текстовая проверка документов",
        True,
    ),
    (
        "ocr_large",
        "Документы",
        "Крупная (сложные случаи)",
        "Повторное извлечение при низкой уверенности/ошибках",
        True,
    ),
    # Агентские слоты помечены local-only не потому, что облако для них
    # запрещено — CLAUDE.md прямо разрешает cloud-модели для planner/auditor и
    # генерации писем, — а потому, что через них проходит содержимое писем,
    # счетов и чертежей. Флаг делает их cloud-opt-in: облако остаётся
    # доступным, но включается осознанно (PATCH /slots/{slot}/allow-cloud с
    # подтверждением), а не побочным эффектом выбора модели из списка.
    # One employee since 2026-10-18: no router, roles or builder turns. The
    # key stays agent_orchestrator so saved revisions keep pointing at it.
    (
        "agent_orchestrator",
        "Агент",
        "Сотрудник",
        "Ведёт диалог, вызывает инструменты и отвечает — весь ход агента",
        True,
    ),
    ("agent_email", "Агент", "Письма", "Генерация деловых писем и черновиков", True),
    (
        "agent_web",
        "Агент",
        "Веб-исследование",
        "Разбирает, что искать в интернете, и выписывает факты с цитатами из "
        "прочитанных страниц. Не задано → та же модель, что у сотрудника",
        True,
    ),
    # Обе настройки существовали и раньше, но задавались мимо каталога:
    # «модель для сжатия» — свободным текстом в настройках агента (опечатка
    # или имя несуществующей модели молча ломали сжатие), аудитор — вовсе не
    # был представлен и просто копировал модель агента.
    (
        "agent_compression",
        "Агент",
        "Сжатие контекста",
        "Сжимает длинный диалог в конспект, когда контекст подходит к пределу. "
        "Не задано → та же модель, что у оркестратора",
        True,
    ),
    (
        "agent_auditor",
        "Агент",
        "Аудитор ответов",
        "Проверяет ответ агента на соответствие вопросу перед выдачей. "
        "Не задано → та же модель, что у оркестратора",
        True,
    ),
    (
        "engineering_verify",
        "Агент",
        "Инженерная верификация и НТД",
        "Сверка ГОСТ/НТД и инженерная проверка решений (автопереключение GPU на точную модель)",
        True,
    ),
    ("embedding", "Поиск", "Векторизация (embedding)", "Семантический поиск по документам", True),
    ("rerank", "Поиск", "Реранкинг", "Переранжирование результатов поиска", True),
    (
        "cad_spec_read",
        "Оцифровка",
        "Чтение чертежа (VLM)",
        "Метод «по описанию»: модель читает исходное изображение в структурный спек",
        True,
    ),
    # The text layer is its own slot because it is its own job: transcribing
    # what is WRITTEN on the sheet, where a small document specialist beats the
    # large general reader (fit recall 0.800 -> 1.000). It used to be a
    # hardcoded model name, so nothing else could be tried against it.
    (
        "cad_text_ocr",
        "Оцифровка",
        "Текстовый слой чертежа (OCR)",
        "Транскрипция надписей и размеров с листа. Специализированная документная "
        "модель читает точнее общего VLM; геометрию не определяет",
        True,
    ),
    # NB: the experimental whole-sheet graph pipeline (layout / fragment /
    # evidence-verify / legacy read) is intentionally NOT surfaced as user
    # slots — it runs opt-in on its model_registry.yaml fallback defaults.
    (
        "cad_spec_draft",
        "Оцифровка",
        "Чертёжник (по описанию)",
        "Генеративная модель строит геометрию из описания (можно LoRA). "
        "Не задано → детерминированный чертёжник тел вращения",
        True,
    ),
]

_SLOT_MODALITY = {
    "ocr_fast": "vision",
    "drawing_vlm": "vision",
    "structured_extraction": "text",
    "ocr_large": "vision",
    "agent_orchestrator": "tool_calling",
    "agent_email": "text",
    "agent_web": "text",
    "agent_compression": "text",
    "agent_auditor": "text",
    "engineering_verify": "text",
    "embedding": "embedding",
    "rerank": "rerank",
    "cad_spec_read": "vision",
    "cad_text_ocr": "vision",
    "cad_spec_draft": "text",
}

# Per-assignment thinking storage. Task slots store the override in
# task_routing.thinking of each listed AITask; agent slots store it in the
# agent_config tri-state *_disable_thinking field(s). Slots absent here don't
# support reasoning (embedding/rerank/ocr_large) → no toggle.
_SLOT_THINKING_TASKS: dict[str, list[str]] = {
    "ocr_fast": ["invoice_ocr", "classification"],
    "drawing_vlm": ["drawing_analysis", "drawing_analysis_vlm"],
    "structured_extraction": ["structured_extraction", "long_context_summarization"],
    "agent_email": ["email_drafting"],
    "agent_web": ["web_research"],
    "engineering_verify": ["engineering_reasoning"],
    "cad_spec_read": ["cad_spec_read"],
    "cad_text_ocr": ["cad_text_ocr"],
    "cad_spec_draft": ["cad_spec_draft"],
}
_SLOT_THINKING_AGENT_FIELDS: dict[str, list[str]] = {
    "agent_orchestrator": ["orchestrator_disable_thinking", "worker_disable_thinking"],
    "agent_auditor": ["auditor_disable_thinking"],
}
# Same slot→field(s) shape as above, for the reasoning-effort level tri-state.
_SLOT_THINKING_LEVEL_AGENT_FIELDS: dict[str, list[str]] = {
    "agent_orchestrator": ["orchestrator_thinking_level", "worker_thinking_level"],
    "agent_auditor": ["auditor_thinking_level"],
}

_THINKING_DISABLE_SUPPORTED_PROVIDERS = {
    "ollama",
    "llamacpp",
    "strata",
    "vllm",
    "openrouter",
    "ollama_cloud",
    "openai",
    "groq",
    "xai",
    "dashscope",
    "qwen",
    "cerebras",
}


def _key_for_raw(
    registry,
    raw: str | None,
    provider: str | None = None,
    *,
    preferred_key: str | None = None,
) -> str | None:
    """Map a raw provider_model name (or key) to its catalog key."""
    if not raw and not preferred_key:
        return None
    from app.ai.model_registry import resolve_catalog_key

    resolved = resolve_catalog_key(registry, raw, provider=provider, preferred_key=preferred_key)
    return resolved or raw


def _slot_current_model(slot: str, registry) -> str | None:
    from app.ai.agent_config import get_builtin_agent_config
    from app.ai.schemas import AITask
    from app.ai.task_routing import get_routing_for

    if slot == "ocr_fast":
        return get_routing_for(AITask.INVOICE_OCR).primary
    if slot == "drawing_vlm":
        return get_routing_for(AITask.DRAWING_ANALYSIS_VLM).primary
    if slot == "engineering_verify":
        return get_routing_for(AITask.ENGINEERING_REASONING).primary
    if slot == "structured_extraction":
        return get_routing_for(AITask.STRUCTURED_EXTRACTION).primary
    if slot == "embedding":
        return get_routing_for(AITask.EMBEDDING).primary
    if slot == "rerank":
        return get_routing_for(AITask.RERANKING).primary
    if slot == "agent_email":
        return get_routing_for(AITask.EMAIL_DRAFTING).primary
    if slot == "agent_web":
        from app.ai.web_research import web_model_assigned

        return get_routing_for(AITask.WEB_RESEARCH).primary if web_model_assigned() else None
    if slot == "cad_spec_read":
        return get_routing_for(AITask.CAD_SPEC_READ).primary
    if slot == "cad_text_ocr":
        return get_routing_for(AITask.CAD_TEXT_OCR).primary
    if slot == "cad_spec_draft":
        return get_routing_for(AITask.CAD_SPEC_DRAFT).primary
    if slot == "ocr_large":
        try:
            return _get_ocr_fallback()
        except Exception:
            return None
    cfg = get_builtin_agent_config()
    if slot == "agent_orchestrator":
        return _key_for_raw(
            registry,
            cfg.orchestrator_model or cfg.model,
            provider=cfg.orchestrator_provider or cfg.provider,
            preferred_key=cfg.orchestrator_model_key or cfg.main_model,
        )
    if slot == "agent_compression":
        return _key_for_raw(
            registry,
            cfg.compression_model,
            provider=cfg.compression_provider or cfg.worker_provider or cfg.provider,
            preferred_key=cfg.compression_model_key or cfg.main_model,
        )
    if slot == "agent_auditor":
        return _key_for_raw(
            registry,
            cfg.auditor_model,
            provider=cfg.auditor_provider or cfg.worker_provider or cfg.provider,
            preferred_key=cfg.auditor_model_key or cfg.main_model,
        )
    return None


class SlotWrite(BaseModel):
    model: str  # catalog key


class SlotDraft(BaseModel):
    """Черновик одного слота: модель и всё, что вместе с ней применяется.

    Раньше черновик вмещал только имя модели, поэтому рассуждение, узел и
    разрешение облака приходилось применять немедленно, отдельными запросами.
    В одной карточке получалось два разных поведения: модель ждала кнопки
    «Применить», а соседний переключатель срабатывал сразу — и понять, что
    именно требует подтверждения, было нельзя.

    Порядок тоже важен: `allow_cloud` расширяет множество допустимых моделей,
    значит должен учитываться ДО валидации, а не после неё. А рассуждение
    зависит от выбранной модели — включить его и следом сменить модель на
    не-думающую означало молча потерять настройку.
    """

    model: str | None = None
    thinking: bool | None = None
    thinking_level: Literal["low", "medium", "high", "max", "xhigh"] | None = None
    allow_cloud: bool | None = None
    preferred_instance: str | None = None
    # «Не использовать» — отдельное решение, а не сброс модели. Сброс вернул бы
    # цепочку из model_registry.yaml, то есть снова включил бы стадию.
    disabled: bool | None = None
    follows_main: bool | None = None


def _as_slot_draft(value: SlotDraft | str | None) -> SlotDraft:
    """Строка означает «только модель» — так выглядели все прежние вызовы."""
    if isinstance(value, SlotDraft):
        return value
    return SlotDraft(model=value)


class AssignmentDraftIn(BaseModel):
    # str | None принимается ради совместимости: так черновик выглядел раньше,
    # и на этой форме держатся существующие тесты и внешние вызовы.
    slots: dict[str, SlotDraft | str | None] = {}
    confirm_warnings: bool = False
    # A new main model (catalog key); every following slot takes it.
    main_model: str | None = None

    @property
    def model_slots(self) -> dict[str, str | None]:
        """Только модели — форма, которую ждёт валидация и применение."""
        return {k: _as_slot_draft(v).model for k, v in self.slots.items()}

    @property
    def drafts(self) -> dict[str, SlotDraft]:
        return {k: _as_slot_draft(v) for k, v in self.slots.items()}


def _cloud_overrides(payload: AssignmentDraftIn) -> dict[str, bool]:
    """Слоты, которым черновик открывает или закрывает облако."""
    return {
        slot: draft.allow_cloud
        for slot, draft in payload.drafts.items()
        if draft.allow_cloud is not None
    }


class AssignmentIssue(BaseModel):
    slot: str
    model: str | None = None
    code: str
    message: str
    severity: str = "warning"


class AssignmentDiffItem(BaseModel):
    slot: str
    old_model: str | None
    new_model: str | None
    affected: list[str]


class AssignmentDraftOut(BaseModel):
    slots: list[SlotOut]
    main_model: str | None = None
    diff: list[AssignmentDiffItem] = []
    warnings: list[AssignmentIssue] = []
    errors: list[AssignmentIssue] = []
    ok_to_apply: bool = True
    revision_id: str | None = None


def _slot_meta(slot: str):
    return next((s for s in _SLOTS if s[0] == slot), None)


# Embeddings and reranking are a different kind of model: they never follow.
_NOT_FOLLOWING_MAIN = frozenset({"embedding", "rerank"})


def _can_follow_main(slot: str) -> bool:
    return slot not in _NOT_FOLLOWING_MAIN and _slot_meta(slot) is not None


def _main_model_state(registry) -> tuple[str | None, set[str]]:
    """The main model and the slots following it.

    Never chosen: the agent's model, followed by the slots already on it —
    with one model for everything that is the state the screen should show.
    """
    from app.ai.agent_config import get_builtin_agent_config

    cfg = get_builtin_agent_config()
    main = cfg.main_model or _slot_current_model("agent_orchestrator", registry)
    if cfg.main_model_slots is not None:
        followers = {s for s in cfg.main_model_slots if _can_follow_main(s)}
    else:
        followers = {
            slot
            for slot, *_ in _SLOTS
            if _can_follow_main(slot) and main and _slot_current_model(slot, registry) == main
        }
    return main, followers


def _resolve_main_model(
    payload: AssignmentDraftIn, registry
) -> tuple[dict[str, str | None], str | None, set[str]]:
    """The draft's models with the main model laid over its followers."""
    main, followers = _main_model_state(registry)
    if payload.main_model:
        main = payload.main_model
    for slot, draft in payload.drafts.items():
        if draft.follows_main is None or not _can_follow_main(slot):
            continue
        if draft.follows_main:
            followers.add(slot)
        else:
            followers.discard(slot)
    models = dict(payload.model_slots)
    for slot in followers:
        # A model chosen by hand for a following slot would be overridden
        # silently; following is the decision on this screen, not a default.
        if main:
            models[slot] = main
    return models, main, followers


def _save_main_model(main: str | None, followers: set[str]) -> None:
    from app.ai.agent_config import BuiltinAgentConfigUpdate, update_builtin_agent_config

    update_builtin_agent_config(
        BuiltinAgentConfigUpdate(main_model=main, main_model_slots=sorted(followers))
    )


def _follow_moved_main(diff: list[AssignmentDiffItem]) -> bool:
    """A Strata switch or rollback moved the followers: the main model moves too.

    Followers left on another model stop following, so the screen never shows
    a slot «on the main model» that runs something else.
    """
    from app.ai.agent_config import get_builtin_agent_config

    cfg = get_builtin_agent_config()
    if not cfg.main_model or cfg.main_model_slots is None:
        return False
    followers = set(cfg.main_model_slots)
    moved = {
        d.slot: d.new_model
        for d in diff
        if d.slot in followers and d.old_model == cfg.main_model and d.new_model
    }
    if not moved:
        return False
    counts: dict[str, int] = {}
    for key in moved.values():
        counts[key] = counts.get(key, 0) + 1
    new_main = max(counts, key=lambda k: counts[k])
    _save_main_model(new_main, {s for s in followers if moved.get(s) == new_main})
    return True


# ── Per-slot cloud opt-in ────────────────────────────────────────────────────
# Confidential slots (documents / digitize / search) default to local-only so
# invoice and drawing content never leaves the machine. An admin may explicitly
# opt a single slot into cloud models; the effective local_only below then flips
# to False, which both unlocks cloud in the picker AND lets the AI router allow
# cloud for that task (routing.local_only follows the assigned model).
#
# The choice lives in the agent config (cloud_allowed_slots), whose durable
# copy is Postgres and which startup hydrates. It used to live only in this
# Redis set, and its auditor mirror auditor_allow_cloud was reset from the
# stale Postgres copy on every start (found 2026-10-07). The set is read once
# at startup to carry an existing choice over (migrate_slot_cloud_choice).
_SLOT_CLOUD_KEY = "providers:slot_allow_cloud"


def _cloud_allowed_slots() -> set[str]:
    try:
        from app.ai.agent_config import get_builtin_agent_config

        return set(get_builtin_agent_config().cloud_allowed_slots)
    except Exception:  # noqa: BLE001 — unreadable config means "no opt-in"
        return set()


def _set_slot_cloud_allowed(slot: str, allowed: bool) -> None:
    """Record the choice in the agent config; the caller persists it."""
    from app.ai.agent_config import BuiltinAgentConfigUpdate, update_builtin_agent_config

    slots = _cloud_allowed_slots()
    if allowed:
        slots.add(slot)
    else:
        slots.discard(slot)
    patch = BuiltinAgentConfigUpdate(cloud_allowed_slots=sorted(slots))
    if slot == "agent_auditor":
        # У аудитора собственный выключатель облака в конфиге агента, и именно
        # его читает роутер при вызове (orchestrator.semantic_audit). Без этой
        # синхронизации разрешение на слоте позволяло ВЫБРАТЬ облачную модель,
        # а вызов всё равно уходил бы локально — то самое молчаливое
        # расхождение, ради которого назначение и собирали в одном месте.
        patch.auditor_allow_cloud = allowed
    update_builtin_agent_config(patch)


async def _persist_agent_config(db: AsyncSession) -> None:
    """Write the agent config to Postgres; startup hydrates Redis from it."""
    from app.ai.agent_config import get_builtin_agent_config

    await model_runtime_store.persist_agent_config(
        db, config=get_builtin_agent_config().model_dump(mode="json")
    )


async def migrate_slot_cloud_choice(db: AsyncSession) -> list[str]:
    """Carry a choice still kept only in the old Redis set into the config."""
    from app.ai.agent_config import (
        BuiltinAgentConfigUpdate,
        get_builtin_agent_config,
        update_builtin_agent_config,
    )
    from app.utils.redis_client import get_sync_redis

    client = get_sync_redis()
    raw = client.smembers(_SLOT_CLOUD_KEY) or set()
    legacy = {m.decode() if isinstance(m, bytes) else str(m) for m in raw}
    if not legacy:
        return []
    config = get_builtin_agent_config()
    merged = sorted(set(config.cloud_allowed_slots) | legacy)
    patch = BuiltinAgentConfigUpdate(cloud_allowed_slots=merged)
    if "agent_auditor" in legacy:
        patch.auditor_allow_cloud = True
    update_builtin_agent_config(patch)
    await _persist_agent_config(db)
    await db.commit()
    client.delete(_SLOT_CLOUD_KEY)
    logger.info("slot_cloud_choice_migrated", slots=merged)
    return merged


def _slot_base_local_only(slot: str) -> bool:
    meta = _slot_meta(slot)
    return bool(meta[4]) if meta else False


@cache
def _slot_hard_confidential(slot: str) -> bool:
    """True, если хотя бы одна задача слота лежит в ``CONFIDENTIAL_TASKS``.

    Это НЕ запрет: выбор модели — решение оператора, и облако доступно для
    любого слота через явное разрешение. Признак нужен, чтобы решение было
    названо вслух: у таких слотов наружу уходит само содержимое счетов и
    чертежей, а не производная от него, — и это отличается от planner'а или
    генерации письма, где облако разрешено по умолчанию решением из CLAUDE.md.

    Список не дублируется: он выводится из того же CONFIDENTIAL_TASKS, что и
    политика роутера, через уже существующее отображение слот → задачи.
    """
    from app.ai.task_routing import CONFIDENTIAL_TASKS

    confidential = {t.value for t in CONFIDENTIAL_TASKS}
    # `_slot_affected` отдаёт и служебные пометки («invoice_ocr (запасная)»),
    # и поля агента («agent_config.worker_model») — задачей считается первое
    # слово, поля агента задачами не являются.
    return any(item.split(" ")[0] in confidential for item in _slot_affected(slot))


def _slot_effective_local_only(slot: str, cloud_slots: set[str] | None = None) -> bool:
    """A slot is local-only unless it is a cloud-opt-in slot the admin enabled."""
    if not _slot_base_local_only(slot):
        return False
    if cloud_slots is None:
        cloud_slots = _cloud_allowed_slots()
    return slot not in cloud_slots


def _slot_supports_thinking(slot: str) -> bool:
    return slot in _SLOT_THINKING_TASKS or slot in _SLOT_THINKING_AGENT_FIELDS


def _slot_thinking_values(slot: str) -> list[bool | None]:
    """Состояние рассуждения по КАЖДОМУ полю, которое стоит за слотом.

    Слот `agent_orchestrator` пишет сразу в две роли (orchestrator и worker), а
    читалось только первое поле. Если значения разошлись — например, роль
    поменяли из другого места, — интерфейс показывал одно и умалчивал про
    второе, и человек видел не то состояние, которое реально применяется.
    """
    if not _slot_supports_thinking(slot):
        return []
    if slot in _SLOT_THINKING_AGENT_FIELDS:
        from app.ai.agent_config import get_builtin_agent_config

        cfg = get_builtin_agent_config()
        out: list[bool | None] = []
        for field in _SLOT_THINKING_AGENT_FIELDS[slot]:
            disable = getattr(cfg, field, None)
            out.append(None if disable is None else (not disable))
        return out
    if slot in _SLOT_THINKING_TASKS:
        from app.ai.schemas import AITask
        from app.ai.task_routing import get_routing_for

        out = []
        for task_value in _SLOT_THINKING_TASKS[slot]:
            try:
                out.append(get_routing_for(AITask(task_value)).thinking)
            except (ValueError, KeyError):
                out.append(None)
        return out
    return []


def _slot_thinking_mixed(slot: str) -> bool:
    """Разошлись ли поля, стоящие за одним переключателем."""
    values = _slot_thinking_values(slot)
    return len(set(values)) > 1 if values else False


def _slot_thinking_override(slot: str) -> bool | None:
    """Current per-assignment reasoning override. None = model default."""
    if not _slot_supports_thinking(slot):
        return None
    if slot in _SLOT_THINKING_AGENT_FIELDS:
        values = _slot_thinking_values(slot)
        return values[0] if values else None
    if slot in _SLOT_THINKING_TASKS:
        from app.ai.schemas import AITask
        from app.ai.task_routing import get_routing_for

        try:
            return get_routing_for(AITask(_SLOT_THINKING_TASKS[slot][0])).thinking
        except (ValueError, KeyError):
            return None
    return None


def _slot_thinking_level_override(slot: str) -> str | None:
    """Current per-assignment reasoning-effort level override, or None."""
    if not _slot_supports_thinking(slot):
        return None
    if slot in _SLOT_THINKING_LEVEL_AGENT_FIELDS:
        from app.ai.agent_config import get_builtin_agent_config

        cfg = get_builtin_agent_config()
        field = _SLOT_THINKING_LEVEL_AGENT_FIELDS[slot][0]
        return getattr(cfg, field, None)
    if slot in _SLOT_THINKING_TASKS:
        from app.ai.schemas import AITask
        from app.ai.task_routing import get_routing_for

        try:
            return get_routing_for(AITask(_SLOT_THINKING_TASKS[slot][0])).thinking_level
        except (ValueError, KeyError):
            return None
    return None


def _slot_thinking_state(slot: str, registry, model_key: str | None) -> dict[str, Any]:
    """Effective reasoning state for the selected model in a slot."""
    slot_supported = _slot_supports_thinking(slot)
    cap = registry.models.get(model_key) if model_key else None
    model_supported = bool(cap and cap.thinking_supported)
    model_default = cap.thinking_enabled if cap and cap.thinking_supported else None
    override = _slot_thinking_override(slot)
    if not slot_supported or not model_supported:
        effective = None
        source = "unsupported"
    elif override is not None:
        effective = override
        source = "slot"
    else:
        effective = bool(model_default)
        source = "model"
    provider = cap.provider.value if cap else None
    disable_supported = provider in _THINKING_DISABLE_SUPPORTED_PROVIDERS if provider else True
    warning = None
    if slot_supported and model_supported and effective is False and not disable_supported:
        warning = (
            "У этого провайдера нет известного API-параметра для выключения reasoning; "
            "сервер может проигнорировать override."
        )

    # Reasoning-effort level — only meaningful when the selected model
    # declares thinking_levels and the slot ends up with thinking ON.
    model_levels = (
        effective_thinking_levels(cap.thinking_supported, cap.provider.value, cap.thinking_levels)
        if cap
        else []
    )
    level_override = _slot_thinking_level_override(slot) if model_levels else None
    level_effective = None
    if effective and model_levels:
        level_effective = level_override
        if level_effective is None:
            level_effective = cap.thinking_level_default or "medium"
        if level_effective not in model_levels:
            level_effective = model_levels[0]

    return {
        "thinking_capable": slot_supported and model_supported,
        "thinking_enabled": override,
        "thinking_supported_by_slot": slot_supported,
        "thinking_supported_by_model": model_supported,
        "thinking_model_default": model_default,
        "thinking_override": override,
        "thinking_effective": effective,
        "thinking_source": source,
        "thinking_disable_supported": disable_supported,
        # За одним переключателем может стоять несколько полей (слот
        # «Оркестратор» пишет и в orchestrator, и в worker). Если они
        # разошлись, честнее сказать об этом, чем показать значение первого.
        "thinking_mixed": _slot_thinking_mixed(slot),
        "thinking_warning": warning,
        "thinking_levels": model_levels,
        "thinking_level_override": level_override,
        "thinking_level_effective": level_effective,
    }


def _set_slot_disabled(slot: str, disabled: bool) -> None:
    """Записать решение «не использовать этот слот» в маршрут задачи."""
    if slot not in _OPTIONAL_SLOTS:
        raise HTTPException(400, f"Слот «{slot}» нельзя выключить: без него конвейер не работает")
    from app.ai.schemas import AITask
    from app.ai.task_routing import get_routing_for, save_task_routing

    for task_value in _SLOT_THINKING_TASKS.get(slot) or []:
        task = AITask(task_value)
        routing = get_routing_for(task)
        save_task_routing(task, routing.model_copy(update={"disabled": bool(disabled)}))
    logger.info("slot_disabled_changed", slot=slot, disabled=bool(disabled))


def _slot_disabled(slot: str) -> bool:
    """Выключен ли слот оператором.

    Состояние живёт в маршруте задачи, а не отдельным ключом: так оно едет тем
    же путём, что и сама модель, — через `persist_task_routing` в Postgres, —
    и переживает перезапуск. Ключ только в Redis откатился бы при первом
    старте, восстановившись из БД.
    """
    if slot not in _OPTIONAL_SLOTS:
        return False
    tasks = _SLOT_THINKING_TASKS.get(slot) or []
    if not tasks:
        return False
    from app.ai.schemas import AITask
    from app.ai.task_routing import get_routing_for

    try:
        return bool(get_routing_for(AITask(tasks[0])).disabled)
    except Exception:  # noqa: BLE001 — недоступная маршрутизация не выключает слот
        return False


def _slot_loop_override(slot: str) -> bool | None:
    """Current per-assignment Strata Loop override, or None."""
    if slot in _SLOT_THINKING_TASKS:
        from app.ai.schemas import AITask
        from app.ai.task_routing import get_routing_for

        try:
            return get_routing_for(AITask(_SLOT_THINKING_TASKS[slot][0])).loop
        except (ValueError, KeyError):
            return None
    from app.ai.agent_config import get_builtin_agent_config

    cfg = get_builtin_agent_config()
    overrides = getattr(cfg, "slot_loop_overrides", None) or {}
    val = overrides.get(slot)
    return bool(val) if val is not None else None


def _slot_loop_state(slot: str, registry, model_key: str | None) -> dict[str, Any]:
    cap = registry.models.get(model_key) if model_key else None
    supported = bool(cap and cap.loop_supported)
    model_default = bool(cap.loop_enabled) if supported and cap else False
    override = _slot_loop_override(slot) if supported else None
    effective = bool(override if override is not None else model_default) if supported else False
    return {
        "loop_supported_by_model": supported,
        "loop_model_default": model_default,
        "loop_override": override,
        "loop_effective": effective,
    }


def _build_slot_out(
    slot: str,
    group: str,
    label: str,
    hint: str,
    local_only: bool,
    model: str | None,
    registry,
    *,
    current_model: str | None | object = ...,
    cloud_slots: set[str] | None = None,
) -> SlotOut:
    """SlotOut with single-source required_modality + effective reasoning state.

    ``local_only`` here is the slot's BASE policy; the response reports the
    EFFECTIVE policy (base minus any admin cloud opt-in) so the picker filters
    correctly and can show the opt-in toggle."""
    applied = _slot_current_model(slot, registry) if current_model is ... else current_model
    thinking = _slot_thinking_state(slot, registry, model)
    loop_state = _slot_loop_state(slot, registry, model)
    cloud_allowed = bool(local_only) and slot in (
        cloud_slots if cloud_slots is not None else _cloud_allowed_slots()
    )
    effective_local_only = bool(local_only) and not cloud_allowed
    return SlotOut(
        slot=slot,
        group=group,
        label=label,
        hint=hint,
        model=model,
        current_model=applied,
        local_only=effective_local_only,
        cloud_optionable=bool(local_only),
        cloud_allowed=cloud_allowed,
        document_content=_slot_hard_confidential(slot),
        required_modality=_SLOT_MODALITY.get(slot),
        optional=slot in _OPTIONAL_SLOTS,
        disabled=_slot_disabled(slot),
        **thinking,
        **loop_state,
    )


def _all_slots_out(model_of, registry, followers: set[str] | None = None) -> list[SlotOut]:
    """Build every SlotOut; `model_of(slot)` returns the assigned model key."""
    cloud_slots = _cloud_allowed_slots()
    if followers is None:
        followers = _main_model_state(registry)[1]
    out = [
        _build_slot_out(
            slot,
            group,
            label,
            hint,
            local_only,
            model_of(slot),
            registry,
            current_model=_slot_current_model(slot, registry),
            cloud_slots=cloud_slots,
        )
        for slot, group, label, hint, local_only in _SLOTS
    ]
    for item in out:
        item.can_follow_main = _can_follow_main(item.slot)
        item.follows_main = item.slot in followers
    return out


@router.get("/slots", response_model=list[SlotOut], dependencies=_admin)
async def get_slots() -> list[SlotOut]:
    registry = _registry()
    return _all_slots_out(lambda s: _slot_current_model(s, registry), registry)


def _set_ocr_fallback(model_key: str | None) -> None:
    """Запасная модель OCR — второй элемент цепочки задачи invoice_ocr.

    Она жила отдельным полем в ai_config и была единственным назначением,
    которое не имело представления в маршрутизации задач. Заводить ради неё
    отдельную AITask не нужно: `TaskRouting.models` — это и есть цепочка, где
    первый элемент основной, а остальные запасные. Так запасная модель
    начинает участвовать в обычном резолве, а не только в одной ветке
    повторного извлечения.
    """
    from app.ai.schemas import AITask
    from app.ai.task_routing import get_routing_for, save_task_routing

    routing = get_routing_for(AITask.INVOICE_OCR)
    head = routing.models[0] if routing.models else None
    tail = list(dict.fromkeys(m for m in routing.models[1:] if m != model_key and m != head))
    models = [m for m in ([head] + ([model_key] if model_key else []) + tail) if m]
    save_task_routing(AITask.INVOICE_OCR, routing.model_copy(update={"models": models}))


def _get_ocr_fallback() -> str | None:
    """Второй элемент цепочки invoice_ocr, если он есть."""
    from app.ai.schemas import AITask
    from app.ai.task_routing import get_routing_for

    models = get_routing_for(AITask.INVOICE_OCR).models
    return models[1] if len(models) > 1 else None


def _slot_affected(slot: str) -> list[str]:
    if slot == "ocr_fast":
        return [
            AITask.INVOICE_OCR.value,
            AITask.CLASSIFICATION.value,
        ]
    if slot == "drawing_vlm":
        return [
            AITask.DRAWING_ANALYSIS.value,
            AITask.DRAWING_ANALYSIS_VLM.value,
        ]
    if slot == "engineering_verify":
        return [AITask.ENGINEERING_REASONING.value]
    if slot == "structured_extraction":
        return [AITask.STRUCTURED_EXTRACTION.value, AITask.LONG_CONTEXT_SUMMARIZATION.value]
    if slot == "ocr_large":
        return [f"{AITask.INVOICE_OCR.value} (запасная)"]
    if slot == "embedding":
        return [AITask.EMBEDDING.value]
    if slot == "rerank":
        return [AITask.RERANKING.value]
    if slot == "agent_email":
        return [AITask.EMAIL_DRAFTING.value]
    if slot == "agent_web":
        return [AITask.WEB_RESEARCH.value]
    if slot == "cad_spec_read":
        return [
            AITask.CAD_SPEC_READ.value,
            AITask.CAD_TEXT_OCR.value,
            AITask.CAD_SPEC_DRAFT.value,
            AITask.DRAWING_ANALYSIS.value,
            AITask.DRAWING_ANALYSIS_VLM.value,
            AITask.CAD_DRAWING_GRAPH_READ.value,
            AITask.CAD_DRAWING_GRAPH_LAYOUT.value,
            AITask.CAD_DRAWING_GRAPH_FRAGMENT_READ.value,
            AITask.CAD_DRAWING_GRAPH_EVIDENCE_VERIFY.value,
        ]
    if slot == "cad_text_ocr":
        return [AITask.CAD_TEXT_OCR.value]
    if slot == "cad_spec_draft":
        return [AITask.CAD_SPEC_DRAFT.value]
    if slot == "agent_orchestrator":
        return [
            "agent_config.orchestrator_model",
            "agent_config.worker_model",
            AITask.ORCHESTRATOR_PLANNING.value,
            AITask.TOOL_CALLING.value,
        ]
    if slot == "agent_compression":
        return ["agent_config.compression_model"]
    if slot == "agent_auditor":
        return ["agent_config.auditor_model"]
    return []


def _assignment_snapshot(registry) -> dict[str, Any]:
    return {"slots": {slot: _slot_current_model(slot, registry) for slot, *_ in _SLOTS}}


async def _loaded_index() -> dict[tuple[str, str], str]:
    """One pass over all local nodes → {(provider, model_or_bare): node}.

    Built once per request and reused, instead of per-slot HTTP fan-out to each
    node's /api/tags during draft validation.
    """
    index: dict[tuple[str, str], str] = {}
    for kind in _LOCAL_KINDS:
        for inst in provider_registry.list_instances(kind):
            for name, _vram in await _node_loaded_models(inst):
                index.setdefault((kind.value, name), inst.name)
                index.setdefault((kind.value, name.split(":")[0]), inst.name)
    return index


def _installed_autoswitch_models() -> dict[tuple[str, str], str]:
    """Downloaded local models eligible for on-demand precision GPU auto-switch."""
    index: dict[tuple[str, str], str] = {}
    try:
        from app.ai.providers import strata_manager

        for vid in strata_manager.installed_quants():
            meta = strata_manager.QUANTS.get(vid) or {}
            try:
                cat_key = strata_manager.catalog_key(vid)
                if cat_key:
                    index.setdefault(("strata_key", cat_key), "strata (auto-switch)")
            except Exception:  # noqa: BLE001
                pass
            fam = meta.get("family")
            if fam:
                index.setdefault((ProviderKind.STRATA.value, fam), "strata (auto-switch)")
            try:
                served = strata_manager.served_name(vid)
                if served:
                    index.setdefault((ProviderKind.STRATA.value, served), "strata (auto-switch)")
            except Exception:  # noqa: BLE001
                pass
            index.setdefault((ProviderKind.STRATA.value, vid), "strata (auto-switch)")
    except Exception:  # noqa: BLE001
        pass
    try:
        from app.ai.providers import vllm_manager

        for item in vllm_manager.list_local_models():
            name = item.get("name")
            if name:
                index.setdefault((ProviderKind.VLLM.value, name), "vllm (auto-switch)")
    except Exception:  # noqa: BLE001
        pass
    return index


def _loaded_node_for(cap: ModelCapability, index: dict[tuple[str, str], str]) -> str | None:
    if cap.provider not in _LOCAL_KINDS:
        return None
    pv = cap.provider.value
    if cap.provider == ProviderKind.STRATA:
        if any(k[0] == "strata_key" for k in index):
            return index.get(("strata_key", cap.name))
        try:
            from app.ai import gpu_runtime
            from app.ai.model_registry import is_maya_catalog_key

            active_engine = gpu_runtime.strata_engine() or "strata"
            if is_maya_catalog_key(cap.name) != (active_engine == "maya"):
                return None
        except Exception:  # noqa: BLE001
            pass
    direct = index.get((pv, cap.provider_model)) or index.get(
        (pv, cap.provider_model.split(":")[0])
    )
    if direct or cap.provider != ProviderKind.STRATA:
        return direct
    # Strata accepts the family alias in requests but reports the concrete
    # variant in /v1/models (for example inkling-2-mini-ud-q4_k_xl). Only a
    # hyphen-bounded prefix is an alias; unrelated families must not match.
    prefix = f"{cap.provider_model.rstrip('-')}-"
    return next(
        (
            node
            for (provider, name), node in index.items()
            if provider == pv and name.startswith(prefix)
        ),
        None,
    )


def _verification_warning(
    slot: str, model_key: str, cap: ModelCapability, is_loaded: bool = False
) -> AssignmentIssue | None:
    """Return only actionable verification warnings.

    A production model with manually curated capabilities is not a failed eval.
    It is the normal state for the static YAML registry. Reserve failure wording
    for explicit failed verification records when such records are wired into
    the catalog.

    A model physically loaded on a node has proven it runs, so catalog-status
    caveats (disabled / not-production / auto-discovered profile) are suppressed
    — the operator already sees it working. Mirrors the frontend `selectable`
    rule where a loaded model is always selectable regardless of catalog status.
    """
    if is_loaded:
        return None
    if cap.status == ModelStatus.DISABLED:
        return AssignmentIssue(
            slot=slot,
            model=model_key,
            code="disabled_model",
            message="Модель отключена в каталоге; используйте только если она реально загружена и нужна как override",
        )
    if cap.status in {ModelStatus.CANDIDATE, ModelStatus.STAGING}:
        return AssignmentIssue(
            slot=slot,
            model=model_key,
            code="not_production",
            message="Модель ещё не переведена в production-профиль",
        )
    if cap.capability_source == "discovered":
        return AssignmentIssue(
            slot=slot,
            model=model_key,
            code="unverified_capability_profile",
            message="Модель обнаружена автоматически; capability-профиль ещё не подтверждён smoke/eval",
        )
    return None


async def _validate_assignment_draft(
    registry,
    draft: dict[str, str | None],
    loaded: dict[tuple[str, str], str] | None = None,
    cloud_overrides: dict[str, bool] | None = None,
) -> tuple[list[AssignmentDiffItem], list[AssignmentIssue], list[AssignmentIssue]]:
    warnings: list[AssignmentIssue] = []
    errors: list[AssignmentIssue] = []
    diff: list[AssignmentDiffItem] = []
    current = _assignment_snapshot(registry)["slots"]
    if loaded is None:
        loaded = await _loaded_index()
    installed_local = _installed_autoswitch_models()

    for slot, model_key in draft.items():
        meta = _slot_meta(slot)
        if meta is None:
            errors.append(
                AssignmentIssue(
                    slot=slot,
                    model=model_key,
                    code="unknown_slot",
                    message="Неизвестный слот",
                    severity="error",
                )
            )
            continue
        if not model_key:
            # Explicit unset (e.g. rollback to an empty old_model) — emit a diff
            # so it is actually applied; no model = no capability checks.
            old = current.get(slot)
            if old is not None:
                diff.append(
                    AssignmentDiffItem(
                        slot=slot, old_model=old, new_model=None, affected=_slot_affected(slot)
                    )
                )
            continue
        cap = registry.models.get(model_key)
        if cap is None:
            errors.append(
                AssignmentIssue(
                    slot=slot,
                    model=model_key,
                    code="unknown_model",
                    message="Модель не найдена в каталоге",
                    severity="error",
                )
            )
            continue
        # Проверка шла по БАЗОВОМУ local_only, то есть игнорировала выданное
        # разрешение на облако: применение (_apply_slot_assignment) его
        # учитывает, а валидация — нет, и она оказывалась строже. Слот, где
        # облако разрешено осознанно, всё равно отвергался.
        cloud_ok = (cloud_overrides or {}).get(slot)
        slot_local_only = not cloud_ok if cloud_ok is not None else _slot_effective_local_only(slot)
        if slot_local_only and not cap.local_only:
            errors.append(
                AssignmentIssue(
                    slot=slot,
                    model=model_key,
                    code="cloud_for_confidential",
                    message=(
                        "Слот работает с содержимым документов — облачную модель "
                        "нужно разрешить для него отдельно"
                    ),
                    severity="error",
                )
            )
        elif not cap.local_only and _slot_hard_confidential(slot):
            # Решение за оператором, но названо оно должно быть вслух: через
            # эти слоты наружу уходит само содержимое счетов и чертежей, а не
            # производные от него.
            warnings.append(
                AssignmentIssue(
                    slot=slot,
                    model=model_key,
                    code="document_content_leaves_perimeter",
                    message=(
                        "Через этот слот наружу уйдёт содержимое документов и чертежей, "
                        f"а не только запрос: {', '.join(_slot_affected(slot))}"
                    ),
                )
            )
        required = _SLOT_MODALITY.get(slot)
        if required and required not in {m.value for m in cap.modalities}:
            # «Не умеет» и «мы не проверяли» — разные вещи для того, кто
            # выбирает модель. Второе чинится пробным запросом, первое нет.
            if getattr(cap, "capabilities_unknown", False):
                warnings.append(
                    AssignmentIssue(
                        slot=slot,
                        model=model_key,
                        code="capabilities_unknown",
                        message=(
                            "Провайдер не сообщает возможности этой модели — "
                            "проверьте пробным запросом"
                        ),
                    )
                )
            elif getattr(cap, "capability_source", "") == "verified":
                # Проверено живой пробой: модель этого действительно не умеет.
                # Раньше это было предупреждением, и назначение проходило —
                # так на слот «Текстовый слой чертежа» (нужен vision) встала
                # модель, объявленная без зрения. Гейт, который ничего не
                # гейтит, хуже отсутствующего: он создаёт видимость проверки.
                errors.append(
                    AssignmentIssue(
                        slot=slot,
                        model=model_key,
                        code="modality_mismatch",
                        message=(
                            f"Модель проверена и не умеет «{required}» — "
                            f"для этого слота она не годится"
                        ),
                        severity="error",
                    )
                )
            else:
                # Каталог заполнен автоматически и ошибается в обе стороны:
                # на стенде ollama_cloud deepseek-v3.1 объявлен без зрения и
                # при этом прочитал чертёж. Пока возможности не подтверждены
                # пробой, это повод предупредить, а не запретить.
                warnings.append(
                    AssignmentIssue(
                        slot=slot,
                        model=model_key,
                        code="modality_mismatch",
                        message=(
                            f"Модель не заявляет capability '{required}' "
                            f"(каталог заполнен автоматически — проверьте пробным запросом)"
                        ),
                    )
                )
        # A loaded local model (or an installed single-model server variant that
        # auto-activates on assignment / precision switch) has proven it is
        # present on disk → suppress catalog-status and not-loaded caveats; only
        # real constraints (modality/confidential) stand.
        node_hit = _loaded_node_for(cap, loaded)
        if node_hit is None:
            node_hit = _loaded_node_for(cap, installed_local)
        is_loaded = cap.provider in _LOCAL_KINDS and node_hit is not None
        verification_warning = _verification_warning(slot, model_key, cap, is_loaded=is_loaded)
        if verification_warning is not None:
            warnings.append(verification_warning)
        if cap.provider in _LOCAL_KINDS and not is_loaded:
            warnings.append(
                AssignmentIssue(
                    slot=slot,
                    model=model_key,
                    code="not_loaded",
                    message="Модель не найдена ни на одном локальном узле сейчас",
                )
            )
        old = current.get(slot)
        if old != model_key:
            diff.append(
                AssignmentDiffItem(
                    slot=slot, old_model=old, new_model=model_key, affected=_slot_affected(slot)
                )
            )

    from app.ai.gpu_auto_switch import PRECISION_AUTO_SWITCH_SLOTS

    effective_slots = {**current, **{k: v for k, v in draft.items() if k in current}}
    resident_strata: dict[str, tuple[str, str]] = {}
    for s_name, s_key in effective_slots.items():
        if not s_key or s_name in PRECISION_AUTO_SWITCH_SLOTS or s_name == "ocr_large":
            continue
        s_cap = registry.models.get(s_key)
        if s_cap is not None and s_cap.provider == ProviderKind.STRATA:
            fam = (s_cap.provider_model or s_key).strip().lower()
            resident_strata[s_name] = (s_key, fam)
    distinct_fams = {fam for _k, fam in resident_strata.values()}
    if len(distinct_fams) > 1:
        primary_fam = (
            resident_strata["agent_orchestrator"][1]
            if "agent_orchestrator" in resident_strata
            else next(iter(distinct_fams))
        )
        for s_name, (s_key, fam) in resident_strata.items():
            if fam != primary_fam and s_name in draft:
                warnings.append(
                    AssignmentIssue(
                        slot=s_name,
                        model=s_key,
                        code="strata_resident_conflict",
                        message=(
                            f"Strata держит одну основную модель ({primary_fam}), "
                            f"а слот «{s_name}» указывает на {fam} и не использует "
                            "автопереключение GPU"
                        ),
                    )
                )
    return diff, warnings, errors


def _apply_slot_assignment(slot: str, model_key: str, registry) -> None:
    cap = registry.models.get(model_key)
    if cap is None:
        raise HTTPException(404, f"Unknown model: {model_key}")
    meta = _slot_meta(slot)
    if meta is None:
        raise HTTPException(400, f"Unknown slot: {slot}")
    if _slot_effective_local_only(slot) and not cap.local_only:
        raise HTTPException(
            400,
            "Этот слот сейчас только для локальных моделей (конфиденциально). "
            "Разрешите облако для этого слота, если это осознанное решение.",
        )

    from app.ai.agent_config import BuiltinAgentConfigUpdate, update_builtin_agent_config
    from app.ai.assignment_groups import DocumentGroup, _mirror_ai_config, _set_primary
    from app.ai.schemas import AITask
    from app.ai.task_routing import get_routing_for, policy_filtered_tail, save_task_routing

    def _assign_task(
        task: AITask,
        model_key: str,
        *,
        fallback_keys: list[str] | None = None,
    ) -> None:
        """Set primary + local/cloud policy from the model (non-confidential tasks).

        Cloud model → local_only=False, allow_cloud=True so the AI router won't
        block it at dispatch; local model → local-only.
        """
        current = get_routing_for(task)
        valid_keys = set(registry.models)
        stale_tail = [m for m in current.models if m != model_key and m not in valid_keys]
        if stale_tail:
            logger.warning(
                "task_routing_stale_fallbacks_dropped",
                task=task.value,
                models=stale_tail,
            )
        source_tail = current.models if fallback_keys is None else fallback_keys
        tail = list(dict.fromkeys(m for m in source_tail if m != model_key and m in valid_keys))
        # Политика следует за выбранной моделью, а хвост цепочки — нет: после
        # облачного назначения в нём оставались облачные модели, и назначение
        # ЛОКАЛЬНОЙ модели на конфиденциальную задачу отвергалось валидацией
        # целиком, с перечислением моделей, которые оператор как раз и хотел
        # убрать. Выйти из облачного назначения через экран было нельзя.
        tail = policy_filtered_tail(task, model_key, tail)
        routing = current.model_copy(
            update={
                "models": [model_key, *tail],
                "local_only": cap.local_only,
                "allow_cloud": not cap.local_only,
                # Облачная модель на задаче, читающей содержимое документов, —
                # осознанное решение оператора: экран показал предупреждение и
                # потребовал разрешить облако для слота. Записываем решение в
                # маршрут, иначе роутер вернёт задачу на локальную модель.
                "cloud_override": not cap.local_only,
            }
        )
        save_task_routing(task, routing)

    key = model_key
    try:
        if slot == "ocr_fast":
            for t in (
                AITask.INVOICE_OCR,
                AITask.CLASSIFICATION,
            ):
                _set_primary(t, key)
            _mirror_ai_config(DocumentGroup(vision_model=key))
        elif slot == "drawing_vlm":
            for t in (AITask.DRAWING_ANALYSIS, AITask.DRAWING_ANALYSIS_VLM):
                _assign_task(t, key)
        elif slot == "engineering_verify":
            _assign_task(AITask.ENGINEERING_REASONING, key)
        elif slot == "structured_extraction":
            for t in (AITask.STRUCTURED_EXTRACTION, AITask.LONG_CONTEXT_SUMMARIZATION):
                _set_primary(t, key)
            _mirror_ai_config(DocumentGroup(text_model=key))
        elif slot == "ocr_large":
            _set_ocr_fallback(key)
            # Зеркало в ai_config пока остаётся: его читает ветка повторного
            # извлечения в extraction.py, переводимая следом.
            _mirror_ai_config(DocumentGroup(ocr_fallback_model=key))
        elif slot == "embedding":
            _set_primary(AITask.EMBEDDING, key)
            _mirror_ai_config(DocumentGroup(embedding_model=key))
        elif slot == "rerank":
            _set_primary(AITask.RERANKING, key)
            _mirror_ai_config(DocumentGroup(rerank_model=key))
        elif slot == "agent_email":
            _assign_task(AITask.EMAIL_DRAFTING, key)
        elif slot == "agent_web":
            _assign_task(AITask.WEB_RESEARCH, key)
        elif slot == "cad_text_ocr":
            _assign_task(AITask.CAD_TEXT_OCR, key)
        elif slot == "cad_spec_read":
            # This slot has a safety-reviewed dedicated route. Do not retain an
            # old generic-VLM tail (notably qwen3-vl) after the operator changes
            # its primary model through the UI. Keep the companion drawing-graph
            # reading tasks synchronized so they never stay pinned to a dead model.
            cad_route = registry.routes.get(AITask.CAD_SPEC_READ)
            cad_tail = list(cad_route.fallback_chain) if cad_route else []
            for cad_task in (
                AITask.CAD_SPEC_READ,
                AITask.CAD_TEXT_OCR,
                AITask.CAD_SPEC_DRAFT,
                AITask.DRAWING_ANALYSIS,
                AITask.DRAWING_ANALYSIS_VLM,
                AITask.CAD_DRAWING_GRAPH_READ,
                AITask.CAD_DRAWING_GRAPH_LAYOUT,
                AITask.CAD_DRAWING_GRAPH_FRAGMENT_READ,
                AITask.CAD_DRAWING_GRAPH_EVIDENCE_VERIFY,
            ):
                _assign_task(cad_task, key, fallback_keys=cad_tail)
        elif slot == "cad_spec_draft":
            _set_primary(AITask.CAD_SPEC_DRAFT, key)
        elif slot == "agent_orchestrator":
            # The employee's model: base, orchestrator and worker fields alike.
            update_builtin_agent_config(
                BuiltinAgentConfigUpdate(
                    provider=cap.provider.value,
                    model=cap.provider_model,
                    orchestrator_provider=cap.provider.value,
                    orchestrator_model=cap.provider_model,
                    orchestrator_model_key=key,
                    worker_provider=cap.provider.value,
                    worker_model=cap.provider_model,
                )
            )
            for t in (AITask.ORCHESTRATOR_PLANNING, AITask.TOOL_CALLING):
                _assign_task(t, key)
        elif slot == "agent_compression":
            # Провайдер обязателен: раньше сжатие всегда уходило провайдеру
            # worker'а, каким бы ни было имя модели — назвать облачную модель
            # значило отправить её запрос в локальную Ollama.
            update_builtin_agent_config(
                BuiltinAgentConfigUpdate(
                    compression_provider=cap.provider.value,
                    compression_model=cap.provider_model,
                    compression_model_key=key,
                )
            )
        elif slot == "agent_auditor":
            update_builtin_agent_config(
                BuiltinAgentConfigUpdate(
                    auditor_provider=cap.provider.value,
                    auditor_model=cap.provider_model,
                    auditor_model_key=key,
                )
            )
    except ValueError as exc:
        raise HTTPException(400, str(exc))


def _unset_slot(slot: str, registry) -> None:
    """Revert a slot to its YAML/default (used by rollback to an empty old_model)."""
    from app.ai.agent_config import (
        BuiltinAgentConfigUpdate,
        _default_config,
        update_builtin_agent_config,
    )
    from app.ai.schemas import AITask
    from app.ai.task_routing import reset_task_routing

    defaults = _default_config()
    if slot == "agent_orchestrator":
        update_builtin_agent_config(
            BuiltinAgentConfigUpdate(
                provider=defaults.provider,
                model=defaults.model,
                orchestrator_provider=defaults.orchestrator_provider,
                orchestrator_model=defaults.orchestrator_model,
                orchestrator_model_key=None,
                worker_provider=defaults.worker_provider,
                worker_model=defaults.worker_model,
            )
        )
        for t in (AITask.ORCHESTRATOR_PLANNING, AITask.TOOL_CALLING):
            reset_task_routing(t)
    elif slot == "agent_compression":
        update_builtin_agent_config(
            BuiltinAgentConfigUpdate(
                compression_provider=defaults.compression_provider,
                compression_model=defaults.compression_model,
                compression_model_key=None,
            )
        )
    elif slot == "agent_auditor":
        update_builtin_agent_config(
            BuiltinAgentConfigUpdate(
                auditor_provider=defaults.auditor_provider,
                auditor_model=defaults.auditor_model,
                auditor_model_key=None,
            )
        )
    else:
        for item in _slot_affected(slot):
            if "." not in item:
                try:
                    reset_task_routing(AITask(item))
                except ValueError:
                    pass


async def _persist_slot_durable(db: AsyncSession, slot: str) -> None:
    """Mirror a just-applied slot's effective state into Postgres (durable).

    task_routing and agent_config are otherwise Redis-only and reset on a flush.
    """
    from app.ai.agent_config import get_builtin_agent_config
    from app.ai.schemas import AITask
    from app.ai.task_routing import get_routing_for

    affected = _slot_affected(slot)
    if slot == "ocr_large":
        # ocr_large IS the 2nd element of the invoice_ocr chain; its affected
        # label "invoice_ocr (запасная)" is not a task value, so the chain was
        # never written to Postgres and the hydrate right after the apply put
        # the old fallback back — the assignment silently reverted.
        affected = [AITask.INVOICE_OCR.value]
    agent_done = False
    for item in affected:
        if item.startswith("agent_config."):
            if not agent_done:
                await model_runtime_store.persist_agent_config(
                    db, config=get_builtin_agent_config().model_dump(mode="json")
                )
                agent_done = True
        elif "." not in item:  # an AITask value
            try:
                task = AITask(item)
            except ValueError:
                continue
            await model_runtime_store.persist_task_routing(
                db, task=task.value, routing=get_routing_for(task).model_dump(mode="json")
            )


async def _apply_draft_atomic(
    db: AsyncSession,
    diff: list[AssignmentDiffItem],
    before: dict,
    registry,
) -> None:
    """Apply all slots; on any failure restore already-applied slots to `before`.

    Redis writes are outside the DB transaction, so we compensate manually to
    avoid a half-applied assignment with no revision.
    """
    applied: list[str] = []
    try:
        for item in diff:
            if item.new_model:
                _apply_slot_assignment(item.slot, item.new_model, registry)
            else:
                _unset_slot(item.slot, registry)
            applied.append(item.slot)
            await _persist_slot_durable(db, item.slot)
        if _follow_moved_main(diff):
            await _persist_agent_config(db)
    except Exception:
        for slot in applied:
            old = before["slots"].get(slot)
            try:
                if old:
                    _apply_slot_assignment(slot, old, registry)
                else:
                    _unset_slot(slot, registry)
            except Exception as exc:  # noqa: BLE001
                logger.warning("assignment_rollback_failed", slot=slot, error=str(exc))
        raise


# Strong refs to fire-and-forget autostart tasks so they aren't GC'd mid-flight.
_AUTOSTART_TASKS: set = set()


async def _autostart_assigned_provider(model_key: str, registry) -> None:
    """Bring a lazy single-model local server up for a newly assigned model.

    vLLM and llama.cpp each serve ONE model from a profile-gated container that
    is stopped between activations; assigning such a model as a provider should
    make it usable without a separate manual "load model" step. Best-effort:
    Ollama is always-on and cloud models are ignored (no-op), and any failure
    only logs — the assignment itself has already been persisted.
    """
    from app.ai.schemas import ProviderKind

    cap = registry.models.get(model_key)
    if cap is None:
        return
    try:
        if cap.provider in (ProviderKind.VLLM, ProviderKind.LLAMACPP):
            # VRAM headroom first (auto-frees resident Ollama models). A generic
            # vLLM/llama.cpp entry has vram_gb_estimate=0, but starting the server
            # still claims most of the GPU (gpu-memory-utilization × total), so use a
            # per-kind floor — otherwise the pre-check is a no-op and the server
            # crashes on startup with "Free memory < desired GPU memory utilization"
            # while a big Ollama model is still resident (observed live 2026-07-23).
            _VRAM_FLOOR = {ProviderKind.VLLM: 18.0, ProviderKind.LLAMACPP: 8.0}
            vram = float(getattr(cap, "vram_gb_estimate", 0) or 0.0)
            vram = max(vram, _VRAM_FLOOR.get(cap.provider, 0.0))
            if vram > 0:
                try:
                    from app.ai import gpu_manager

                    await gpu_manager.ensure_vram_for(cap.provider.value, vram, auto_free=True)
                except Exception as exc:  # noqa: BLE001 — pre-check is advisory
                    logger.warning("assignment_autostart_vram_failed", error=str(exc)[:160])

        if cap.provider == ProviderKind.VLLM:
            from app.ai.providers import vllm_manager

            pm = str(cap.provider_model or "")
            # vLLM serves one model under a fixed served-name; a generic entry
            # ("local"/"") just needs the server up, while a concrete HF-repo
            # entry additionally sets that model before (re)starting.
            if pm and pm != "local":
                res = await vllm_manager.ensure_model_active(pm)
            else:
                res = await vllm_manager.ensure_server_running()
            logger.info(
                "assignment_autostart",
                provider="vllm",
                model=pm,
                status=res.get("status"),
            )
        elif cap.provider == ProviderKind.LLAMACPP:
            from app.ai.providers import llamacpp_manager

            pm = str(cap.provider_model or "")
            if pm.endswith(".gguf"):
                # A concrete GGUF was assigned → load exactly that file + start.
                res = await llamacpp_manager.activate_model({"path": pm})
                status = getattr(res, "status", None)
            else:
                # Generic llama.cpp entry → just ensure the server is up with its
                # currently-active GGUF (chosen via the model-management UI).
                res = await llamacpp_manager.ensure_server_running()
                status = res.get("status") if isinstance(res, dict) else None
            logger.info("assignment_autostart", provider="llamacpp", status=status)
        elif cap.provider == ProviderKind.STRATA:
            import uuid

            from app.ai import gpu_auto_switch, gpu_lock, gpu_runtime
            from app.ai.providers import strata_manager
            from app.api import strata_api

            pm = str(cap.provider_model or model_key or "")
            vid = gpu_auto_switch.resolve_strata_installed_variant(
                model_key
            ) or gpu_auto_switch.resolve_strata_installed_variant(pm)
            if vid is None:
                logger.warning("assignment_autostart_strata_not_installed", model=pm)
                return
            if gpu_lock.is_locked():
                logger.warning("assignment_autostart_gpu_locked", model=vid)
                return
            lock_token = f"assign:{uuid.uuid4().hex}"
            await gpu_auto_switch._wait_for_lock(lock_token)
            try:
                desired = strata_manager.read_desired()
                context, vision, loop = strata_api._load_settings(vid)
                plan = strata_manager.ram_plan(vid, context)
                setup_pass = strata_manager.ram_setup_needed(vid, plan)
                if strata_manager.family_supports_loop(strata_manager.QUANTS[vid]["family"]):
                    strata_manager.write_runtime(qwen4_loop=loop)
                needs_reload = desired.get("id") != vid or not gpu_auto_switch.strata_model_matches(
                    pm, desired.get("id"), gpu_runtime.strata_model()
                )
                if needs_reload:
                    strata_manager.write_desired(
                        model=vid,
                        context=context,
                        vision=vision,
                        loop=loop,
                        reinstall=setup_pass,
                        ram=plan,
                    )
                    strata_manager.apply_recommended_runtime_for_variant(vid, loop_override=loop)
                    strata_manager.apply_runtime_keys()
                    if gpu_runtime.current_owner() == gpu_runtime.STRATA:
                        restarted = await strata_manager.restart_if_running()
                        if not restarted:
                            await strata_manager.start_strata()
                    else:
                        await strata_manager.start_strata()
                elif (
                    gpu_runtime.current_owner() != gpu_runtime.STRATA
                    or not await strata_manager.is_server_running(vid)
                ):
                    await strata_manager.start_strata()
                logger.info("assignment_autostart", provider="strata", model=vid)
            finally:
                gpu_auto_switch._release_redis_lock(lock_token)

        # Give the freshly (re)started server a full idle window so the on-demand
        # idle reaper (server_lifecycle.stop_idle_servers) doesn't stop it before
        # a request ever arrives — a start triggered by assignment records no use.
        try:
            from app.ai import server_lifecycle

            server_lifecycle.mark_used(cap.provider.value)
        except Exception:  # noqa: BLE001
            pass
    except Exception as exc:  # noqa: BLE001 — never fail an assignment on autostart
        logger.warning("assignment_autostart_failed", model=model_key, error=str(exc)[:200])


def _select_resident_strata_autostart(
    model_keys,
    registry,
    slot_assignments: dict[str, str | None] | None = None,
) -> str | None:
    """Pick the resident Strata model to activate after an assignment change.

    Precision auto-switch slots (drawing_vlm, cad_spec_read, agent_auditor, etc.)
    hot-switch GPU on demand and must NEVER hijack the resident Strata model.
    """
    from app.ai.gpu_auto_switch import PRECISION_AUTO_SWITCH_SLOTS
    from app.ai.schemas import ProviderKind

    def _is_strata(key: str | None) -> bool:
        cap = registry.models.get(key) if key else None
        return cap is not None and cap.provider == ProviderKind.STRATA

    if slot_assignments is None:
        chosen = None
        for model_key in model_keys:
            if _is_strata(model_key):
                chosen = model_key
        return chosen

    # If the main agent slot was assigned to Strata, it always wins as resident.
    orch_assigned = slot_assignments.get("agent_orchestrator")
    if _is_strata(orch_assigned):
        return orch_assigned

    # Otherwise check other touched non-precision resident slots, unless
    # agent_orchestrator already holds a Strata model.
    current_orch = None
    try:
        current_orch = _slot_current_model("agent_orchestrator", registry)
    except Exception:  # noqa: BLE001
        current_orch = None
    if _is_strata(current_orch):
        # Resident Strata belongs to agent_orchestrator; precision-only edits
        # must not switch Strata away from it.
        return None

    for slot in (
        "ocr_fast",
        "structured_extraction",
        "agent_web",
        "agent_email",
        "agent_compression",
    ):
        if slot in slot_assignments and _is_strata(slot_assignments.get(slot)):
            return slot_assignments[slot]
    for slot, key in slot_assignments.items():
        if slot not in PRECISION_AUTO_SWITCH_SLOTS and slot != "ocr_large" and _is_strata(key):
            return key
    return None


def _schedule_provider_autostart(
    model_keys,
    registry,
    *,
    slot_assignments: dict[str, str | None] | None = None,
) -> None:
    """Fire-and-forget autostart for assigned models. Bringing an ML server up
    can take minutes, so it must never block the assignment response. At most one
    model per lazy kind (vLLM/llama.cpp/Strata) is started — a single-model server
    can only serve one, so the last assigned model of each kind wins without racing
    container restarts."""
    import asyncio

    from app.ai.schemas import ProviderKind

    per_kind: dict = {}
    for model_key in model_keys:
        cap = registry.models.get(model_key) if model_key else None
        if cap is not None and cap.provider in (ProviderKind.VLLM, ProviderKind.LLAMACPP):
            per_kind[cap.provider] = model_key
    strata_key = _select_resident_strata_autostart(
        model_keys, registry, slot_assignments=slot_assignments
    )
    if strata_key:
        per_kind[ProviderKind.STRATA] = strata_key
    for model_key in per_kind.values():
        task = asyncio.create_task(_autostart_assigned_provider(model_key, registry))
        _AUTOSTART_TASKS.add(task)
        task.add_done_callback(_AUTOSTART_TASKS.discard)


@router.get("/assignment-draft", response_model=AssignmentDraftOut, dependencies=_admin)
async def get_assignment_draft(db: AsyncSession = Depends(get_db)) -> AssignmentDraftOut:
    registry = _registry()
    return AssignmentDraftOut(
        slots=_all_slots_out(lambda s: _slot_current_model(s, registry), registry),
        main_model=_main_model_state(registry)[0],
    )


@router.post("/assignment-draft/validate", response_model=AssignmentDraftOut, dependencies=_admin)
async def validate_assignment_draft(
    payload: AssignmentDraftIn,
    db: AsyncSession = Depends(get_db),
) -> AssignmentDraftOut:
    registry = _registry()
    models, main, followers = _resolve_main_model(payload, registry)
    # allow_cloud из черновика расширяет множество допустимых моделей, поэтому
    # учитывается ДО проверки — иначе выбор облачной модели вместе с галочкой
    # «разрешить облако» отвергался бы как ошибка.
    diff, warnings, errors = await _validate_assignment_draft(
        registry, models, cloud_overrides=_cloud_overrides(payload)
    )
    return AssignmentDraftOut(
        # model_slots, а не slots: в черновике теперь лежит объект, и его
        # нельзя подставить туда, где ждут ключ модели.
        slots=_all_slots_out(
            lambda s: models.get(s, _slot_current_model(s, registry)),
            registry,
            followers,
        ),
        main_model=main,
        diff=diff,
        warnings=warnings,
        errors=errors,
        ok_to_apply=not errors,
    )


@router.post("/assignment-draft/apply", response_model=AssignmentDraftOut, dependencies=_admin)
async def apply_assignment_draft(
    payload: AssignmentDraftIn,
    db: AsyncSession = Depends(get_db),
    user: UserInfo = Depends(get_current_user),
) -> AssignmentDraftOut:
    registry = _registry()
    loaded = await _loaded_index()
    models, main, followers = _resolve_main_model(payload, registry)
    diff, warnings, errors = await _validate_assignment_draft(
        registry, models, loaded, cloud_overrides=_cloud_overrides(payload)
    )
    if errors:
        raise HTTPException(400, {"errors": [e.model_dump() for e in errors]})
    if warnings and not payload.confirm_warnings:
        raise HTTPException(409, {"warnings": [w.model_dump() for w in warnings]})

    before = _assignment_snapshot(registry)
    # Разрешение облака применяется ПЕРВЫМ: оно определяет, законно ли само
    # назначение. Остальное — после того, как модель встала на место, потому
    # что рассуждение и узел зависят от выбранной модели.
    cloud_changed = False
    for slot, d in payload.drafts.items():
        if d.allow_cloud is not None and _slot_base_local_only(slot):
            _set_slot_cloud_allowed(slot, d.allow_cloud)
            cloud_changed = True
    if cloud_changed:
        await _persist_agent_config(db)

    await _apply_draft_atomic(db, diff, before, registry)  # rolls back Redis on error
    # The operator's choice on this screen, after the move-along of the hook.
    _save_main_model(main, followers)
    await _persist_agent_config(db)

    for slot, d in payload.drafts.items():
        if d.disabled is not None:
            _set_slot_disabled(slot, d.disabled)
            await _persist_slot_durable(db, slot)
        if d.thinking is not None or d.thinking_level is not None:
            try:
                _apply_slot_thinking(slot, d.thinking, d.thinking_level)
            except HTTPException:
                raise
            except Exception as exc:  # noqa: BLE001
                logger.warning("slot_thinking_apply_failed", slot=slot, error=str(exc))
        if d.preferred_instance is not None:
            model_key = d.model or _slot_current_model(slot, registry)
            if model_key:
                pin = await _instance_id_for_pin(db, d.preferred_instance)
                from app.ai.model_registry import set_preferred_instance

                set_preferred_instance(model_key, pin)
                await model_runtime_store.persist_model_override(
                    db, model_key=model_key, preferred_instance=pin or ""
                )
    after_registry = _registry()
    after = _assignment_snapshot(after_registry)
    revision = await model_runtime_store.create_assignment_revision(
        db,
        created_by=user.sub,
        before_snapshot=before,
        after_snapshot=after,
        diff=[d.model_dump() for d in diff],
        warnings=[w.model_dump() for w in warnings],
    )
    await db.commit()
    await model_runtime_store.hydrate_runtime_cache(db)
    _schedule_provider_autostart(
        [d.new_model for d in diff],
        after_registry,
        slot_assignments={d.slot: d.new_model for d in diff},
    )
    return AssignmentDraftOut(
        slots=_all_slots_out(lambda s: _slot_current_model(s, after_registry), after_registry),
        main_model=main,
        diff=diff,
        warnings=warnings,
        ok_to_apply=True,
        revision_id=str(revision.id),
    )


class ModelCandidateReason(BaseModel):
    code: str
    message: str
    # Что нажать, чтобы это починить: подключить облако, включить узел,
    # скачать модель. `none` — чинить нечем, это свойство самой модели.
    fix_action: Literal[
        "open_cloud_provider", "enable_node", "pull_model", "verify_model", "none"
    ] = "none"
    fix_target: str | None = None


class ModelCandidateOut(BaseModel):
    key: str
    provider: str
    provider_model: str
    node: str | None = None
    availability: str = "unknown"
    modalities: list[str] = []
    max_context_tokens: int | None = None
    supports_tool_calling: bool = False
    supports_structured_output: bool = False
    cost_per_1k_input: float | None = None
    cost_per_1k_output: float | None = None
    vram_gb_estimate: float | None = None
    thinking_supported: bool = False
    thinking_levels: list[str] = []
    local_only: bool = True
    capabilities_unknown: bool = False
    notes: str | None = None
    # ok — можно назначать; needs_action — чинится действием человека;
    # unsuitable — не подходит слоту, но выбор возможен с предупреждением;
    # forbidden — выбор запрещён политикой.
    eligibility: Literal["ok", "needs_action", "unsuitable", "forbidden"] = "ok"
    reasons: list[ModelCandidateReason] = []


def _model_eligibility(
    slot: str,
    cap: ModelCapability,
    *,
    is_loaded: bool,
    slot_local_only: bool,
) -> tuple[str, list[ModelCandidateReason]]:
    """Пригодность модели для слота — по тем же правилам, что и валидация.

    Правила жили только в _validate_assignment_draft, поэтому интерфейс держал
    их вторую копию на TypeScript. Копии уже расходились: список локальных
    провайдеров и набор умеющих выключать рассуждение отличались от серверных.
    Здесь один источник для обоих.
    """
    reasons: list[ModelCandidateReason] = []
    verdict = "ok"

    if slot_local_only and not cap.local_only:
        reasons.append(
            ModelCandidateReason(
                code="cloud_for_confidential",
                message="Слот работает с содержимым документов — выберите облако осознанно",
                fix_action="open_cloud_provider",
                fix_target=cap.provider.value,
            )
        )
        verdict = "forbidden"

    if cap.provider in _LOCAL_KINDS and not is_loaded:
        reasons.append(
            ModelCandidateReason(
                code="not_loaded",
                message="Модели нет ни на одном включённом узле",
                fix_action="pull_model",
                fix_target=cap.provider_model,
            )
        )
        if verdict == "ok":
            verdict = "needs_action"

    required = _SLOT_MODALITY.get(slot)
    if required and required not in {m.value for m in cap.modalities}:
        if getattr(cap, "capabilities_unknown", False):
            reasons.append(
                ModelCandidateReason(
                    code="capabilities_unknown",
                    message="Провайдер не сообщает возможности модели — проверьте пробным запросом",
                    fix_action="verify_model",
                    fix_target=cap.name,
                )
            )
            if verdict == "ok":
                verdict = "needs_action"
        else:
            reasons.append(
                ModelCandidateReason(
                    code="modality_mismatch",
                    message=f"Модель не заявляет «{required}»",
                )
            )
            if verdict == "ok":
                verdict = "unsuitable"

    return verdict, reasons


@router.get(
    "/slots/{slot}/candidates",
    response_model=list[ModelCandidateOut],
    dependencies=_admin,
)
async def slot_candidates(slot: str) -> list[ModelCandidateOut]:
    """Модели для слота с готовым вердиктом пригодности.

    Интерфейс раньше решал это сам и потому повторял серверные правила на
    TypeScript. Здесь тот же расчёт, что и в валидации черновика, вместе с
    подсказкой, каким действием чинится каждая помеха.
    """
    if _slot_meta(slot) is None:
        raise HTTPException(404, f"Unknown slot: {slot}")

    registry = _registry()
    loaded = await _loaded_index()
    slot_local_only = _slot_effective_local_only(slot)

    try:
        from app.ai.provider_registry import catalog_availability

        avail = {
            k: v.value
            for k, v in (await asyncio.to_thread(catalog_availability, registry.models)).items()
        }
    except Exception as exc:  # noqa: BLE001
        logger.warning("slot_candidates_availability_failed", error=str(exc))
        avail = {}

    installed_strata_keys, variant_alias_to_catalog_key, all_known_variant_aliases = (
        _installed_strata_catalog_info()
    )
    seen_keys = {
        key
        for key, cap in registry.models.items()
        if cap.provider in _LOCAL_KINDS and _loaded_node_for(cap, loaded) is not None
    }
    for (prov, pm), _node in loaded.items():
        if prov == ProviderKind.STRATA.value:
            cat_key = variant_alias_to_catalog_key.get(pm.lower())
            if cat_key and cat_key in registry.models:
                seen_keys.add(cat_key)

    (
        downloaded_local_keys,
        configured_cloud_kinds,
    ) = await _downloaded_local_keys_and_configured_cloud(
        registry, seen_keys, installed_strata_keys
    )
    try:
        current_slot_model = _slot_current_model(slot, registry)
    except Exception:  # noqa: BLE001
        current_slot_model = None

    autoswitch_idx = _installed_autoswitch_models()
    out: list[ModelCandidateOut] = []
    for key, cap in registry.models.items():
        if cap.status == ModelStatus.DISABLED:
            continue
        if (
            cap.provider == ProviderKind.STRATA
            and cap.capability_source == "discovered"
            and cap.provider_model.lower() in all_known_variant_aliases
        ):
            continue
        if cap.provider in _LOCAL_KINDS or cap.local_only:
            if key not in downloaded_local_keys and key != current_slot_model:
                continue
        else:
            if cap.provider not in configured_cloud_kinds and key != current_slot_model:
                continue
        node = _loaded_node_for(cap, loaded) or _loaded_node_for(cap, autoswitch_idx)
        verdict, reasons = _model_eligibility(
            slot, cap, is_loaded=node is not None, slot_local_only=slot_local_only
        )
        cand_avail = avail.get(key, "unknown")
        if node is not None and cap.provider in _LOCAL_KINDS and cand_avail != "available":
            cand_avail = "available"
        out.append(
            ModelCandidateOut(
                key=key,
                provider=cap.provider.value,
                provider_model=cap.provider_model,
                node=node,
                availability=cand_avail,
                modalities=sorted(m.value for m in cap.modalities),
                thinking_supported=cap.thinking_supported,
                thinking_levels=effective_thinking_levels(
                    cap.thinking_supported, cap.provider.value, cap.thinking_levels
                ),
                local_only=cap.local_only,
                capabilities_unknown=getattr(cap, "capabilities_unknown", False),
                vram_gb_estimate=cap.vram_gb_estimate,
                eligibility=verdict,
                reasons=reasons,
                **_capability_facts(cap),
            )
        )
    return out


class SlotHealthOut(BaseModel):
    slot: str
    label: str
    model: str | None
    provider: str | None
    availability: str
    node: str | None
    calls: int = 0
    errors: int = 0
    error_rate: float = 0.0
    avg_latency_ms: int = 0
    tokens_in: int = 0
    tokens_out: int = 0
    # None означает «цена неизвестна», а не «бесплатно»: у большинства
    # моделей cost_per_1k_* в каталоге не заполнена.
    cost_usd: float | None = None
    priced: bool = False


@router.get("/slots/health", response_model=list[SlotHealthOut], dependencies=_admin)
async def slots_health() -> list[SlotHealthOut]:
    """Здоровье каждого слота одним запросом.

    Три источника уже существовали, но лежали на разных вкладках: доступность
    модели — в каталоге, вызовы и задержка — в телеметрии, мёртвые звенья
    цепочки — в отдельной панели. Человек, назначивший модель, не мог узнать,
    работает ли она, не уходя с экрана.

    Задержка честно называется средней: телеметрия хранит сумму и счётчик, а
    не гистограмму, поэтому медианы здесь взяться неоткуда.
    """
    from app.ai import telemetry
    from app.ai.provider_registry import catalog_availability

    registry = _registry()
    try:
        avail = {
            k: v.value
            for k, v in (await asyncio.to_thread(catalog_availability, registry.models)).items()
        }
    except Exception as exc:  # noqa: BLE001
        logger.warning("slot_health_availability_failed", error=str(exc))
        avail = {}

    # Телеметрия хранит строку на КАЖДУЮ пару (задача, модель): у одной задачи
    # их столько, сколько моделей на ней перебывало. Схлопывать по задаче
    # нельзя — иначе слот показывает статистику давно снятой модели: на стенде
    # так и вышло, embedding отдавал 100% ошибок от local_embedding_ollama,
    # которой в каталоге уже нет, вместо 0.7% у назначенной сейчас.
    by_task_model: dict[tuple[str, str], dict] = {}
    try:
        for row in telemetry.get_summary().get("by_model") or []:
            by_task_model[(str(row.get("task")), str(row.get("model")))] = row
    except Exception as exc:  # noqa: BLE001 — телеметрия не критична
        logger.warning("slot_health_telemetry_failed", error=str(exc))

    out: list[SlotHealthOut] = []
    for slot, _group, label, _hint, _local in _SLOTS:
        model_key = _slot_current_model(slot, registry)
        cap = registry.models.get(model_key) if model_key else None

        calls = errors = tokens_in = tokens_out = latency_sum = 0
        for task in _slot_affected(slot):
            row = by_task_model.get((task, model_key or ""))
            if not row:
                continue
            c = int(row.get("calls") or 0)
            calls += c
            errors += int(row.get("errors") or 0)
            tokens_in += int(row.get("tokens_in") or 0)
            tokens_out += int(row.get("tokens_out") or 0)
            latency_sum += int(row.get("avg_latency_ms") or 0) * c

        priced = bool(cap and (cap.cost_per_1k_input or cap.cost_per_1k_output))
        cost = None
        if priced and cap:
            cost = tokens_in / 1000 * (cap.cost_per_1k_input or 0) + tokens_out / 1000 * (
                cap.cost_per_1k_output or 0
            )

        out.append(
            SlotHealthOut(
                slot=slot,
                label=label,
                model=model_key,
                provider=cap.provider.value if cap else None,
                availability=avail.get(model_key or "", "unknown"),
                node=_pin_display_name(cap.preferred_instance) if cap else None,
                calls=calls,
                errors=errors,
                error_rate=(errors / calls) if calls else 0.0,
                avg_latency_ms=round(latency_sum / calls) if calls else 0,
                tokens_in=tokens_in,
                tokens_out=tokens_out,
                cost_usd=round(cost, 4) if cost is not None else None,
                priced=priced,
            )
        )
    return out


class CostRow(BaseModel):
    model: str
    provider: str | None = None
    calls: int = 0
    tokens_in: int = 0
    tokens_out: int = 0
    cost_usd: float | None = None
    # Цена известна. Без этого флага «0» читалось бы как «ничего не
    # потрачено», хотя означает «не знаем сколько».
    priced: bool = False


class ReceiptCostRow(BaseModel):
    """Расход по квитанциям вызовов: цена каждой зафиксирована в момент вызова."""

    provider: str
    model: str | None = None
    currency: str
    calls: int
    priced_calls: int
    # Сумма по вызовам с известной ценой — строкой, без потери копеек.
    amount: str
    # Вызовы без цены по причине: нет тарифа / счётчики токенов неизвестны.
    unknown: dict[str, int] = {}


class CostReportOut(BaseModel):
    # Оценка ниже — телеметрия по ТЕКУЩЕЙ цене каталога: смена цены
    # переписывает её прошлое. Точный учёт — receipts.
    total_usd: float
    priced_models: int
    unpriced_models: list[str]
    by_model: list[CostRow]
    receipts: list[ReceiptCostRow] = []


async def _receipt_costs(db: AsyncSession) -> list[ReceiptCostRow]:
    """Сумма квитанций v2 по провайдеру, модели и валюте (T4)."""
    from sqlalchemy import text

    from app.domain.work_budget_usage import LLM_USAGE_EVENT_TYPE, LLM_USAGE_SCHEMA_V2

    rows = (
        await db.execute(
            text(
                """
                SELECT payload->>'provider' AS provider,
                       payload->>'model' AS model,
                       payload->'cost'->>'currency' AS currency,
                       payload->'cost'->>'status' AS status,
                       payload->'cost'->>'reason' AS reason,
                       count(*) AS calls,
                       sum(CASE WHEN payload->'cost'->>'status' = 'known'
                                THEN (payload->'cost'->>'amount')::numeric END) AS amount
                FROM work_events
                WHERE event_type = :event_type AND payload->>'schema' = :schema
                GROUP BY 1, 2, 3, 4, 5
                """
            ),
            {"event_type": LLM_USAGE_EVENT_TYPE, "schema": LLM_USAGE_SCHEMA_V2},
        )
    ).all()
    out: dict[tuple, ReceiptCostRow] = {}
    for provider, model, currency, status, reason, calls, amount in rows:
        row = out.setdefault(
            (provider, model, currency),
            ReceiptCostRow(
                provider=provider,
                model=model,
                currency=currency,
                calls=0,
                priced_calls=0,
                amount="0",
            ),
        )
        row.calls += int(calls)
        if status == "known":
            row.priced_calls += int(calls)
            row.amount = format(Decimal(row.amount) + Decimal(amount or 0), "f")
        else:
            row.unknown[reason or "unknown"] = row.unknown.get(reason or "unknown", 0) + int(calls)
    return sorted(out.values(), key=lambda r: (r.provider, r.model or "", r.currency))


@router.get("/cost-report", response_model=CostReportOut, dependencies=_admin)
async def cost_report(db: AsyncSession = Depends(get_db)) -> CostReportOut:
    """Во что обошлись облачные вызовы.

    Токены телеметрия копит с самого начала, цена лежит в каталоге — но вместе
    их никто не сводил, и вопрос «сколько мы тратим на облако» оставался без
    ответа.

    Сумма показывается как нижняя оценка: у моделей, для которых цена в
    каталоге не заполнена, расход неизвестен, и делать вид, что он нулевой,
    нельзя. Такие модели перечислены отдельно — это и есть список того, что
    мешает считать точно.
    """
    from app.ai import telemetry

    registry = _registry()
    try:
        rows = telemetry.get_summary().get("by_model") or []
    except Exception as exc:  # noqa: BLE001
        logger.warning("cost_report_telemetry_failed", error=str(exc))
        rows = []

    # Одна модель встречается в нескольких задачах — расход считаем по модели.
    agg: dict[str, dict] = {}
    for row in rows:
        key = str(row.get("model") or "")
        if not key:
            continue
        acc = agg.setdefault(key, {"calls": 0, "tokens_in": 0, "tokens_out": 0})
        acc["calls"] += int(row.get("calls") or 0)
        acc["tokens_in"] += int(row.get("tokens_in") or 0)
        acc["tokens_out"] += int(row.get("tokens_out") or 0)

    out: list[CostRow] = []
    unpriced: list[str] = []
    total = 0.0
    for key, acc in agg.items():
        cap = registry.models.get(key)
        # Локальные модели денег не стоят — в списке «цена неизвестна» им не
        # место, иначе он превратится в шум.
        if cap is not None and cap.local_only:
            continue
        priced = bool(cap and (cap.cost_per_1k_input or cap.cost_per_1k_output))
        cost = None
        if priced and cap:
            cost = acc["tokens_in"] / 1000 * (cap.cost_per_1k_input or 0) + acc[
                "tokens_out"
            ] / 1000 * (cap.cost_per_1k_output or 0)
            total += cost
        elif acc["calls"]:
            unpriced.append(key)
        out.append(
            CostRow(
                model=key,
                provider=cap.provider.value if cap else None,
                calls=acc["calls"],
                tokens_in=acc["tokens_in"],
                tokens_out=acc["tokens_out"],
                cost_usd=round(cost, 4) if cost is not None else None,
                priced=priced,
            )
        )

    out.sort(key=lambda r: (r.cost_usd or 0, r.calls), reverse=True)
    return CostReportOut(
        total_usd=round(total, 2),
        priced_models=sum(1 for r in out if r.priced),
        unpriced_models=sorted(unpriced),
        by_model=out,
        receipts=await _receipt_costs(db),
    )


class TariffIn(BaseModel):
    provider: str
    model: str
    currency: str = "USD"
    input_per_1m: Decimal | None = None
    output_per_1m: Decimal | None = None
    free: bool = False
    source: str
    effective_from: datetime | None = None


class TariffOut(BaseModel):
    id: str
    provider: str
    model: str
    currency: str
    input_per_1m: Decimal | None
    output_per_1m: Decimal | None
    free: bool
    source: str
    effective_from: datetime
    created_by: str | None
    created_at: datetime


def _tariff_out(row) -> TariffOut:
    return TariffOut(
        id=str(row.id),
        provider=row.provider,
        model=row.model,
        currency=row.currency,
        input_per_1m=row.input_per_1m,
        output_per_1m=row.output_per_1m,
        free=row.free,
        source=row.source,
        effective_from=row.effective_from,
        created_by=row.created_by,
        created_at=row.created_at,
    )


@router.get("/tariffs", response_model=list[TariffOut], dependencies=_admin)
async def list_tariffs(
    provider: str | None = None,
    model: str | None = None,
    db: AsyncSession = Depends(get_db),
) -> list[TariffOut]:
    """Все версии тарифов, новые сверху. Версии не правятся и не удаляются."""
    from app.db.work_budget_models import LlmTariff

    query = select(LlmTariff)
    if provider:
        query = query.where(LlmTariff.provider == provider)
    if model:
        query = query.where(LlmTariff.model == model)
    rows = (
        await db.scalars(
            query.order_by(LlmTariff.provider, LlmTariff.model, LlmTariff.effective_from.desc())
        )
    ).all()
    return [_tariff_out(row) for row in rows]


@router.post("/tariffs", response_model=TariffOut, status_code=201)
async def add_tariff(
    payload: TariffIn,
    db: AsyncSession = Depends(get_db),
    user: UserInfo = Depends(require_role(UserRole.admin)),
) -> TariffOut:
    """Новая версия цены модели (T4).

    Действует с ``effective_from`` (по умолчанию — сейчас) и не раньше: вызовы,
    уже сделанные, посчитаны по своей цене. Ноль — только с ``free=true``;
    пустая цена означает «неизвестно», а не «бесплатно».
    """
    from sqlalchemy.exc import IntegrityError

    from app.audit.service import log_action
    from app.domain.llm_tariffs import TariffRejected, add_tariff_version

    try:
        row = await add_tariff_version(
            db,
            provider=payload.provider,
            model=payload.model,
            currency=payload.currency,
            input_per_1m=payload.input_per_1m,
            output_per_1m=payload.output_per_1m,
            free=payload.free,
            source=payload.source,
            effective_from=payload.effective_from,
            created_by=user.sub,
        )
    except TariffRejected as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(status_code=409, detail="Версия с этой датой начала уже есть") from exc
    await log_action(
        db,
        action="settings.llm_tariff.added",
        entity_type="llm_tariff",
        entity_id=row.id,
        user_id=user.sub,
        details={
            "provider": row.provider,
            "model": row.model,
            "currency": row.currency,
            "input_per_1m": None if row.input_per_1m is None else str(row.input_per_1m),
            "output_per_1m": None if row.output_per_1m is None else str(row.output_per_1m),
            "free": row.free,
            "source": row.source,
            "effective_from": row.effective_from.isoformat(),
        },
    )
    await db.commit()
    await db.refresh(row)
    return _tariff_out(row)


class AssignmentRevisionOut(BaseModel):
    id: str
    created_at: datetime
    created_by: str
    summary: list[dict]
    warnings_count: int


@router.get(
    "/assignments/revisions",
    response_model=list[AssignmentRevisionOut],
    dependencies=_admin,
)
async def list_assignment_revisions(
    limit: int = 20, db: AsyncSession = Depends(get_db)
) -> list[AssignmentRevisionOut]:
    """История назначений.

    Ревизии писались с самого начала — с автором, снимками до и после, diff и
    предупреждениями, — но прочитать их было нечем: существовал только откат
    по id. Поэтому «Откатить» работал лишь для последнего изменения текущей
    вкладки и исчезал при перезагрузке страницы, а узнать, кто и когда сменил
    модель, было нельзя вовсе.
    """
    from app.db.models import ModelAssignmentRevision

    rows = (
        (
            await db.execute(
                select(ModelAssignmentRevision)
                .order_by(ModelAssignmentRevision.created_at.desc())
                .limit(max(1, min(limit, 100)))
            )
        )
        .scalars()
        .all()
    )

    return [
        AssignmentRevisionOut(
            id=str(r.id),
            created_at=r.created_at,
            created_by=r.created_by,
            summary=[
                {
                    "slot": d.get("slot"),
                    "old_model": d.get("old_model"),
                    "new_model": d.get("new_model"),
                }
                for d in (r.diff or [])
            ],
            warnings_count=len(r.warnings or []),
        )
        for r in rows
    ]


@router.post(
    "/assignments/{revision_id}/rollback", response_model=AssignmentDraftOut, dependencies=_admin
)
async def rollback_assignment_revision(
    revision_id: str,
    confirm_warnings: bool = False,
    db: AsyncSession = Depends(get_db),
    user: UserInfo = Depends(get_current_user),
) -> AssignmentDraftOut:
    revision = await model_runtime_store.get_assignment_revision(db, revision_id)
    if revision is None:
        raise HTTPException(404, "Assignment revision not found")
    registry = _registry()
    loaded = await _loaded_index()
    before = _assignment_snapshot(registry)
    # Restore every changed slot to its old value, INCLUDING slots that were
    # previously unset (old_model is None) → explicit unset on rollback.
    target = {
        item.get("slot"): item.get("old_model")
        for item in (revision.diff or [])
        if item.get("slot") and item.get("slot") not in _RETIRED_SLOTS
    }
    diff, warnings, errors = await _validate_assignment_draft(registry, target, loaded)
    if errors:
        raise HTTPException(400, {"errors": [e.model_dump() for e in errors]})
    if warnings and not confirm_warnings:
        raise HTTPException(409, {"warnings": [w.model_dump() for w in warnings]})
    await _apply_draft_atomic(db, diff, before, registry)
    after_registry = _registry()
    after = _assignment_snapshot(after_registry)
    rollback_revision = await model_runtime_store.create_assignment_revision(
        db,
        created_by=user.sub,
        before_snapshot=before,
        after_snapshot=after,
        diff=[d.model_dump() for d in diff],
        warnings=[w.model_dump() for w in warnings],
    )
    await db.commit()
    await model_runtime_store.hydrate_runtime_cache(db)
    _schedule_provider_autostart(
        [d.new_model for d in diff],
        after_registry,
        slot_assignments={d.slot: d.new_model for d in diff},
    )
    return AssignmentDraftOut(
        slots=_all_slots_out(lambda s: _slot_current_model(s, after_registry), after_registry),
        diff=diff,
        warnings=warnings,
        ok_to_apply=True,
        revision_id=str(rollback_revision.id),
    )


@router.put("/slots/{slot}", dependencies=_admin)
async def set_slot(
    slot: str,
    payload: SlotWrite,
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Assign a model to a slot immediately. Kept for compatibility."""
    registry = _registry()
    _apply_slot_assignment(slot, payload.model, registry)
    await _persist_slot_durable(db, slot)
    await db.commit()
    await model_runtime_store.hydrate_runtime_cache(db)
    _schedule_provider_autostart([payload.model], registry, slot_assignments={slot: payload.model})
    key = payload.model
    return {"ok": True, "slot": slot, "model": key}


class SlotCloudWrite(BaseModel):
    allowed: bool


@router.patch("/slots/{slot}/allow-cloud", dependencies=_admin)
async def set_slot_allow_cloud(
    slot: str, payload: SlotCloudWrite, db: AsyncSession = Depends(get_db)
) -> dict:
    """Opt a confidential slot into (or out of) cloud models — protected setting.

    Only meaningful for a base-local-only slot: enabling it lets the picker offer
    cloud models for this slot and lets the AI router send this task's content to
    a cloud provider once a cloud model is assigned. Non-confidential slots always
    allow cloud, so this is a no-op there.
    """
    meta = _slot_meta(slot)
    if meta is None:
        raise HTTPException(404, f"Unknown slot: {slot}")
    if not _slot_base_local_only(slot):
        return {
            "ok": True,
            "slot": slot,
            "cloud_allowed": True,
            "note": "slot already allows cloud",
        }
    if _slot_hard_confidential(slot) and payload.allowed:
        # Не отказ: решение за оператором. Но оно должно быть видно в журнале —
        # через эти слоты наружу уходит само содержимое документов.
        logger.warning(
            "slot_cloud_opt_in_for_document_content",
            slot=slot,
            tasks=_slot_affected(slot),
        )
    _set_slot_cloud_allowed(slot, payload.allowed)
    await _persist_agent_config(db)
    await db.commit()
    return {"ok": True, "slot": slot, "cloud_allowed": payload.allowed}


class DataAccessWrite(BaseModel):
    enabled: bool
    # Turning it on is the operator's decision, stated, not a side effect of
    # a form save: without it the request is refused.
    acknowledged: bool = False


def _data_access_state() -> dict:
    from app.ai.data_access import SECRET_COLUMNS, SECRET_TABLES, sql_full_access_enabled

    return {
        "sql_full_access": sql_full_access_enabled(),
        "secret_tables": sorted(SECRET_TABLES),
        "secret_columns": {table: sorted(cols) for table, cols in SECRET_COLUMNS.items()},
    }


@router.get("/policy/data-access", dependencies=_admin)
async def get_data_access() -> dict:
    """Full SQL read access of every model — the current state."""
    return _data_access_state()


@router.put("/policy/data-access")
async def set_data_access(
    payload: DataAccessWrite,
    db: AsyncSession = Depends(get_db),
    user: UserInfo = Depends(require_role(UserRole.admin)),
) -> dict:
    """Turn full SQL read access for every model on or off — protected setting.

    On: every model, cloud ones included, sees the schema of every table but
    the secret ones and reads them through the agent SQL pipeline. The query
    content (schema and task) goes to whichever provider the reasoning slot
    names. Off restores the seven-table allowlist and local-only recipient.
    """
    from app.ai.agent_config import BuiltinAgentConfigUpdate, update_builtin_agent_config
    from app.ai.data_access import revoke_full_reader_grants, sync_full_reader_grants
    from app.audit.service import log_action

    if payload.enabled and not payload.acknowledged:
        raise HTTPException(
            422,
            "Полный доступ включается только с явным подтверждением (acknowledged=true)",
        )
    granted = None
    if payload.enabled:
        granted = await sync_full_reader_grants(db)
    else:
        await revoke_full_reader_grants(db)
    config = update_builtin_agent_config(BuiltinAgentConfigUpdate(sql_full_access=payload.enabled))
    # Postgres is the durable copy: startup hydrates Redis from it, and a
    # Redis-only write was undone by the next restart (live 2026-10-07).
    await model_runtime_store.persist_agent_config(db, config=config.model_dump(mode="json"))
    await log_action(
        db,
        action="settings.sql_full_access." + ("enabled" if payload.enabled else "disabled"),
        entity_type="agent_config",
        user_id=user.sub,
        details={"sql_full_access": payload.enabled, "granted_tables": granted},
    )
    await db.commit()
    from app.ai import table_sql_pipeline

    table_sql_pipeline._FULL_SCHEMA_CACHE = None
    logger.warning("sql_full_access_changed", enabled=payload.enabled, by=user.sub, tables=granted)
    return {**_data_access_state(), "granted_tables": granted}


class PiiVaultWrite(BaseModel):
    enabled: bool


def _pii_vault_state() -> dict:
    from app.ai import pii_vault as _pii_vault_mod
    from app.ai.agent_config import get_builtin_agent_config

    cfg = get_builtin_agent_config()
    return {
        "cloud_pii_vault_enabled": bool(cfg.cloud_pii_vault_enabled),
        "rust_fastcore_active": bool(_pii_vault_mod.is_rust_pii_vault_active()),
        "protected_entities": [
            "inn_mod11",
            "kpp",
            "bank_account_20d",
            "legal_entity",
            "email",
            "phone",
        ],
    }


@router.get("/policy/pii-vault", dependencies=_admin)
async def get_pii_vault_policy() -> dict:
    """Reversible PII Turn Vault policy for outbound cloud LLM calls."""
    return _pii_vault_state()


@router.put("/policy/pii-vault")
async def set_pii_vault_policy(
    payload: PiiVaultWrite,
    db: AsyncSession = Depends(get_db),
    user: UserInfo = Depends(require_role(UserRole.admin)),
) -> dict:
    """Toggle reversible PII Turn Vault on outbound cloud LLM calls."""
    from app.ai.agent_config import BuiltinAgentConfigUpdate, update_builtin_agent_config
    from app.audit.service import log_action

    config = update_builtin_agent_config(
        BuiltinAgentConfigUpdate(cloud_pii_vault_enabled=payload.enabled)
    )
    await model_runtime_store.persist_agent_config(db, config=config.model_dump(mode="json"))
    await log_action(
        db,
        action="settings.cloud_pii_vault." + ("enabled" if payload.enabled else "disabled"),
        entity_type="agent_config",
        user_id=user.sub,
        details={"cloud_pii_vault_enabled": payload.enabled},
    )
    await db.commit()
    logger.info("cloud_pii_vault_changed", enabled=payload.enabled, by=user.sub)
    return _pii_vault_state()


class SlotThinkingWrite(BaseModel):
    enabled: bool | None  # None → model default; True/False → force on/off for this slot
    level: str | None = (
        None  # reasoning-effort level; only valid for the selected model's thinking_levels
    )


class SlotSmokeIn(BaseModel):
    model: str | None = None
    thinking: bool | None = None
    thinking_level: str | None = None
    dry_run: bool = True


class SlotSmokeOut(BaseModel):
    ok: bool
    slot: str
    model: str | None
    provider: str | None = None
    provider_model: str | None = None
    dry_run: bool = True
    thinking_requested: bool | None = None
    thinking_payload_supported: bool = True
    latency_ms: int | None = None
    warnings: list[AssignmentIssue] = []
    error: str | None = None


def _apply_slot_thinking(slot: str, enabled: bool | None, level: str | None = None) -> None:
    """Set per-assignment reasoning (+ optional level) for a slot
    (task_routing + agent_config). The same model can thus reason in one
    slot and not in another. Idempotent.
    """
    # Task-routing slots: write thinking into each underlying task.
    if slot in _SLOT_THINKING_TASKS:
        from app.ai.schemas import AITask
        from app.ai.task_routing import get_routing_for, save_task_routing

        for tval in _SLOT_THINKING_TASKS[slot]:
            try:
                task = AITask(tval)
            except ValueError:
                continue
            routing = get_routing_for(task).model_copy(
                update={"thinking": enabled, "thinking_level": level}
            )
            save_task_routing(task, routing)
    # Agent-config slots: write the tri-state *_disable_thinking field(s).
    if slot in _SLOT_THINKING_AGENT_FIELDS:
        from app.ai.agent_config import BuiltinAgentConfigUpdate, update_builtin_agent_config

        disable = None if enabled is None else (not enabled)
        patch = {field: disable for field in _SLOT_THINKING_AGENT_FIELDS[slot]}
        if slot in _SLOT_THINKING_LEVEL_AGENT_FIELDS:
            patch.update({field: level for field in _SLOT_THINKING_LEVEL_AGENT_FIELDS[slot]})
        update_builtin_agent_config(BuiltinAgentConfigUpdate(**patch))


@router.patch("/slots/{slot}/thinking", dependencies=_admin)
async def set_slot_thinking(
    slot: str,
    payload: SlotThinkingWrite,
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Per-assignment reasoning toggle (None=model default, True/False=force)."""
    if not _slot_supports_thinking(slot):
        raise HTTPException(400, f"Слот '{slot}' не поддерживает переключение рассуждения")
    _apply_slot_thinking(slot, payload.enabled, payload.level)
    await _persist_slot_durable(db, slot)
    await db.commit()
    await model_runtime_store.hydrate_runtime_cache(db)
    return {
        "ok": True,
        "slot": slot,
        "thinking_enabled": payload.enabled,
        "thinking_level": payload.level,
    }


class SlotLoopWrite(BaseModel):
    enabled: bool | None = None


@router.patch("/slots/{slot}/loop", dependencies=_admin)
async def set_slot_loop(
    slot: str,
    payload: SlotLoopWrite,
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Per-assignment Strata Loop toggle (None=model default, True/False=force)."""
    meta = _slot_meta(slot)
    if meta is None:
        raise HTTPException(404, f"Unknown slot: {slot}")
    if slot in _SLOT_THINKING_TASKS:
        from app.ai.schemas import AITask
        from app.ai.task_routing import get_routing_for, save_task_routing

        for task_value in _SLOT_THINKING_TASKS[slot]:
            task = AITask(task_value)
            routing = get_routing_for(task)
            save_task_routing(task, routing.model_copy(update={"loop": payload.enabled}))
    else:
        from app.ai.agent_config import (
            BuiltinAgentConfigUpdate,
            get_builtin_agent_config,
            update_builtin_agent_config,
        )

        cfg = get_builtin_agent_config()
        overrides = dict(getattr(cfg, "slot_loop_overrides", None) or {})
        if payload.enabled is None:
            overrides.pop(slot, None)
        else:
            overrides[slot] = bool(payload.enabled)
        update_builtin_agent_config(BuiltinAgentConfigUpdate(slot_loop_overrides=overrides))

    await _persist_slot_durable(db, slot)
    await db.commit()
    await model_runtime_store.hydrate_runtime_cache(db)

    restart_required = False
    registry = _registry()
    current_model = _slot_current_model(slot, registry)
    if payload.enabled is True and current_model == "strata_qwen4_35b_a3b":
        try:
            from app.ai.providers import strata_manager

            if not strata_manager.read_runtime().get("qwen4_loop"):
                strata_manager.write_runtime(qwen4_loop=True)
                strata_manager.apply_runtime_keys()
            restart_required = not strata_manager.loop_configured()
        except Exception as exc:  # noqa: BLE001
            logger.warning("strata_slot_loop_runtime_sync_failed", error=str(exc)[:200])

    return {
        "ok": True,
        "slot": slot,
        "loop_enabled": payload.enabled,
        "restart_required": restart_required,
    }


def _slot_smoke_task(slot: str) -> AITask:
    affected = [item for item in _slot_affected(slot) if "." not in item]
    for item in affected:
        try:
            return AITask(item)
        except ValueError:
            continue
    return AITask.CLASSIFICATION


@router.post("/slots/{slot}/smoke", response_model=SlotSmokeOut, dependencies=_admin)
async def smoke_slot_assignment(
    slot: str,
    payload: SlotSmokeIn,
    db: AsyncSession = Depends(get_db),
) -> SlotSmokeOut:
    """Validate a slot/model pair and optionally run one tiny provider call.

    ``dry_run`` is intentionally true by default: the endpoint resolves catalog,
    policy, loaded-node and reasoning-payload state without spending tokens or
    changing any assignment. Passing ``dry_run=false`` performs a short live call.
    """
    import time as _time

    registry = _registry()
    meta = _slot_meta(slot)
    if meta is None:
        raise HTTPException(404, f"Unknown slot: {slot}")
    model_key = payload.model or _slot_current_model(slot, registry)
    if not model_key:
        return SlotSmokeOut(ok=False, slot=slot, model=None, error="No model selected")
    cap = registry.models.get(model_key)
    if cap is None:
        return SlotSmokeOut(ok=False, slot=slot, model=model_key, error="Unknown model")

    loaded = await _loaded_index()
    warnings: list[AssignmentIssue] = []
    # Действующая политика, а не базовая: проверка шла по базовому флагу и
    # отказывала даже там, где оператор облако уже разрешил, — «Проверить»
    # отвечало отказом на модель, которую сам же экран назначил.
    if _slot_effective_local_only(slot) and not cap.local_only:
        return SlotSmokeOut(
            ok=False,
            slot=slot,
            model=model_key,
            provider=cap.provider.value,
            provider_model=cap.provider_model,
            error="Слот работает с содержимым документов — сначала разрешите для него облако",
        )
    required = _SLOT_MODALITY.get(slot)
    if required and required not in {m.value for m in cap.modalities}:
        warnings.append(
            AssignmentIssue(
                slot=slot,
                model=model_key,
                code="modality_mismatch",
                message=f"Модель не заявляет capability '{required}'",
            )
        )
    is_loaded = cap.provider in _LOCAL_KINDS and _loaded_node_for(cap, loaded) is not None
    if cap.provider in _LOCAL_KINDS and not is_loaded:
        warnings.append(
            AssignmentIssue(
                slot=slot,
                model=model_key,
                code="not_loaded",
                message="Модель не найдена ни на одном локальном узле сейчас",
            )
        )
    thinking_state = _slot_thinking_state(slot, registry, model_key)
    thinking_requested = (
        payload.thinking if payload.thinking is not None else thinking_state["thinking_effective"]
    )
    thinking_level_requested = (
        payload.thinking_level
        if payload.thinking_level is not None
        else thinking_state["thinking_level_effective"]
    )
    thinking_payload_supported = bool(thinking_state["thinking_disable_supported"])
    if thinking_state["thinking_warning"]:
        warnings.append(
            AssignmentIssue(
                slot=slot,
                model=model_key,
                code="thinking_disable_not_guaranteed",
                message=thinking_state["thinking_warning"],
            )
        )

    if payload.dry_run:
        return SlotSmokeOut(
            ok=True,
            slot=slot,
            model=model_key,
            provider=cap.provider.value,
            provider_model=cap.provider_model,
            dry_run=True,
            thinking_requested=thinking_requested,
            thinking_payload_supported=thinking_payload_supported,
            warnings=warnings,
        )

    from app.ai.router import ai_router
    from app.ai.schemas import AIRequest, ChatMessage

    task = _slot_smoke_task(slot)
    request = AIRequest(
        task=task,
        messages=[ChatMessage(role="user", content="Ответь коротко: ok")],
        input_text="ok",
        # Та же логика, что в AIRouter.run: разрешение оператора снимает
        # пометку конфиденциальности, иначе проверка облачной модели падала бы
        # политикой на слоте, для которого облако уже открыто.
        confidential=_slot_effective_local_only(slot),
        allow_cloud=not cap.local_only,
        preferred_model=model_key,
        thinking=thinking_requested,
        thinking_level=thinking_level_requested,
        metadata={"documents": ["ok", "other"]} if task == AITask.RERANKING else {},
    )
    started = _time.perf_counter()
    try:
        response = await ai_router.run(request)
    except Exception as exc:  # noqa: BLE001
        return SlotSmokeOut(
            ok=False,
            slot=slot,
            model=model_key,
            provider=cap.provider.value,
            provider_model=cap.provider_model,
            dry_run=False,
            thinking_requested=thinking_requested,
            thinking_payload_supported=thinking_payload_supported,
            latency_ms=int((_time.perf_counter() - started) * 1000),
            warnings=warnings,
            error=str(exc),
        )
    if response.model != cap.provider_model:
        warnings.append(
            AssignmentIssue(
                slot=slot,
                model=model_key,
                code="smoke_used_fallback",
                message=f"Smoke ушёл на fallback model '{response.model}'",
            )
        )
    return SlotSmokeOut(
        ok=bool(response.text or response.data or response.embedding or response.scores),
        slot=slot,
        model=model_key,
        provider=response.provider.value,
        provider_model=response.model,
        dry_run=False,
        thinking_requested=thinking_requested,
        thinking_payload_supported=thinking_payload_supported,
        latency_ms=int((_time.perf_counter() - started) * 1000),
        warnings=warnings,
    )
