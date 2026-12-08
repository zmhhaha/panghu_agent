from dataclasses import FrozenInstanceError, replace
from datetime import date, datetime, timezone
from decimal import Decimal, localcontext

import pytest

from stock_workbench.financials import (
    ATTRIBUTABLE,
    CONSOLIDATED,
    NET_PROFIT,
    OPERATING_CASH_FLOW,
    WEIGHTED_AVERAGE_ROE,
    FinancialDataError,
    FinancialPeriod,
    calculate_ttm,
    select_as_of_versions,
    three_year_cash_conversion,
    three_year_roe_median,
)


AS_OF = datetime(2026, 11, 11, 12, 30, tzinfo=timezone.utc)


def statement(year, value, *, end=(12, 31), metric=NET_PROFIT, scope=CONSOLIDATED, **changes):
    data = dict(
        ticker="600000.SH", metric=metric, currency="CNY", scope=scope,
        period_start=date(year, 1, 1), period_end=date(year, *end),
        disclosed_at=datetime(year + (end == (12, 31)), 4 if end == (12, 31) else 10, 20,
                              tzinfo=timezone.utc), value=value,
    )
    data.update(changes)
    return FinancialPeriod(**data)


def ttm_inputs():
    return statement(2025, 100), statement(2026, 70, end=(9, 30)), statement(2025, 60, end=(9, 30))


def annual_series(values, *, metric=NET_PROFIT, scope=CONSOLIDATED, years=(2023, 2024, 2025)):
    return [statement(year, value, metric=metric, scope=scope) for year, value in zip(years, values)]


def test_ttm_uses_cumulative_period_difference_and_decimal():
    assert calculate_ttm(*ttm_inputs(), as_of=AS_OF) == Decimal("110")
    assert isinstance(calculate_ttm(*ttm_inputs(), as_of=AS_OF), Decimal)


def test_period_is_immutable():
    period = statement(2025, 100)
    with pytest.raises(FrozenInstanceError):
        period.value = Decimal(200)


@pytest.mark.parametrize("value", [True, False, float("nan"), float("inf"), float("-inf"),
                                  Decimal("NaN"), Decimal("Infinity"), Decimal("sNaN"), "100", None])
def test_invalid_numbers_are_rejected(value):
    with pytest.raises(FinancialDataError):
        statement(2025, value)


@pytest.mark.parametrize("missing", [0, 1, 2])
def test_missing_ttm_component_is_not_zero_filled(missing):
    inputs = list(ttm_inputs())
    inputs[missing] = None
    with pytest.raises(FinancialDataError, match="missing"):
        calculate_ttm(*inputs, as_of=AS_OF)


@pytest.mark.parametrize("field,value", [
    ("ticker", "600001.SH"), ("metric", OPERATING_CASH_FLOW),
    ("currency", "USD"), ("scope", ATTRIBUTABLE), ("unit", "ten_thousand"),
])
def test_ttm_rejects_identity_and_accounting_mismatch(field, value):
    annual, current, prior = ttm_inputs()
    with pytest.raises(FinancialDataError, match="must match"):
        calculate_ttm(annual, replace(current, **{field: value}), prior, as_of=AS_OF)


def test_ttm_rejects_future_disclosure_even_on_same_day():
    annual, current, prior = ttm_inputs()
    current = replace(current, disclosed_at=AS_OF.replace(hour=13))
    with pytest.raises(FinancialDataError, match="disclosed after"):
        calculate_ttm(annual, current, prior, as_of=AS_OF)


def test_ttm_rejects_late_acquisition():
    annual, current, prior = ttm_inputs()
    current = replace(current, acquired_at=AS_OF.replace(hour=13))
    with pytest.raises(FinancialDataError, match="acquired after"):
        calculate_ttm(annual, current, prior, as_of=AS_OF)


@pytest.mark.parametrize("change", [
    {"period_start": date(2026, 7, 1)},
    {"period_end": date(2026, 6, 30)},
    {"period_start": date(2024, 1, 1), "period_end": date(2024, 9, 30)},
])
def test_ttm_rejects_quarter_not_ytd_and_misaligned_anchors(change):
    annual, current, prior = ttm_inputs()
    with pytest.raises(FinancialDataError):
        calculate_ttm(annual, replace(current, **change), prior, as_of=AS_OF)


def test_ttm_requires_complete_annual_statement():
    annual, current, prior = ttm_inputs()
    with pytest.raises(FinancialDataError, match="complete calendar-year"):
        calculate_ttm(replace(annual, period_end=date(2025, 9, 30)), current, prior, as_of=AS_OF)


def test_corrections_do_not_backfill_historical_values():
    original = statement(2025, 100, version_id="v1")
    correction = replace(original, value=150, version_id="v2", disclosed_at=AS_OF.replace(hour=13))
    assert select_as_of_versions([correction, original], as_of=AS_OF) == (original,)
    assert select_as_of_versions([original, correction], as_of=AS_OF.replace(hour=14)) == (correction,)
    assert original.value == Decimal(100)


def test_correction_needs_to_have_been_acquired_if_timestamp_is_supplied():
    original = statement(2025, 100)
    correction = replace(original, value=150, version_id="v2",
                         disclosed_at=AS_OF.replace(hour=11), acquired_at=AS_OF.replace(hour=13))
    assert select_as_of_versions([correction, original], as_of=AS_OF) == (original,)


def test_ambiguous_versions_are_rejected():
    original = statement(2025, 100)
    contradictory = replace(original, value=150, version_id="other")
    with pytest.raises(FinancialDataError, match="ambiguous"):
        select_as_of_versions([original, contradictory], as_of=AS_OF)


def test_three_year_cash_conversion_is_ratio_of_sums():
    cash = annual_series([8, 24, 48], metric=OPERATING_CASH_FLOW)
    profits = annual_series([10, 30, 60])
    assert three_year_cash_conversion(reversed(cash), profits, as_of=AS_OF) == Decimal("0.8")


@pytest.mark.parametrize("values", [[-1, 100, 100], [0, 100, 100]])
@pytest.mark.parametrize("side", ["cash", "profit"])
def test_positive_total_does_not_hide_nonpositive_year(values, side):
    cash = annual_series(values if side == "cash" else [10, 10, 10], metric=OPERATING_CASH_FLOW)
    profits = annual_series(values if side == "profit" else [10, 10, 10])
    with pytest.raises(FinancialDataError, match="every annual"):
        three_year_cash_conversion(cash, profits, as_of=AS_OF)


def test_cash_conversion_cannot_mix_consolidated_cash_and_attributable_profit():
    cash = annual_series([10, 10, 10], metric=OPERATING_CASH_FLOW)
    profits = annual_series([10, 10, 10], scope=ATTRIBUTABLE)
    with pytest.raises(FinancialDataError, match="consolidated"):
        three_year_cash_conversion(cash, profits, as_of=AS_OF)


@pytest.mark.parametrize("years", [(2022, 2024, 2025), (2024, 2024, 2025)])
def test_three_year_series_must_be_consecutive_and_distinct(years):
    cash = annual_series([10, 10, 10], metric=OPERATING_CASH_FLOW, years=years)
    profits = annual_series([10, 10, 10], years=years)
    with pytest.raises(FinancialDataError, match="distinct consecutive"):
        three_year_cash_conversion(cash, profits, as_of=AS_OF)


def test_cash_and_profit_must_cover_same_years():
    cash = annual_series([10, 10, 10], metric=OPERATING_CASH_FLOW, years=(2022, 2023, 2024))
    profits = annual_series([10, 10, 10])
    with pytest.raises(FinancialDataError, match="matching ticker, currency, and periods"):
        three_year_cash_conversion(cash, profits, as_of=AS_OF)


def test_three_disclosed_annual_weighted_roe_values_use_median():
    periods = annual_series([Decimal("0.10"), Decimal("0.90"), Decimal("0.20")],
                            metric=WEIGHTED_AVERAGE_ROE, scope=ATTRIBUTABLE)
    assert three_year_roe_median(periods, as_of=AS_OF) == Decimal("0.20")
    with pytest.raises(FinancialDataError, match="exactly three"):
        three_year_roe_median(periods[:2], as_of=AS_OF)


def test_roe_cannot_be_reconstructed_from_a_different_metric_or_scope():
    periods = annual_series([0.1, 0.2, 0.3], metric=WEIGHTED_AVERAGE_ROE, scope=CONSOLIDATED)
    with pytest.raises(FinancialDataError, match="attributable"):
        three_year_roe_median(periods, as_of=AS_OF)


def test_naive_timestamps_are_rejected():
    with pytest.raises(FinancialDataError, match="timezone-aware"):
        statement(2025, 100, disclosed_at=datetime(2026, 4, 20))
    with pytest.raises(FinancialDataError, match="timezone-aware"):
        calculate_ttm(*ttm_inputs(), as_of=datetime(2026, 11, 11))


def test_disclosure_cannot_precede_the_statement_period_end():
    with pytest.raises(FinancialDataError, match="period end"):
        statement(2025, 100, disclosed_at=datetime(2025, 1, 1, tzinfo=timezone.utc))


@pytest.mark.parametrize("end,disclosed_at", [
    ((12, 31), "2025-12-31T23:59:59+08:00"),
    ((12, 31), "2025-12-31T15:59:59Z"),
    ((12, 31), "2026-01-01T00:30:00+14:00"),
    ((9, 30), "2025-09-30T15:59:59Z"),
])
def test_disclosure_must_follow_the_entire_shanghai_period_end_day(end, disclosed_at):
    with pytest.raises(FinancialDataError, match="period end"):
        statement(2025, 100, end=end, disclosed_at=datetime.fromisoformat(disclosed_at))


@pytest.mark.parametrize("end,disclosed_at", [
    ((12, 31), "2025-12-31T16:00:00Z"),
    ((12, 31), "2026-01-01T00:00:00+08:00"),
    ((9, 30), "2025-09-30T16:00:00Z"),
])
def test_disclosure_uses_shanghai_day_even_when_utc_day_has_not_ended(end, disclosed_at):
    published = datetime.fromisoformat(disclosed_at)
    assert statement(2025, 100, end=end, disclosed_at=published).disclosed_at == published


def test_arithmetic_does_not_inherit_callers_decimal_precision():
    with localcontext() as context:
        context.prec = 1
        assert calculate_ttm(*ttm_inputs(), as_of=AS_OF) == Decimal("110")


def test_cash_and_profit_must_have_same_amount_unit():
    cash = annual_series([10, 10, 10], metric=OPERATING_CASH_FLOW)
    profits = [replace(period, unit="ten_thousand") for period in annual_series([10, 10, 10])]
    with pytest.raises(FinancialDataError, match="units"):
        three_year_cash_conversion(cash, profits, as_of=AS_OF)


def test_latest_unambiguous_correction_selection_is_order_independent():
    original = statement(2025, 100, version_id="v1")
    conflicting_old = replace(original, value=101, version_id="v1-conflict")
    latest = replace(original, value=150, version_id="v2", disclosed_at=AS_OF)
    assert select_as_of_versions([original, conflicting_old, latest], as_of=AS_OF) == (latest,)
    assert select_as_of_versions([latest, conflicting_old, original], as_of=AS_OF) == (latest,)
