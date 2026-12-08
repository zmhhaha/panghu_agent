from copy import deepcopy
from datetime import datetime, timezone
from decimal import Decimal, localcontext
import hashlib
import json

import pytest

from stock_workbench.price_policy import quote_cost_upper, validate_cost_quote, validate_price_policy


AS_OF = datetime.fromisoformat("2026-11-26T12:00:00+08:00")


def policy(currency="USD"):
    result = {
        "schema_version": "stock-price-policy.v1", "policy_id": "fixture-20261126",
        "provider": "fixture-gateway", "model_alias": "fixture-model",
        "source_url": "https://source.example/pricing?model=fixture-model&currency=USD",
        "captured_at": "2026-11-26T08:00:00+08:00",
        "valid_from": "2026-11-26T00:00:00+08:00",
        "valid_until": "2026-11-27T00:00:00+08:00",
        "currency": currency, "quoted_unit": "1m",
        "input_per_million": "2.5", "output_per_million": "10",
    }
    if currency == "USD":
        result["fx"] = {
            "rate_to_cny": "7.2", "source_url": "https://source.example/fx/USD-CNY",
            "captured_at": result["captured_at"], "valid_from": result["valid_from"],
            "valid_until": result["valid_until"],
        }
    return result


def quote(value=None, **bounds):
    options = {"max_input_tokens": 10_000, "max_output_tokens": 2_000, "max_requests": 3, "as_of": AS_OF}
    options.update(bounds)
    return quote_cost_upper(policy() if value is None else value, **options)


def test_usd_quote_includes_every_request_and_traceable_currency_conversion():
    result = quote()
    assert result["upper_cny"] == "0.972000"
    evidence = result["pricing_evidence"]
    assert evidence["upper_quote_currency_unrounded"] == "0.135"
    assert evidence["upper_cny_unrounded"] == "0.9720"
    assert evidence["max_requests"] == 3
    assert evidence["max_input_tokens"] == 10_000
    assert evidence["max_output_tokens"] == 2_000
    assert evidence["token_bounds_scope"] == "per-request"
    assert evidence["fx_rate_to_cny"] == "7.2"
    assert evidence["policy"]["provider"] == "fixture-gateway"
    assert evidence["policy"]["model_alias"] == "fixture-model"
    assert evidence["policy"]["fx"]["source_url"] == "https://source.example/fx/USD-CNY"
    assert evidence["quoted_at"] == "2026-11-26T04:00:00.000000Z"
    assert result["policy_sha256"] == evidence["policy_sha256"]
    encoded = json.dumps(evidence["policy"], ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    assert hashlib.sha256(encoded).hexdigest() == result["policy_sha256"]
    assert json.loads(json.dumps(result)) == result


def test_cny_quote_uses_identity_conversion_and_needs_no_exchange_feed():
    result = quote(policy("CNY"))
    assert result["upper_cny"] == "0.135000"
    assert result["pricing_evidence"]["fx_rate_to_cny"] == "1"
    assert "fx" not in result["pricing_evidence"]["policy"]
    supplied = policy("CNY")
    supplied["fx"] = policy()["fx"]
    with pytest.raises(ValueError, match="CNY quotes"):
        quote(supplied)


def test_admission_quote_requires_source_digests_and_recomputes_price_and_expiry():
    value = policy()
    value["source_sha256"] = "a" * 64
    with pytest.raises(ValueError, match="fx.source_sha256"):
        validate_cost_quote(quote(value), as_of=AS_OF)
    value["fx"]["source_sha256"] = "b" * 64
    cost = quote(value)
    assert validate_cost_quote(cost, as_of=AS_OF) == cost
    assert cost["pricing_evidence"]["policy"]["fx"]["source_sha256"] == "b" * 64
    with pytest.raises(ValueError, match="not valid"):
        validate_cost_quote(cost, as_of=datetime.fromisoformat("2026-11-27T00:00:00+08:00"))
    with pytest.raises(ValueError, match="does not match"):
        validate_cost_quote({**cost, "upper_cny": "0.000000"}, as_of=AS_OF)


def test_rounding_occurs_only_after_summing_requests_and_converting_currency():
    value = policy()
    value.update(input_per_million="0.1", output_per_million="0.1")
    value["fx"]["rate_to_cny"] = "1.1"
    result = quote(value, max_input_tokens=1, max_output_tokens=1, max_requests=3)
    assert result["upper_cny"] == "0.000001"  # Exact 0.00000066; per-term rounding would overstate it.
    assert Decimal(result["pricing_evidence"]["upper_cny_unrounded"]) == Decimal("0.00000066")
    value.update(input_per_million="0.000000000001", output_per_million="0.000000000001")
    value["fx"]["rate_to_cny"] = "0.000000000001"
    assert quote(value, max_input_tokens=1, max_output_tokens=1, max_requests=1)["upper_cny"] == "0.000001"


def test_exact_decimal_calculation_ignores_callers_decimal_context():
    value = policy()
    value.update(input_per_million="999999999999.999999999999",
                 output_per_million="999999999999.999999999999")
    value["fx"]["rate_to_cny"] = "999999999999.999999999999"
    expected = quote(value, max_input_tokens=1_000_000, max_output_tokens=1_000_000, max_requests=16)
    with localcontext() as context:
        context.prec = 1
        assert quote(value, max_input_tokens=1_000_000, max_output_tokens=1_000_000, max_requests=16) == expected
    assert Decimal(expected["upper_cny"]) >= Decimal(expected["pricing_evidence"]["upper_cny_unrounded"])


def test_canonical_policy_is_detached_and_equivalent_representations_hash_equally():
    original = policy()
    before = deepcopy(original)
    alternate = deepcopy(original)
    alternate.update(input_per_million="2.5000", output_per_million="10.000000000000")
    alternate["fx"]["rate_to_cny"] = "7.2000"
    for quote_evidence in (alternate, alternate["fx"]):
        for field in ("captured_at", "valid_from", "valid_until"):
            quote_evidence[field] = datetime.fromisoformat(quote_evidence[field]).astimezone(timezone.utc).isoformat()
    first, second = quote(original), quote(alternate)
    assert first == second
    assert original == before
    first["pricing_evidence"]["policy"]["fx"]["rate_to_cny"] = "1"
    assert original == before
    assert validate_price_policy(validate_price_policy(original, as_of=AS_OF), as_of=AS_OF) == second["pricing_evidence"]["policy"]
    alternate["output_per_million"] = "11"
    assert quote(alternate)["policy_sha256"] != second["policy_sha256"]


@pytest.mark.parametrize("field", ["policy_id", "provider", "model_alias", "source_url", "captured_at",
                                  "valid_from", "valid_until", "currency", "input_per_million",
                                  "output_per_million", "quoted_unit", "fx"])
def test_missing_quote_evidence_is_never_interpreted_as_free(field):
    value = policy()
    del value[field]
    with pytest.raises(ValueError):
        quote(value)


@pytest.mark.parametrize("field", ["rate_to_cny", "source_url", "captured_at", "valid_from", "valid_until"])
def test_usd_requires_complete_fx_evidence(field):
    value = policy()
    del value["fx"][field]
    with pytest.raises(ValueError, match="fx"):
        quote(value)


@pytest.mark.parametrize("field", ["provider", "model_alias"])
@pytest.mark.parametrize("identity", ["unknown", "unconfigured", "", " ", True, None])
def test_unknown_provider_or_model_cannot_claim_free_rates(field, identity):
    value = policy()
    value.update(input_per_million="0", output_per_million="0", zero_rate_reason="Fixture public zero quote")
    value[field] = identity
    with pytest.raises(ValueError):
        quote(value)


@pytest.mark.parametrize("field", ["input_per_million", "output_per_million"])
def test_zero_rate_needs_explicit_source_documentation(field):
    value = policy()
    value[field] = "0.000"
    with pytest.raises(ValueError, match="zero_rate_reason"):
        quote(value)
    value.update(input_per_million="0.000", output_per_million="0", zero_rate_reason="The fixture source explicitly quotes zero input and output fees.")
    result = quote(value)
    assert result["upper_cny"] == "0.000000"
    assert result["pricing_evidence"]["policy"]["input_per_million"] == "0"
    assert result["pricing_evidence"]["policy"]["source_url"] == value["source_url"]


@pytest.mark.parametrize("value", [None, True, False, 0, 1.5, "NaN", "Infinity", "-1", "-0", "1e-2",
                                  "+1", "1.0000000000001", "1000000000000", " 1", "01", "0."])
@pytest.mark.parametrize("field", ["input_per_million", "output_per_million", "rate_to_cny"])
def test_invalid_decimal_rates_are_rejected(value, field):
    supplied = policy()
    destination = supplied["fx"] if field == "rate_to_cny" else supplied
    destination[field] = value
    with pytest.raises(ValueError, match=field):
        quote(supplied)


@pytest.mark.parametrize("rate", ["0", "0.000000000000"])
def test_zero_fx_cannot_erase_a_nonzero_bill(rate):
    value = policy()
    value["fx"]["rate_to_cny"] = rate
    with pytest.raises(ValueError, match="positive"):
        quote(value)


@pytest.mark.parametrize("section", ["policy", "fx"])
@pytest.mark.parametrize("field,timestamp", [
    ("captured_at", "2026-11-26T12:00:01+08:00"),
    ("valid_from", "2026-11-26T12:00:01+08:00"),
    ("valid_until", "2026-11-26T12:00:00+08:00"),
    ("valid_until", "2026-11-25T12:00:00+08:00"),
    ("valid_until", "2026-11-27T00:00:00"),
    ("valid_until", "2026-11-31T00:00:00Z"),
    ("valid_until", None),
])
def test_quote_and_fx_must_both_be_current_and_have_known_expiry(section, field, timestamp):
    value = policy()
    target = value if section == "policy" else value["fx"]
    target[field] = timestamp
    with pytest.raises(ValueError):
        quote(value)


def test_effective_start_is_inclusive_and_expiration_is_exclusive():
    value = policy()
    for target in (value, value["fx"]):
        target["captured_at"] = target["valid_from"]
    quote(value, as_of=datetime.fromisoformat(value["valid_from"]))
    with pytest.raises(ValueError, match="not valid"):
        quote(value, as_of=datetime.fromisoformat(value["valid_until"]))
    with pytest.raises(ValueError, match="as_of"):
        quote(value, as_of=datetime(2026, 11, 26))


@pytest.mark.parametrize("source", [
    "http://source.example/pricing", "https://user:super-secret@source.example/pricing",
    "https://source.example/pricing#super-secret", "https://source.example/pricing?api_key=super-secret",
    "https://source.example/pricing?access_token=super-secret",
    "https://source.example/pricing?%61pi%5fkey=super-secret",
    "https://source.example/pricing?X-Amz-Signature=super-secret",
    "https://source.example/pricing?authorization=super-secret",
    "https://source.example:bad/pricing", "https:///pricing",
])
@pytest.mark.parametrize("section", ["policy", "fx"])
def test_source_urls_reject_credentials_and_errors_do_not_echo_them(source, section):
    value = policy()
    target = value if section == "policy" else value["fx"]
    target["source_url"] = source
    with pytest.raises(ValueError, match="source_url") as error:
        quote(value)
    assert "super-secret" not in str(error.value)
    assert source not in str(error.value)


@pytest.mark.parametrize("field,value", [
    ("max_input_tokens", 0), ("max_input_tokens", 1_000_001), ("max_input_tokens", True),
    ("max_output_tokens", -1), ("max_output_tokens", 1_000_001), ("max_output_tokens", False),
    ("max_output_tokens", 1.5), ("max_requests", 0), ("max_requests", 17),
    ("max_requests", True), ("max_requests", "3"),
])
def test_explicit_execution_bounds_are_positive_bounded_integers(field, value):
    with pytest.raises(ValueError, match=field):
        quote(**{field: value})


def test_request_count_defaults_to_one_but_token_bounds_are_required():
    assert quote_cost_upper(policy(), max_input_tokens=10_000, max_output_tokens=2_000, as_of=AS_OF)["upper_cny"] == "0.324000"
    with pytest.raises(TypeError):
        quote_cost_upper(policy(), as_of=AS_OF)


@pytest.mark.parametrize("field,value", [("upper_cny", "300"), ("budget_cny", "300"),
                                        ("actual_charge", "0"), ("usage", {"tokens": 1})])
def test_caller_budget_and_agent_claims_are_not_pricing_evidence(field, value):
    supplied = policy()
    supplied[field] = value
    with pytest.raises(ValueError, match="unsupported"):
        quote(supplied)


@pytest.mark.parametrize("field,value", [("currency", "EUR"), ("currency", None),
                                        ("quoted_unit", "1k"), ("quoted_unit", 1_000_000)])
def test_currency_and_billing_unit_are_never_inferred(field, value):
    supplied = policy()
    supplied[field] = value
    with pytest.raises(ValueError, match=field):
        quote(supplied)
