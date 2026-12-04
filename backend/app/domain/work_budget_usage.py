"""Versioned, non-secret usage evidence for recorded physical LLM attempts."""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Literal

from sqlalchemy import select

from app.db.models import WorkEvent, WorkOrder
from app.db.work_budget_models import WorkBudgetLedger, WorkBudgetReservation

LLM_USAGE_EVENT_TYPE = "budget.llm_usage_receipt"
LLM_USAGE_SCHEMA = "llm_usage_receipt.v1"
# v2 names the provider and model of the call (T4); v1 stays valid as written.
LLM_USAGE_SCHEMA_V2 = "llm_usage_receipt.v2"
# Every LLM chat provider kind (``app.ai.schemas.ProviderKind`` minus ComfyUI
# and the generic cloud placeholder): a cloud call metered inside durable work
# is receipted under its own name, not as "ollama".
RECEIPT_PROVIDERS = frozenset(
    {
        "ollama",
        "strata",
        "openai_compatible",
        "vllm",
        "llamacpp",
        "lmstudio",
        "anthropic",
        "openrouter",
        "deepseek",
        "gemini",
        "openai",
        "ollama_cloud",
        "moonshot",
        "minimax",
        "dashscope",
        "mistral",
        "groq",
        "together",
    }
)
LLM_USAGE_ACTOR = "budget-ledger"
_USAGE_EVENT_NAMESPACE = uuid.UUID("ea221aef-9ddf-4aa4-a891-7d4c98b689c4")

_OUTCOMES = frozenset(
    {
        "response_observed",
        "response_not_observed",
        "http_error",
        "response_body_invalid",
    }
)
_UNKNOWN_REASONS = frozenset(
    {
        "missing",
        "invalid_type",
        "negative",
        "response_not_observed",
        "http_error",
        "response_body_invalid",
    }
)
_TOTAL_UNKNOWN_REASONS = frozenset({"terminal_not_observed", "component_unknown"})
KNOWN_LLM_CALL_SETTLEMENT_DIGEST = hashlib.sha256(
    json.dumps(
        {"unknown": False, "actual_units": "1"},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode()
).hexdigest()


@dataclass(frozen=True)
class TokenComponentEvidence:
    units: int | None
    unknown_reason: str | None


@dataclass(frozen=True)
class OllamaUsageEvidence:
    """Strict evidence captured from one provider HTTP response boundary.

    The name is historical: since T4 it also carries OpenAI-compatible
    providers (Strata). ``provider``/``model`` name what answered; an Ollama
    receipt without a model keeps the v1 shape exactly.
    """

    outcome: str
    terminal_observed: bool
    input_tokens: TokenComponentEvidence
    output_tokens: TokenComponentEvidence
    provider: str = "ollama"
    model: str | None = None
    cache_read_tokens: TokenComponentEvidence | None = None
    cache_creation_tokens: TokenComponentEvidence | None = None


def usage_event_id(reservation_id: uuid.UUID) -> uuid.UUID:
    """Return one stable WorkEvent identity for one physical reservation."""
    return uuid.uuid5(_USAGE_EVENT_NAMESPACE, str(reservation_id))


def _component(raw: dict[str, Any], field: str) -> TokenComponentEvidence:
    if field not in raw:
        return TokenComponentEvidence(units=None, unknown_reason="missing")
    value = raw[field]
    if isinstance(value, bool) or not isinstance(value, int):
        return TokenComponentEvidence(units=None, unknown_reason="invalid_type")
    if value < 0:
        return TokenComponentEvidence(units=None, unknown_reason="negative")
    return TokenComponentEvidence(units=value, unknown_reason=None)


def ollama_usage_from_body(body: Any) -> OllamaUsageEvidence:
    """Parse only top-level Ollama counters; never coerce missing values to zero."""
    if not isinstance(body, dict):
        return unknown_ollama_usage("response_body_invalid")
    return OllamaUsageEvidence(
        outcome="response_observed",
        terminal_observed=body.get("done") is True,
        input_tokens=_component(body, "prompt_eval_count"),
        output_tokens=_component(body, "eval_count"),
    )


def unknown_ollama_usage(
    reason: str, *, provider: str = "ollama", model: str | None = None
) -> OllamaUsageEvidence:
    """Build an explicit unknown receipt without carrying response/error text."""
    if reason not in _UNKNOWN_REASONS:
        raise ValueError("Unsupported Ollama usage unknown reason")
    outcome = reason if reason in _OUTCOMES else "response_not_observed"
    component = TokenComponentEvidence(units=None, unknown_reason=reason)
    return OllamaUsageEvidence(
        outcome=outcome,
        terminal_observed=False,
        input_tokens=component,
        output_tokens=component,
        provider=provider,
        model=model,
    )


def openai_usage_from_body(body: Any, *, provider: str, model: str | None) -> OllamaUsageEvidence:
    """Counters of an OpenAI-compatible answer (``usage.prompt_tokens`` /
    ``completion_tokens``), from the raw body; nothing missing becomes zero."""
    if not isinstance(body, dict):
        return unknown_ollama_usage("response_body_invalid", provider=provider, model=model)
    usage = body.get("usage")
    usage = usage if isinstance(usage, dict) else {}
    choices = body.get("choices") if isinstance(body.get("choices"), list) else []
    terminal = any(isinstance(c, dict) and c.get("finish_reason") for c in choices)
    prompt_details = usage.get("prompt_tokens_details")
    if isinstance(prompt_details, dict) and "cached_tokens" in prompt_details:
        cached = _component(prompt_details, "cached_tokens")
    elif "prompt_cache_hit_tokens" in usage:
        cached = _component(usage, "prompt_cache_hit_tokens")
    else:
        cached = None
    return OllamaUsageEvidence(
        outcome="response_observed",
        terminal_observed=terminal,
        input_tokens=_component(usage, "prompt_tokens"),
        output_tokens=_component(usage, "completion_tokens"),
        provider=provider,
        model=model,
        cache_read_tokens=cached,
    )


def anthropic_usage_from_body(
    body: Any, *, provider: str = "anthropic", model: str | None = None
) -> OllamaUsageEvidence:
    """Counters of an Anthropic Messages API body including prompt cache tokens."""
    if not isinstance(body, dict):
        return unknown_ollama_usage("response_body_invalid", provider=provider, model=model)
    usage = body.get("usage")
    usage = usage if isinstance(usage, dict) else {}
    raw_in = _component(usage, "input_tokens")
    out_comp = _component(usage, "output_tokens")
    cache_read = (
        _component(usage, "cache_read_input_tokens") if "cache_read_input_tokens" in usage else None
    )
    cache_write = (
        _component(usage, "cache_creation_input_tokens")
        if "cache_creation_input_tokens" in usage
        else None
    )
    if raw_in.units is None:
        in_comp = raw_in
    elif cache_read is not None and cache_read.units is None:
        in_comp = TokenComponentEvidence(units=None, unknown_reason=cache_read.unknown_reason)
    elif cache_write is not None and cache_write.units is None:
        in_comp = TokenComponentEvidence(units=None, unknown_reason=cache_write.unknown_reason)
    else:
        total_in = (
            raw_in.units
            + (cache_read.units if cache_read is not None and cache_read.units is not None else 0)
            + (
                cache_write.units
                if cache_write is not None and cache_write.units is not None
                else 0
            )
        )
        in_comp = TokenComponentEvidence(units=total_in, unknown_reason=None)
    terminal = bool(body.get("stop_reason")) or body.get("type") == "message_stop"
    return OllamaUsageEvidence(
        outcome="response_observed",
        terminal_observed=terminal,
        input_tokens=in_comp,
        output_tokens=out_comp,
        provider=provider,
        model=model,
        cache_read_tokens=cache_read,
        cache_creation_tokens=cache_write,
    )


@dataclass
class OllamaUsageCapture:
    """Task-local sink for the one HTTP response of one physical reservation."""

    evidence: OllamaUsageEvidence = field(
        default_factory=lambda: unknown_ollama_usage("response_not_observed")
    )
    observations: int = 0
    provider: str = "ollama"
    model: str | None = None


_OLLAMA_USAGE_CAPTURE: ContextVar[OllamaUsageCapture | None] = ContextVar(
    "ollama_usage_capture", default=None
)


@contextmanager
def capture_ollama_usage(
    *, provider: str = "ollama", model: str | None = None
) -> Iterator[OllamaUsageCapture]:
    """Collect strict raw-body evidence while one budgeted dispatch runs.

    ``provider``/``model`` are those of the dispatch: a Strata call that
    observed nothing used to be receipted as "ollama" (T4).
    """
    capture = OllamaUsageCapture(
        evidence=unknown_ollama_usage("response_not_observed", provider=provider, model=model),
        provider=provider,
        model=model,
    )
    token = _OLLAMA_USAGE_CAPTURE.set(capture)
    try:
        yield capture
    finally:
        _OLLAMA_USAGE_CAPTURE.reset(token)


def _record_ollama_evidence(evidence: OllamaUsageEvidence) -> None:
    capture = _OLLAMA_USAGE_CAPTURE.get()
    if capture is None:
        return
    capture.observations += 1
    if evidence.provider == "ollama" and capture.provider != "ollama":
        # Ollama-path helpers record without knowing the dispatch; the
        # capture does.
        from dataclasses import replace

        evidence = replace(evidence, provider=capture.provider, model=capture.model)
    elif evidence.model is None and capture.model is not None:
        from dataclasses import replace

        evidence = replace(evidence, model=capture.model)
    # One reservation covers one POST; a second response cannot be attributed
    # to it, so the receipt degrades to unknown for good.
    capture.evidence = (
        evidence
        if capture.observations == 1
        else unknown_ollama_usage(
            "response_not_observed", provider=capture.provider, model=capture.model
        )
    )


def record_openai_compatible_body(body: Any) -> None:
    """Record counters of an OpenAI-compatible answer for the active capture."""
    capture = _OLLAMA_USAGE_CAPTURE.get()
    if capture is None:
        return
    _record_ollama_evidence(
        openai_usage_from_body(body, provider=capture.provider, model=capture.model)
    )


def record_anthropic_body(body: Any) -> None:
    """Record counters of an Anthropic answer for the active capture."""
    capture = _OLLAMA_USAGE_CAPTURE.get()
    if capture is None:
        return
    _record_ollama_evidence(
        anthropic_usage_from_body(body, provider=capture.provider, model=capture.model)
    )


def record_ollama_http_error() -> None:
    """Record that the provider answered with an HTTP error status."""
    _record_ollama_evidence(unknown_ollama_usage("http_error"))


def record_ollama_terminal_body(body: Any) -> None:
    """Record strict counters from a full body or the final streaming chunk."""
    _record_ollama_evidence(ollama_usage_from_body(body))


def observe_ollama_response(response) -> Any:
    """Raise/parse an Ollama response, recording usage for an active capture.

    Counts come from the raw JSON body, never from the coerced ``AIUsage``
    model, so ``"3"``/``True`` stay unknown instead of becoming integers.
    """
    try:
        response.raise_for_status()
    except Exception:
        record_ollama_http_error()
        raise
    try:
        body = response.json()
    except Exception:
        _record_ollama_evidence(unknown_ollama_usage("response_body_invalid"))
        raise
    record_ollama_terminal_body(body)
    return body


def _canonical_component(component: TokenComponentEvidence) -> dict[str, Any]:
    if component.units is not None:
        if (
            isinstance(component.units, bool)
            or not isinstance(component.units, int)
            or component.units < 0
            or component.unknown_reason is not None
        ):
            raise ValueError("Known token evidence must be a non-negative integer")
        return {"status": "known", "units": component.units}
    if component.unknown_reason not in _UNKNOWN_REASONS:
        raise ValueError("Unknown token evidence requires a supported reason")
    return {"status": "unknown", "reason": component.unknown_reason}


_UNKNOWN_COST = {
    "status": "unknown",
    "currency": "USD",
    "reason": "tariff_unavailable",
    "tariff_version": None,
}
_AMOUNT_QUANTUM = Decimal("0.00000001")


@dataclass(frozen=True)
class TariffTerms:
    """The price in force when a call was reserved, copied into its receipt."""

    version: str
    currency: str
    input_per_1m: Decimal | None
    output_per_1m: Decimal | None
    free: bool


def _decimal_text(value: Decimal) -> str:
    text = format(value, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def _cost(
    tariff: TariffTerms | None,
    input_units: int | None,
    output_units: int | None,
    *,
    cache_read_units: int = 0,
    cache_creation_units: int = 0,
) -> dict:
    """Known only from an explicit tariff: free, or both counters observed."""
    if tariff is None:
        return dict(_UNKNOWN_COST)
    if not tariff.free and (tariff.input_per_1m is None or tariff.output_per_1m is None):
        raise ValueError("A paid tariff needs both prices")
    if tariff.free:
        amount = Decimal(0)
    elif input_units is None or output_units is None:
        return {
            "status": "unknown",
            "currency": tariff.currency,
            "reason": "tokens_unknown",
            "tariff_version": tariff.version,
        }
    else:
        uncached_units = max(0, input_units - cache_read_units - cache_creation_units)
        amount = (
            Decimal(uncached_units) * tariff.input_per_1m
            + Decimal(cache_read_units) * tariff.input_per_1m * Decimal("0.1")
            + Decimal(cache_creation_units) * tariff.input_per_1m * Decimal("1.25")
            + Decimal(output_units) * tariff.output_per_1m
        ) / Decimal(1_000_000)
    return {
        "status": "known",
        "currency": tariff.currency,
        "amount": _decimal_text(amount.quantize(_AMOUNT_QUANTUM)),
        "tariff_version": tariff.version,
        "free": tariff.free,
        "input_per_1m": None if tariff.free else _decimal_text(tariff.input_per_1m),
        "output_per_1m": None if tariff.free else _decimal_text(tariff.output_per_1m),
    }


def _tariff_from_cost(cost: Any) -> TariffTerms | None:
    """Rebuild the copied tariff from a stored receipt's cost, for re-checking."""
    if not isinstance(cost, dict) or cost.get("tariff_version") is None:
        return None
    version = cost.get("tariff_version")
    currency = cost.get("currency")
    if not isinstance(version, str) or not isinstance(currency, str):
        raise ValueError("Malformed receipt tariff")
    if cost.get("status") == "known":
        free = cost.get("free")
        if not isinstance(free, bool):
            raise ValueError("Malformed receipt tariff")
        if free:
            return TariffTerms(version, currency, None, None, True)
        return TariffTerms(
            version,
            currency,
            Decimal(str(cost.get("input_per_1m"))),
            Decimal(str(cost.get("output_per_1m"))),
            False,
        )
    # "tokens_unknown": any prices rebuild the same unknown cost, and known
    # counters with them would come out "known" — a forged unknown fails.
    return TariffTerms(version, currency, Decimal(0), Decimal(0), False)


def _is_v2(evidence: OllamaUsageEvidence) -> bool:
    return evidence.provider != "ollama" or evidence.model is not None


def canonical_usage_payload(
    reservation: WorkBudgetReservation,
    evidence: OllamaUsageEvidence,
    *,
    owner_key: str,
    tariff: TariffTerms | None = None,
) -> dict[str, Any]:
    """Bind canonical evidence to authoritative reservation fields.

    ``tariff`` is the version in force at reservation; only a v2 receipt (it
    names the model) can carry one.
    """
    if evidence.outcome not in _OUTCOMES or not isinstance(evidence.terminal_observed, bool):
        raise ValueError("Unsupported Ollama usage outcome")
    if evidence.provider not in RECEIPT_PROVIDERS:
        raise ValueError("Unsupported usage receipt provider")
    v2 = _is_v2(evidence)
    input_component = _canonical_component(evidence.input_tokens)
    output_component = _canonical_component(evidence.output_tokens)
    cache_read_component = (
        _canonical_component(evidence.cache_read_tokens)
        if (v2 and evidence.cache_read_tokens is not None)
        else None
    )
    cache_creation_component = (
        _canonical_component(evidence.cache_creation_tokens)
        if (v2 and evidence.cache_creation_tokens is not None)
        else None
    )
    if evidence.outcome != "response_observed" and (
        evidence.terminal_observed
        or input_component["status"] == "known"
        or output_component["status"] == "known"
        or (cache_read_component is not None and cache_read_component["status"] == "known")
        or (cache_creation_component is not None and cache_creation_component["status"] == "known")
    ):
        raise ValueError("Unobserved Ollama responses cannot carry known usage")
    total_known = (
        evidence.terminal_observed
        and input_component["status"] == "known"
        and output_component["status"] == "known"
    )
    if total_known:
        total_component: dict[str, Any] = {
            "status": "known",
            "units": input_component["units"] + output_component["units"],
        }
    else:
        total_component = {
            "status": "unknown",
            "reason": (
                "terminal_not_observed" if not evidence.terminal_observed else "component_unknown"
            ),
        }
    tokens_payload: dict[str, Any] = {
        "input": input_component,
        "output": output_component,
        "total": total_component,
    }
    if cache_read_component is not None:
        tokens_payload["cache_read"] = cache_read_component
    if cache_creation_component is not None:
        tokens_payload["cache_creation"] = cache_creation_component
    cache_unknown = (
        cache_read_component is not None and cache_read_component["status"] == "unknown"
    ) or (cache_creation_component is not None and cache_creation_component["status"] == "unknown")
    cost_known = total_known and not cache_unknown
    return {
        "schema": LLM_USAGE_SCHEMA_V2 if v2 else LLM_USAGE_SCHEMA,
        "reservation_id": str(reservation.id),
        "ledger_id": str(reservation.ledger_id),
        "work_order_id": str(reservation.work_order_id),
        "owner_key": owner_key,
        "operation_key": reservation.operation_key,
        "request_digest": reservation.request_digest,
        "binding_digest": reservation.binding_digest,
        "provider": evidence.provider,
        **({"model": evidence.model} if v2 else {}),
        "outcome": evidence.outcome,
        "terminal_observed": evidence.terminal_observed,
        "tokens": tokens_payload,
        "cost": _cost(
            tariff if v2 else None,
            input_component.get("units") if cost_known else None,
            output_component.get("units") if cost_known else None,
            cache_read_units=(
                cache_read_component["units"]
                if (cost_known and cache_read_component is not None)
                else 0
            ),
            cache_creation_units=(
                cache_creation_component["units"]
                if (cost_known and cache_creation_component is not None)
                else 0
            ),
        ),
    }


def valid_usage_receipt_payload(
    payload: Any,
    reservation: WorkBudgetReservation,
    *,
    owner_key: str,
) -> bool:
    if not isinstance(payload, dict):
        return False
    v2 = payload.get("schema") == LLM_USAGE_SCHEMA_V2
    expected_identity = {
        "schema": LLM_USAGE_SCHEMA_V2 if v2 else LLM_USAGE_SCHEMA,
        "reservation_id": str(reservation.id),
        "ledger_id": str(reservation.ledger_id),
        "work_order_id": str(reservation.work_order_id),
        "owner_key": owner_key,
        "operation_key": reservation.operation_key,
        "request_digest": reservation.request_digest,
        "binding_digest": reservation.binding_digest,
    }
    if v2:
        if payload.get("provider") not in RECEIPT_PROVIDERS:
            return False
        model = payload.get("model")
        if model is not None and not isinstance(model, str):
            return False
    elif payload.get("provider") != "ollama":
        return False
    if set(payload) != {
        *expected_identity,
        "provider",
        *(("model",) if v2 else ()),
        "outcome",
        "terminal_observed",
        "tokens",
        "cost",
    } or any(payload.get(key) != value for key, value in expected_identity.items()):
        return False
    cost = payload.get("cost")
    if not v2 and cost != _UNKNOWN_COST:
        return False
    try:
        tariff = _tariff_from_cost(cost)
    except (ArithmeticError, ValueError):
        return False
    tokens = payload.get("tokens")
    required_token_keys = {"input", "output", "total"}
    allowed_token_keys = (
        {"input", "output", "total", "cache_read", "cache_creation"} if v2 else required_token_keys
    )
    if (
        not isinstance(tokens, dict)
        or not required_token_keys.issubset(tokens)
        or not set(tokens).issubset(allowed_token_keys)
    ):
        return False
    component_keys = ["input", "output"]
    for opt_key in ("cache_read", "cache_creation"):
        if opt_key in tokens:
            component_keys.append(opt_key)
    parsed_components: dict[str, TokenComponentEvidence] = {}
    for key in component_keys:
        component = tokens.get(key)
        if not isinstance(component, dict):
            return False
        if set(component) == {"status", "units"} and component.get("status") == "known":
            units = component.get("units")
            if isinstance(units, bool) or not isinstance(units, int) or units < 0:
                return False
            parsed_components[key] = TokenComponentEvidence(units=units, unknown_reason=None)
        elif (
            set(component) == {"status", "reason"}
            and component.get("status") == "unknown"
            and isinstance(component.get("reason"), str)
            and component.get("reason") in _UNKNOWN_REASONS
        ):
            parsed_components[key] = TokenComponentEvidence(
                units=None, unknown_reason=component["reason"]
            )
        else:
            return False
    total = tokens.get("total")
    if not isinstance(total, dict):
        return False
    if set(total) == {"status", "units"} and total.get("status") == "known":
        total_units = total.get("units")
        if (
            isinstance(total_units, bool)
            or not isinstance(total_units, int)
            or total_units < 0
            or parsed_components["input"].units is None
            or parsed_components["output"].units is None
            or total_units != parsed_components["input"].units + parsed_components["output"].units
        ):
            return False
    elif not (
        set(total) == {"status", "reason"}
        and total.get("status") == "unknown"
        and isinstance(total.get("reason"), str)
        and total.get("reason") in _TOTAL_UNKNOWN_REASONS
    ):
        return False
    try:
        evidence = OllamaUsageEvidence(
            outcome=payload.get("outcome"),
            terminal_observed=payload.get("terminal_observed"),
            input_tokens=parsed_components["input"],
            output_tokens=parsed_components["output"],
            provider=payload.get("provider"),
            model=payload.get("model"),
            cache_read_tokens=parsed_components.get("cache_read"),
            cache_creation_tokens=parsed_components.get("cache_creation"),
        )
        return (
            canonical_usage_payload(reservation, evidence, owner_key=owner_key, tariff=tariff)
            == payload
        )
    except (ArithmeticError, TypeError, ValueError):
        return False


def _valid_reservation_binding(reservation: WorkBudgetReservation) -> bool:
    request_digest = str(reservation.request_digest or "").lower()
    if len(request_digest) != 64 or any(c not in "0123456789abcdef" for c in request_digest):
        return False
    reserved = Decimal(reservation.reserved_units)
    reserved_text = format(reserved, "f")
    if "." in reserved_text:
        reserved_text = reserved_text.rstrip("0").rstrip(".")
    expected = hashlib.sha256(
        json.dumps(
            {
                "work_order_id": str(reservation.work_order_id),
                "operation_key": reservation.operation_key,
                "dimension": reservation.dimension,
                "reserved_units": reserved_text,
                "request_digest": request_digest,
            },
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
        ).encode()
    ).hexdigest()
    return reservation.binding_digest == expected


async def read_recorded_llm_usage(
    session_factory,
    *,
    work_order_id: uuid.UUID,
    expected_owner_key: str,
) -> dict[str, Any]:
    """Aggregate only physical LLM reservations recorded on one shared ledger."""
    from app.domain.work_budget_ledger import BudgetBindingConflict

    async with session_factory() as db:
        async with db.begin():
            order = await db.get(WorkOrder, work_order_id, with_for_update=True)
            if (
                order is None
                or order.owner_key != expected_owner_key
                or order.budget_ledger_id is None
            ):
                raise BudgetBindingConflict("Usage summary WorkOrder binding is invalid")
            ledger = await db.get(WorkBudgetLedger, order.budget_ledger_id, with_for_update=True)
            if ledger is None or ledger.owner_key != expected_owner_key:
                raise BudgetBindingConflict("Usage summary ledger owner binding is invalid")
            bound_orders = list(
                await db.scalars(select(WorkOrder).where(WorkOrder.budget_ledger_id == ledger.id))
            )
            if not bound_orders or any(row.owner_key != expected_owner_key for row in bound_orders):
                raise BudgetBindingConflict("Shared ledger contains a different owner")
            reservations = list(
                await db.scalars(
                    select(WorkBudgetReservation)
                    .where(
                        WorkBudgetReservation.ledger_id == ledger.id,
                        WorkBudgetReservation.dimension == "llm_calls",
                        WorkBudgetReservation.reserved_units > 0,
                    )
                    .order_by(WorkBudgetReservation.reserved_at, WorkBudgetReservation.id)
                )
            )
            event_ids = [usage_event_id(row.id) for row in reservations]
            events = (
                list(await db.scalars(select(WorkEvent).where(WorkEvent.id.in_(event_ids))))
                if event_ids
                else []
            )

    events_by_id = {event.id: event for event in events}
    known_input = 0
    known_output = 0
    known_lower_bound = 0
    exact_total = 0
    unknown_attempts = 0
    missing_receipts = 0
    invalid_receipts = 0
    reserved_attempts = 0
    known_total_attempts = 0
    unsupported_reservations = 0
    bound_order_ids = {row.id for row in bound_orders}

    for reservation in reservations:
        if (
            Decimal(reservation.reserved_units) != 1
            or reservation.work_order_id not in bound_order_ids
            or not _valid_reservation_binding(reservation)
        ):
            unsupported_reservations += 1
            unknown_attempts += 1
            continue
        event = events_by_id.get(usage_event_id(reservation.id))
        if reservation.state == "reserved":
            reserved_attempts += 1
        if event is None:
            missing_receipts += 1
            unknown_attempts += 1
            continue
        if (
            event.work_order_id != reservation.work_order_id
            or event.event_type != LLM_USAGE_EVENT_TYPE
            or event.actor != LLM_USAGE_ACTOR
            or not valid_usage_receipt_payload(
                event.payload, reservation, owner_key=expected_owner_key
            )
        ):
            invalid_receipts += 1
            unknown_attempts += 1
            continue
        if (
            reservation.state != "charged"
            or reservation.actual_unknown is not False
            or Decimal(reservation.actual_units or 0) != 1
            or reservation.settlement_digest != KNOWN_LLM_CALL_SETTLEMENT_DIGEST
            or reservation.settled_at is None
        ):
            invalid_receipts += 1
            unknown_attempts += 1
            continue
        tokens = event.payload["tokens"]
        input_units = tokens["input"].get("units") if tokens["input"]["status"] == "known" else None
        output_units = (
            tokens["output"].get("units") if tokens["output"]["status"] == "known" else None
        )
        if input_units is not None:
            known_input += input_units
            known_lower_bound += input_units
        if output_units is not None:
            known_output += output_units
            known_lower_bound += output_units
        if tokens["total"]["status"] != "known":
            unknown_attempts += 1
            continue
        known_total_attempts += 1
        exact_total += tokens["total"]["units"]

    attempts = len(reservations)
    token_status: Literal["known", "partial", "unknown"]
    if unknown_attempts == 0:
        token_status = "known"
    elif known_lower_bound > 0 or known_total_attempts > 0:
        token_status = "partial"
    else:
        token_status = "unknown"
    return {
        "ledger_id": str(ledger.id),
        "root_work_order_id": str(ledger.root_work_order_id),
        "owner_key": expected_owner_key,
        "coverage": {
            "scope": "recorded_physical_llm_reservations",
            "complete_for_scope": unknown_attempts == 0,
            "system_wide": "not_claimed",
        },
        "attempts": {
            "recorded": attempts,
            "known_total": known_total_attempts,
            "unknown": unknown_attempts,
            "missing_receipts": missing_receipts,
            "invalid_receipts": invalid_receipts,
            "reserved": reserved_attempts,
            "unsupported_reservations": unsupported_reservations,
        },
        "tokens": {
            "status": token_status,
            "input_known_lower_bound": known_input,
            "output_known_lower_bound": known_output,
            "known_lower_bound": known_lower_bound,
            "total": exact_total if unknown_attempts == 0 else None,
        },
        "cost": {
            "status": "not_observed" if attempts == 0 else "unknown",
            "currency": "USD",
            "total": None,
            "reason": None if attempts == 0 else "tariff_unavailable",
        },
    }
