import json
import unittest

from dawn.benchmark import HORIZON_S, REVIEW_CAP, SCENARIOS, run_benchmark


class NightBenchmarkTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.report = run_benchmark()

    def scenario(self, name):
        scenario = self.report["scenarios"][name]
        return scenario["baseline_fifo_polling"], scenario["event_driven"]

    def test_exact_reproducibility_and_honest_label(self):
        self.assertEqual(run_benchmark(), self.report)
        self.assertEqual(self.report["horizon_s"], 8 * 3600)
        self.assertTrue(self.report["synthetic"])
        self.assertEqual(self.report["actual_provider_calls"], 0)
        self.assertEqual(self.report["actual_model_tokens"], 0)
        self.assertIsNone(self.report["real_provider_cost_usd"])
        self.assertEqual(self.report["real_ai_changes_verified"], 0)
        json.dumps(self.report, allow_nan=False)

    def test_same_workload_complete_accounting_and_no_extra_tasks(self):
        for name, jobs in SCENARIOS.items():
            with self.subTest(name=name):
                a, b = self.scenario(name)
                for result in (a, b):
                    self.assertEqual(sum(result["task_counts"].values()), len(jobs))
                    self.assertEqual(result["completed_fixture_tasks"], result["task_counts"]["succeeded"])
                    self.assertEqual(len(result["finish_times_s"]), result["completed_fixture_tasks"])
                    self.assertTrue(all(0 <= t <= HORIZON_S for t in result["finish_times_s"].values()))
                    self.assertEqual(result["reviewed_fixture_tasks"] + result["pending_fixture_reviews"],
                                     result["completed_fixture_tasks"])
                self.assertEqual(b["status_poll_requests"], 0)
                self.assertLessEqual(b["max_unreviewed"], REVIEW_CAP)

    def test_mixed_night_continues_independent_tasks_without_inventing_success(self):
        a, b = self.scenario("mixed_night")
        self.assertEqual((a["completed_fixture_tasks"], a["status_poll_requests"]), (1, 478))
        self.assertEqual(b["completed_fixture_tasks"], 7)
        self.assertEqual(b["task_counts"], {"pending": 1, "running": 0, "blocked": 4,
                                           "succeeded": 7, "failed": 1})
        self.assertEqual(b["blocked_or_failed_reasons"]["approval"], "operator_approval_missing")
        self.assertEqual(b["blocked_or_failed_reasons"]["price"], "cost_bound_unknown")
        self.assertEqual(b["blocked_or_failed_reasons"]["test-failed"], "fixture_check_failed")
        self.assertNotIn("dependent", b["finish_times_s"])
        self.assertGreater(b["trusted_fixture_heartbeats"], 1)
        self.assertEqual(b["finish_times_s"]["build"], a["finish_times_s"]["build"])

    def test_groundhog_stops_repetitions_not_useful_successor(self):
        a, b = self.scenario("groundhog")
        self.assertEqual((a["loop_operations"], b["loop_operations"]), (207, 9))
        self.assertEqual(b["blocked_or_failed_reasons"]["loop"], "groundhog")
        self.assertNotIn("loop", b["finish_times_s"])
        self.assertLess(b["finish_times_s"]["next"], a["finish_times_s"]["next"])

    def test_compaction_stops_on_second_ineffective_reduction(self):
        a, b = self.scenario("compaction")
        self.assertEqual((a["compaction_operations"], b["compaction_operations"]), (6, 2))
        self.assertEqual(b["blocked_or_failed_reasons"]["compact"], "compaction_loop")
        self.assertEqual(b["completed_fixture_tasks"], 1)

    def test_timer_wait_does_not_poll_or_delay_independent_task(self):
        a, b = self.scenario("quota_wait")
        self.assertEqual((a["status_poll_requests"], b["status_poll_requests"]), (20, 0))
        self.assertEqual((a["timer_wakes"], b["timer_wakes"]), (1, 1))
        self.assertEqual(a["finish_times_s"]["quota"], b["finish_times_s"]["quota"])
        self.assertEqual(b["finish_times_s"]["independent"], 300)
        self.assertEqual(a["finish_times_s"]["independent"], 1560)

    def test_review_pressure_cap_and_explicit_tradeoff(self):
        a, b = self.scenario("review_pressure")
        self.assertEqual(a["max_unreviewed"], 6)
        self.assertEqual(b["max_unreviewed"], 3)
        self.assertEqual(a["completed_fixture_tasks"], b["completed_fixture_tasks"])
        self.assertGreater(b["finish_times_s"]["feature-4"], a["finish_times_s"]["feature-4"])
        self.assertGreater(b["review_capacity_wait_s"], 0)

    def test_unknown_cost_denial_and_recovery_probes(self):
        a, b = self.scenario("unknown_cost")
        self.assertEqual((a["unknown_cost_denials"], b["unknown_cost_denials"]), (1, 1))
        self.assertEqual(b["completed_fixture_tasks"], 1)
        self.assertEqual(b["task_counts"]["blocked"], 1)
        self.assertTrue(all(self.report["offline_safety_probes"].values()))


if __name__ == "__main__":
    unittest.main()
