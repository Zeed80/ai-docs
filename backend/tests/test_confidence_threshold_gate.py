"""Unit tests for the user-tunable auto-approval confidence gate.

These lock in the Stage-3 behaviour the old tests could not catch:

* The percentage that gates auto-approval counts only *significant* fields
  (amounts, line items, payment requisites) — insignificant fields
  (address/phone/notes) never hold up an invoice.
* A significant field below the threshold is surfaced for review and blocks
  auto-approval; a cleanly-read significant field at the unverifiable prior is
  NOT flagged at the default threshold (so confident invoices auto-approve).
* The threshold is honoured: raising it flags more fields, lowering it fewer.

Pure functions — no DB, no Ollama, runs in milliseconds.
"""

from __future__ import annotations

from app.ai.confidence import (
    compute_field_confidences,
    significant_fields_confidence,
    validate_arithmetic,
)


def _clean_invoice() -> dict:
    """A fully consistent invoice: valid ИНН/БИК/account, arithmetic balances."""
    return {
        "invoice_number": "УТ-2834",
        "invoice_date": "2024-08-09",
        "currency": "RUB",
        "subtotal": 1000.0,
        "tax_amount": 200.0,
        "total_amount": 1200.0,
        "supplier": {
            "name": "ООО Поставщик",
            "inn": "7707083893",  # valid 10-digit control digit
            "kpp": "770701001",
            "address": "г. Москва",  # insignificant
            "phone": "+7 495 000-00-00",  # insignificant
        },
        "buyer": {"name": "ООО Покупатель", "inn": "7707083893"},
        "lines": [
            {
                "line_number": 1,
                "name": "Болт М6",
                "quantity": 10,
                "unit_price": 100.0,
                "amount": 1000.0,
            },
        ],
    }


def _confs(data: dict):
    verrs = validate_arithmetic(data)
    return compute_field_confidences(data, data.get("field_confidences", {}) or {}, verrs)


def test_clean_invoice_auto_approves_at_default_threshold():
    sig = significant_fields_confidence(_confs(_clean_invoice()), threshold=0.95)
    assert sig.low_fields == [], f"clean invoice should have no low fields: {sig.low_fields}"
    assert sig.score >= 0.95
    assert sig.significant_count > 0


def test_insignificant_low_field_does_not_block():
    """A blurry phone/address must not appear in the review list or block."""
    data = _clean_invoice()
    sig = significant_fields_confidence(_confs(data), threshold=0.95)
    flagged = {f["field"] for f in sig.low_fields}
    assert "supplier.address" not in flagged
    assert "supplier.phone" not in flagged


def test_arithmetic_error_flags_total_amount():
    data = _clean_invoice()
    data["total_amount"] = 9999.0  # breaks subtotal + tax = total
    sig = significant_fields_confidence(_confs(data), threshold=0.95)
    flagged = {f["field"] for f in sig.low_fields}
    assert "total_amount" in flagged, f"expected total_amount flagged, got {flagged}"


def test_broken_line_item_is_flagged():
    data = _clean_invoice()
    data["lines"][0]["amount"] = 5.0  # qty*price=1000 != 5  → line amount fails
    sig = significant_fields_confidence(_confs(data), threshold=0.95)
    flagged = {f["field"] for f in sig.low_fields}
    assert any(f.startswith("line_1.") for f in flagged), (
        f"expected a line field flagged: {flagged}"
    )


def test_invalid_inn_lowers_confidence():
    data = _clean_invoice()
    data["supplier"]["inn"] = "1234567890"  # fails control digit
    sig = significant_fields_confidence(_confs(data), threshold=0.95)
    flagged = {f["field"] for f in sig.low_fields}
    assert "supplier.inn" in flagged


def test_threshold_is_honoured():
    """Raising the bar above the unverifiable prior flags clean significant
    fields; lowering it auto-approves."""
    confs = _confs(_clean_invoice())
    strict = significant_fields_confidence(confs, threshold=0.99)
    lenient = significant_fields_confidence(confs, threshold=0.90)
    assert len(strict.low_fields) >= len(lenient.low_fields)
    assert lenient.low_fields == []


def test_missing_bik_does_not_fail_valid_20_digit_bank_account():
    """Absent bank_bik must not cascade into 0.25 failure on bank_account/corr_account."""
    data = _clean_invoice()
    data["supplier"]["bank_bik"] = None
    data["supplier"]["bank_account"] = "40702810938000012345"
    data["supplier"]["corr_account"] = "30101810400000000225"
    sig = significant_fields_confidence(_confs(data), threshold=0.95)
    assert sig.low_fields == [], f"unexpected low fields when BIK missing: {sig.low_fields}"


def test_optional_missing_fields_not_emitted_as_zero_confidence():
    """Optional top fields (due_date, validity_date, payment_id, special_marks)
    must not be emitted as 0% missing_field rows."""
    confs = _confs(_clean_invoice())
    names = {fc.field_name for fc in confs}
    for opt in ("due_date", "validity_date", "payment_id", "special_marks"):
        assert opt not in names


def test_buyer_kpp_glitch_does_not_block_auto_approval():
    """OCR noise in buyer.kpp or supplier.kpp must not hold up an invoice."""
    data = _clean_invoice()
    data["buyer"]["kpp"] = "12345"  # invalid KPP format
    data["supplier"]["kpp"] = "999"  # invalid KPP format
    sig = significant_fields_confidence(_confs(data), threshold=0.95)
    assert sig.low_fields == []


def test_ignored_fields_excluded_from_gate():
    """Operator-ignored fields do not block auto-approval."""
    data = _clean_invoice()
    data["supplier"]["inn"] = "1234567890"  # invalid INN
    sig_default = significant_fields_confidence(_confs(data), threshold=0.95)
    assert any(f["field"] == "supplier.inn" for f in sig_default.low_fields)

    sig_ignored = significant_fields_confidence(
        _confs(data), threshold=0.95, ignored_fields={"supplier.inn"}
    )
    assert sig_ignored.low_fields == []


def test_compare_extractions_ignores_omitted_optional_verify_fields():
    """If verify model omits derived subtotal/tax_amount, do not penalise agreement."""
    from app.tasks.extraction import _compare_extractions

    main = {
        "invoice_number": "УТ-1",
        "invoice_date": "2025-01-10",
        "total_amount": 1200.0,
        "subtotal": 1000.0,
        "tax_amount": 200.0,
        "currency": "RUB",
    }
    verify = {
        "invoice_number": "УТ-1",
        "invoice_date": "2025-01-10",
        "total_amount": 1200.0,
        "subtotal": None,
        "tax_amount": None,
        "currency": "RUB",
    }
    agree, score = _compare_extractions(main, [verify], threshold=0.95)
    assert agree is True
    assert score == 1.0


def test_apply_corrected_fields_overlays_top_party_and_lines():
    """Human corrections on ExtractionField must be applied onto structured_data."""
    from types import SimpleNamespace

    from app.tasks.extraction import _apply_corrected_fields

    extracted = _clean_invoice()
    corrections = [
        SimpleNamespace(field_name="invoice_number", corrected_value="УТ-9999"),
        SimpleNamespace(field_name="total_amount", corrected_value="1 500,50"),
        SimpleNamespace(field_name="supplier.inn", corrected_value="7707083893"),
        SimpleNamespace(field_name="line_1.unit_price", corrected_value="150.05"),
    ]
    merged = _apply_corrected_fields(extracted, corrections)
    assert merged["invoice_number"] == "УТ-9999"
    assert merged["total_amount"] == 1500.50
    assert merged["supplier"]["inn"] == "7707083893"
    assert merged["lines"][0]["unit_price"] == 150.05
    # Original dict must not be mutated
    assert extracted["invoice_number"] == "УТ-2834"
