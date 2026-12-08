import copy
import unittest

from stock_workbench.contracts import validate_snapshot


def fixture():
    return {
        "schema_version": "stock-feature-snapshot.v1",
        "snapshot_id": "test-20261110", "as_of": "2026-11-10T20:30:00+08:00",
        "trade_date": "2026-11-10", "industry_version": "industry-v1",
        "price_basis": "total-return-v1",
        "stocks": [{"code": "600001.SH", "exchange": "SH", "board": "main",
                    "source_id": "fixture", "available_at": "2026-11-10T12:30:00Z"}],
    }


class SnapshotContractTests(unittest.TestCase):
    def test_missing_facts_stay_missing_and_input_is_not_changed(self):
        value = fixture()
        value["stocks"][0]["close"] = None
        value["sources"] = [{"id": "fixture", "metadata": {"license": "fixture"}}]
        before = copy.deepcopy(value)
        result = validate_snapshot(value)
        self.assertEqual(value, before)
        self.assertFalse(result["stocks"][0]["status_known"])
        self.assertNotIn("is_st", result["stocks"][0])
        self.assertNotIn("ma60", result["stocks"][0])
        self.assertIsNone(result["stocks"][0]["close"])
        result["sources"][0]["metadata"]["license"] = "changed"
        self.assertEqual(value, before)

    def test_incomplete_known_status_cannot_claim_eligibility(self):
        value = fixture()
        value["stocks"][0]["status_known"] = True
        with self.assertRaisesRegex(ValueError, "is_financial"):
            validate_snapshot(value)
        row = value["stocks"][0]
        row.update({flag: False for flag in ("is_financial", "is_st", "is_delisting", "is_delisted", "is_suspended")})
        row.update(listing_date="2000-01-01", industry="industry-a")
        self.assertTrue(validate_snapshot(value)["stocks"][0]["status_known"])
        for field in ("is_st", "listing_date", "industry"):
            changed = copy.deepcopy(value)
            del changed["stocks"][0][field]
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, field):
                validate_snapshot(changed)

    def test_rejects_nonfinite_and_boolean_numbers(self):
        for field in ("close", "return20", "ttm_net_profit", "pe_ttm", "debt_ratio"):
            for number in (float("nan"), float("inf"), float("-inf"), True, False):
                value = fixture()
                value["stocks"][0][field] = number
                with self.subTest(field=field, number=number), self.assertRaisesRegex(ValueError, field):
                    validate_snapshot(value)

    def test_numeric_domains_and_amount_window(self):
        for field, number in (("close", 0), ("ma60", -1), ("ma120", 0), ("mdd120", -0.1), ("mdd120", 1.1), ("debt_ratio", -0.1)):
            value = fixture()
            value["stocks"][0][field] = number
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, field):
                validate_snapshot(value)
        for amounts in ([0] * 59, [0] * 61, [0] * 59 + [-1], [0] * 59 + [True], [0] * 59 + [float("nan")]):
            value = fixture()
            value["stocks"][0]["amount_60d"] = amounts
            with self.subTest(amounts=amounts[-1:]), self.assertRaisesRegex(ValueError, "amount_60d"):
                validate_snapshot(value)
        value = fixture()
        value["stocks"][0]["amount_60d"] = [0] * 59 + [None]
        self.assertIsNone(validate_snapshot(value)["stocks"][0]["amount_60d"][-1])

    def test_high_debt_ratios_do_not_reject_the_stock_batch(self):
        value = fixture()
        original = value["stocks"][0]
        ratios = [0, 0.4, 1, 1.1, 12, 1e300, None]
        value["stocks"] = [dict(original, code=f"{600001 + index}.SH", debt_ratio=ratio)
                           for index, ratio in enumerate(ratios)]
        self.assertEqual([row["debt_ratio"] for row in validate_snapshot(value)["stocks"]], ratios)

    def test_timestamps_are_aware_and_compared_as_instants(self):
        for timestamp in ("2026-11-10T20:30:00", "2026-11-10", "2026-02-30T10:00:00Z"):
            value = fixture()
            value["as_of"] = timestamp
            with self.subTest(timestamp=timestamp), self.assertRaisesRegex(ValueError, "as_of"):
                validate_snapshot(value)
        value = fixture()
        value["stocks"][0]["available_at"] = "2026-11-10T12:30:01Z"
        with self.assertRaisesRegex(ValueError, "available_at"):
            validate_snapshot(value)
        value = fixture()
        value["trade_date"] = "2026-11-11"
        with self.assertRaisesRegex(ValueError, "trade_date"):
            validate_snapshot(value)

    def test_signal_day_must_match_the_shanghai_date_of_as_of(self):
        for trade_date in ("2026-01-02", "2026-11-09", "2026-11-11"):
            value = fixture()
            value["trade_date"] = trade_date
            with self.subTest(trade_date=trade_date), self.assertRaisesRegex(ValueError, "Asia/Shanghai"):
                validate_snapshot(value)

    def test_utc_previous_date_can_be_the_correct_shanghai_signal_day(self):
        value = fixture()
        value["as_of"] = "2026-11-09T16:30:00Z"
        value["stocks"][0]["available_at"] = "2026-11-09T16:00:00Z"
        self.assertEqual(validate_snapshot(value)["trade_date"], "2026-11-10")
        value["trade_date"] = "2026-11-09"
        with self.assertRaisesRegex(ValueError, "Asia/Shanghai"):
            validate_snapshot(value)

    def test_duplicate_codes_and_exchange_mismatch(self):
        value = fixture()
        value["stocks"].append(copy.deepcopy(value["stocks"][0]))
        with self.assertRaisesRegex(ValueError, "duplicate stock code"):
            validate_snapshot(value)
        value = fixture()
        value["stocks"][0]["exchange"] = "SZ"
        with self.assertRaisesRegex(ValueError, "exchange"):
            validate_snapshot(value)

    def test_annual_duplicates_future_disclosure_and_numeric_types(self):
        base = {"year": 2025, "published_at": "2026-04-10T00:00:00Z", "roe": None}
        for annuals, error in (([base, base], "duplicate annual"),
                              ([dict(base, published_at="2026-11-10T12:30:01Z")], "published_at"),
                              ([dict(base, year=True)], "year"),
                              ([dict(base, net_profit=False)], "net_profit"),
                              ([dict(base, operating_cashflow=float("inf"))], "operating_cashflow")):
            value = fixture()
            value["stocks"][0]["annual_financials"] = annuals
            with self.subTest(error=error), self.assertRaisesRegex(ValueError, error):
                validate_snapshot(value)
        value = fixture()
        value["stocks"][0]["annual_financials"] = [base]
        self.assertNotIn("net_profit", validate_snapshot(value)["stocks"][0]["annual_financials"][0])

    def test_annual_publication_requires_the_year_to_have_ended_in_shanghai(self):
        for published in ("2025-06-01T10:00:00+08:00", "2025-12-31T23:59:59+08:00",
                          "2025-12-31T15:59:59Z", "2026-01-01T00:30:00+14:00"):
            value = fixture()
            value["stocks"][0]["annual_financials"] = [{"year": 2025, "published_at": published}]
            with self.subTest(published=published), self.assertRaisesRegex(ValueError, "annual period end"):
                validate_snapshot(value)
        for published in ("2025-12-31T16:00:00Z", "2026-01-01T00:00:00+08:00"):
            value = fixture()
            value["stocks"][0]["annual_financials"] = [{"year": 2025, "published_at": published}]
            with self.subTest(published=published):
                self.assertEqual(validate_snapshot(value)["stocks"][0]["annual_financials"][0]["published_at"], published)

    def test_required_identity_and_size_bounds(self):
        for field in ("snapshot_id", "industry_version"):
            value = fixture()
            value[field] = " "
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, field):
                validate_snapshot(value)
        value = fixture()
        value["stocks"][0]["source_id"] = ""
        with self.assertRaisesRegex(ValueError, "source_id"):
            validate_snapshot(value)
        value = fixture()
        value["stocks"] *= 10001
        with self.assertRaisesRegex(ValueError, "at most 10000"):
            validate_snapshot(value)


if __name__ == "__main__":
    unittest.main()
