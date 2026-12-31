import unittest
import tempfile
from pathlib import Path
from decimal import Decimal

from dawn.watchdog import Limits, Observation, PersistentWatchdog, Watchdog, state_fingerprint


class WatchdogTests(unittest.TestCase):
    def setUp(self):
        self.t = 0
        self.seq = 0
        self.w = self.guard()

    def guard(self, **limits):
        return Watchdog(Limits(**limits), clock=lambda: self.t)

    def complete(self, state="a", args=("reader", "module.py"), code=0, **kw):
        self.seq += 1
        return self.w.observe(Observation(str(self.seq), args, state, exit_code=code, **kw))

    def test_same_state_and_structured_command_without_progress(self):
        for i in range(3):
            self.t = i * 10
            self.assertEqual(self.complete().action, "continue")
        self.t = 30
        self.assertEqual(self.complete().reason, "groundhog")
        self.assertEqual(self.complete("now corrected").action, "pause")

    def test_fast_tight_loop_reaches_time_gate_after_window_rotates(self):
        for i in range(30):
            self.t = i
            self.assertEqual(self.complete().action, "continue")
        self.t = 30
        self.assertEqual(self.complete().reason, "groundhog")

    def test_alternating_two_reads_still_detected(self):
        for i in range(6):
            self.t += 7
            self.assertEqual(self.complete(args=("cat", str(i % 2))).action, "continue")
        self.t += 7
        self.assertEqual(self.complete(args=("cat", "0")).reason, "groundhog")

    def test_changes_reset_evidence_including_failures(self):
        for i in range(20):
            self.t += 40
            self.assertEqual(self.complete(str(i // 2), code=1).action, "continue")

    def test_unknown_state_is_not_a_repeated_state(self):
        for _ in range(5):
            self.assertEqual(self.complete(None, code=1).action, "continue")

    def test_failure_cap_stops_quick_retries(self):
        for _ in range(2):
            self.assertEqual(self.complete(code=1).action, "continue")
        self.assertEqual(self.complete(code=2).reason, "retry_limit")

    def test_argv_boundaries_and_distinct_operations(self):
        for args in (("a b", "c"), ("a", "b c")) * 2:
            self.t += 100
            self.assertEqual(self.complete(args=args, code=1).action, "continue")

    def test_replay_does_not_consume_retry_or_budget(self):
        o = Observation("one", ("lint",), "s", exit_code=1, tokens_total=3)
        for _ in range(10):
            d = self.w.observe(o)
            self.assertEqual((d.action, d.tokens_total), ("continue", 3))

    def test_long_sampled_build_vs_missing_monitor(self):
        for i in range(10):
            self.t += 280
            d = self.w.observe(Observation(str(i), ("build",), "unchanged", "running"))
            self.assertEqual((d.action, d.reason), ("continue", "running"))
        self.t += 301
        self.assertEqual(self.w.tick().action, "notify")
        self.t += 301
        self.assertEqual(self.w.tick().reason, "liveness_unconfirmed")

    def test_expected_poll_allowed_but_errors_not_exempt(self):
        for _ in range(10):
            self.t += 10
            self.assertEqual(self.complete(expected_poll=True).action, "continue")
        for _ in range(3):
            d = self.complete(code=1, expected_poll=True)
        self.assertEqual(d.reason, "retry_limit")

    def test_elapsed_without_any_event(self):
        self.w = self.guard(max_elapsed_s=60)
        self.t = 60
        self.assertEqual(self.w.tick().reason, "elapsed_limit")

    def test_unknown_cost_distinct_from_zero_and_exact_ceiling(self):
        self.assertIsNone(self.w.tick().cost_total_usd)
        self.w = self.guard(max_cost_usd="0.30")
        self.assertEqual(self.w.tick().reason, "cost_unknown")
        self.assertEqual(self.complete(cost_total_usd="0").action, "continue")
        self.assertEqual(self.complete(cost_total_usd="0.29").action, "continue")
        self.assertEqual(self.complete().reason, "cost_unknown")
        d = self.complete(cost_total_usd=Decimal("0.30"))
        self.assertEqual((d.reason, d.cost_total_usd), ("cost_limit", Decimal("0.30")))

    def test_token_cap_rejects_counter_regression_even_after_gap(self):
        self.w = self.guard(max_tokens=1000)
        self.assertEqual(self.w.tick().reason, "token_usage_unknown")
        self.complete(tokens_total=950)
        self.complete()
        with self.assertRaises(ValueError):
            self.complete(tokens_total=900)
        self.assertEqual(self.complete(tokens_total=1000).reason, "token_limit")

    def test_honest_fingerprint(self):
        self.assertNotEqual(state_fingerprint(b"ab", b"c"), state_fingerprint(b"a", b"bc"))
        self.assertNotEqual(state_fingerprint(b"x", b"pass"), state_fingerprint(b"x", b"fail"))

    def test_input_limits(self):
        for kw in ({"max_cost_usd": "NaN"}, {"max_cost_usd": "Infinity"},
                   {"max_elapsed_s": -1}, {"max_tokens": -1}, {"window": 1},
                   {"repeat_limit": True}):
            with self.subTest(kw=kw), self.assertRaises(ValueError):
                self.guard(**kw)
        with self.assertRaises(ValueError):
            self.w.observe(Observation("bad", argv="echo unsafe", exit_code=0))
        self.t = -1
        with self.assertRaises(ValueError):
            self.w.tick()


class DurableWatchdogTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "guard.sqlite"
        self.mono, self.wall = 0., 1000.
        self.limits = Limits(min_stagnant_s=10, repeat_limit=2, max_elapsed_s=100,
                             max_cost_usd="0.4")

    def open(self, task="one", limits=None):
        return PersistentWatchdog(self.path, task, limits or self.limits,
                                  clock=lambda: self.mono, wall_clock=lambda: self.wall)

    def sample(self, event, cost="0.1"):
        return Observation(event, ("cat", "secret argument"), "secret state",
                           exit_code=0, tokens_total=10, cost_total_usd=cost)

    def advance(self, dt):
        self.mono += dt
        self.wall += dt

    def test_restart_dedup_and_sticky_pause(self):
        with self.open() as g:
            self.assertEqual(g.observe(self.sample("id1")).action, "continue")
            self.advance(5)
        self.advance(6)
        self.mono = 0   # simulated reboot/new monotonic timebase
        with self.open() as g:
            self.assertEqual(g.observe(self.sample("id1")).action, "continue")
            d = g.observe(self.sample("id2"))
            self.assertEqual((d.reason, d.elapsed_s), ("groundhog", 11))
        with self.open() as g:
            self.assertEqual(g.tick().reason, "groundhog")

    def test_same_id_conflict_rolls_back_and_usage_persists(self):
        with self.open() as g:
            g.observe(self.sample("id", "0.2"))
            with self.assertRaises(ValueError):
                g.observe(self.sample("id", "0.3"))
        with self.open() as g:
            self.assertEqual(g.tick().cost_total_usd, Decimal("0.2"))
            with self.assertRaises(ValueError):
                g.observe(self.sample("new", "0.1"))
            self.assertEqual(g.observe(self.sample("new", "0.4")).reason, "cost_limit")

    def test_cross_instance_transaction_dedup_and_tasks_independent(self):
        with self.open() as g, self.open() as duplicate, self.open("two") as other:
            g.observe(self.sample("x"))
            self.advance(15)
            self.assertEqual(duplicate.observe(self.sample("x")).action, "continue")
            self.assertEqual(other.observe(self.sample("x")).action, "continue")
            self.assertEqual(duplicate.observe(self.sample("y")).reason, "groundhog")
            self.assertEqual(g.tick().reason, "groundhog")
            self.assertEqual(other.tick().action, "continue")

    def test_long_deterministic_wait_survives_restart_and_replay(self):
        event = Observation("wait", phase="waiting", wait_for_s=80, cost_total_usd="0")
        with self.open() as g:
            self.assertEqual(g.observe(event).retry_after_s, 80)
            self.advance(20)
            self.assertEqual(g.observe(event).retry_after_s, 60)
        self.advance(40)
        with self.open() as g:
            d = g.tick()
            self.assertEqual((d.reason, d.retry_after_s), ("scheduled_wait", 20))
            self.advance(20)
            self.assertEqual(g.tick().reason, "wait_elapsed")
            self.assertEqual(g.observe(event).reason, "wait_elapsed")
            self.advance(20)
            self.assertEqual(g.tick().reason, "elapsed_limit")

    def test_backward_wall_after_restart_fails_closed(self):
        with self.open() as g:
            g.observe(self.sample("x"))
        self.wall -= 1
        with self.open() as g:
            self.assertEqual(g.tick().reason, "clock_uncertain")

    def test_cannot_reset_limits_by_reopening_and_raw_data_not_stored(self):
        with self.open() as g:
            g.observe(self.sample("unique event"))
        with self.assertRaises(ValueError):
            self.open(limits=Limits(max_cost_usd=50))
        persisted = self.path.read_bytes()
        for secret in (b"secret argument", b"secret state", b"unique event"):
            self.assertNotIn(secret, persisted)

    def test_two_failed_compactions_pause_and_survive_restart(self):
        def comp(event, before, after, state="same"):
            return Observation(event, ("provider", "compact"), state, exit_code=0,
                               compaction_before_tokens=before, compaction_after_tokens=after,
                               compaction_window_tokens=258400, cost_total_usd="0.1")
        with self.open() as g:
            g.observe(comp("first", 247360, 247302))
            self.assertEqual(g.observe(comp("first", 247360, 247302)).action, "continue")
            self.assertEqual(g.observe(comp("useful", 247302, 100000)).action, "continue")
            self.assertEqual(g.observe(comp("next", 250000, 247000)).action, "continue")
        with self.open() as g:
            # A lower local estimate is deliberately unavailable to the API; it
            # cannot mask the actual near-full context after the next request.
            self.assertEqual(g.observe(comp("again", 247000, 247300)).reason, "compaction_loop")

    def test_useful_compaction_not_generic_loop(self):
        with self.open() as g:
            for i in range(5):
                self.advance(15)
                d = g.observe(Observation(str(i), ("provider", "compact"), "same",
                                   exit_code=0, compaction_before_tokens=200000,
                                   compaction_after_tokens=50000, compaction_window_tokens=258400,
                                   cost_total_usd="0.1"))
                self.assertEqual(d.action, "continue")

    def test_equivalent_decimal_replay(self):
        with self.open() as g:
            first = g.observe(self.sample("same", "0.10"))
            self.assertEqual(g.observe(self.sample("same", "0.100")), first)

    def test_unknown_completion_breaks_continuity(self):
        with self.open() as g:
            g.observe(self.sample("one"))
            self.advance(40)
            g.observe(Observation("unseen", ("cat",), exit_code=0, cost_total_usd="0.1"))
            self.assertEqual(g.observe(self.sample("two")).action, "continue")


if __name__ == "__main__":
    unittest.main()
