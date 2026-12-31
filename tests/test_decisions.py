from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import tempfile
import sqlite3
import threading
import unittest

from dawn.core import Store
from dawn.decisions import DecisionStore


class DecisionTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "decisions.db"
        self.q = DecisionStore(self.path)
        self.addCleanup(self.q.close)

    def add(self, task_id, deps=()):
        return self.q.add_task(task_id, deps=deps, task_id=task_id)

    def test_blockers_do_not_stop_independent_tasks(self):
        a = self.add("a")
        b = self.add("b", [a])
        c = self.add("c")
        self.assertEqual(self.q.claim("r-a", "e1").task.id, a.id)
        self.q.park(a.id, "r-a", "q1", "requirements", "question-card", "e2")
        self.q.park(a.id, "r-a", "q2", "ambiguous_scope", "scope-card", "e3")
        self.assertEqual(self.q.claim("r-c", "e4").task.id, c.id)
        self.q.finish(c.id, "r-c", "succeeded", "e5")
        self.assertIsNone(self.q.claim("r-empty", "e6"))
        self.q.resolve("q1", "answered", "e7", "answer-card")
        with self.assertRaises(ValueError):
            self.q.resume(a.id, "r-a", "reviewed-state", "e8")
        self.q.resolve("q2", "defer", "e9")
        self.assertEqual([q.question_id for q in self.q.blocked_questions()], ["q2"])
        self.q.resolve("q2", "skip", "e10", "skip-card")
        self.assertTrue(self.q.reconcile_stopped(a.id, "r-a", "stop-proof", "stop-event", workers_stopped=True))
        self.q.resume(a.id, "r-a", "reviewed-state", "e11")
        run = self.q.claim("r-a2", "e12")
        self.assertEqual(run.task.id, a.id)
        self.assertEqual(run.predecessor_run_id, "r-a")
        self.assertEqual(run.resume_checkpoint_ref, "reviewed-state")
        self.q.finish(a.id, "r-a2", "succeeded", "e13")
        self.assertEqual(self.q.claim("r-b", "e14").task.id, b.id)

    def test_provider_approval_is_not_a_product_decision(self):
        self.add("a")
        self.q.claim("r", "e1")
        self.q.park("a", "r", "q", "provider_approval", "native-prompt-ref", "e2")
        with self.assertRaises(ValueError):
            self.q.resolve("q", "answered", "e3", "yes-card")
        self.assertEqual(self.q.blocked_questions()[0].state, "open")
        self.assertIsNone(self.q.claim("r2", "e4"))
        self.q.resolve("q", "skip", "e5", "discard-step-ref")
        with self.assertRaises(ValueError):
            self.q.resume("a", "r", "replan-after-skip", "e6")
        self.assertIsNone(self.q.claim("r-no-stop", "e6a"))
        with self.assertRaises(ValueError):
            self.q.reconcile_stopped("a", "r", "unverified-stop", "e6b")
        self.q.reconcile_stopped("a", "r", "native-stop-witness", "e6b", workers_stopped=True)
        self.q.resume("a", "r", "replan-after-skip", "e6")
        run = self.q.claim("r3", "e7")
        self.assertEqual(run.resume_checkpoint_ref, "replan-after-skip")
        self.assertEqual(self.q.blocked_questions(include_resolved=True)[0].choice, "skip")

    def test_duplicate_event_never_reissues_work(self):
        self.add("a")
        self.add("b")
        self.assertEqual(self.q.claim("r1", "e1").task.id, "a")
        self.assertIsNone(self.q.claim("r1", "e1"))
        with self.assertRaises(ValueError):
            self.q.claim("r2", "e1")
        with self.assertRaises(ValueError):
            self.q.claim("r1", "e2")
        self.assertTrue(self.q.checkpoint("a", "r1", "cp", "e3"))
        self.assertFalse(self.q.checkpoint("a", "r1", "cp", "e3"))
        with self.assertRaises(ValueError):
            self.q.checkpoint("a", "r1", "other", "e3")
        self.assertTrue(self.q.finish("a", "r1", "succeeded", "e4"))
        self.assertFalse(self.q.finish("a", "r1", "succeeded", "e4"))
        self.assertIsNone(self.q.claim("r1", "e1"))
        self.assertEqual(self.q.claim("r2", "e5").task.id, "b")
        self.assertEqual(len(self.q.decision_events()), 4)

    def test_duplicate_empty_event_stays_empty_after_submission(self):
        self.assertIsNone(self.q.claim("empty-run", "e1"))
        self.add("a")
        self.assertIsNone(self.q.claim("empty-run", "e1"))
        with self.assertRaises(ValueError):
            self.q.claim("empty-run", "e2")
        self.assertEqual(self.q.claim("fresh-run", "e2").task.id, "a")

    def test_recovery_survives_restart_and_requires_reconciliation(self):
        self.add("a")
        self.add("b")
        self.q.claim("r-a", "e1")
        self.q.checkpoint("a", "r-a", "observed-state", "e2")
        with DecisionStore(self.path) as other:
            with self.assertRaises(ValueError):
                other.recover("recover-e")
            self.assertEqual(other.recover("recover-e", workers_stopped=True), 1)
            self.assertEqual(other.recover("recover-e", workers_stopped=True), 0)
            self.assertEqual(other.recover("recover-e2", workers_stopped=True), 0)
            self.assertEqual(other.runs("a")[0]["checkpoint_ref"], "observed-state")
            q, = other.blocked_questions("a")
            self.assertEqual(q.kind, "recovery")
            self.assertEqual(other.claim("r-b", "e3").task.id, "b")
            with self.assertRaises(ValueError):
                other.resume("a", "r-a", "review", "e4")
            with self.assertRaises(ValueError):
                other.resolve(q.question_id, "answered", "e5", "yes")
            other.resolve(q.question_id, "reconciled", "e5", "reviewed-state")
            with self.assertRaises(ValueError):
                other.resume("a", "r-a", "reviewed-state", "e4")
            self.assertTrue(other.reconcile_stopped("a", "r-a", "exclusive-stop-proof", "stop-event", workers_stopped=True))
            self.assertFalse(other.reconcile_stopped("a", "r-a", "exclusive-stop-proof", "stop-event", workers_stopped=True))
            self.assertTrue(other.resume("a", "r-a", "reviewed-state", "e4"))
            r = other.claim("r-a2", "e6")
            self.assertEqual(r.resume_checkpoint_ref, "reviewed-state")
            with self.assertRaises(ValueError):
                other.finish("a", "r-a", "succeeded", "stale-event")

    def test_legacy_api_cannot_requeue_or_claim_managed_tasks(self):
        self.add("managed")
        with Store(self.path) as old:
            old.add_task("Legacy task", task_id="legacy")
            self.assertEqual(old.claim_next().id, "legacy")
            self.assertIsNone(old.claim_next())
            self.assertEqual(self.q.claim("r", "e1").task.id, "managed")
            self.assertEqual(old.recover(), 1)
            self.assertEqual(dict((t.id, t.status) for t in old.list_tasks())["managed"], "running")
            with self.assertRaises(ValueError):
                old.transition("managed", "succeeded")
            self.q.park("managed", "r", "q", "product_decision", "card", "e2")
            with self.assertRaises(ValueError):
                old.transition("managed", "pending")
            self.assertIsNone(old.claim_next())
            with self.assertRaises(ValueError):
                old.add_task("managed", task_id="managed")
            with self.assertRaises(ValueError):
                self.q.add_task("Legacy task", task_id="legacy")

    def test_racing_claims_and_duplicate_event(self):
        self.add("a")
        barrier = threading.Barrier(2)
        def worker(i):
            with DecisionStore(self.path) as q:
                barrier.wait(timeout=5)
                return q.claim("same-run", "same-event")
        with ThreadPoolExecutor(max_workers=2) as pool:
            result = list(pool.map(worker, range(2)))
        self.assertEqual(sum(r is not None for r in result), 1)
        self.assertEqual(len(self.q.decision_events()), 1)
        self.assertEqual(len(self.q.runs()), 1)

    def test_stale_wrong_task_and_invalid_ids_are_rejected(self):
        self.add("a")
        self.add("b")
        self.q.claim("r-a", "e1")
        self.q.claim("r-b", "e2")
        with self.assertRaises(ValueError):
            self.q.park("a", "r-b", "q", "product_decision", "card", "e3")
        with self.assertRaises(ValueError):
            self.q.park("a", "r-a", "q", "product_decision", "shell command", "e3")
        with self.assertRaises(ValueError):
            self.q.park("a", "r-a", "recovery-internal", "product_decision", "card", "e3")
        self.assertEqual(len(self.q.decision_events()), 2)
        self.assertEqual(self.q.blocked_questions(), [])

    def test_question_id_collision_is_transactional(self):
        self.add("a")
        self.add("b")
        self.q.claim("r-a", "e1")
        self.q.claim("r-b", "e2")
        self.q.park("a", "r-a", "q", "requirements", "card-a", "e3")
        with self.assertRaises(ValueError):
            self.q.park("b", "r-b", "q", "requirements", "card-b", "e4")
        self.assertEqual({t.id:t.status for t in self.q.list_tasks()}["b"], "running")
        self.assertEqual(self.q.runs("b")[0]["phase"], "running")
        self.assertEqual(len(self.q.decision_events()), 3)
        self.assertTrue(self.q.park("b", "r-b", "q2", "requirements", "card-b", "e4"))

    def test_replay_old_question_after_new_run_does_not_block(self):
        self.add("a")
        self.q.claim("r1", "e1")
        self.q.park("a", "r1", "q", "requirements", "card-a", "e2")
        self.q.resolve("q", "answered", "e3", "answer")
        self.q.reconcile_stopped("a", "r1", "stop-proof", "stop-event", workers_stopped=True)
        self.q.resume("a", "r1", "review", "e4")
        self.q.claim("r2", "e5")
        self.assertFalse(self.q.park("a", "r1", "q", "requirements", "card-a", "e2"))
        self.assertFalse(self.q.resolve("q", "answered", "e3", "answer"))
        with self.assertRaises(ValueError):
            self.q.park("a", "r1", "q2", "requirements", "new-card", "e6")
        self.assertEqual(self.q.list_tasks()[0].status, "running")

    def test_migration_parks_legacy_requeued_work_without_stop_proof(self):
        path = self.path.parent / "legacy-schema.db"
        with DecisionStore(path) as q:
            q.add_task("Old work", task_id="old")
            q.add_task("Independent", task_id="independent")
            q.claim("old-run", "claim-old")
            q.park("old", "old-run", "q-old", "provider_approval", "card", "park-old")
            q.resolve("q-old", "skip", "skip-old", "discard")
            q.reconcile_stopped("old", "old-run", "proof", "stop-old", workers_stopped=True)
            q.resume("old", "old-run", "checkpoint", "resume-old")
        # Simulate pre-migration schema that had no durable stopped_ref.
        with sqlite3.connect(path) as legacy:
            legacy.execute("ALTER TABLE decision_runs DROP COLUMN stopped_ref")
        with DecisionStore(path) as q:
            self.assertEqual({t.id: t.status for t in q.list_tasks()},
                             {"old":"blocked", "independent":"pending"})
            self.assertIsNone(q.runs("old")[0]["resume_ref"])
            self.assertEqual(q.claim("new-independent", "claim-independent").task.id, "independent")
            with self.assertRaises(ValueError):
                q.resume("old", "old-run", "fresh-checkpoint", "resume-again")

    def test_active_run_requires_current_attempt_and_exact_worktree(self):
        worktree = self.path.parent / "tree"
        worktree.mkdir()
        other = self.path.parent / "other"
        other.mkdir()
        self.q.add_task("A", task_id="a", worktree=str(worktree.resolve()))
        with self.assertRaises(ValueError):
            with self.q.active_run("a", "r", str(worktree)):
                self.fail("pending task has no active attempt")
        self.q.claim("r", "e1")
        with self.q.active_run("a", "r", str(worktree)) as task:
            self.assertEqual(task.status, "running")
        for run_id, path in (("stale", str(worktree)), ("r", str(other)), ("r", "tree")):
            with self.subTest(run=run_id, worktree=path), self.assertRaises(ValueError):
                with self.q.active_run("a", run_id, path):
                    self.fail("grant must not accept stale/cross-worktree identity")
        self.q.park("a", "r", "q1", "provider_approval", "card", "e2")
        with self.assertRaises(ValueError):
            with self.q.active_run("a", "r", str(worktree)):
                self.fail("parked provider run cannot consume grant")

    def test_stopped_witness_is_durable_and_cannot_skip_question(self):
        self.add("a")
        self.q.claim("r1", "e1")
        self.q.park("a", "r1", "q", "provider_approval", "card", "e2")
        self.q.reconcile_stopped("a", "r1", "observed-termination", "stop", workers_stopped=True)
        with DecisionStore(self.path) as reopened:
            self.assertEqual(reopened.runs("a")[0]["stopped_ref"], "observed-termination")
            with self.assertRaises(ValueError):
                reopened.resume("a", "r1", "progress-review", "resume")
            reopened.resolve("q", "skip", "skip", "discard-step")
            reopened.resume("a", "r1", "progress-review", "resume")
            next_run = reopened.claim("r2", "new-claim")
            self.assertEqual(next_run.predecessor_run_id, "r1")
            self.assertEqual(next_run.resume_checkpoint_ref, "progress-review")
            with self.assertRaises(ValueError):
                reopened.reconcile_stopped("a", "r1", "forged-stop", "new-stop", workers_stopped=True)

    def test_no_inference_work_or_raw_question_contents(self):
        self.add("a")
        self.q.claim("r", "e1")
        self.q.park("a", "r", "q", "requirements", "card-ref", "e2")
        with self.assertRaises(ValueError):
            self.q.resolve("q", "answered", "e3", "Do not store this raw answer")
        self.assertTrue(self.q.resolve("q", "answered", "e3", "answer-card"))
        self.assertNotIn("Do not store", str(self.q.decision_events()))
        self.assertNotIn("answer-card", str(self.q.events()))
        self.assertEqual(self.q.list_tasks()[0].status, "blocked")


if __name__ == "__main__":
    unittest.main()
