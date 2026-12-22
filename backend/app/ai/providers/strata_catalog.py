"""Versioned, fail-closed catalog of models supported by Strata.

The catalog contains data only: runtime behavior is selected through local
enums, never through shell arguments or paths supplied by an upstream source.
The helpers at the bottom deliberately retain the shape of the legacy
``FAMILIES``/``QUANTS`` mappings so lifecycle code can migrate incrementally.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.ai.schemas import Modality, ModelCapability, ModelStatus, ProviderKind

BUNDLED_CATALOG_PATH = (
    Path(__file__).resolve().parents[1] / "config" / "strata_official_catalog.v1.json"
)

MAX_MODEL_SIZE_GB = 1_000_000.0
MAX_CONTEXT_TOKENS = 10_000_000

_SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_SAFE_SERVED_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]*$")
_SAFE_TAG = re.compile(r"^(?:[A-Za-z0-9][A-Za-z0-9._-]*)?$")
_VERSION = re.compile(r"^[0-9]+(?:\.[0-9]+){0,3}(?:[-+][0-9A-Za-z.-]+)?$")
_CAPABILITY_FIELDS = set(ModelCapability.model_fields) - {"name", "provider", "provider_model"}

EngineKind = Literal["strata", "maya", "seppia"]
FamilyKind = Literal["pack", "budget", "own", "mem_total", "shape", "maya", "seppia", "unknown"]
RuntimeProfile = Literal[
    "flash_next_pack",
    "unsloth_budget",
    "qwen36_own",
    "gyro_gguf",
    "nvfp4_pack",
    "hy4_shape",
    "inkling_shape",
    "ling32_shape",
    "qwen4_shape",
    "nemochonk_shape",
    "generic_shape",
    "maya_glm",
    "maya_ds4",
    "maya_mm3",
    "maya_pack",
    "maya_ling",
    "maya_qwen4",
    "maya_qwen",
    "maya_nemochonk",
    "seppia_qwen4",
    "seppia_nemochonk",
    "seppia_inkling2",
    "seppia_qwen36",
    "seppia_deepseek",
    "unknown",
]
SetupPolicy = Literal["default", "disable_experimental_speed_projection", "unknown"]
DiskLayout = Literal["strata_standard", "maya_shared", "seppia_shared", "unknown"]
CatalogOrigin = Literal["official", "retired", "bundled"]


class CatalogValidationError(ValueError):
    """An update would change stable identity or violate catalog invariants."""


class _CatalogModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


def _validate_safe_id(value: str, *, served_name: bool = False, tag: bool = False) -> str:
    pattern = _SAFE_TAG if tag else _SAFE_SERVED_NAME if served_name else _SAFE_ID
    if not pattern.fullmatch(value) or ".." in value:
        raise ValueError(f"unsafe catalog identifier: {value!r}")
    return value


def _validate_version(value: str | None) -> str | None:
    if value is not None and not _VERSION.fullmatch(value):
        raise ValueError(f"invalid Strata version requirement: {value!r}")
    return value


def _validate_parallel_choices(value: list[int] | None) -> list[int] | None:
    if value is None:
        return None
    cleaned: list[int] = []
    for item in value:
        if isinstance(item, bool) or not isinstance(item, int) or not (1 <= item <= 256):
            raise ValueError(f"invalid parallel choice: {item!r}")
        cleaned.append(item)
    if not cleaned:
        raise ValueError("parallel_choices must not be empty")
    return sorted(set(cleaned))


_ALLOWED_DRAFTING_VALUES = frozenset(
    {
        "auto",
        "on",
        "off",
        "mtp",
        "dflash2",
        "dfly2",
        "dspark",
        "lookup",
        "mtp+lookup",
        "dspark+lookup",
    }
)
_ALLOWED_KV_VALUES = frozenset({"f16", "q8", "q4"})
_ALLOWED_VISION_DEVICES = frozenset({"gpu", "cpu", "auto"})
_ALLOWED_SAMPLING_KEYS = frozenset(
    {
        "temperature",
        "top_p",
        "top_k",
        "min_p",
        "presence_penalty",
        "frequency_penalty",
        "repetition_penalty",
    }
)


def _validate_context_choices(value: list[int] | None) -> list[int] | None:
    if value is None:
        return None
    cleaned: list[int] = []
    for item in value:
        if (
            isinstance(item, bool)
            or not isinstance(item, int)
            or not (1024 <= item <= MAX_CONTEXT_TOKENS)
        ):
            raise ValueError(f"invalid context choice: {item!r}")
        cleaned.append(item)
    if not cleaned:
        raise ValueError("context_choices must not be empty")
    return sorted(set(cleaned))


def _validate_str_choices(
    value: list[str] | None, allowed: frozenset[str], field_name: str
) -> list[str] | None:
    if value is None:
        return None
    cleaned: list[str] = []
    for item in value:
        norm = str(item).strip().lower()
        if norm not in allowed:
            raise ValueError(f"invalid {field_name} choice: {item!r}")
        if norm not in cleaned:
            cleaned.append(norm)
    if not cleaned:
        raise ValueError(f"{field_name} must not be empty")
    return cleaned


def _validate_default_sampling(
    value: dict[str, float | int] | None,
) -> dict[str, float | int] | None:
    if value is None:
        return None
    out: dict[str, float | int] = {}
    for k, v in value.items():
        if k not in _ALLOWED_SAMPLING_KEYS:
            raise ValueError(f"unknown default_sampling field: {k!r}")
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            raise ValueError(f"invalid default_sampling value for {k!r}")
        out[k] = v
    return out


class StrataFamily(_CatalogModel):
    id: str = Field(min_length=1, max_length=160)
    title: str = Field(min_length=1, max_length=300)
    about: str = Field(max_length=4000)
    tag: str = Field(max_length=160)
    engine: EngineKind = "strata"
    kind: FamilyKind
    catalog_key: str = Field(min_length=1, max_length=200)
    served_name: str = Field(min_length=1, max_length=240)
    runtime_profile: RuntimeProfile
    setup_policy: SetupPolicy
    disk_layout: DiskLayout
    min_version: str | None = Field(default=None, max_length=80)
    upstream_present: bool
    origin: CatalogOrigin
    available: bool = True
    unavailable_reason: str | None = Field(default=None, max_length=1000)
    feed: bool = False
    parallel_max: int | None = Field(default=None, ge=1, le=256)
    parallel_choices: list[int] | None = None
    context_choices: list[int] | None = None
    drafting_choices: list[str] | None = None
    kv_type_choices: list[str] | None = None
    vision_device_choices: list[str] | None = None
    supports_vram_reserve: bool | None = None
    default_sampling: dict[str, float | int] | None = None
    capability: dict[str, Any] = Field(default_factory=dict)

    @field_validator("id", "catalog_key")
    @classmethod
    def _safe_ids(cls, value: str) -> str:
        return _validate_safe_id(value)

    @field_validator("served_name")
    @classmethod
    def _safe_served_name(cls, value: str) -> str:
        return _validate_safe_id(value, served_name=True)

    @field_validator("tag")
    @classmethod
    def _safe_tag(cls, value: str) -> str:
        return _validate_safe_id(value, tag=True)

    @field_validator("min_version")
    @classmethod
    def _valid_version(cls, value: str | None) -> str | None:
        return _validate_version(value)

    @field_validator("parallel_choices")
    @classmethod
    def _valid_parallel_choices(cls, value: list[int] | None) -> list[int] | None:
        return _validate_parallel_choices(value)

    @field_validator("context_choices")
    @classmethod
    def _valid_context_choices(cls, value: list[int] | None) -> list[int] | None:
        return _validate_context_choices(value)

    @field_validator("drafting_choices")
    @classmethod
    def _valid_drafting_choices(cls, value: list[str] | None) -> list[str] | None:
        return _validate_str_choices(value, _ALLOWED_DRAFTING_VALUES, "drafting_choices")

    @field_validator("kv_type_choices")
    @classmethod
    def _valid_kv_type_choices(cls, value: list[str] | None) -> list[str] | None:
        return _validate_str_choices(value, _ALLOWED_KV_VALUES, "kv_type_choices")

    @field_validator("vision_device_choices")
    @classmethod
    def _valid_vision_device_choices(cls, value: list[str] | None) -> list[str] | None:
        return _validate_str_choices(value, _ALLOWED_VISION_DEVICES, "vision_device_choices")

    @field_validator("default_sampling")
    @classmethod
    def _valid_default_sampling(
        cls, value: dict[str, float | int] | None
    ) -> dict[str, float | int] | None:
        return _validate_default_sampling(value)

    @field_validator("capability")
    @classmethod
    def _valid_capability(cls, value: dict[str, Any]) -> dict[str, Any]:
        unknown = set(value) - _CAPABILITY_FIELDS
        if unknown:
            names = ", ".join(sorted(unknown))
            raise ValueError(f"unknown ModelCapability fields: {names}")
        # Validate curated data at the catalog boundary. ModelCapability itself
        # ignores extras for historical reasons, hence the explicit set check.
        ModelCapability(
            name="catalog-validation",
            provider=ProviderKind.STRATA,
            provider_model="catalog-validation",
            **value,
        )
        return value


class StrataVariant(_CatalogModel):
    id: str = Field(min_length=1, max_length=160)
    setup_id: str = Field(min_length=1, max_length=160)
    family: str = Field(min_length=1, max_length=160)
    model: str = Field(min_length=1, max_length=160)
    label: str = Field(min_length=1, max_length=500)
    download_gb: float = Field(gt=0, le=MAX_MODEL_SIZE_GB, allow_inf_nan=False)
    experts_gb: float | None = Field(default=None, gt=0, le=MAX_MODEL_SIZE_GB, allow_inf_nan=False)
    ram_gb: float = Field(gt=0, le=MAX_MODEL_SIZE_GB, allow_inf_nan=False)
    prepare_gb: float | None = Field(default=None, gt=0, le=MAX_MODEL_SIZE_GB, allow_inf_nan=False)
    format: str | None = Field(default=None, max_length=40)
    mem_total: bool = False
    available: bool = True
    unavailable_reason: str | None = Field(default=None, max_length=1000)
    default_context: int = Field(default=65536, gt=0, le=MAX_CONTEXT_TOKENS)
    recommended_context: int | None = Field(default=None, gt=0, le=MAX_CONTEXT_TOKENS)
    min_version: str | None = Field(default=None, max_length=80)
    engine_min: str | None = Field(default=None, max_length=80)
    engine: EngineKind | None = None
    model_group: str | None = Field(default=None, max_length=200)
    quant_source: str | None = Field(default=None, max_length=120)
    recommended_params: dict[str, Any] | None = None
    parallel_max: int | None = Field(default=None, ge=1, le=256)
    parallel_choices: list[int] | None = None
    context_choices: list[int] | None = None
    drafting_choices: list[str] | None = None
    kv_type_choices: list[str] | None = None
    vision_device_choices: list[str] | None = None
    supports_vram_reserve: bool | None = None
    upstream_present: bool
    origin: CatalogOrigin

    @field_validator("id", "setup_id", "family", "model")
    @classmethod
    def _safe_ids(cls, value: str) -> str:
        return _validate_safe_id(value)

    @field_validator("min_version", "engine_min")
    @classmethod
    def _valid_version(cls, value: str | None) -> str | None:
        return _validate_version(value)

    @field_validator("parallel_choices")
    @classmethod
    def _valid_parallel_choices(cls, value: list[int] | None) -> list[int] | None:
        return _validate_parallel_choices(value)

    @field_validator("context_choices")
    @classmethod
    def _valid_variant_context_choices(cls, value: list[int] | None) -> list[int] | None:
        return _validate_context_choices(value)

    @field_validator("drafting_choices")
    @classmethod
    def _valid_variant_drafting_choices(cls, value: list[str] | None) -> list[str] | None:
        return _validate_str_choices(value, _ALLOWED_DRAFTING_VALUES, "drafting_choices")

    @field_validator("kv_type_choices")
    @classmethod
    def _valid_variant_kv_type_choices(cls, value: list[str] | None) -> list[str] | None:
        return _validate_str_choices(value, _ALLOWED_KV_VALUES, "kv_type_choices")

    @field_validator("vision_device_choices")
    @classmethod
    def _valid_variant_vision_device_choices(cls, value: list[str] | None) -> list[str] | None:
        return _validate_str_choices(value, _ALLOWED_VISION_DEVICES, "vision_device_choices")

    @field_validator("format")
    @classmethod
    def _safe_format(cls, value: str | None) -> str | None:
        return _validate_safe_id(value) if value is not None else None

    @field_validator("recommended_params")
    @classmethod
    def _valid_recommended_params(cls, value: dict[str, Any] | None) -> dict[str, Any] | None:
        if value is None:
            return None
        allowed_keys = {
            "context",
            "vision",
            "loop",
            "parallel",
            "sampling",
            "reasoning_effort",
            "thinking_level",
            "thinking_enabled",
            "thinking_budget",
            "mtp_mode",
            "kv",
            "kv_type",
            "drafting",
            "vram_reserve_gb",
            "turbo_ssd",
            "vision_device",
            "vision_max_pixels",
            "recommended",
        }
        unknown = set(value) - allowed_keys
        if unknown:
            names = ", ".join(sorted(unknown))
            raise ValueError(f"unknown recommended_params fields: {names}")
        for key, item in value.items():
            if item is None:
                continue
            if key == "sampling":
                if not isinstance(item, dict):
                    raise ValueError("recommended_params.sampling must be a dict")
                for sk, sv in item.items():
                    if sk not in {
                        "temperature",
                        "top_p",
                        "top_k",
                        "min_p",
                        "presence_penalty",
                        "frequency_penalty",
                        "repetition_penalty",
                    }:
                        raise ValueError(f"unknown sampling field: {sk!r}")
                    if isinstance(sv, bool) or not isinstance(sv, (int, float)):
                        raise ValueError(f"invalid sampling value for {sk!r}")
            elif isinstance(item, str):
                if len(item) > 80 or any(
                    ch in item for ch in ("/", "\\", ";", "|", "&", "`", "$", "\n", "\r")
                ):
                    raise ValueError(f"unsafe recommended_params string for {key!r}")
            elif not isinstance(item, (bool, int, float)):
                raise ValueError(f"invalid recommended_params value type for {key!r}")
        return value


class StrataCatalogV1(_CatalogModel):
    schema_version: Literal[1]
    source: str = Field(min_length=1, max_length=200)
    source_revision: str = Field(min_length=1, max_length=500)
    fetched_at: datetime
    feed_revision: str | None = Field(default=None, max_length=500)
    families: list[StrataFamily]
    variants: list[StrataVariant]

    @field_validator("fetched_at")
    @classmethod
    def _aware_timestamp(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("fetched_at must include a timezone")
        return value

    @model_validator(mode="after")
    def _unique_and_referential_identities(self) -> StrataCatalogV1:
        family_ids = [family.id for family in self.families]
        if len(family_ids) != len(set(family_ids)):
            raise ValueError("duplicate Strata family id")

        served_by_key: dict[str, str] = {}
        for family in self.families:
            previous = served_by_key.setdefault(family.catalog_key, family.served_name)
            if previous != family.served_name:
                raise ValueError(
                    f"catalog_key {family.catalog_key!r} is shared by different served names"
                )

        variant_ids = [variant.id for variant in self.variants]
        if len(variant_ids) != len(set(variant_ids)):
            raise ValueError("duplicate Strata variant id")

        family_model_pairs = [(variant.family, variant.model) for variant in self.variants]
        if len(family_model_pairs) != len(set(family_model_pairs)):
            raise ValueError("duplicate Strata family/model pair")

        known_families = set(family_ids)
        missing = sorted({variant.family for variant in self.variants} - known_families)
        if missing:
            raise ValueError(f"variants reference unknown families: {', '.join(missing)}")
        return self


CatalogInput = StrataCatalogV1 | Mapping[str, Any]


def _as_catalog(value: CatalogInput) -> StrataCatalogV1:
    if isinstance(value, StrataCatalogV1):
        return value
    return StrataCatalogV1.model_validate(dict(value))


_BUNDLED_CACHE: tuple[int, StrataCatalogV1] | None = None


def load_bundled_catalog() -> StrataCatalogV1:
    """Load and fully validate the offline snapshot shipped with the backend."""
    global _BUNDLED_CACHE
    try:
        mtime_ns = BUNDLED_CATALOG_PATH.stat().st_mtime_ns
    except OSError:
        mtime_ns = -1
    if _BUNDLED_CACHE is not None and _BUNDLED_CACHE[0] == mtime_ns:
        return _BUNDLED_CACHE[1]
    with BUNDLED_CATALOG_PATH.open(encoding="utf-8") as handle:
        payload = json.load(handle)
    parsed = StrataCatalogV1.model_validate(payload)
    _BUNDLED_CACHE = (mtime_ns, parsed)
    return parsed


def family_map(catalog: CatalogInput) -> dict[str, dict[str, Any]]:
    """Return the legacy ``FAMILIES`` mapping plus non-breaking catalog metadata."""
    return {
        family.id: family.model_dump(exclude={"capability"}, exclude_none=True)
        for family in _as_catalog(catalog).families
    }


def variant_map(catalog: CatalogInput) -> dict[str, dict[str, Any]]:
    """Return variants keyed by stable id, including legacy ``family``/``model``."""
    return {
        variant.id: variant.model_dump(exclude_none=True)
        for variant in _as_catalog(catalog).variants
    }


def catalog_capability(family: StrataFamily) -> ModelCapability:
    """Translate curated facts, or conservatively mark a new family as unknown."""
    common = {
        "name": family.catalog_key,
        "provider": ProviderKind.STRATA,
        "provider_model": family.served_name,
    }
    if not family.capability:
        return ModelCapability(
            **common,
            status=ModelStatus.CANDIDATE,
            modalities={Modality.TEXT},
            capability_source="discovered",
            capabilities_unknown=True,
            local_only=True,
        )
    return ModelCapability(**common, **family.capability)


_FAMILY_IDENTITY = (
    "id",
    "catalog_key",
    "served_name",
    "runtime_profile",
    "setup_policy",
    "disk_layout",
)
_VARIANT_IDENTITY = ("id", "setup_id", "family", "model")


def _check_identity(
    previous: Any,
    incoming: Any,
    fields: tuple[str, ...],
    kind: str,
    *,
    promoted_families: set[str] | None = None,
) -> None:
    # A family discovered by an older backend was deliberately persisted with
    # placeholder identity and runtime="unknown". A later backend may promote
    # that same official family through its local curated profile. This is the
    # only permitted identity change; already supported families stay immutable.
    profile_promotion = kind == "family" and (
        (
            previous.runtime_profile == "unknown"
            and incoming.runtime_profile != "unknown"
            and previous.kind == "unknown"
            and incoming.kind != "unknown"
        )
        or (
            previous.runtime_profile == "generic_shape"
            and incoming.runtime_profile not in ("unknown", "generic_shape")
        )
        or (
            previous.runtime_profile == "maya_pack"
            and incoming.runtime_profile.startswith("maya_")
            and incoming.runtime_profile != "maya_pack"
        )
    )
    variant_promotion = (
        kind == "variant" and bool(promoted_families) and previous.family in promoted_families
    )
    promotable = {"catalog_key", "served_name", "runtime_profile", "setup_policy", "disk_layout"}
    for field in fields:
        old_value = getattr(previous, field)
        new_value = getattr(incoming, field)
        if old_value != new_value and not (
            (profile_promotion and field in promotable)
            or (variant_promotion and field == "setup_id")
        ):
            raise CatalogValidationError(
                f"immutable {kind} identity changed for {previous.id!r}: "
                f"{field} {old_value!r} -> {new_value!r}"
            )


def _active(entry: Any) -> Any:
    data = entry.model_dump()
    data["upstream_present"] = True
    if data["origin"] == "retired":
        data["origin"] = "official"
    return type(entry).model_validate(data)


def _retired(entry: Any) -> Any:
    return type(entry).model_validate(
        {**entry.model_dump(), "upstream_present": False, "origin": "retired"}
    )


def _merge_entries(
    previous: list[Any],
    incoming: list[Any],
    identity: tuple[str, ...],
    kind: str,
    *,
    promoted_families: set[str] | None = None,
) -> tuple[list[Any], int, int, int]:
    old_by_id = {entry.id: entry for entry in previous}
    new_by_id = {entry.id: entry for entry in incoming}
    merged: list[Any] = []
    added = updated = retired = 0

    for old in previous:
        new = new_by_id.get(old.id)
        if new is None:
            replacement = _retired(old) if old.upstream_present else old.model_copy(deep=True)
            if replacement.model_dump(mode="json") != old.model_dump(mode="json"):
                retired += 1
        else:
            _check_identity(old, new, identity, kind, promoted_families=promoted_families)
            replacement = _active(new) if new.upstream_present else _retired(new)
            if replacement.model_dump(mode="json") != old.model_dump(mode="json"):
                updated += 1
        merged.append(replacement)

    for new in incoming:
        if new.id not in old_by_id:
            merged.append(_active(new) if new.upstream_present else _retired(new))
            added += 1

    return merged, added, updated, retired


def merge_catalogs(
    previous: CatalogInput, incoming: CatalogInput
) -> tuple[StrataCatalogV1, dict[str, int | bool]]:
    """Merge an upstream snapshot without deleting history or changing identity.

    ``added``/``updated``/``retired`` count families and variants together.
    ``changed`` also covers catalog-level provenance, so a source revision
    change is observable even when no model entry changed.
    """
    old = _as_catalog(previous)
    new = _as_catalog(incoming)
    new_fams = {f.id: f for f in new.families}
    promoted_families = {
        f.id
        for f in old.families
        if f.id in new_fams
        and (
            (f.runtime_profile == "unknown" and new_fams[f.id].runtime_profile != "unknown")
            or (
                f.runtime_profile == "generic_shape"
                and new_fams[f.id].runtime_profile not in ("unknown", "generic_shape")
            )
            or (
                f.runtime_profile == "maya_pack"
                and new_fams[f.id].runtime_profile.startswith("maya_")
                and new_fams[f.id].runtime_profile != "maya_pack"
            )
        )
    }
    families, families_added, families_updated, families_retired = _merge_entries(
        old.families, new.families, _FAMILY_IDENTITY, "family"
    )
    variants, variants_added, variants_updated, variants_retired = _merge_entries(
        old.variants,
        new.variants,
        _VARIANT_IDENTITY,
        "variant",
        promoted_families=promoted_families,
    )
    payload = new.model_dump()
    payload["families"] = [entry.model_dump() for entry in families]
    payload["variants"] = [entry.model_dump() for entry in variants]
    merged = StrataCatalogV1.model_validate(payload)
    counts: dict[str, int | bool] = {
        "added": families_added + variants_added,
        "updated": families_updated + variants_updated,
        "retired": families_retired + variants_retired,
        "changed": merged.model_dump(mode="json") != old.model_dump(mode="json"),
    }
    return merged, counts


_CURATED_MAYA_VISION_FAMILY_IDS = frozenset(
    {"glm53_flash", "deepseek41", "maya_qwen", "maya_ling", "maya_qwen4", "maya_nemochonk"}
)


def merge_curated_bundled(
    previous: CatalogInput,
) -> tuple[StrataCatalogV1, dict[str, int | bool]]:
    """Apply a backend upgrade's curated additions without emulating an upstream refresh.

    Existing official entries are never retired by the bundled file. Missing
    records (including historical tombstones) are added, and a previously
    discovered unknown family may receive its new curated runtime profile.
    """
    old = _as_catalog(previous)
    bundled = load_bundled_catalog()
    incoming = old.model_copy(deep=True)
    bundled_families = {family.id: family for family in bundled.families}
    bundled_variants = {variant.setup_id: variant for variant in bundled.variants}
    bundled_by_pair = {(variant.family, variant.model): variant for variant in bundled.variants}
    old_families = {family.id: family for family in old.families}
    old_variants = {variant.setup_id: variant for variant in old.variants}
    old_pairs = {(variant.family, variant.model) for variant in old.variants}
    promoted: set[str] = set()

    families = []
    for family in old.families:
        curated = bundled_families.get(family.id)
        if family.engine == "seppia":
            if curated is not None:
                families.append(curated.model_copy(deep=True))
            # Omit removed Seppia families from incoming so merge_catalogs marks them retired.
            continue
        if curated and family.runtime_profile == "unknown" and curated.runtime_profile != "unknown":
            promoted.add(family.id)
            if curated.engine in ("maya", "seppia"):
                families.append(curated.model_copy(deep=True))
            else:
                families.append(
                    curated.model_copy(
                        update={
                            "upstream_present": family.upstream_present,
                            "origin": family.origin,
                            "available": family.available,
                            "unavailable_reason": family.unavailable_reason,
                            "feed": family.feed,
                        }
                    )
                )
        elif (
            family.id in _CURATED_MAYA_VISION_FAMILY_IDS
            and family.runtime_profile != "unknown"
            and family.capability
        ):
            updated_fam = family.model_copy(deep=True)
            mods = list(updated_fam.capability.get("modalities") or ["text", "tool_calling"])
            if "vision" not in mods:
                updated_fam.capability["modalities"] = sorted({*mods, "vision"})
            families.append(updated_fam)
        else:
            families.append(family.model_copy(deep=True))
    families.extend(
        family.model_copy(deep=True) for family in bundled.families if family.id not in old_families
    )

    variants = []
    for variant in old.variants:
        old_fam = old_families.get(variant.family)
        is_seppia_var = variant.engine == "seppia" or (
            old_fam is not None and old_fam.engine == "seppia"
        )
        if is_seppia_var:
            curated = bundled_variants.get(variant.setup_id)
            if (
                curated is not None
                and curated.id == variant.id
                and curated.family == variant.family
                and curated.model == variant.model
            ):
                variants.append(curated.model_copy(deep=True))
            # Omit removed/superseded Seppia variants so merge_catalogs marks them retired.
            continue
        curated = bundled_variants.get(variant.setup_id) or bundled_by_pair.get(
            (variant.family, variant.model)
        )
        if variant.family in promoted and curated:
            variants.append(
                curated.model_copy(
                    update={
                        "id": variant.id,
                        "upstream_present": variant.upstream_present,
                        "origin": variant.origin,
                        "available": variant.available,
                        "unavailable_reason": variant.unavailable_reason,
                    }
                )
            )
        else:
            variants.append(variant.model_copy(deep=True))
    variants.extend(
        variant.model_copy(deep=True)
        for variant in bundled.variants
        if variant.setup_id not in old_variants and (variant.family, variant.model) not in old_pairs
    )
    incoming.families = families
    incoming.variants = variants
    return merge_catalogs(old, incoming)


__all__ = [
    "BUNDLED_CATALOG_PATH",
    "CatalogValidationError",
    "StrataCatalogV1",
    "StrataFamily",
    "StrataVariant",
    "catalog_capability",
    "family_map",
    "load_bundled_catalog",
    "merge_catalogs",
    "merge_curated_bundled",
    "variant_map",
]
