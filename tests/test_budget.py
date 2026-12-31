import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from pathlib import Path

from dawn.budget import BudgetLedger


class BudgetTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "budget.sqlite"

    def open(self, **kw):
        return BudgetLedger(self.path, **kw)

    def test_exact_shared_reservation_and_release(self):
        with self.open(max_tokens=100, max_cost_usd="0.30") as b:
            self.assertTrue(b.reserve("parent", tokens=40, cost_usd="0.10").admitted)
            self.assertTrue(b.reserve("child", tokens=50, cost_usd="0.20").admitted)
            self.assertEqual(b.reserve("other", tokens=10, cost_usd="0.01").reason, "cost_limit")
            d = b.snapshot()
            self.assertEqual((d.reserved_tokens, d.reserved_cost_usd), (90, Decimal("0.3")))
            self.assertIsNone(d.cost_spent_usd)
            d = b.settle("parent", tokens=35, cost_usd="0.03")
            self.assertEqual((d.known_tokens_spent, d.known_cost_spent_usd,
                              d.reserved_tokens, d.reserved_cost_usd),
                             (35, Decimal("0.03"), 50, Decimal("0.20")))
            self.assertTrue(b.reserve("other", tokens=15, cost_usd="0.07").admitted)
            self.assertEqual(b.reserve("extra", tokens=1, cost_usd="0").reason, "token_limit")

    def test_concurrent_admission_locks_global_budget(self):
        with self.open(max_tokens=30, max_cost_usd="3.00"):
            pass
        barrier = threading.Barrier(8)
        def worker(i):
            with self.open(max_tokens=30, max_cost_usd="3.00") as b:
                barrier.wait(timeout=10)
                return b.reserve(str(i), tokens=10, cost_usd="1").admitted
        with ThreadPoolExecutor(max_workers=8) as pool:
            result = list(pool.map(worker, range(8)))
        self.assertEqual(sum(result), 3)
        with self.open(max_tokens=30, max_cost_usd="3.00") as b:
            self.assertEqual((b.snapshot().pending, b.snapshot().reserved_tokens), (3, 30))

    def test_idempotent_reserve_settle_and_restart(self):
        with self.open(max_tokens=100, max_cost_usd=10) as b:
            self.assertTrue(b.reserve("secret request", tokens=4, cost_usd="0.10").admitted)
        with self.open(max_tokens=100, max_cost_usd="10.0") as b:
            self.assertEqual(b.reserve("secret request", tokens=4, cost_usd="0.1").reason,
                             "already_reserved")
            d = b.settle("secret request", tokens=3, cost_usd="0.07")
            self.assertEqual(d.tokens_spent, 3)
            self.assertEqual(b.settle("secret request", tokens=3, cost_usd="0.07"), d)
            self.assertEqual(b.settle("secret request"), d)
            self.assertEqual(b.reserve("secret request", tokens=4, cost_usd="0.10").reason,
                             "already_reported")
            with self.assertRaises(ValueError):
                b.reserve("secret request", tokens=3, cost_usd="0.10")
            with self.assertRaises(ValueError):
                b.settle("secret request", tokens=2, cost_usd="0.07")
            with self.assertRaises(KeyError):
                b.settle("never reserved", tokens=0, cost_usd=0)
            self.assertEqual(b.snapshot(), d)
        self.assertNotIn(b"secret request", self.path.read_bytes())

    def test_unknown_bounds_and_actuals_never_count_as_free(self):
        with self.open(max_tokens=10, max_cost_usd=1) as b:
            self.assertEqual(b.reserve("one", tokens=1).reason, "cost_bound_unknown")
            self.assertEqual(b.reserve("one", cost_usd="0.01").reason, "token_bound_unknown")
            self.assertTrue(b.reserve("one", tokens=1, cost_usd="0.50").admitted)
            d = b.settle("one", tokens=1)    # price missing from trusted report
            self.assertEqual(d.reserved_cost_usd, Decimal("0.50"))
            self.assertEqual((d.tokens_spent, d.cost_spent_usd, d.unreconciled), (1, None, 1))
            self.assertEqual(b.reserve("two", tokens=2, cost_usd="0.01").reason, "cost_unknown")
            d = b.settle("one", cost_usd="0.02")
            self.assertEqual((d.cost_spent_usd, d.unreconciled), (Decimal("0.02"), 0))
            self.assertTrue(b.reserve("two", tokens=1, cost_usd="0.98").admitted)

    def test_overshoot_is_evidence_not_erased(self):
        with self.open(max_tokens=100, max_cost_usd="1") as b:
            b.reserve("one", tokens=5, cost_usd="0.50")
            d = b.settle("one", tokens=2, cost_usd="1.01")
            self.assertTrue(d.bound_violation)
            self.assertEqual(d.cost_spent_usd, Decimal("1.01"))
            self.assertEqual(b.reserve("new", tokens=0, cost_usd=0).reason, "bound_violation")
        with self.open(max_tokens=100, max_cost_usd="1.0") as b:
            self.assertTrue(b.snapshot().bound_violation)

    def test_unmetered_plan_reports_unknown_money(self):
        with self.open(max_tokens=100) as b:
            self.assertTrue(b.reserve("one", tokens=5).admitted)
            self.assertEqual(b.snapshot().reserved_cost_usd, None)
            d = b.settle("one", tokens=4)
            self.assertEqual(d.tokens_spent, 4)
            self.assertIsNone(d.cost_spent_usd)
            self.assertTrue(b.reserve("two", tokens=5).admitted)

    def test_restart_cannot_inflate_budget(self):
        with self.open(max_tokens=10):
            pass
        with self.assertRaises(ValueError):
            self.open(max_tokens=20)

    def test_validations_and_precision(self):
        with self.open(max_cost_usd="0.000000000003") as b:
            for invalid in ("NaN", "-1", "Infinity", "1e-13"):
                with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                    b.reserve("bad", cost_usd=invalid)
            for i in range(3):
                self.assertTrue(b.reserve(str(i), cost_usd="0.000000000001").admitted)
            self.assertEqual(b.reserve("more", cost_usd="1e-12").reason, "cost_limit")


if __name__ == "__main__":
    unittest.main()
