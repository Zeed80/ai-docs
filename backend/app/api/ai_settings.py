"""AI settings API — model management and config."""

import json
from pathlib import Path

import httpx
import structlog
import yaml
from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import update as sql_update
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai import model_runtime_store
from app.ai.agent_config import (
    BuiltinAgentConfig,
    BuiltinAgentConfigUpdate,
    get_builtin_agent_config,
    reset_builtin_agent_config,
    update_builtin_agent_config,
)
from app.ai.gateway_config import gateway_config
from app.ai.model_registry import ModelRegistry
from app.ai.policy_engine import is_full_access_mode
from app.ai.schemas import AITask, Modality
from app.auth.jwt import require_role
from app.auth.models import UserInfo, UserRole
from app.config import settings
from app.db.models import MemoryEmbeddingRecord
from app.db.session import get_db

router = APIRouter()
logger = structlog.get_logger()

_CONFIG_FILE = Path(__file__).parent.parent.parent / "data" / "ai_config.json"
_CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)

_REDIS_KEY = "ai_config"

_DEFAULT_CONFIG = {
    "model_agent": "qwen3.5:9b",
    "model_ocr": settings.ollama_model_ocr,
    "model_ocr_provider": "ollama",
    "model_reasoning": settings.ollama_model_reasoning,
    "model_reasoning_provider": "ollama",
    "model_vlm": settings.ollama_model_vlm,
    "model_vlm_provider": "ollama",
    # qwen3-embedding:8b via Ollama (4.4 GB, 4096-dim) — best quality for 24 GB VRAM.
    # Runs AFTER OCR completes (sequential pipeline), so no VRAM conflict.
    "embedding_model": "qwen3_embedding_8b_ollama",
    # LLM-as-reranker: a generate-capable model judges (query, document) pairs via
    # yes/no logprobs (true cross-encoder). Dedicated reranker GGUFs (qwen3-reranker,
    # bge-reranker) are broken on Ollama 0.30.x (zero vectors / crash), so we use a
    # small fast instruct model. See OllamaProvider.rerank.
    "reranker_model": "gemma4_e2b_ollama",
    "verify_model_1": settings.ollama_model_ocr,
    "verify_model_1_provider": "ollama",
    # Auto-approval gate: an invoice is auto-approved when the confidence of its
    # *significant* fields (amounts, line items, payment requisites) is at least
    # this threshold AND all control-digit checksums pass. Below it, the document
    # is held for human review with the low-confidence fields highlighted.
    # User-tunable from Settings → AI.
    # Catalog key of the large fallback model for re-extraction when primary OCR
    # produces arithmetic errors or misses mandatory fields.
    # Set via Settings → Models → OCR fallback. Resolved to raw name at use time.
    "model_ocr_fallback": None,
    "auto_approve_confidence_threshold": 0.95,
    # When on (default), every extracted invoice runs through auto-verification
    # so high-confidence documents are approved with no human action (minimal
    # intervention). A per-upload ``auto_verify`` flag overrides this default.
    "auto_verify_enabled": True,
    # Per-doc-type auto-approval toggles (non-invoice docs auto-approve when
    # classification confidence >= auto_approve_generic_confidence_threshold).
    "auto_approve_doc_types": {
        "invoice": True,
        "letter": True,
        "contract": True,
        "act": True,
        "waybill": True,
        "commercial_offer": True,
        "other": False,
    },
    "auto_approve_generic_confidence_threshold": 0.75,
    # Operator-chosen field names that should never block auto-approval.
    "auto_approve_ignored_fields": [],
    "turboquant_enabled": False,
    "turboquant_kv_cache_dtype": "turboquant_k8v4",
    "turboquant_max_model_len": 131072,
}


def _redis_get_config() -> dict | None:
    """Read config from Redis (shared between backend and workers)."""
    try:
        from app.utils.redis_client import get_sync_redis

        raw = get_sync_redis().get(_REDIS_KEY)
        if raw:
            return json.loads(raw)
    except Exception:
        pass
    return None


def _redis_set_config(cfg: dict) -> None:
    """Write config to Redis so all workers pick it up immediately."""
    try:
        from app.utils.redis_client import get_sync_redis

        get_sync_redis().set(_REDIS_KEY, json.dumps(cfg, ensure_ascii=False))
    except Exception as e:
        logger.warning("ai_config_redis_write_failed", error=str(e))


def get_ai_config() -> dict:
    # 1. Redis — shared across all containers
    redis_cfg = _redis_get_config()
    if redis_cfg:
        cfg = {**_DEFAULT_CONFIG, **redis_cfg}
        cfg.pop("verify_model_2", None)
        return cfg
    # 2. Local file fallback (backend container only)
    if _CONFIG_FILE.exists():
        try:
            file_cfg = json.loads(_CONFIG_FILE.read_text())
            # Migrate to Redis so workers can read it
            _redis_set_config(file_cfg)
            cfg = {**_DEFAULT_CONFIG, **file_cfg}
            cfg.pop("verify_model_2", None)
            return cfg
        except Exception:
            pass
    return dict(_DEFAULT_CONFIG)


def save_ai_config(cfg: dict) -> None:
    # File-first: ensures durable backup exists before workers read from Redis.
    # If Redis write fails, the file serves as ground truth on next load.
    _CONFIG_FILE.write_text(json.dumps(cfg, indent=2, ensure_ascii=False))
    try:
        _redis_set_config(cfg)
    except Exception:
        pass  # File is the authoritative backup; Redis is best-effort for workers


def _sync_ai_model_agent(model_name: str | None) -> None:
    """Mirror built-in agent model into ai_config for backward compatibility."""
    if not model_name:
        return
    cfg = get_ai_config()
    cfg["model_agent"] = str(model_name)
    cfg.pop("verify_model_2", None)
    save_ai_config(cfg)


# ── Models list ───────────────────────────────────────────────────────────────


@router.get("/models")
async def list_models() -> dict:
    ollama_url = settings.ollama_url
    error_detail: str | None = None
    models: list[dict] = []
    gpu_info: dict | None = None
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.get(f"{ollama_url}/api/tags")
            resp.raise_for_status()
            data = resp.json()
            models = sorted(
                [
                    {
                        "name": m["name"],
                        "size": m.get("size", 0),
                        "modified_at": m.get("modified_at", ""),
                        "parameter_size": m.get("details", {}).get("parameter_size", ""),
                        "family": m.get("details", {}).get("family", ""),
                    }
                    for m in data.get("models", [])
                ],
                key=lambda x: x["name"],
            )
            # Check GPU visibility via Ollama's /api/ps endpoint (shows running models + GPU)
            try:
                ps_resp = await client.get(f"{ollama_url}/api/ps")
                if ps_resp.status_code == 200:
                    ps_data = ps_resp.json()
                    gpu_info = {
                        "running_models": [
                            {"name": m.get("name"), "size_vram": m.get("size_vram", 0)}
                            for m in ps_data.get("models", [])
                        ],
                        "has_gpu": any(
                            m.get("size_vram", 0) > 0 for m in ps_data.get("models", [])
                        ),
                    }
            except Exception:
                gpu_info = None
    except Exception as e:
        error_detail = str(e)
        logger.warning("ollama_unavailable", url=ollama_url, error=error_detail)

    return {
        "models": models,
        "ollama_url": ollama_url,
        "ollama_available": error_detail is None,
        "ollama_error": error_detail,
        "gpu_info": gpu_info,
    }


# ── Pull model (streaming progress) ──────────────────────────────────────────


class PullRequest(BaseModel):
    name: str


@router.post("/models/pull")
async def pull_model(payload: PullRequest):
    """Pull a model from Ollama registry. Streams NDJSON progress."""

    async def _stream():
        try:
            async with httpx.AsyncClient(timeout=600) as client:
                async with client.stream(
                    "POST",
                    f"{settings.ollama_url}/api/pull",
                    json={"name": payload.name, "stream": True},
                ) as resp:
                    if resp.status_code >= 400:
                        err = await resp.aread()
                        yield json.dumps({"status": "error", "error": err.decode()}) + "\n"
                        return
                    async for line in resp.aiter_lines():
                        if line:
                            yield line + "\n"
        except Exception as e:
            yield json.dumps({"status": "error", "error": str(e)}) + "\n"

    return StreamingResponse(_stream(), media_type="application/x-ndjson")


# ── Delete model ──────────────────────────────────────────────────────────────


@router.delete("/models/{model_name:path}")
async def delete_model(model_name: str) -> dict:
    try:
        async with httpx.AsyncClient(timeout=30) as client:
            resp = await client.request(
                "DELETE",
                f"{settings.ollama_url}/api/delete",
                json={"name": model_name},
            )
            if resp.status_code == 404:
                raise HTTPException(status_code=404, detail="Model not found")
            resp.raise_for_status()
            return {"deleted": model_name}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=503, detail=str(e))


# ── Config CRUD ───────────────────────────────────────────────────────────────


def _with_cad_upscale(cfg: dict) -> dict:
    """Конфигурация плюс итоговые параметры улучшения листа для экрана настроек.

    Хранятся только поля ``cad_upscale_*``, заданные оператором; ``cad_upscale``
    в ответе — что реально применится (с умолчаниями окружения) и пределы.
    """
    from app.ai.cad_recognize.sheet_upscale import LIMITS, upscale_options
    from app.ai.confidence import get_field_importance_schema

    options = upscale_options(
        {},
        cfg,
        env_enabled=settings.cad_auto_upscale,
        env_timeout_s=settings.cad_upscale_timeout_s,
    )
    return {
        **cfg,
        "field_importance": get_field_importance_schema(cfg.get("auto_approve_ignored_fields")),
        "cad_upscale": {
            **options.as_event(),
            "env_enabled": settings.cad_auto_upscale,
            "limits": {key: list(bounds) for key, bounds in LIMITS.items()},
        },
    }


@router.get("/config")
async def get_config() -> dict:
    return _with_cad_upscale(get_ai_config())


@router.get("/config/status")
async def get_config_status() -> dict:
    cfg = get_ai_config()
    warnings: list[str] = []
    installed_models: set[str] = set()
    installed_model_aliases: set[str] = set()
    ollama_available = False

    try:
        async with httpx.AsyncClient(timeout=5) as client:
            resp = await client.get(f"{settings.ollama_url}/api/tags")
            resp.raise_for_status()
            installed_models = {item.get("name", "") for item in resp.json().get("models", [])}
            installed_model_aliases = {
                model.removesuffix(":latest") for model in installed_models if model
            } | installed_models
            ollama_available = True
    except Exception as exc:
        warnings.append(f"Ollama unavailable: {exc}")

    for key in ("model_agent", "model_ocr", "model_reasoning", "model_vlm"):
        model_name = cfg.get(key)
        if model_name and installed_models and model_name not in installed_model_aliases:
            warnings.append(f"{key} points to a missing Ollama model: {model_name}")

    registry = ModelRegistry.from_yaml("backend/app/ai/config/model_registry.yaml")
    registry_warnings: list[str] = []
    for key in ("embedding_model", "reranker_model"):
        model_key = cfg.get(key)
        if not model_key:
            continue
        try:
            model = registry.get_model(model_key)
        except KeyError:
            registry_warnings.append(f"{key} is not in model registry: {model_key}")
            continue
        if (
            model.provider == "ollama"
            and installed_models
            and model.provider_model not in installed_model_aliases
        ):
            registry_warnings.append(
                f"{key} provider model is not installed in Ollama: {model.provider_model}"
            )

    warnings.extend(registry_warnings)
    return {
        "ok": not warnings,
        "ollama_available": ollama_available,
        "installed_models": sorted(installed_models),
        "config": cfg,
        "warnings": warnings,
    }


class ConfigUpdate(BaseModel):
    # Which skills the chat agent may see. Kept here rather than in gateway.yml
    # because the file is read-only in the deployment.
    exposed_skills: list[str] | None = None
    model_agent: str | None = None
    model_ocr: str | None = None
    model_ocr_provider: str | None = None
    model_reasoning: str | None = None
    model_reasoning_provider: str | None = None
    model_vlm: str | None = None
    model_vlm_provider: str | None = None
    embedding_model: str | None = None
    reranker_model: str | None = None
    verify_model_1: str | None = None
    verify_model_1_provider: str | None = None
    model_ocr_fallback: str | None = None
    auto_approve_confidence_threshold: float | None = None
    auto_verify_enabled: bool | None = None
    auto_approve_doc_types: dict[str, bool] | None = None
    auto_approve_generic_confidence_threshold: float | None = Field(default=None, ge=0.5, le=0.99)
    auto_approve_ignored_fields: list[str] | None = None
    turboquant_enabled: bool | None = None
    turboquant_kv_cache_dtype: str | None = None
    turboquant_max_model_len: int | None = None
    # Улучшение грубого листа перед оцифровкой (SeedVR2). null — вернуть
    # решение окружению (CAD_AUTO_UPSCALE). Пределы — sheet_upscale.LIMITS.
    cad_upscale_enabled: bool | None = None
    cad_upscale_min_line_px: float | None = Field(default=None, ge=2.0, le=12.0)
    cad_upscale_max_factor: int | None = Field(default=None, ge=2, le=8)
    cad_upscale_timeout_s: float | None = Field(default=None, ge=60.0, le=3600.0)
    cad_upscale_min_agreement: float | None = Field(default=None, ge=0.5, le=0.95)


@router.patch("/config")
async def update_config(
    payload: ConfigUpdate,
    db: AsyncSession = Depends(get_db),
) -> dict:
    cfg = get_ai_config()
    previous_embedding_model = cfg.get("embedding_model")
    update = payload.model_dump(include=payload.model_fields_set)
    cfg.update(update)
    cfg.pop("verify_model_2", None)
    save_ai_config(cfg)
    if "model_agent" in update and update["model_agent"]:
        update_builtin_agent_config(BuiltinAgentConfigUpdate(model=str(update["model_agent"])))
        await model_runtime_store.persist_current_agent_config(db)
        await db.commit()
    if (
        payload.embedding_model
        and previous_embedding_model
        and payload.embedding_model != previous_embedding_model
    ):
        await db.execute(
            sql_update(MemoryEmbeddingRecord)
            .where(MemoryEmbeddingRecord.status.in_(["queued", "indexed"]))
            .values(status="stale")
        )
        await db.commit()
    logger.info("ai_config_updated", **update)
    return _with_cad_upscale(cfg)


# ── Built-in agent config ────────────────────────────────────────────────────


@router.get("/agent-config", response_model=BuiltinAgentConfig)
async def get_agent_config() -> BuiltinAgentConfig:
    return get_builtin_agent_config()


@router.patch("/agent-config", response_model=BuiltinAgentConfig)
async def patch_agent_config(
    payload: BuiltinAgentConfigUpdate,
    db: AsyncSession = Depends(get_db),
) -> BuiltinAgentConfig:
    config = update_builtin_agent_config(payload)
    await model_runtime_store.persist_current_agent_config(db)
    await db.commit()
    if payload.model is not None:
        _sync_ai_model_agent(payload.model)
    logger.info("builtin_agent_config_updated", **payload.model_dump(exclude_unset=True))
    return config


@router.post("/agent-config/reset", response_model=BuiltinAgentConfig)
async def reset_agent_config(db: AsyncSession = Depends(get_db)) -> BuiltinAgentConfig:
    config = reset_builtin_agent_config()
    _sync_ai_model_agent(config.model)
    await model_runtime_store.persist_current_agent_config(db)
    await db.commit()
    logger.info("builtin_agent_config_reset")
    return config


@router.get("/agent-skills")
async def list_agent_skills() -> dict:
    config = get_builtin_agent_config()
    approval_gates = set(config.approval_gates)
    full_access = is_full_access_mode(config)

    # Capabilities mode: return capabilities, not raw registry endpoints
    if gateway_config.skills_mode == "capabilities":
        if not gateway_config.capabilities_path.exists():
            return {"skills": [], "mode": "capabilities"}
        from app.ai.capability_manifest import load_capability_manifest

        skills = []
        for cap in load_capability_manifest().capabilities:
            gate_actions = cap.gate_actions
            skills.append(
                {
                    "name": cap.name,
                    "description": cap.description.strip()[:200],
                    "method": cap.method,
                    "path": cap.path or f"/api/agent/cap/{cap.name}",
                    "enabled": True,
                    "approval_required": False if full_access else bool(gate_actions),
                    "gate_actions": gate_actions,
                }
            )
        return {"skills": skills, "mode": "capabilities"}

    # Legacy registry mode: deduplicate by name
    registry_path = gateway_config.registry_path
    if not registry_path.exists():
        return {"skills": [], "mode": "registry"}
    data = yaml.safe_load(registry_path.read_text(encoding="utf-8")) or {}
    exposed = set(config.exposed_skills)
    seen: set[str] = set()
    skills = []
    for skill in data.get("skills") or data.get("tools") or []:
        name = skill.get("name")
        if not name or name in seen:
            continue
        seen.add(name)
        skills.append(
            {
                "name": name,
                "description": skill.get("description", ""),
                "method": skill.get("method", ""),
                "path": skill.get("path", ""),
                "enabled": name in exposed,
                "approval_required": False if full_access else (name in approval_gates),
            }
        )
    return {"skills": skills, "mode": "registry"}


@router.get("/embedding-profile")
async def get_embedding_profile() -> dict:
    from app.ai.embeddings import get_active_embedding_profile

    return get_active_embedding_profile().__dict__


class VectorReindexResult(BaseModel):
    """What a switch of the embedding model actually rebuilt."""

    model_key: str
    dimension: int
    documents_indexed: int = 0
    catalog_indexed: int = 0
    recipe_triggers_indexed: int = 0
    connector_triggers_indexed: int = 0
    errors: list[str] = []
    message: str = ""


@router.post("/vector-reindex", response_model=VectorReindexResult)
async def reindex_vector_stores(db: AsyncSession = Depends(get_db)) -> VectorReindexResult:
    """Rebuild every vector store for the CURRENTLY assigned embedding model.

    Changing the embedding model changes the vector dimension, and the stores
    do not follow on their own: name-scoped collections (documents, recipe and
    connector triggers) start empty under the new name, while the fixed-name
    ones (tool_catalog, drawings) keep the old dimension and reject writes.
    Both symptoms are silent — searches simply stop finding things — so this
    is one explicit button that puts everything back on the active profile.
    """
    from app.ai import connectors as connectors_module
    from app.ai import recipes as recipes_module
    from app.ai.embeddings import get_active_embedding_profile

    profile = get_active_embedding_profile()
    errors: list[str] = []

    documents_indexed = 0
    try:
        from app.api.memory import (
            index_active_memory_embeddings,
            rebuild_active_memory_embeddings,
        )
        from app.domain.graph import (
            MemoryEmbeddingIndexRequest,
            MemoryEmbeddingRebuildRequest,
        )

        await rebuild_active_memory_embeddings(MemoryEmbeddingRebuildRequest(limit=5000), db)
        while True:
            batch = await index_active_memory_embeddings(MemoryEmbeddingIndexRequest(limit=500), db)
            if not batch.indexed:
                break
            documents_indexed += batch.indexed
    except Exception as exc:  # noqa: BLE001 — report, don't abort the rest
        errors.append(f"documents: {str(exc)[:200]}")

    catalog_indexed = 0
    try:
        from app.api.tool_catalog import ReindexCatalogRequest, reindex_catalog

        result = await reindex_catalog(ReindexCatalogRequest(), db)
        catalog_indexed = result.entries_indexed
    except Exception as exc:  # noqa: BLE001
        errors.append(f"tool_catalog: {str(exc)[:200]}")

    recipe_triggers = connector_triggers = 0
    try:
        recipe_triggers = (await recipes_module.reindex_all_triggers(db))["triggers_indexed"]
    except Exception as exc:  # noqa: BLE001
        errors.append(f"recipes: {str(exc)[:200]}")
    try:
        connector_triggers = (await connectors_module.reindex_all_triggers(db))["triggers_indexed"]
    except Exception as exc:  # noqa: BLE001
        errors.append(f"connectors: {str(exc)[:200]}")

    try:
        from app.vector.qdrant_store import sync_qdrant_aliases_and_hygiene

        sync_qdrant_aliases_and_hygiene(prune_empty_inactive=True, prune_inactive_triggers=False)
    except Exception as exc:  # noqa: BLE001
        errors.append(f"vector_hygiene: {str(exc)[:200]}")

    return VectorReindexResult(
        model_key=profile.model_key,
        dimension=profile.dimension,
        documents_indexed=documents_indexed,
        catalog_indexed=catalog_indexed,
        recipe_triggers_indexed=recipe_triggers,
        connector_triggers_indexed=connector_triggers,
        errors=errors,
        message=(
            f"Переиндексировано под «{profile.model_key}» ({profile.dimension} измерений): "
            f"документы {documents_indexed}, каталог {catalog_indexed}, "
            f"триггеры рецептов {recipe_triggers}, коннекторов {connector_triggers}."
            + (f" Ошибки: {'; '.join(errors)}" if errors else "")
        ),
    )


class VectorHygieneRequest(BaseModel):
    reindex_triggers: bool = True
    prune_empty_inactive: bool = True
    prune_inactive_triggers: bool = False


@router.get("/vector-health")
async def get_vector_health() -> dict:
    """Inspect live Qdrant collections, aliases, and split scopes vs active embedding profile."""
    from app.vector.qdrant_store import inspect_qdrant_vector_health

    return inspect_qdrant_vector_health()


@router.post("/vector-hygiene")
async def run_vector_hygiene(
    req: VectorHygieneRequest = VectorHygieneRequest(),
    db: AsyncSession = Depends(get_db),
    _admin: UserInfo = Depends(require_role(UserRole.admin)),
) -> dict:
    """Sync Qdrant active-profile aliases, optionally reindex triggers, and prune safe orphans."""
    from app.ai import connectors as connectors_module
    from app.ai import recipes as recipes_module
    from app.vector.qdrant_store import sync_qdrant_aliases_and_hygiene

    errors: list[str] = []
    recipe_triggers = 0
    connector_triggers = 0
    if req.reindex_triggers:
        try:
            recipe_triggers = (await recipes_module.reindex_all_triggers(db))["triggers_indexed"]
        except Exception as exc:  # noqa: BLE001
            errors.append(f"recipes: {str(exc)[:200]}")
        try:
            connector_triggers = (await connectors_module.reindex_all_triggers(db))[
                "triggers_indexed"
            ]
        except Exception as exc:  # noqa: BLE001
            errors.append(f"connectors: {str(exc)[:200]}")

    allow_trigger_prune = req.prune_inactive_triggers and not errors
    report = sync_qdrant_aliases_and_hygiene(
        prune_empty_inactive=req.prune_empty_inactive,
        prune_inactive_triggers=allow_trigger_prune,
    )
    report["recipe_triggers_reindexed"] = recipe_triggers
    report["connector_triggers_reindexed"] = connector_triggers
    report["errors"] = errors
    return report


@router.get("/models/capabilities")
async def list_model_capabilities() -> dict:
    """List registry models with embedding/reranker capabilities."""
    registry = ModelRegistry.from_yaml("backend/app/ai/config/model_registry.yaml")
    return {
        "models": [model.model_dump(mode="json") for model in registry.models.values()],
        "routes": {
            task.value: route.model_dump(mode="json")
            for task, route in registry.routes.items()
            if task in {AITask.EMBEDDING, AITask.RERANKING}
        },
    }


@router.get("/models/discover")
async def discover_local_model_capabilities() -> dict:
    """Discover local Ollama models and infer initial embedding/reranker metadata."""
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.get(f"{settings.ollama_url}/api/tags")
            resp.raise_for_status()
            data = resp.json()
    except Exception as e:
        raise HTTPException(status_code=503, detail=f"Ollama unavailable: {e}")

    discovered = []
    for item in data.get("models", []):
        name = item.get("name", "")
        details = item.get("details", {})
        family = details.get("family") or ""
        modalities = ["text"]
        if any(token in name.lower() for token in ("embed", "bge", "e5", "nomic")):
            modalities = [Modality.EMBEDDING.value]
        discovered.append(
            {
                "name": name,
                "provider": "ollama",
                "provider_model": name,
                "modalities": modalities,
                "model_family": family,
                "parameter_size": details.get("parameter_size", ""),
                "capability_source": "discovered",
                "embedding_dimension": _known_embedding_dimension(name),
                "distance_metric": "cosine",
                "normalize_embeddings": True,
                "supports_batching": Modality.EMBEDDING.value in modalities,
            }
        )
    return {"models": discovered}


def _known_embedding_dimension(model_name: str) -> int | None:
    name = model_name.lower()
    if "nomic-embed-text" in name:
        return 768
    if "multilingual-e5-large" in name:
        return 1024
    if "bge-m3" in name:
        return 1024
    return None
