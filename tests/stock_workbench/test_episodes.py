from copy import deepcopy
import unittest

from stock_workbench.episodes import transition_episode


def diagnostic(status="qualified", reasons=None, *, code="600001.SH", pool="B"):
    return {"code": code, "pool": pool, "status": status, "reasons": reasons or []}


def observe(previous=None, status="qualified", reasons=None, *, day="2026-11-02",
            run=None, version="stock-rules.v1", code="600001.SH", pool="B"):
    return transition_episode(previous, diagnostic(status, reasons, code=code, pool=pool),
                              trade_date=day, run_id=run or "run-" + day, rule_version=version)


class EpisodeTests(unittest.TestCase):
    def test_only_qualified_stock_starts_episode_and_id_is_deterministic(self):
        for status in ("missing", "suspended", "excluded"):
            reasons = ["trend_condition_failed"] if status == "excluded" else ["unavailable"]
            self.assertEqual(observe(status=status, reasons=reasons), (None, []))
        first = observe()
        self.assertEqual(first, observe())
        self.assertEqual(first[0]["state"], "active")
        self.assertEqual([event["type"] for event in first[1]], ["entered"])
        self.assertTrue(first[1][0]["research_state_change_only"])

    def test_staying_qualified_keeps_original_signal(self):
        first, _ = observe()
        before = deepcopy(first)
        latest, events = observe(first, day="2026-11-03")
        self.assertEqual(first, before)
        self.assertEqual(latest["id"], first["id"])
        self.assertEqual(latest["entered_on"], "2026-11-02")
        self.assertEqual(events, [])

    def test_soft_failure_exits_after_three_effective_observations(self):
        episode, _ = observe()
        for day, count in (("2026-11-03", 1), ("2026-11-04", 2), ("2026-11-05", 3)):
            episode, events = observe(episode, "excluded", ["trend_condition_failed"], day=day)
            self.assertEqual(episode["soft_failure_count"], count)
            self.assertEqual(episode["state"], "exited" if count == 3 else "weak")
        self.assertEqual(episode["exited_on"], "2026-11-05")
        self.assertEqual([event["type"] for event in events], ["exited"])

    def test_missing_and_suspension_pause_counter_and_recovery_rechecks(self):
        episode, _ = observe()
        episode, _ = observe(episode, "excluded", ["trend_condition_failed"], day="2026-11-03")
        episode, events = observe(episode, "missing", ["industry_peers_below_20"], day="2026-11-04")
        self.assertEqual(episode["soft_failure_count"], 1)
        self.assertEqual([event["type"] for event in events], ["data_missing"])
        episode, events = observe(episode, "suspended", ["trading_suspended"], day="2026-11-05")
        self.assertEqual(episode["soft_failure_count"], 1)
        self.assertEqual([event["type"] for event in events], ["paused"])
        episode, events = observe(episode, "excluded", ["trend_condition_failed"], day="2026-11-06")
        self.assertEqual(episode["soft_failure_count"], 2)
        self.assertEqual([event["type"] for event in events], ["restored", "weakened"])
        episode, events = observe(episode, day="2026-11-09")
        self.assertEqual(episode["soft_failure_count"], 0)
        self.assertEqual(episode["state"], "active")
        self.assertEqual([event["type"] for event in events], ["restored"])

    def test_hard_failure_immediate_and_mixed_failure_is_hard(self):
        for reason in ("is_st", "amount_median_below_threshold", "ttm_profit_not_positive",
                       "annual_profit_or_cashflow_not_positive", "cash_conversion_below_0_8"):
            with self.subTest(reason=reason):
                episode, _ = observe()
                episode, events = observe(episode, "excluded", [reason, "trend_condition_failed"],
                                          day="2026-11-03")
                self.assertEqual(episode["state"], "exited")
                self.assertEqual([event["type"] for event in events], ["hard_failure", "exited"])

    def test_pe_and_debt_are_soft(self):
        for reason in ("pe_above_positive_industry_median_or_invalid", "debt_above_industry_median"):
            episode, _ = observe(pool="C")
            episode, _ = observe(episode, "excluded", [reason], pool="C", day="2026-11-03")
            self.assertEqual(episode["state"], "weak")

    def test_same_day_replay_does_not_emit_or_increment_twice(self):
        episode, _ = observe()
        weak, _ = observe(episode, "excluded", ["trend_condition_failed"], day="2026-11-03")
        replay, events = observe(weak, "excluded", ["trend_condition_failed"], day="2026-11-03")
        self.assertEqual(replay, weak)
        self.assertEqual(events, [])
        replay, events = observe(weak, "excluded", ["trend_condition_failed"],
                                 day="2026-11-03", run="new-same-decision")
        self.assertEqual(replay, weak)
        self.assertEqual(events, [])

    def test_same_day_correction_replaces_observation_from_day_start(self):
        episode, _ = observe()
        weak, _ = observe(episode, "excluded", ["trend_condition_failed"], day="2026-11-03")
        corrected, _ = observe(weak, day="2026-11-03", run="correction-1")
        self.assertEqual(corrected["soft_failure_count"], 0)
        second, _ = observe(corrected, "excluded", ["industry_relative_return_not_positive"],
                            day="2026-11-03", run="correction-2")
        self.assertEqual(second["soft_failure_count"], 1)
        self.assertEqual(second["id"], episode["id"])
        self.assertNotIn("day_start", second["day_start"])

    def test_same_day_correction_can_undo_exit_without_new_entry(self):
        episode, _ = observe()
        exited, _ = observe(episode, "excluded", ["is_st"], day="2026-11-03")
        corrected, events = observe(exited, day="2026-11-03", run="correction")
        self.assertEqual(corrected["state"], "active")
        self.assertEqual(corrected["id"], episode["id"])
        self.assertEqual(events, [])

    def test_same_day_correction_can_undo_provisional_first_entry(self):
        episode, _ = observe()
        self.assertEqual(observe(episode, "excluded", ["is_st"], run="correction"), (None, []))

    def test_reentry_links_prior_episode(self):
        episode, _ = observe()
        exited, _ = observe(episode, "excluded", ["is_st"], day="2026-11-03")
        unchanged, events = observe(exited, "missing", ["no_data"], day="2026-11-04")
        self.assertEqual(unchanged["state"], "exited")
        self.assertEqual(events, [])
        reentry, events = observe(unchanged, day="2026-11-05")
        self.assertNotEqual(reentry["id"], episode["id"])
        self.assertEqual(reentry["previous_episode_id"], episode["id"])
        self.assertEqual(reentry["entered_on"], "2026-11-05")
        self.assertEqual([event["type"] for event in events], ["entered"])

    def test_rule_change_preserves_entry_version(self):
        episode, _ = observe()
        current, _ = observe(episode, day="2026-11-03", version="stock-rules.v2")
        self.assertEqual(current["rule_version"], "stock-rules.v1")
        self.assertEqual(current["last_rule_version"], "stock-rules.v2")

    def test_invalid_identity_backdate_and_conflicting_run_are_rejected(self):
        episode, _ = observe()
        for kwargs in ({"day": "2026-10-30"}, {"code": "600002.SH"}, {"pool": "C"},
                       {"status": "excluded", "reasons": ["is_st"]}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                observe(episode, **kwargs)
        with self.assertRaises(ValueError):
            observe(episode, "excluded", ["unknown_rule"], day="2026-11-03")

    def test_legacy_same_day_state_needs_correction_baseline(self):
        episode, _ = observe()
        del episode["day_start"]
        with self.assertRaisesRegex(ValueError, "day_start"):
            observe(episode, "excluded", ["is_st"], run="correction")


if __name__ == "__main__":
    unittest.main()
