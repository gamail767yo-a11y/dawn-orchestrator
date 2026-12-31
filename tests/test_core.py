from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import tempfile
import threading
import unittest

from dawn.core import Store


class QueueTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "run.db"
        self.q = Store(self.path)
        self.addCleanup(self.q.close)

    def test_independent_work_does_not_wait(self):
        a = self.q.add_task("Needs review")
        b = self.q.add_task("Depends on review", deps=[a])
        c = self.q.add_task("Independent")
        self.assertEqual(self.q.claim_next().id, a.id)
        self.q.transition(a.id, "blocked", "awaiting_approval")
        self.assertEqual(self.q.claim_next().id, c.id)
        self.q.transition(c.id, "succeeded")
        self.assertIsNone(self.q.claim_next())
        self.q.transition(a.id, "pending", "retry")
        self.assertEqual(self.q.claim_next().id, a.id)
        self.q.transition(a.id, "succeeded")
        self.assertEqual(self.q.claim_next().id, b.id)

    def test_transactional_duplicate_claim(self):
        a = self.q.add_task("One worker")
        barrier = threading.Barrier(2)
        def worker():
            with Store(self.path) as q:
                barrier.wait(timeout=3)
                claim = q.claim_next()
                return None if claim is None else claim.id
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(worker) for _ in range(2)]
            self.assertCountEqual([f.result() for f in futures], [a.id, None])
        self.assertEqual([e["kind"] for e in self.q.events()], ["created", "claimed"])

    def test_restart_never_replays_interrupted_work(self):
        a = self.q.add_task("Interrupted side effect", worktree="workspace-a")
        self.q.claim_next()
        with Store(self.path) as reopened:
            self.assertIsNone(reopened.claim_next())
            self.assertEqual(reopened.recover(), 1)
            self.assertEqual(reopened.recover(), 0)
            self.assertIsNone(reopened.claim_next())
            t, = reopened.list_tasks()
            self.assertEqual((t.id, t.status, t.worktree), (a.id, "blocked", "workspace-a"))
            interrupted = [e for e in reopened.events() if e["detail"] == "interrupted"]
            self.assertEqual(len(interrupted), 1)

    def test_submission_and_checkpoint_idempotent(self):
        a = self.q.add_task("A", task_id="stable")
        self.q.claim_next()
        self.q.transition(a.id, "succeeded", "tests_passed")
        before = self.q.events()
        self.assertEqual(self.q.add_task("A", task_id="stable").status, "succeeded")
        self.q.transition(a.id, "succeeded", "tests_passed")
        self.assertEqual(before, self.q.events())
        with self.assertRaises(ValueError):
            self.q.add_task("Another spec", task_id="stable")
        with self.assertRaises(ValueError):
            self.q.transition(a.id, "pending")

    def test_invalid_requests_leave_no_audit(self):
        with self.assertRaises(KeyError):
            self.q.add_task("Missing dependency", deps=["absent"])
        with self.assertRaises(ValueError):
            self.q.add_task("Cycle", deps=["me"], task_id="me")
        self.assertEqual(self.q.list_tasks(), [])
        self.assertEqual(self.q.events(), [])
        a = self.q.add_task("A")
        b = self.q.add_task("B", deps=[a])
        with self.assertRaises(ValueError):
            self.q.transition(b.id, "running")
        self.assertEqual([e["kind"] for e in self.q.events(b.id)], ["created"])

    def test_no_raw_output_in_metadata_audit(self):
        a = self.q.add_task("Check")
        self.q.record_event(a.id, "do not store me", "unexpected raw terminal string")
        self.q.transition(a.id, "blocked", "raw approval payload")
        self.assertEqual(self.q.events(a.id)[1]["kind"], "note")
        self.assertEqual(self.q.events(a.id)[1]["detail"], "omitted")
        self.assertEqual(self.q.events(a.id)[-1]["detail"], "omitted")
        self.assertNotIn("raw", str(self.q.events()))
        self.assertEqual([e["seq"] for e in self.q.events()], [1, 2, 3, 4])

    def test_failed_prerequisite_and_dependency_order(self):
        a = self.q.add_task("A")
        b = self.q.add_task("B")
        c = self.q.add_task("C", deps=[b, a, b])
        self.assertEqual(c.dependencies, (b.id, a.id))
        self.q.claim_next()
        self.q.transition(a.id, "failed")
        self.assertEqual(self.q.claim_next().id, b.id)
        self.q.transition(b.id, "succeeded")
        self.assertIsNone(self.q.claim_next())


if __name__ == "__main__":
    unittest.main()
