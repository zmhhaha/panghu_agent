"""Validate operator-supplied source receipts without retaining private files."""
from datetime import datetime, timezone
from decimal import Context, Decimal, ROUND_HALF_UP, localcontext
import hashlib
from pathlib import Path
from zoneinfo import ZoneInfo

from .price_policy import _object, _rate, _text, _timestamp, _utc, evidence_sha256

SHANGHAI = ZoneInfo("Asia/Shanghai")
DATA_EXPENSE = "stock-data-expense.v1"
_FIELDS = {"schema_version", "vendor", "expense_ref", "occurred_at", "currency",
           "amount", "actual_cny", "receipt_sha256", "fx"}
_FX_REQUIRED = {"rate_to_cny", "source_sha256"}
_FX_FIELDS = _FX_REQUIRED | {"settlement_fee_cny", "cny_decimal_places"}


def _verify_receipt(path, expected, field):
    matched = evidence_sha256(expected, field)
    if path is None:
        raise ValueError(f"{field}: corresponding source file required")
    with Path(path).open("rb") as stream:
        observed = hashlib.file_digest(stream, "sha256").hexdigest()
    if observed != matched:
        raise ValueError(f"{field}: source file digest mismatch")
    return observed


def validate_data_expense(payload, receipt, *, fx_receipt=None, now=None):
    _object(payload, _FIELDS, _FIELDS - {"fx"}, "data expense")
    if payload["schema_version"] != DATA_EXPENSE:
        raise ValueError("Unsupported data expense schema")
    occurred_at = _timestamp(payload["occurred_at"], "occurred_at")
    if occurred_at > (now or datetime.now(timezone.utc)):
        raise ValueError("Expense occurrence cannot be in the future")
    currency = payload["currency"]
    if currency not in ("CNY", "USD"):
        raise ValueError("Expense currency must be CNY or USD")
    amount = _rate(payload["amount"], "amount", positive=True)
    actual = _rate(payload["actual_cny"], "actual_cny", positive=True)
    record = dict(schema_version=DATA_EXPENSE, vendor=_text(payload["vendor"], "vendor", maximum=128),
                  expense_ref=_text(payload["expense_ref"], "expense_ref", maximum=128),
                  occurred_at=_utc(occurred_at), month=occurred_at.astimezone(SHANGHAI).strftime("%Y-%m"),
                  currency=currency, amount=amount, actual_cny=actual,
                  receipt_sha256=_verify_receipt(receipt, payload["receipt_sha256"], "receipt_sha256"))
    if currency == "CNY":
        if Decimal(amount) != Decimal(actual) or "fx" in payload or fx_receipt is not None:
            raise ValueError("CNY expense requires the same charged and original amount without FX evidence")
    else:
        fx = payload.get("fx")
        _object(fx, _FX_FIELDS, _FX_REQUIRED, "fx")
        rate = _rate(fx["rate_to_cny"], "fx.rate_to_cny", positive=True)
        fee = _rate(fx.get("settlement_fee_cny", "0"), "fx.settlement_fee_cny")
        precision = fx.get("cny_decimal_places", 2)
        if type(precision) is not int or not 2 <= precision <= 6:
            raise ValueError("fx.cny_decimal_places: integer from 2 through 6 required")
        with localcontext(Context(prec=80)):
            converted = (Decimal(amount) * Decimal(rate) + Decimal(fee)).quantize(
                Decimal(1).scaleb(-precision), rounding=ROUND_HALF_UP)
        if converted != Decimal(actual):
            raise ValueError("Actual CNY must match the source rate and settlement fee at the recorded precision")
        record["fx"] = dict(rate_to_cny=rate, settlement_fee_cny=fee, cny_decimal_places=precision,
                            source_sha256=_verify_receipt(fx_receipt, fx["source_sha256"], "fx.source_sha256"))
    return record
