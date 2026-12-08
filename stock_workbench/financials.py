"""Point-in-time financial arithmetic; no data acquisition or estimates.

Amounts use Decimal. Dates describe calendar-year Chinese financial statements;
disclosure and optional acquisition timestamps must include a timezone. Callers
remain responsible for proving the source, selecting the latest applicable
reporting period, and retaining the returned version identities in their snapshot.
The disclosure date in Asia/Shanghai must strictly follow the period end date;
a date-only period end does not establish that the same day has already ended.
"""

from dataclasses import dataclass
from datetime import date, datetime
from decimal import Context, Decimal, localcontext
from typing import Iterable
from zoneinfo import ZoneInfo


CONSOLIDATED = "consolidated"
ATTRIBUTABLE = "attributable"
NET_PROFIT = "net_profit"
OPERATING_CASH_FLOW = "operating_cash_flow"
WEIGHTED_AVERAGE_ROE = "weighted_average_roe"
_CHINA = ZoneInfo("Asia/Shanghai")


class FinancialDataError(ValueError):
    """A required financial value, period, identity, or timestamp is invalid."""


def _timestamp(value: datetime, name: str) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise FinancialDataError(f"{name} must be a timezone-aware datetime")
    return value


def _number(value: Decimal | int | float) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (Decimal, int, float)):
        raise FinancialDataError("value must be a finite Decimal, int, or float; bool is invalid")
    result = value if isinstance(value, Decimal) else Decimal(str(value))
    if not result.is_finite():
        raise FinancialDataError("value must be finite")
    return result


@dataclass(frozen=True, slots=True)
class FinancialPeriod:
    ticker: str
    metric: str
    currency: str
    scope: str
    period_start: date
    period_end: date
    disclosed_at: datetime
    value: Decimal | int | float
    version_id: str = "original"
    acquired_at: datetime | None = None
    unit: str = "base"

    def __post_init__(self) -> None:
        for name in ("ticker", "metric", "currency", "scope", "version_id", "unit"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value or value != value.strip():
                raise FinancialDataError(f"{name} must be a nonempty, trimmed string")
        if self.scope not in (CONSOLIDATED, ATTRIBUTABLE):
            raise FinancialDataError("scope must be consolidated or attributable")
        for name in ("period_start", "period_end"):
            if type(getattr(self, name)) is not date:
                raise FinancialDataError(f"{name} must be a date, not a datetime")
        if self.period_start > self.period_end:
            raise FinancialDataError("period_start must not follow period_end")
        _timestamp(self.disclosed_at, "disclosed_at")
        if self.disclosed_at.astimezone(_CHINA).date() <= self.period_end:
            raise FinancialDataError("disclosure Asia/Shanghai date must be after the statement period end")
        if self.acquired_at is not None:
            _timestamp(self.acquired_at, "acquired_at")
        object.__setattr__(self, "value", _number(self.value))

    @property
    def identity(self) -> tuple[str, str, str, str, str]:
        return self.ticker, self.metric, self.currency, self.scope, self.unit

    @property
    def period_key(self) -> tuple[str, str, str, str, str, date, date]:
        return (*self.identity, self.period_start, self.period_end)


def _visible(period: FinancialPeriod | None, as_of: datetime) -> FinancialPeriod:
    _timestamp(as_of, "as_of")
    if not isinstance(period, FinancialPeriod):
        raise FinancialDataError("missing required FinancialPeriod")
    if period.disclosed_at > as_of:
        raise FinancialDataError("financial period was disclosed after as_of")
    if period.acquired_at is not None and period.acquired_at > as_of:
        raise FinancialDataError("financial period was acquired after as_of")
    return period


def select_as_of_versions(
    periods: Iterable[FinancialPeriod], *, as_of: datetime
) -> tuple[FinancialPeriod, ...]:
    """Select the latest known disclosure per exact period without backfilling.

    A correction published (or, if recorded, acquired) after as_of is excluded.
    Ambiguous simultaneous disclosures with different values are rejected.
    Missing acquisition evidence is not manufactured by this function.
    """
    _timestamp(as_of, "as_of")
    groups: dict[tuple[str, str, str, str, str, date, date], list[FinancialPeriod]] = {}
    for period in periods:
        if not isinstance(period, FinancialPeriod):
            raise FinancialDataError("expected FinancialPeriod")
        if period.disclosed_at > as_of or (
            period.acquired_at is not None and period.acquired_at > as_of
        ):
            continue
        groups.setdefault(period.period_key, []).append(period)
    selected = []
    for key in sorted(groups):
        latest_timestamp = max(period.disclosed_at for period in groups[key])
        latest = [period for period in groups[key] if period.disclosed_at == latest_timestamp]
        if len({(period.value, period.version_id) for period in latest}) != 1:
            raise FinancialDataError("ambiguous versions share a disclosure timestamp")
        selected.append(min(latest, key=lambda period: (
            period.acquired_at or period.disclosed_at, period.acquired_at is not None
        )))
    return tuple(selected)


def _annual(period: FinancialPeriod) -> None:
    year = period.period_end.year
    if period.period_start != date(year, 1, 1) or period.period_end != date(year, 12, 31):
        raise FinancialDataError("a complete calendar-year statement is required")


def _ytd(period: FinancialPeriod) -> None:
    end = period.period_end
    if period.period_start != date(end.year, 1, 1) or (end.month, end.day) not in (
        (3, 31), (6, 30), (9, 30), (12, 31)
    ):
        raise FinancialDataError("YTD must start January 1 and end at a reporting quarter")


def calculate_ttm(
    annual: FinancialPeriod | None,
    current_ytd: FinancialPeriod | None,
    prior_ytd: FinancialPeriod | None,
    *,
    as_of: datetime,
) -> Decimal:
    """Return annual + current YTD - prior matching YTD, or reject the input."""
    annual = _visible(annual, as_of)
    current_ytd = _visible(current_ytd, as_of)
    prior_ytd = _visible(prior_ytd, as_of)
    if not (annual.identity == current_ytd.identity == prior_ytd.identity):
        raise FinancialDataError("TTM ticker, metric, currency, scope, and unit must match")
    _annual(annual)
    _ytd(current_ytd)
    _ytd(prior_ytd)
    if (
        current_ytd.period_end.year != annual.period_end.year + 1
        or prior_ytd.period_end.year != annual.period_end.year
        or (current_ytd.period_end.month, current_ytd.period_end.day)
        != (prior_ytd.period_end.month, prior_ytd.period_end.day)
    ):
        raise FinancialDataError("TTM periods must use consecutive years and matching YTD anchors")
    with localcontext(Context(prec=38)):
        return annual.value + current_ytd.value - prior_ytd.value


def _three_years(
    periods: Iterable[FinancialPeriod], *, as_of: datetime, metric: str, scope: str
) -> tuple[FinancialPeriod, ...]:
    _timestamp(as_of, "as_of")
    values = tuple(_visible(period, as_of) for period in periods)
    if len(values) != 3:
        raise FinancialDataError("exactly three complete consecutive annual statements are required")
    for period in values:
        _annual(period)
        if period.metric != metric or period.scope != scope:
            raise FinancialDataError(f"expected {scope} {metric}")
    if any(period.identity != values[0].identity for period in values):
        raise FinancialDataError("annual ticker, metric, currency, scope, and unit must match")
    ordered = tuple(sorted(values, key=lambda period: period.period_end))
    years = [period.period_end.year for period in ordered]
    if years != list(range(years[0], years[0] + 3)):
        raise FinancialDataError("annual statements must cover three distinct consecutive years")
    return ordered


def three_year_cash_conversion(
    cash_flows: Iterable[FinancialPeriod],
    profits: Iterable[FinancialPeriod],
    *,
    as_of: datetime,
) -> Decimal:
    """C-pool ratio: summed consolidated CFO / summed consolidated profit.

    Every annual CFO and profit must be positive, not just the three-year sum.
    This computes a metric; it does not assert that a strategy is profitable.
    """
    cash = _three_years(cash_flows, as_of=as_of, metric=OPERATING_CASH_FLOW, scope=CONSOLIDATED)
    income = _three_years(profits, as_of=as_of, metric=NET_PROFIT, scope=CONSOLIDATED)
    for flow, profit in zip(cash, income):
        if (flow.ticker, flow.currency, flow.unit, flow.period_start, flow.period_end) != (
            profit.ticker, profit.currency, profit.unit, profit.period_start, profit.period_end
        ):
            raise FinancialDataError("cash flow and profit must have matching ticker, currency, and periods/units")
        if flow.value <= 0 or profit.value <= 0:
            raise FinancialDataError("every annual cash flow and profit must be positive")
    with localcontext(Context(prec=38)):
        return sum((period.value for period in cash), Decimal(0)) / sum(
            (period.value for period in income), Decimal(0)
        )


def three_year_roe_median(
    periods: Iterable[FinancialPeriod], *, as_of: datetime
) -> Decimal:
    """Median of three disclosed annual weighted-average attributable ROEs.

    Values must already use one consistent unit (for example, decimal ratios);
    this function does not infer percent versus ratio from the numeric value.
    """
    values = _three_years(
        periods, as_of=as_of, metric=WEIGHTED_AVERAGE_ROE, scope=ATTRIBUTABLE
    )
    return sorted(period.value for period in values)[1]
