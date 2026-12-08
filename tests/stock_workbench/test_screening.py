"""Behavioral checks for frozen v1 rules; no data source or model calls."""
from copy import deepcopy
import unittest

from stock_workbench.screening import DEFAULT_CONFIG, _percentiles, get_default_config, screen_snapshot


def snapshot(count=20):
    stocks = []
    for i in range(count):
        stocks.append({
            "code": f"{600001 + i:06d}.SH", "name": f"Stock {i}", "exchange": "SH",
            "board": "main", "industry": "manufacturing", "is_financial": False,
            "listing_date": "2020-01-01", "status_known": True, "is_st": False,
            "is_delisting": False, "is_delisted": False, "is_suspended": False,
            "available_at": "2026-11-11T19:00:00+08:00", "source_id": "fixture-source",
            "amount_60d": [50_000_000] * 60, "close": 12, "ma60": 11, "ma120": 10,
            "return20": i / 100, "mdd120": 0.1, "ttm_net_profit": 100,
            "ttm_operating_cashflow": 110, "pe_ttm": 10, "debt_ratio": 0.4,
            "annual_financials": [{"year": year, "net_profit": 100,
                "operating_cashflow": 100, "roe": (i + 1) / 100,
                "published_at": f"{year + 1}-04-01T10:00:00+08:00"}
                for year in (2023, 2024, 2025)]})
    return {"schema_version": "stock-feature-snapshot.v1", "snapshot_id": "fixture-001",
            "as_of": "2026-11-11T20:30:00+08:00", "trade_date": "2026-11-11",
            "industry_version": "fixture-v1", "price_basis": "total-return-v1", "stocks": stocks}


def diagnostic(result, code, pool="B"):
    return next(row for row in result["diagnostics"] if row["code"] == code and row["pool"] == pool)


class ScreeningTests(unittest.TestCase):
    def test_peer_boundary_and_exact_scores(self):
        too_small = screen_snapshot(snapshot(19))
        self.assertEqual(too_small["pools"], {"B": [], "C": []})
        self.assertEqual(too_small["coverage"]["pools"]["B"]["missing"], 19)
        result = screen_snapshot(snapshot())
        self.assertEqual(len(result["pools"]["B"]), 10)
        self.assertEqual(len(result["pools"]["C"]), 8)
        self.assertEqual(result["pools"]["B"][0]["code"], "600020.SH")
        self.assertAlmostEqual(result["pools"]["B"][0]["score"], 75)
        self.assertAlmostEqual(result["pools"]["C"][0]["score"], 70)

    def test_peer_population_precedes_profit_and_trend_selection(self):
        data = snapshot()
        for stock in data["stocks"][:-1]:
            stock["ttm_net_profit"] = -100
            stock["ma120"] = 20
        result = screen_snapshot(data)
        self.assertEqual([row["code"] for row in result["pools"]["B"]], ["600020.SH"])
        row = result["pools"]["B"][0]
        self.assertEqual(row["metrics"]["peer_count"], 20)
        self.assertAlmostEqual(row["metrics"]["industry_return20"], 0.095)

    def test_average_tied_ranks_and_deterministic_code_tiebreak(self):
        self.assertEqual(_percentiles({"c": 4, "a": 1, "b": 1}), {"a": 0.25, "b": 0.25, "c": 1})
        data = snapshot()
        for stock in data["stocks"][10:]:
            stock["return20"] = 0.2
        before = deepcopy(data)
        result = screen_snapshot(data)
        self.assertEqual(data, before)
        codes = [row["code"] for row in result["pools"]["B"]]
        self.assertEqual(codes, sorted(codes))
        data["stocks"].reverse()
        self.assertEqual(screen_snapshot(data), result)

    def test_missing_amount_is_not_zero_or_shortened_window(self):
        data = snapshot(21)
        data["stocks"][0]["amount_60d"][0] = None
        data["stocks"][1]["amount_60d"] = [0] * 60
        result = screen_snapshot(data)
        self.assertEqual(diagnostic(result, "600001.SH")["status"], "missing")
        self.assertEqual(diagnostic(result, "600002.SH")["status"], "excluded")
        self.assertIn("amount_median_below_threshold", diagnostic(result, "600002.SH")["reasons"])

    def test_future_annual_report_cannot_fill_three_year_history(self):
        data = snapshot(21)
        data["stocks"][0]["annual_financials"][-1]["published_at"] = "2026-11-12T10:00:00+08:00"
        with self.assertRaises(ValueError):
            screen_snapshot(data)

    def test_future_row_is_rejected_by_snapshot_contract(self):
        data = snapshot()
        data["stocks"][0]["available_at"] = "2026-11-12T10:00:00+08:00"
        with self.assertRaises(ValueError):
            screen_snapshot(data)

    def test_backdated_signal_cannot_use_later_metadata_and_financials(self):
        data = snapshot()
        data["trade_date"] = "2026-01-02"
        with self.assertRaisesRegex(ValueError, "Asia/Shanghai"):
            screen_snapshot(data)

    def test_high_debt_stock_remains_in_c_peers_and_is_excluded_by_comparison(self):
        data = snapshot()
        data["stocks"][-1]["debt_ratio"] = 1.2
        result = screen_snapshot(data)
        row = diagnostic(result, "600020.SH", "C")
        self.assertEqual(row["status"], "excluded")
        self.assertEqual(row["reasons"], ["debt_above_industry_median"])
        self.assertEqual(row["comparison_peer_count"], 20)
        self.assertEqual(len(result["pools"]["C"]), 7)
        self.assertEqual(result["pools"]["C"][0]["metrics"]["debt_median"], 0.4)
        self.assertTrue(all(stock["metrics"]["peer_count"] == 20 for stock in result["pools"]["C"]))

    def test_three_years_must_be_consecutive_and_each_positive(self):
        data = snapshot(22)
        data["stocks"][-1]["annual_financials"][0]["year"] = 2022
        data["stocks"][-2]["annual_financials"][0]["net_profit"] = -1
        result = screen_snapshot(data)
        self.assertEqual(diagnostic(result, "600022.SH", "C")["status"], "missing")
        self.assertIn("annual_profit_or_cashflow_not_positive", diagnostic(result, "600021.SH", "C")["reasons"])

    def test_scope_status_suspension_and_listing_age(self):
        data = snapshot(25)
        data["stocks"][0]["board"] = "growth"
        data["stocks"][1]["status_known"] = False
        data["stocks"][2]["is_suspended"] = True
        data["stocks"][3]["is_financial"] = True
        data["stocks"][4]["listing_date"] = "2025-11-12"
        result = screen_snapshot(data)
        expected = ["excluded", "missing", "suspended", "excluded", "excluded"]
        for stock, status in zip(data["stocks"], expected):
            self.assertEqual(diagnostic(result, stock["code"])["status"], status)
        self.assertEqual(result["coverage"]["qualification_unknown"], 1)
        self.assertEqual(result["coverage"]["base_eligible"], 20)

    def test_cash_conversion_threshold_and_independent_pools(self):
        data = snapshot()
        for annual in data["stocks"][-1]["annual_financials"]:
            annual["operating_cashflow"] = 79
        result = screen_snapshot(data)
        self.assertIn("600020.SH", [row["code"] for row in result["pools"]["B"]])
        self.assertIn("cash_conversion_below_0_8", diagnostic(result, "600020.SH", "C")["reasons"])
        data["stocks"][-1]["annual_financials"][0]["operating_cashflow"] = 82
        self.assertEqual(diagnostic(screen_snapshot(data), "600020.SH", "C")["status"], "qualified")

    def test_negative_pe_not_used_for_positive_pe_reference(self):
        data = snapshot(21)
        data["stocks"][0]["pe_ttm"] = -1
        result = screen_snapshot(data)
        self.assertEqual(result["pools"]["C"][0]["metrics"]["positive_pe_peer_count"], 20)
        data["stocks"][1]["pe_ttm"] = -1
        self.assertEqual(screen_snapshot(data)["pools"]["C"], [])

    def test_unknown_config_is_not_silently_ignored(self):
        with self.assertRaises(ValueError):
            screen_snapshot(snapshot(), {"min_peers": 2})

    def test_future_listing_is_excluded_without_anniversary_overflow(self):
        data = snapshot(21)
        data["stocks"][0]["listing_date"] = "9999-12-31"
        self.assertEqual(diagnostic(screen_snapshot(data), "600001.SH")["status"], "excluded")

    def test_default_configuration_is_detached_and_explicitly_unvalidated(self):
        config = get_default_config()
        self.assertEqual(config["validation_status"], "unvalidated-hypothesis")
        self.assertEqual(screen_snapshot(snapshot(), config), screen_snapshot(snapshot()))
        config["base"]["minimum_industry_peers"] = 2
        self.assertEqual(get_default_config()["base"]["minimum_industry_peers"], 20)
        with self.assertRaises(ValueError):
            screen_snapshot(snapshot(), config)

    def test_known_ttm_failure_precedes_peer_gap_and_missing_price(self):
        data = snapshot(19)
        data["stocks"][0]["ttm_net_profit"] = 0
        data["stocks"][0]["ma60"] = None
        result = screen_snapshot(data)
        row = diagnostic(result, "600001.SH")
        self.assertEqual(row["status"], "excluded")
        self.assertEqual(row["reasons"], ["ttm_profit_not_positive"])
        self.assertIn("ma60_missing", row["data_reasons"])
        self.assertIn("industry_peers_below_20", row["data_reasons"])
        self.assertEqual(row["comparison_peer_count"], 18)
        self.assertEqual(result["coverage"]["pools"]["B"]["indicators_complete"], 18)

    def test_known_annual_failure_precedes_missing_comparison(self):
        data = snapshot(19)
        data["stocks"][0]["annual_financials"][0]["net_profit"] = -1
        data["stocks"][0]["pe_ttm"] = None
        row = diagnostic(screen_snapshot(data), "600001.SH", "C")
        self.assertEqual(row["status"], "excluded")
        self.assertIn("annual_profit_or_cashflow_not_positive", row["reasons"])
        self.assertIn("pe_ttm_missing", row["data_reasons"])

    def test_known_cash_failure_does_not_require_complete_roe_or_pe(self):
        data = snapshot(19)
        for annual in data["stocks"][0]["annual_financials"]:
            annual.update(operating_cashflow=70, roe=None)
        row = diagnostic(screen_snapshot(data), "600001.SH", "C")
        self.assertEqual(row["status"], "excluded")
        self.assertEqual(row["reasons"], ["cash_conversion_below_0_8"])
        self.assertIn("annual_financials_incomplete", row["data_reasons"])

    def test_hard_financial_failure_survives_paused_observation(self):
        data = snapshot(21)
        data["stocks"][0].update(is_suspended=True, ttm_operating_cashflow=0)
        row = diagnostic(screen_snapshot(data), "600001.SH")
        self.assertEqual(row["status"], "excluded")
        self.assertEqual(row["reasons"], ["ttm_cashflow_not_positive"])
        self.assertIn("trading_suspended", row["data_reasons"])

    def test_c_financial_failures_stay_in_frozen_comparison_population(self):
        data = snapshot()
        for stock in data["stocks"][:-1]:
            stock["annual_financials"][0]["net_profit"] = -1
        result = screen_snapshot(data)
        self.assertEqual([row["code"] for row in result["pools"]["C"]], ["600020.SH"])
        self.assertEqual(result["pools"]["C"][0]["metrics"]["peer_count"], 20)

    def test_exported_config_mutation_cannot_change_authoritative_rules(self):
        original = deepcopy(DEFAULT_CONFIG)
        try:
            DEFAULT_CONFIG["base"]["minimum_industry_peers"] = 1
            self.assertEqual(get_default_config()["base"]["minimum_industry_peers"], 20)
            self.assertEqual(screen_snapshot(snapshot(19))["pools"], {"B": [], "C": []})
            with self.assertRaises(ValueError):
                screen_snapshot(snapshot(), DEFAULT_CONFIG)
        finally:
            DEFAULT_CONFIG.clear()
            DEFAULT_CONFIG.update(original)

    def test_config_does_not_accept_boolean_as_numeric_threshold(self):
        config = get_default_config()
        config["base"]["minimum_listing_years"] = True
        with self.assertRaises(ValueError):
            screen_snapshot(snapshot(), config)


if __name__ == "__main__":
    unittest.main()
