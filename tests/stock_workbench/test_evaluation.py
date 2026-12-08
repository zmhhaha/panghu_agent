from copy import deepcopy
from datetime import date, timedelta
import unittest

from stock_workbench.evaluation import evaluate_signal, summarize_evaluations, validate_market_data


def calendar(size=300):
    result, current = [], date(2025, 1, 2)
    while len(result) < size:
        if current.weekday() < 5:
            result.append(current.isoformat())
        current += timedelta(days=1)
    return result


def bars(days, code="600001.SH", price=100):
    return [{"code": code, "date": day, "open": price, "close": price,
             "price_basis": "total-return-v1"} for day in days]


def signal(days, **fields):
    return {"id": "signal-1", "code": "600001.SH", "pool": "B",
            "entered_on": days[0], "rule_version": "stock-rules.v1", **fields}


class EvaluationTests(unittest.TestCase):
    def setUp(self):
        self.days = calendar()
        self.rows = bars(self.days)
        self.signal = signal(self.days)

    def evaluate(self, *, rows=None, as_of=None, members=None, current_signal=None):
        return evaluate_signal(current_signal or self.signal, self.days,
                               self.rows if rows is None else rows,
                               as_of=as_of or self.days[60], benchmark_members=members)

    def test_entry_is_next_open_and_end_is_signal_plus_horizon(self):
        self.rows[0].update(open=10000, close=10000)
        self.rows[1]["open"] = 100
        self.rows[20]["close"] = 120
        self.rows[21]["close"] = 1000
        first, second = self.evaluate()
        self.assertEqual((first["start_date"], first["end_date"]), (self.days[1], self.days[20]))
        self.assertAlmostEqual(first["return"], 0.2)
        self.assertEqual(second["end_date"], self.days[60])
        self.assertTrue(first["reference_prices_only"])
        self.assertFalse(first["trading_simulation"])

    def test_daily_close_drawdown_includes_initial_open_and_negative_results(self):
        self.rows[1]["open"] = 200
        self.rows[1]["close"] = 160
        self.rows[2]["close"] = 100
        self.rows[20]["close"] = 180
        result = self.evaluate()[0]
        self.assertAlmostEqual(result["return"], -0.1)
        self.assertAlmostEqual(result["max_drawdown"], 0.5)

    def test_exit_does_not_shorten_fixed_window(self):
        exited = dict(self.signal, exited_on=self.days[3], state="exited")
        self.rows[20]["close"] = 80
        self.assertEqual(self.evaluate(current_signal=exited), self.evaluate())
        self.assertAlmostEqual(self.evaluate()[0]["return"], -0.2)

    def test_horizons_are_pool_specific_and_unmatured_stay_empty(self):
        result = self.evaluate(as_of=self.days[20])
        self.assertEqual([row["status"] for row in result], ["evaluated", "unmatured"])
        self.assertIsNone(result[1]["return"])
        c = self.evaluate(current_signal=dict(self.signal, pool="C"), as_of=self.days[120])
        self.assertEqual([row["horizon"] for row in c], [120, 250])
        self.assertEqual([row["status"] for row in c], ["evaluated", "unmatured"])

    def test_future_price_values_do_not_leak_into_earlier_evaluation(self):
        prior = self.evaluate(as_of=self.days[20])
        for row in self.rows[21:]:
            row.update(open=float("nan"), close=-100, price_basis="untrusted")
        self.rows.append(dict(self.rows[25]))
        self.assertEqual(self.evaluate(as_of=self.days[20]), prior)

    def test_same_day_close_is_unavailable_before_market_close(self):
        self.assertEqual(self.evaluate(as_of=self.days[20] + "T14:59:59+08:00")[0]["status"], "unmatured")
        self.assertEqual(self.evaluate(as_of=self.days[20] + "T07:00:00Z")[0]["status"], "evaluated")

    def test_missing_open_end_or_intermediate_close_is_retained(self):
        for index, field in ((1, "open"), (20, "close"), (10, "close")):
            with self.subTest(index=index, field=field):
                changed = deepcopy(self.rows)
                changed[index][field] = None
                result = self.evaluate(rows=changed)[0]
                self.assertEqual(result["status"], "not_evaluable")
                self.assertIsNone(result["return"])
                self.assertEqual(result["start_date"], self.days[1])
                self.assertTrue(result["reasons"])

    def test_delisted_missing_rows_are_not_dropped_or_filled(self):
        result = self.evaluate(rows=self.rows[:10])[0]
        self.assertEqual(result["status"], "not_evaluable")
        self.assertIn("end_price_missing", result["reasons"])
        summary = summarize_evaluations([result])
        self.assertEqual(summary["groups"][0]["all_events"]["event_count"], 1)
        self.assertEqual(summary["groups"][0]["all_events"]["evaluation_coverage_ratio"], 0)

    def test_suspension_and_unadjusted_prices_are_not_silently_filled(self):
        for change in ({"is_suspended": True}, {"price_basis": "raw"}):
            changed = deepcopy(self.rows)
            changed[1].update(change)
            result = self.evaluate(rows=changed)[0]
            self.assertEqual(result["status"], "not_evaluable")

    def test_limit_price_is_marked_without_claiming_execution(self):
        self.rows[1]["is_limit_up"] = True
        result = self.evaluate()[0]
        self.assertEqual(result["status"], "evaluated")
        self.assertEqual(result["trading_state_flags"], [{"date": self.days[1], "type": "is_limit_up"}])
        self.assertFalse(result["trading_simulation"])

    def test_later_available_correction_cannot_replace_as_of_price(self):
        self.rows[10]["available_at"] = self.days[61] + "T12:00:00+08:00"
        early = self.evaluate()[0]
        late = self.evaluate(as_of=self.days[62])[0]
        self.assertEqual(early["status"], "not_evaluable")
        self.assertEqual(late["status"], "evaluated")

    def test_replay_restores_visible_precompletion_observations_for_signal_and_benchmark(self):
        benchmark = bars(self.days, "600002.SH")
        signal_prior = dict(self.rows[20], close=120)
        benchmark_prior = dict(benchmark[20], close=110)
        completed_at = self.days[21] + "T17:00:00+08:00"
        # The new high was filled later, while the earlier close stayed valid.
        self.rows[20] = dict(signal_prior, high=125, available_at=completed_at)
        benchmark[20] = dict(benchmark_prior, high=115, available_at=completed_at)
        current = self.rows + benchmark
        versions = [self.rows[20], signal_prior, benchmark[20], benchmark_prior]
        for as_of in (self.days[20], self.days[21]):
            with self.subTest(as_of=as_of):
                result = evaluate_signal(self.signal, self.days, current, as_of=as_of,
                                         benchmark_members=["600002.SH"], bar_revisions=versions)[0]
                self.assertEqual(result["status"], "evaluated")
                self.assertEqual(result["benchmark"]["coverage_ratio"], 1)
                self.assertAlmostEqual(result["return"], 0.2)
                self.assertAlmostEqual(result["excess_return"], 0.1)

    def test_replay_selects_latest_eligible_revision_without_leaking_future_completion(self):
        original = dict(self.rows[20], close=None)
        first = dict(original, close=120, available_at=self.days[21] + "T17:00:00+08:00")
        latest = dict(first, high=125, available_at=self.days[22] + "T17:00:00+08:00")
        self.rows[20] = latest
        for versions in ([latest, original, first], [first, original, latest]):
            with self.subTest(versions=versions):
                early, mature, completed = [evaluate_signal(self.signal, self.days, self.rows, as_of=day,
                    bar_revisions=versions)[0] for day in self.days[20:23]]
                self.assertIn("end_close_missing_or_invalid", early["reasons"])
                self.assertAlmostEqual(mature["return"], 0.2)
                self.assertAlmostEqual(completed["return"], 0.2)

    def test_replay_rejects_conflicting_versions_with_equal_availability(self):
        source = dict(self.rows[20], available_at=self.days[20] + "T17:00:00+08:00")
        conflict = dict(source, available_at=self.days[20] + "T09:00:00Z", close=120)
        self.rows[20] = source
        with self.assertRaisesRegex(ValueError, "same availability time"):
            evaluate_signal(self.signal, self.days, self.rows, as_of=self.days[20], bar_revisions=[conflict])

    def test_replay_recognizes_legacy_quote_fills_at_identical_availability(self):
        available_at = self.days[20] + "T17:00:00+08:00"
        original = dict(self.rows[20], close=None, available_at=available_at, source_id="original")
        legacy_completion = dict(original, close=120, source_id="legacy-completion")
        self.rows[20] = dict(legacy_completion, high=125, available_at=self.days[21] + "T17:00:00+08:00")
        for revisions in ([original, legacy_completion], [legacy_completion, original]):
            with self.subTest(revisions=revisions):
                result = evaluate_signal(self.signal, self.days, self.rows, as_of=self.days[20],
                                         bar_revisions=revisions)[0]
                self.assertAlmostEqual(result["return"], 0.2)

    def test_frozen_benchmark_needs_all_members(self):
        benchmark = bars(self.days, "600002.SH")
        benchmark[20]["close"] = 110
        self.rows[20]["close"] = 120
        result = self.evaluate(rows=self.rows + benchmark, members=["600001.SH", "600002.SH"])[0]
        self.assertAlmostEqual(result["benchmark"]["return"], 0.15)
        self.assertAlmostEqual(result["excess_return"], 0.05)
        benchmark[10]["close"] = None
        missing = self.evaluate(rows=self.rows + benchmark, members=["600001.SH", "600002.SH"])[0]
        self.assertEqual(missing["status"], "evaluated")
        self.assertEqual(missing["benchmark"]["coverage_ratio"], 0.5)
        self.assertIsNone(missing["benchmark"]["return"])
        self.assertIsNone(missing["excess_return"])
        self.assertAlmostEqual(missing["benchmark"]["observed_subset_return"], 0.2)
        self.assertEqual(missing["benchmark"]["members"], ["600001.SH", "600002.SH"])

    def test_missing_future_calendar_does_not_invent_end_date(self):
        result = evaluate_signal(self.signal, self.days[:21], self.rows, as_of=self.days[20])
        self.assertEqual(result[1]["status"], "unmatured")
        self.assertIsNone(result[1]["end_date"])
        self.assertIn("horizon_calendar_incomplete", result[1]["reasons"])

    def test_bad_calendar_duplicate_prices_future_signal_and_naive_cutoff_rejected(self):
        for bad_calendar in ([self.days[0], self.days[0]], list(reversed(self.days))):
            with self.assertRaises(ValueError):
                evaluate_signal(self.signal, bad_calendar, self.rows, as_of=self.days[60])
        with self.assertRaises(ValueError):
            self.evaluate(rows=self.rows + [self.rows[10]])
        with self.assertRaises(ValueError):
            self.evaluate(as_of="2024-12-31")
        with self.assertRaises(ValueError):
            self.evaluate(as_of=self.days[60] + "T20:30:00")
        with self.assertRaises(ValueError):
            self.evaluate(members=["600001.SH", "600001.SH"])

    def test_functions_do_not_mutate_inputs(self):
        before = deepcopy((self.signal, self.rows, self.days))
        records = self.evaluate()
        saved = deepcopy(records)
        summarize_evaluations(records)
        self.assertEqual((self.signal, self.rows, self.days), before)
        self.assertEqual(records, saved)

    def test_summary_keeps_pools_horizons_versions_separate(self):
        b = self.evaluate(as_of=self.days[250])
        c = self.evaluate(current_signal=dict(self.signal, id="c", pool="C"), as_of=self.days[250])
        v2 = self.evaluate(current_signal=dict(self.signal, id="v2", rule_version="rules.v2"), as_of=self.days[250])
        summary = summarize_evaluations(b + c + v2)
        self.assertEqual(len(summary["groups"]), 6)
        self.assertEqual(summary["event_count"], 3)
        self.assertEqual(summary["unique_stock_count"], 1)
        self.assertFalse(summary["observations_independent"])

    def test_monthly_first_entry_is_chosen_without_survivorship_filter(self):
        first = self.evaluate(rows=self.rows[2:], as_of=self.days[100])
        later_signal = dict(self.signal, id="signal-2", entered_on=self.days[3])
        second = self.evaluate(current_signal=later_signal, as_of=self.days[100])
        summary = summarize_evaluations(second + first)
        for group in summary["groups"]:
            self.assertEqual(group["all_events"]["event_count"], 2)
            self.assertEqual(group["monthly_first_entries"]["event_count"], 1)
            self.assertEqual(group["monthly_first_entries"]["not_evaluable_count"], 1)
            self.assertEqual(group["monthly_first_signal_ids"], ["signal-1"])
            self.assertEqual(group["repeated_month_entries"], 1)

    def test_summary_replays_deduplicate_and_latest_observation_wins(self):
        early = self.evaluate(as_of=self.days[20])
        latest = self.evaluate(as_of=self.days[60])
        summary = summarize_evaluations(latest + early + latest)
        self.assertEqual(summary["input_record_count"], 6)
        self.assertEqual(summary["evaluation_count"], 2)
        self.assertEqual(summary["event_count"], 1)
        self.assertEqual(summary["groups"][1]["all_events"]["evaluated_count"], 1)


class MarketDataValidationTests(unittest.TestCase):
    def setUp(self):
        self.days = calendar(3)
        self.payload = {"calendar": self.days, "bars": bars(self.days)}

    def test_preserves_metadata_and_null_quotes_in_detached_copy(self):
        self.payload["bars"][0].update(open=None, source_id="public-fixture",
                                       available_at=self.days[0] + "T16:00:00+08:00",
                                       provenance={"version": "v1"})
        days, rows = validate_market_data(self.payload)
        self.assertEqual(rows, self.payload["bars"])
        rows[0]["provenance"]["version"] = "v2"
        days.append("2099-01-01")
        self.assertEqual(self.payload["bars"][0]["provenance"]["version"], "v1")
        self.assertEqual(len(self.payload["calendar"]), 3)

    def test_duplicates_outside_calendar_and_bad_codes_rejected(self):
        for mutation in (lambda p: p["bars"].append(deepcopy(p["bars"][0])),
                         lambda p: p["bars"][0].update(date="2000-01-01"),
                         lambda p: p["bars"][0].update(code="invalid"),
                         lambda p: p["calendar"].reverse()):
            changed = deepcopy(self.payload)
            mutation(changed)
            with self.assertRaises(ValueError):
                validate_market_data(changed)

    def test_ohlc_domains_and_enclosure(self):
        for change in ({"open": True}, {"close": float("nan")}, {"open": 0},
                       {"high": 99}, {"low": 101}, {"volume": -1}, {"amount": False},
                       {"price_basis": "raw"}, {"is_suspended": 1}):
            with self.subTest(change=change):
                changed = deepcopy(self.payload)
                changed["bars"][0].update(change)
                with self.assertRaises(ValueError):
                    validate_market_data(changed)
        self.payload["bars"][0].update(high=110, low=90, volume=0, amount=0)
        validate_market_data(self.payload)

    def test_optional_provenance_has_explicit_valid_types(self):
        for change in ({"source_id": ""}, {"available_at": self.days[0]},
                       {"available_at": self.days[0] + "T16:00:00"},
                       {"provenance": {"not_finite": float("inf")}}):
            changed = deepcopy(self.payload)
            changed["bars"][0].update(change)
            with self.assertRaises(ValueError):
                validate_market_data(changed)

    def test_bar_limit_is_checked_before_row_processing(self):
        self.payload["bars"] = [None] * 200001
        with self.assertRaisesRegex(ValueError, "200000"):
            validate_market_data(self.payload)


if __name__ == "__main__":
    unittest.main()
