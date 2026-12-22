"""Who owns the GPU right now: GPU-Ollama or Strata.

Strata fills the whole card with its expert cache and keeps 30-50 GB of
experts in RAM; a GPU-Ollama model loaded beside it does not fail loudly —
Ollama quietly spills it to CPU and the RAM it takes is the RAM Strata's
experts live in. So the two are never run side by side: the operator switches
the GPU between them (``/api/local-models/strata/switch``) and this module is
the single answer to "may this call go out now?".

Scope of the guard: the GPU Ollama node is the DEFAULT Ollama node (the
host server). Extra Ollama nodes — the CPU node for embeddings/reranking,
other machines — are unaffected by the switch.

An unreadable owner is *unknown*, not "ollama": a Redis blip must not start
refusing calls to a Strata that is actually serving.
"""

from __future__ import annotations

import structlog

logger = structlog.get_logger()

OWNER_KEY = "gpu_runtime:owner"
OLLAMA = "ollama"
STRATA = "strata"
OWNERS = (OLLAMA, STRATA)
_AUTO: object = object()
# The model Strata serves (its family's served name, e.g. "qwen3.6-35b-a3b").
# Strata answers to ANY model name, so a slot left on another Strata family
# would silently get this one; the guard refuses it with the reason instead.
STRATA_MODEL_KEY = "gpu_runtime:strata_model"
# Active Strata-family engine: "strata" (Niko1221/Strata), "maya" (mw00/project-maya),
# or "seppia" (sfumato-ai/seppia).
STRATA_ENGINE_KEY = "gpu_runtime:strata_engine"
STRATA_ENGINES = ("strata", "maya", "seppia")


def engine_display_name(engine: str | None = None) -> str:
    """Human-readable name for a Strata-family GPU engine."""
    eff = engine if engine is not None else strata_engine()
    if eff == "maya":
        return "Project Maya"
    if eff == "seppia":
        return "Seppia"
    return "Strata"


class GpuRuntimeUnavailable(RuntimeError):
    """The call targets the runtime that does not own the GPU right now."""


def _owner_key(device_id: int = 0) -> str:
    if device_id < 0:
        raise ValueError(f"Invalid GPU device_id: {device_id}")
    return OWNER_KEY if device_id == 0 else f"{OWNER_KEY}:gpu{device_id}"


def current_owner(device_id: int = 0) -> str | None:
    """``"ollama"`` / ``"strata"``; ``"ollama"`` when never switched; None if unreadable."""
    try:
        from app.utils.redis_client import get_sync_redis

        raw = get_sync_redis().get(_owner_key(device_id))
    except Exception as exc:  # noqa: BLE001 — unknown, not a decision
        logger.warning("gpu_runtime_owner_unreadable", device_id=device_id, error=str(exc)[:200])
        return None
    if raw is None:
        return OLLAMA
    value = raw.decode() if isinstance(raw, bytes) else str(raw)
    return value if value in OWNERS else OLLAMA


def set_owner(owner: str, device_id: int = 0) -> None:
    if owner not in OWNERS:
        raise ValueError(f"unknown GPU runtime: {owner}")
    from app.utils.redis_client import get_sync_redis

    get_sync_redis().set(_owner_key(device_id), owner)
    logger.info("gpu_runtime_owner_set", owner=owner, device_id=device_id)


def strata_model() -> str | None:
    """The served model's name; None when never published or unreadable (= refuse nothing)."""
    try:
        from app.utils.redis_client import get_sync_redis

        raw = get_sync_redis().get(STRATA_MODEL_KEY)
    except Exception as exc:  # noqa: BLE001
        logger.warning("gpu_runtime_strata_model_unreadable", error=str(exc)[:200])
        return None
    if not raw:
        return None
    return raw.decode() if isinstance(raw, bytes) else str(raw)


def set_strata_model(name: str) -> None:
    from app.utils.redis_client import get_sync_redis

    get_sync_redis().set(STRATA_MODEL_KEY, name)


def strata_engine() -> str:
    """Active Strata-family engine: ``"strata"``, ``"maya"``, or ``"seppia"`` (defaults to ``"strata"``)."""
    try:
        from app.utils.redis_client import get_sync_redis

        raw = get_sync_redis().get(STRATA_ENGINE_KEY)
    except Exception as exc:  # noqa: BLE001
        logger.warning("gpu_runtime_strata_engine_unreadable", error=str(exc)[:200])
        return "strata"
    if not raw:
        return "strata"
    value = raw.decode() if isinstance(raw, bytes) else str(raw)
    return value if value in STRATA_ENGINES else "strata"


def set_strata_engine(engine: str) -> None:
    if engine not in STRATA_ENGINES:
        raise ValueError(f"unknown Strata engine: {engine}")
    from app.utils.redis_client import get_sync_redis

    get_sync_redis().set(STRATA_ENGINE_KEY, engine)


def _norm(url: str | None) -> str:
    return (url or "").strip().rstrip("/").removesuffix("/v1").lower()


def is_gpu_ollama(base_url: str | None) -> bool:
    """Is ``base_url`` the default (GPU) Ollama node?"""
    if not base_url:
        return True
    try:
        from app.ai.provider_registry import _default_instance
        from app.ai.schemas import ProviderKind

        default = _default_instance(ProviderKind.OLLAMA).base_url
    except Exception:  # noqa: BLE001
        from app.config import settings

        default = settings.ollama_url
    return _norm(base_url) == _norm(default)


def is_embedded_strata(base_url: str | None) -> bool:
    """Is ``base_url`` the host-managed embedded Strata/Maya/Seppia container?"""
    if not base_url:
        return True
    from app.config import settings

    target = _norm(base_url)
    embedded = {
        _norm(settings.strata_url),
        _norm(settings.maya_url),
        _norm(settings.seppia_url),
    }
    embedded.discard("")
    return target in embedded


def _resolve_ollama_device_from_registry(base_url: str | None) -> tuple[bool, int | None]:
    """Return ``(explicit, device_id)`` when ``base_url`` has ``extra['gpu_device']``."""
    if not base_url:
        return False, None
    try:
        from app.ai.provider_registry import list_instances
        from app.ai.schemas import ProviderKind

        target = _norm(base_url)
        for inst in list_instances(ProviderKind.OLLAMA):
            if _norm(inst.base_url) == target and "gpu_device" in (inst.extra or {}):
                return True, inst.gpu_device_id
    except Exception:  # noqa: BLE001
        pass
    return False, None


def check_call(
    provider: str,
    base_url: str | None = None,
    model: str | None = None,
    *,
    device_id: int | None = _AUTO,  # type: ignore[assignment]
) -> None:
    """Raise ``GpuRuntimeUnavailable`` if ``provider`` may not be called now.

    ``model`` (Strata only): the provider model the call asks for — refused
    when Strata holds another one.
    """
    if provider not in (OLLAMA, STRATA):
        return
    if device_id is None:
        return

    eff_device: int | None
    if device_id is _AUTO:
        if provider == OLLAMA:
            explicit, resolved_dev = _resolve_ollama_device_from_registry(base_url)
            if explicit:
                eff_device = resolved_dev
            elif is_gpu_ollama(base_url):
                eff_device = 0
            else:
                return
        else:
            if not is_embedded_strata(base_url):
                return
            eff_device = 0
    else:
        eff_device = int(device_id)

    if eff_device is None:
        return

    owner = current_owner() if eff_device == 0 else current_owner(device_id=eff_device)
    if owner is None:
        return
    eng_name = engine_display_name()
    if provider == STRATA and owner != STRATA:
        raise GpuRuntimeUnavailable(
            f"{eng_name} выключена: видеокарта отдана Ollama. Включите {eng_name} в «Модели → "
            "Провайдеры» или назначьте слот на модель Ollama."
        )
    if provider == OLLAMA and owner == STRATA:
        raise GpuRuntimeUnavailable(
            f"Видеокарта отдана {eng_name}: модели Ollama на GPU сейчас не запускаются. "
            f"Назначьте слот на {eng_name} или переключите видеокарту обратно на Ollama "
            "в «Модели → Провайдеры»."
        )
    if provider == STRATA and model:
        served = strata_model()
        if served and model.strip().lower() != served.strip().lower():
            raise GpuRuntimeUnavailable(
                f"В {eng_name} сейчас загружена {served}, а вызов просит {model}. Загрузите нужную "
                f"модель в {eng_name} («Модели → Провайдеры») или переназначьте слот."
            )
