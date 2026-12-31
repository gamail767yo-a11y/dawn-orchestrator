"""Offline composition test, not an implementation of a live provider runner.

The supervisor in this test stitches public component APIs together explicitly.
SQLite connections really close and reopen. Only fixed local Git provenance
commands and a predeclared built-in read-only hash verifier can execute;
never agent-supplied requests.
No provider account, authentication, API, Telegram, or network is involved.
"""
from contextlib import ExitStack
from datetime import datetime, timezone
from decimal import Decimal
import os
from hashlib import sha256
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from dawn import acceptance
from dawn.budget import BudgetLedger
from dawn.control import preview_command
from dawn.decisions import DecisionStore
from dawn.evidence import build_report
from dawn.grants import GrantLedger, sign_approval
from dawn.provider import Binding, FixtureTransport, ProviderError, ProviderStore
from dawn.watchdog import Limits, Observation, PersistentWatchdog
from dawn.supervisor import reconcile_offline_native_approval, preview_local_admission
from dawn.workspace import create_worktree, inspect_worktree


@unittest.skipUnless(shutil.which("git", path=os.defpath), "system Git required")
class NightShiftScenario(unittest.TestCase):
    def test_reconnect_native_gate_independent_progress_and_honest_preview(self):
        with tempfile.TemporaryDirectory() as directory, ExitStack() as restrictions:
            root = Path(directory).resolve()
            git = shutil.which("git", path=os.defpath)
            real_run = subprocess.run
            git_calls = []
            verifier_calls = []
            check_argv = None

            # Block Python networking and all but fixed Git and one hash-verifier process. Git
            # itself can only touch this isolated fixture and use local metadata
            # commands; the native approval payload and local grant are data.
            def guarded_run(argv, *args, **kwargs):
                self.assertIsInstance(argv, (list, tuple))
                self.assertFalse(kwargs.get("shell", False))
                if check_argv is not None and tuple(argv) == tuple(check_argv):
                    self.assertEqual(Path(kwargs["cwd"]), worktrees["verify-note"].path)
                    verifier_calls.append(tuple(argv))
                    return real_run(argv, *args, **kwargs)
                self.assertEqual(argv[0], git)
                cwd = Path(argv[argv.index("-C") + 1]).resolve()
                self.assertTrue(cwd.is_relative_to(root))
                self.assertEqual(kwargs.get("env", {}).get("GIT_ALLOW_PROTOCOL"), "")
                verb = argv[argv.index("-C") + 2]
                # Test-owned Git setup, readbacks, and worktree provenance only.
                self.assertIn(verb, {"init", "add", "commit", "rev-parse", "config",
                                     "worktree", "symbolic-ref", "merge-base",
                                     "diff", "ls-files", "ls-tree", "status", "show"})
                git_calls.append(tuple(argv))
                return real_run(argv, *args, **kwargs)

            restrictions.enter_context(patch("socket.socket", side_effect=AssertionError("network prohibited")))
            restrictions.enter_context(patch("subprocess.run", side_effect=guarded_run))

            def fixture_git(path, *args):
                return subprocess.run(
                    [git, "-c", "core.hooksPath="+os.devnull, "-c", "user.name=Fixture",
                     "-c", "user.email=fixture@example.invalid", "-C", str(path), *args],
                    stdin=subprocess.DEVNULL, capture_output=True, check=True, timeout=20, shell=False,
                    env={"PATH": os.defpath, "LC_ALL": "C", "GIT_CONFIG_NOSYSTEM": "1",
                         "GIT_CONFIG_GLOBAL": os.devnull, "GIT_ALLOW_PROTOCOL": "",
                         "GIT_TERMINAL_PROMPT": "0"})

            repo = root / "repo"
            repo.mkdir()
            owner = root / "owner"
            owner.mkdir(mode=0o700)
            evidence = root / "evidence"
            evidence.mkdir(mode=0o700)
            fixture_git(repo, "init", "--initial-branch=main")
            payload = b"independent verification fixture\n"
            (repo / "note.txt").write_bytes(payload)
            fixture_git(repo, "add", "--", "note.txt")
            fixture_git(repo, "commit", "-m", "Fixture")
            base = fixture_git(repo, "rev-parse", "HEAD").stdout.decode().strip()
            started = datetime.now(timezone.utc).isoformat()
            shift = "night-fixture"
            worktrees = {t: create_worktree(repo, root/"pool", t, base)
                         for t in ("needs-review", "verify-note", "dependent")}
            # Predeclare independent behavior check before any task is claimed.
            check_argv = acceptance.file_sha256_argv("note.txt", sha256(payload).hexdigest())
            plan = acceptance.declare_acceptance(
                evidence, worktrees["verify-note"], run_id=shift,
                builder_id="fixture-builder", verifier_id="fixture-reviewer",
                criteria=[{"name": "fixture.note", "description": "Committed fixture note matches fixed hash",
                           "argv": check_argv}])

            queue_db, provider_db = owner/"queue.db", owner/"provider.db"
            grant_db, budget_db, watch_db = owner/"grant.db", owner/"budget.db", owner/"watch.db"
            key = b"fixture-test-key-only-not-a-real-key!!"
            # Inject deterministic fixture clocks, never rely on wall-time sleep.
            now = [1000]
            clock = lambda: now[0]
            caps = {"max_tokens": 300, "max_cost_usd": "0.25"}
            a = Binding(worktrees["needs-review"], base, "attempt-a", "fixture", "thread-a", "turn-a")
            b = Binding(worktrees["verify-note"], base, "attempt-b", "fixture", "thread-b", "turn-b")
            native_event = FixtureTransport.event(a, 2, "approval_required", approval="command",
                                                  event_id="native-review-2")

            dry_argv = ("git", "status", "--short")

            # Crash window: native approval is durably ingested before the
            # scheduler gets its park event. No worker is actually running.
            with (DecisionStore(queue_db) as q, ProviderStore(provider_db) as p,
                  GrantLedger(grant_db, key, decisions=q, worktrees=worktrees, clock=clock) as grants,
                  BudgetLedger(budget_db, **caps) as budget):
                for title, tid, deps in (("Needs native review", "needs-review", ()),
                    ("Read fixed committed note", "verify-note", ()),
                    ("Depends on native-review task", "dependent", ("needs-review",))):
                    q.add_task(title, task_id=tid, deps=deps, worktree=str(worktrees[tid].path))
                claim = q.claim(a.run_id, "dispatch-a")
                self.assertEqual(claim.task.id, a.worktree.task_id)
                self.assertTrue(budget.reserve("usage-a", tokens=180, cost_usd="0.12").admitted)
                p.register(a)
                p.ingest(a, FixtureTransport.event(a, 1, "started"))
                gate = preview_local_admission(q, p, a)
                self.assertTrue(gate.eligible_for_local_review)
                self.assertFalse(gate.authorized)
                self.assertFalse(gate.executed)
                # Valid local signed review was created while this exact run
                # was active. It will become unusable after native parking.
                local = grants.request(a.run_id, "needs-review", "local-metadata", dry_argv,
                                       a.worktree.path, a.worktree.path)
                with self.assertRaises(ValueError):
                    grants.request(a.run_id, "needs-review", "denied-install",
                                   ("npm", "install"), a.worktree.path, a.worktree.path)
                self.assertFalse(grants.owner_approve(local, now[0]+20, "not-a-signature").allowed)
                signature = sign_approval(key, local, now[0]+20)
                self.assertTrue(grants.owner_approve(local, now[0]+20, signature).allowed)
                self.assertEqual(p.ingest(a, native_event).action, "park_and_show_native_approval")
                self.assertEqual(q.list_tasks()[0].status, "running")
                # Native approval committed but queue park not yet applied:
                # supervisor's separate provider check must already deny.
                audit_before = grants.audit()
                gate = preview_local_admission(q, p, a)
                self.assertFalse(gate.eligible_for_local_review)
                self.assertFalse(gate.authorized)
                self.assertEqual(gate.reason, "provider_not_running")
                self.assertEqual(grants.audit(), audit_before)
                self.assertEqual(grants.records()[0].status, "approved")
                # No claim/retry or approval on simulated controller exit.

            with (DecisionStore(queue_db) as q, ProviderStore(provider_db) as p,
                  GrantLedger(grant_db, key, decisions=q, worktrees=worktrees, clock=clock) as grants,
                  BudgetLedger(budget_db, **caps) as budget):
                # Reconnect exactly the persisted event identity; a duplicate
                # must not dispatch. Reconcile scheduler state from the stored
                # provider state (a future live controller must implement this).
                self.assertIsNone(q.claim(a.run_id, "dispatch-a"))
                self.assertFalse(budget.reserve("usage-a", tokens=180, cost_usd="0.12").admitted)
                self.assertTrue(p.ingest(a, native_event).duplicate)
                self.assertTrue(p.state(a.run_id).requires_native_review)
                self.assertEqual(p.state(a.run_id).last_seq, 2)
                self.assertEqual(q.list_tasks()[0].status, "running")
                self.assertFalse(preview_local_admission(q, p, a).eligible_for_local_review)
                recovered = reconcile_offline_native_approval(q, p, a)
                self.assertEqual(recovered.outcome, "native_review")
                self.assertTrue(recovered.changed)
                repeated = reconcile_offline_native_approval(q, p, a)
                self.assertEqual(repeated.question_id, recovered.question_id)
                self.assertFalse(repeated.changed)
                self.assertEqual(len(q.blocked_questions()), 1)
                # Even a signed local grant minted before the approval cannot
                # clear that native gate or be consumed by the parked attempt.
                self.assertFalse(grants.consume(local.request_id, a.run_id, "needs-review",
                    "local-metadata", dry_argv, a.worktree.path, a.worktree.path).allowed)
                with self.assertRaises(ValueError):
                    q.resolve(recovered.question_id, "answered", "answer-native", "signed-local-review")
                with self.assertRaises(ValueError):
                    q.resume("needs-review", a.run_id, "review-ref", "resume-native")
                with self.assertRaises(ProviderError):
                    p.ingest(a, FixtureTransport.event(a, 3, "completed"))
                self.assertEqual(p.state(a.run_id).status, "awaiting_native_review")
                self.assertEqual(q.list_tasks()[0].status, "blocked")
                # Synthetic fixture metering only; not reported as real spend.
                budget.settle("usage-a", tokens=80, cost_usd="0.05")
                claim = q.claim(b.run_id, "dispatch-b")
                self.assertEqual(claim.task.id, "verify-note")
                self.assertTrue(budget.reserve("usage-b", tokens=220, cost_usd="0.10").admitted)
                p.register(b)
                p.ingest(b, FixtureTransport.event(b, 1, "started"))
                self.assertTrue(preview_local_admission(q, p, b).eligible_for_local_review)
                valid = grants.request(b.run_id, "verify-note", "local-metadata", dry_argv,
                                       b.worktree.path, b.worktree.path)
                self.assertTrue(grants.owner_approve(valid, now[0]+20,
                    sign_approval(key, valid, now[0]+20)).allowed)
                self.assertFalse(grants.consume(local.request_id, b.run_id, "verify-note",
                    "local-metadata", dry_argv, b.worktree.path, b.worktree.path).allowed)
                self.assertTrue(preview_local_admission(q, p, b).eligible_for_local_review)
                self.assertTrue(grants.consume(valid.request_id, b.run_id, "verify-note",
                    "local-metadata", dry_argv, b.worktree.path, b.worktree.path).allowed)
                wait = Observation("fixture-wait", phase="waiting", wait_for_s=30, tokens_total=0)
                limits = Limits(max_tokens=220)
                with PersistentWatchdog(watch_db, "verify-note", limits, clock=clock, wall_clock=clock) as w:
                    self.assertEqual(w.observe(wait).reason, "scheduled_wait")

            now[0] += 12
            with (DecisionStore(queue_db) as q, ProviderStore(provider_db) as p,
                  GrantLedger(grant_db, key, decisions=q, worktrees=worktrees, clock=clock) as grants,
                  BudgetLedger(budget_db, **caps) as budget,
                  PersistentWatchdog(watch_db, "verify-note", limits, clock=clock, wall_clock=clock) as w):
                self.assertFalse(grants.consume(local.request_id, a.run_id, "needs-review",
                    "local-metadata", dry_argv, a.worktree.path, a.worktree.path).allowed)
                self.assertFalse(grants.consume(valid.request_id, b.run_id, "verify-note",
                    "local-metadata", dry_argv, b.worktree.path, b.worktree.path).allowed)
                self.assertTrue(p.ingest(a, native_event).duplicate)
                self.assertFalse(reconcile_offline_native_approval(q, p, a).changed)
                self.assertEqual(w.observe(wait).retry_after_s, 18)
                now[0] += 19
                self.assertEqual(w.tick().reason, "wait_elapsed")
                self.assertFalse(budget.reserve("usage-b", tokens=220, cost_usd="0.10").admitted)
                self.assertEqual(p.ingest(b, FixtureTransport.event(b, 2, "completed")).action,
                                 "verify_independent_evidence")
                self.assertEqual({t.id:t.status for t in q.list_tasks()}["verify-note"], "running")
                self.assertFalse(preview_local_admission(q, p, b).eligible_for_local_review)
                # Provider completion alone is not a success. Independently
                # observe the fixed predeclared Git check on the pinned commit.
                receipt = acceptance.run_declared_check(evidence, plan, b.worktree,
                    name="fixture.note", verifier_id="fixture-reviewer", supervisor_argv=check_argv)
                self.assertEqual(receipt["exit_code"], 0)
                self.assertEqual((b.worktree.path / "note.txt").read_bytes(), payload)
                ident = dict(run_id=shift, task_id="verify-note", worktree_id=b.worktree.branch, commit=base)
                manifest = dict(ident, changed_files=[], checks=[receipt])
                def make_report(completed):
                    rows = []
                    for task in q.list_tasks():
                        active = worktrees[task.id]
                        state = ("completed" if task.id == "verify-note" and completed else
                                 task.status)
                        rows.append({"task_id": task.id, "worktree_id": active.branch,
                                     "commit": inspect_worktree(active).head, "state": state,
                                     "required_checks": ["fixture.note"]})
                    return build_report(shift, rows, [manifest], started_at=started,
                        ended_at=datetime.now(timezone.utc).isoformat(), evidence_root=evidence,
                        acceptance_plans={"verify-note": plan}, worktrees=worktrees, simulated=True)
                verified = make_report(True)
                self.assertEqual(verified["counts"]["verified"], 1, verified["tasks"])
                reviewed = next(r for r in verified["tasks"] if r["task_id"] == "verify-note")
                self.assertEqual(reviewed["verification_level"], "independent_record")
                self.assertEqual(reviewed["checks"]["fixture.note"]["sha256"], receipt["sha256"])
                q.finish("verify-note", b.run_id, "succeeded", "finish-b")
                budget.settle("usage-b", tokens=120, cost_usd="0.04")
                final_spend = budget.settle("usage-b", tokens=120, cost_usd="0.04")
                self.assertEqual(final_spend.tokens_spent, 200)
                self.assertEqual(final_spend.cost_spent_usd, Decimal("0.09"))
                self.assertFalse(budget.reserve("over-cap", tokens=101, cost_usd="0").admitted)
                self.assertIsNone(q.claim("waiting-dependency", "claim-empty"))
                self.assertEqual({t.id:t.status for t in q.list_tasks()},
                    {"needs-review":"blocked", "verify-note":"succeeded", "dependent":"pending"})
                report = make_report(True)
                self.assertEqual(report["counts"], {"verified":1,"blocked":1,"failed":0,"unverified":1})
                self.assertEqual(report["independently_verified"], 0)  # simulation, not a live night
                self.assertEqual(report["cost"]["status"], "unknown")   # no fabricated real billing
                def ctrl(command, sender=123):
                    return preview_command(report, command, owner_id=123, sender_id=sender)
                status = ctrl("/status")
                self.assertEqual(status, ctrl("/status night-fixture"))
                self.assertIn("SIMULATED", status["payload"]["text"])
                self.assertIn("Verified: 1 / 3", status["payload"]["text"])
                self.assertIn("Blocked: 1", status["payload"]["text"])
                self.assertIn("Unverified: 1", status["payload"]["text"])
                self.assertEqual(ctrl("/status", sender=124)["status"], "denied")
                blocked = ctrl(f"/merge {shift} needs-review {a.worktree.branch} {base}")
                self.assertEqual(blocked["status"], "blocked")
                merge = ctrl(f"/merge {shift} verify-note {b.worktree.branch} {base}")
                self.assertEqual(merge["status"], "preview")
                self.assertTrue(merge["confirmation_required"])
                stop = ctrl(f"/stop {shift}")
                for output in (status, blocked, merge, stop):
                    self.assertFalse(output["sent"])
                    self.assertFalse(output["executed"])
                    self.assertFalse(output["authenticated"])
                self.assertEqual(p.state(a.run_id).last_seq, 2)
                self.assertEqual(p.state(a.run_id).status, "awaiting_native_review")
                self.assertEqual(len(q.blocked_questions("needs-review")), 1)
                self.assertEqual(q.decision_events()[-1]["outcome"], "empty")
                # Even an explicit "skip blocked step" does not prove the old
                # native worker stopped; requeue stays forbidden without a
                # separate trusted termination witness, which this offline
                # provider intentionally cannot manufacture.
                self.assertTrue(q.resolve(recovered.question_id, "skip", "skip-native", "discard-blocked-step"))
                with self.assertRaises(ValueError):
                    q.resume("needs-review", a.run_id, "replan-skipped-step", "resume-after-skip")
                self.assertIsNone(q.claim("no-native-successor", "claim-after-skip"))
                self.assertEqual(p.state(a.run_id).status, "awaiting_native_review")
                self.assertIsNone(q.runs("needs-review")[0]["stopped_ref"])

            # Fixed Git calls occurred, but no requested local review command or
            # denied install was executed; source and all fixture branches intact.
            self.assertTrue(git_calls)
            self.assertEqual(verifier_calls, [tuple(check_argv)])
            self.assertFalse(any(cmd[-2:] == dry_argv[-2:] for cmd in git_calls))
            self.assertEqual(fixture_git(repo, "rev-parse", "HEAD").stdout.decode().strip(), base)
            self.assertEqual(fixture_git(repo, "status", "--porcelain").stdout, b"")
            self.assertEqual({inspect_worktree(h).head for h in worktrees.values()}, {base})


if __name__ == "__main__":
    unittest.main()
