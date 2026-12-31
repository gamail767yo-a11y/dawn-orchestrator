import concurrent.futures
from dataclasses import replace
from pathlib import Path
import os
import shutil
import sqlite3
import subprocess
import secrets
import tempfile
import unittest

from dawn.grants import GrantLedger, MAX_TTL_SECONDS, sign_approval, sign_revocation
from dawn.policy import evaluate
from dawn.decisions import DecisionStore
from dawn.workspace import create_worktree


@unittest.skipUnless(shutil.which('git', path=os.defpath), 'system Git required')
class GrantTests(unittest.TestCase):
    def setUp(self):
        dir_ = tempfile.TemporaryDirectory()
        self.addCleanup(dir_.cleanup)
        base = Path(dir_.name).resolve()
        self.repo = base / "repo"
        self.repo.mkdir()
        self.git(self.repo, "init", "-b", "main")
        (self.repo / "code").mkdir()
        (self.repo / "code" / "file.txt").write_text("fixture")
        self.git(self.repo, "add", "--", "code/file.txt")
        self.commit(self.repo)
        self.head = self.git(self.repo, "rev-parse", "HEAD").strip().decode()
        self.handle = create_worktree(self.repo, base / "worker-pool", "t", self.head)
        self.root = self.handle.path
        self.cwd = self.root / "code"
        secure = base / "owner"
        secure.mkdir(mode=0o700)
        self.db = secure / "grants.db"
        self.decision_db = secure / "decision.db"
        self.decisions = DecisionStore(self.decision_db)
        self.addCleanup(self.decisions.close)
        self.decisions.add_task("fixture", worktree=str(self.root), task_id="t")
        self.assertIsNotNone(self.decisions.claim("r", "claim-r"))
        self.key = secrets.token_bytes(32)
        self.time = 10000
        self.argv = ["git", "status", "--short"]
        self.ledger = self.open()
        self.addCleanup(lambda: self.ledger.close())

    @staticmethod
    def git(path, *args):
        return subprocess.run([shutil.which("git", path=os.defpath), "-C", str(path),
                               "-c", f"core.hooksPath={os.devnull}", *args],
                              check=True, capture_output=True,
                              env={"PATH": os.defpath, "LC_ALL": "C", "GIT_CONFIG_NOSYSTEM": "1",
                                   "GIT_CONFIG_GLOBAL": os.devnull, "GIT_ALLOW_PROTOCOL": ""}).stdout

    def commit(self, path):
        self.git(path, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                 "commit", "-m", "fixture")

    def open(self, decisions=None, path=None):
        return GrantLedger(path or self.db, self.key, decisions=decisions or self.decisions,
                           worktrees={"t": self.handle}, clock=lambda: self.time)

    def request(self, action="a", **kw):
        return self.ledger.request("r", "t", action, self.argv, self.cwd, self.root, **kw)

    def approve(self, req, expiry=None):
        expiry = self.time + 20 if expiry is None else expiry
        return self.ledger.owner_approve(req, expiry, sign_approval(self.key, req, expiry))

    def consume(self, req, run="r", task="t", action="a", argv=None,
                cwd=None, root=None, ledger=None):
        return (ledger or self.ledger).consume(
            req.request_id, run, task, action, self.argv if argv is None else argv,
            self.cwd if cwd is None else cwd, self.root if root is None else root)

    def test_owner_signature_and_separate_operations(self):
        req = self.request()
        self.assertEqual(evaluate(self.argv, self.cwd, self.root).verdict, "review")
        self.assertFalse(self.consume(req).allowed)
        self.assertFalse(self.ledger.owner_approve(
            req, self.time + 20, "owner said yes").allowed)
        fake = sign_approval(secrets.token_bytes(32), req, self.time + 20)
        self.assertFalse(self.ledger.owner_approve(req, self.time + 20, fake).allowed)
        signature = sign_approval(self.key, req, self.time + 20)
        self.assertFalse(self.ledger.owner_revoke(req, signature).allowed)
        self.assertFalse(self.ledger.owner_approve(
            req, self.time + 21, signature).allowed)
        self.assertTrue(self.approve(req).allowed)
        self.assertTrue(self.consume(req).allowed)
        # Local grant did not alter the underlying evaluator.
        self.assertEqual(evaluate(self.argv, self.cwd, self.root).verdict, "review")
        self.assertFalse(self.consume(req).allowed)

    def test_exact_scope_and_command_binding(self):
        req = self.request()
        self.assertTrue(self.approve(req).allowed)
        for kw in ({"run":"other"}, {"task":"other"}, {"action":"other"},
                   {"argv":["git","status"]}, {"argv":["git","push"]},
                   {"argv":["git","status","--short","&&","pwd"]},
                   {"argv":["pwd"]}, {"cwd":self.root}, {"root":self.cwd}):
            with self.subTest(kw=kw):
                self.assertFalse(self.consume(req, **kw).allowed)
        self.assertTrue(self.consume(req).allowed)

    def test_request_distinct_from_action_id_reuse_and_clock(self):
        req = self.request(ttl_seconds=3)
        self.assertEqual(self.request(), req)
        with self.assertRaises(ValueError):
            self.ledger.request("r","t","a",["git","status"],self.cwd,self.root)
        self.assertFalse(self.approve(req).allowed)
        self.assertTrue(self.approve(req, expiry=self.time+2).allowed)
        self.time += 2
        self.assertFalse(self.consume(req).allowed)
        self.assertEqual(self.request().status, "expired")
        self.time -= 2
        self.assertFalse(self.consume(req).allowed)
        self.assertFalse(self.approve(req, expiry=self.time+2).allowed)
        self.time += 2
        self.assertFalse(self.approve(req).allowed)
        self.assertNotEqual(req.request_id, self.request("b").request_id)

    def test_revoke_pending_and_approved(self):
        for action in ("a", "b"):
            req = self.request(action)
            if action == "b":
                self.assertTrue(self.approve(req).allowed)
            self.assertFalse(self.ledger.owner_revoke(req, "no").allowed)
            self.assertTrue(self.ledger.owner_revoke(req, sign_revocation(self.key, req)).allowed)
            self.assertFalse(self.consume(req, action=action).allowed)
            self.assertFalse(self.approve(req).allowed)
            self.assertEqual(self.request(action).status, "revoked")

    def test_deny_hard_policy_and_native_gate_not_representable(self):
        for invalid in (["git","push"], ["rm","-rf","."], ["cat",".env"],
                        ["sh","-c","pwd"], "yes", ["ls"],
                        ["claude","--dangerously-skip-permissions"],
                        ["codex","--dangerously-bypass-approvals-and-sandbox"],
                        ["gemini","--yolo"], ["codex","--sandbox=danger-full-access"],
                        ["claude","--permission-mode","bypassPermissions"],
                        ["codex","exec"], ["claude"], ["opencode","run"], ["happy","codex"]):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                self.ledger.request("r","t","a",invalid,self.cwd,self.root)
        # Never register a terminal text approval or an arbitrary source event.
        with self.assertRaises(TypeError):
            self.ledger.request("r","t","a",self.argv,self.cwd,self.root,
                                stdout="Approved")
        with self.assertRaises(ValueError):
            self.request(ttl_seconds=MAX_TTL_SECONDS+1)

    def test_path_replacement_and_escape(self):
        req = self.request()
        self.assertTrue(self.approve(req).allowed)
        # Same path but changed directory inode.
        self.cwd.rename(self.root / "old")
        self.cwd.mkdir()
        self.assertFalse(self.consume(req).allowed)
        self.cwd.rename(self.root/"replacement")
        (self.root/"old").rename(self.cwd)
        outside = self.root.parent / "outside"
        outside.mkdir()
        (self.root/"escape").symlink_to(outside, target_is_directory=True)
        self.assertFalse(self.consume(req, cwd=self.root/"escape").allowed)
        self.assertTrue(self.consume(req).allowed)

    def test_durable_separation_and_concurrent_replay(self):
        req = self.request()
        self.assertTrue(self.approve(req).allowed)
        self.ledger.close()
        self.ledger = self.open()
        def claim(_):
            with DecisionStore(self.decision_db) as decisions, self.open(decisions) as concurrent:
                return self.consume(req, ledger=concurrent).allowed
        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
            self.assertEqual(sum(pool.map(claim, range(12))), 1)
        self.assertEqual(self.request().status, "consumed")
        self.assertFalse(self.approve(req).allowed)
        self.ledger.close()
        self.ledger = self.open()
        self.assertFalse(self.consume(req).allowed)
        self.assertEqual(sum(e["event"] == "consumed" for e in self.ledger.audit()),1)

    def test_cross_request_signature_replay_and_audit_redaction(self):
        req = self.request()
        other = self.request("b")
        expiry = self.time+20
        signature = sign_approval(self.key, req, expiry)
        for replacement in (other, replace(req, request_id=other.request_id),
                            replace(req, fingerprint=other.fingerprint)):
            self.assertFalse(self.ledger.owner_approve(replacement, expiry, signature).allowed)
        self.assertTrue(self.approve(req).allowed)
        self.assertTrue(self.consume(req).allowed)
        raw = self.db.read_bytes()
        for value in (b"git", b"--short", str(self.root).encode(), self.key,
                      signature.encode()):
            self.assertNotIn(value, raw)
        self.assertTrue(all(set(event) == {"seq","request_id","event","at"}
                            for event in self.ledger.audit()))

    def test_protected_ledger_path(self):
        private = self.root / "bad"
        private.mkdir(mode=0o700)
        with self.open(path=private/"ledger") as ledger:
            with self.assertRaises(ValueError):
                ledger.request("r","t","a",self.argv,self.cwd,self.root)
        public = self.root.parent / "public"
        public.mkdir(mode=0o755)
        with self.assertRaises(ValueError):
            GrantLedger(public/"ledger", self.key)
        fake = self.db.parent / "symlink"
        fake.symlink_to(self.db)
        with self.assertRaises(ValueError):
            GrantLedger(fake,self.key)

    def test_changed_head_invalidates_pending_and_approved(self):
        pending = self.request("pending")
        approved = self.request()
        self.assertTrue(self.approve(approved).allowed)
        (self.root / "code" / "file.txt").write_text("changed fixture")
        self.git(self.root, "add", "--", "code/file.txt")
        self.commit(self.root)
        self.assertNotEqual(self.git(self.root, "rev-parse", "HEAD").strip().decode(), self.head)
        self.assertFalse(self.approve(pending).allowed)
        self.assertFalse(self.consume(approved).allowed)
        with self.assertRaises(ValueError):
            self.request()
        # A new action at the new actual HEAD is a distinct owner decision.
        fresh = self.request("fresh")
        self.assertTrue(self.approve(fresh).allowed)
        self.assertTrue(self.consume(fresh, action="fresh").allowed)

    def test_same_path_same_head_replacement_denied_by_sealed_checkout(self):
        req = self.request()
        waiting = self.request("pending")
        self.assertTrue(self.approve(req).allowed)
        moved = self.root.with_name("old-checkout")
        self.root.rename(moved)
        self.root.mkdir()
        shutil.copy2(moved / ".git", self.root / ".git")
        shutil.copytree(moved / "code", self.root / "code")
        self.assertFalse(self.consume(req).allowed)
        self.assertFalse(self.approve(waiting).allowed)
        with self.assertRaises(ValueError):
            self.request("replacement")

    def test_parked_run_and_fresh_resume_never_reuse_review(self):
        req = self.request()
        pending = self.request("pending")
        self.assertTrue(self.approve(req).allowed)
        self.decisions.park("t","r","q","provider_approval","native-q","park-r")
        self.assertFalse(self.approve(pending).allowed)
        self.assertFalse(self.consume(req).allowed)
        with self.assertRaises(ValueError):
            self.request("parked")
        self.decisions.resolve("q","skip","skip-q",answer_ref="human-ref")
        self.decisions.reconcile_stopped("t","r","observed-fixture-stop","stop-r", workers_stopped=True)
        self.decisions.resume("t","r","checkpoint","resume-r")
        self.assertIsNotNone(self.decisions.claim("new-run","claim-new-run"))
        self.assertFalse(self.consume(req).allowed)
        self.assertFalse(self.consume(req,run="new-run").allowed)
        fresh = self.ledger.request("new-run","t","a",self.argv,self.cwd,self.root)
        self.assertTrue(self.approve(fresh).allowed)
        self.assertTrue(self.consume(fresh,run="new-run").allowed)

    def test_completed_run_invalidates_grant(self):
        req = self.request()
        self.assertTrue(self.approve(req).allowed)
        self.decisions.finish("t","r","succeeded","finish-r")
        self.assertFalse(self.consume(req).allowed)
        with self.assertRaises(ValueError):
            self.request("finished")

    def test_recovered_run_invalidates_grant(self):
        req = self.request()
        self.assertTrue(self.approve(req).allowed)
        self.decisions.recover("recover-r",workers_stopped=True)
        self.assertFalse(self.consume(req).allowed)
        with self.assertRaises(ValueError):
            self.request("recovered")

    def test_absent_or_wrong_supervisor_context_fails_closed(self):
        req = self.request()
        with GrantLedger(self.db,self.key,clock=lambda:self.time) as ledger:
            with self.assertRaises(ValueError):
                ledger.request("r","t","unbound",self.argv,self.cwd,self.root)
            expiry = self.time+20
            self.assertFalse(ledger.owner_approve(req,expiry,sign_approval(self.key,req,expiry)).allowed)
        self.assertTrue(self.approve(req).allowed)
        with GrantLedger(self.db,self.key,clock=lambda:self.time) as ledger:
            self.assertFalse(self.consume(req,ledger=ledger).allowed)
        # A different ledger with identical opaque run/task IDs cannot spend.
        with DecisionStore(self.db.parent/"different.db") as other:
            other.add_task("fixture",worktree=str(self.root),task_id="t")
            other.claim("r","claim-r")
            with self.open(other) as ledger:
                self.assertFalse(self.consume(req,ledger=ledger).allowed)
        self.assertTrue(self.consume(req).allowed)

    def test_legacy_unbound_pending_and_approved_records_revoked(self):
        self.ledger.close()
        old_db = self.db.parent / "old-grants.db"
        with sqlite3.connect(old_db) as db:
            db.execute("""CREATE TABLE grant_requests (
                request_id TEXT PRIMARY KEY, action_scope TEXT NOT NULL UNIQUE,
                fingerprint TEXT NOT NULL, created_at INTEGER NOT NULL,
                deadline INTEGER NOT NULL, status TEXT NOT NULL, expires_at INTEGER)""")
            db.executemany("INSERT INTO grant_requests VALUES(?,?,?,?,?,?,?)",
                           [("a"*32,"a"*64,"b"*64,self.time,self.time+100,"approved",self.time+50),
                            ("b"*32,"c"*64,"d"*64,self.time,self.time+100,"pending",None)])
        old_db.chmod(0o600)
        self.ledger = self.open(path=old_db)
        self.assertEqual([r.status for r in self.ledger.records()],["revoked","revoked"])
        self.assertEqual(sum(e["event"]=="legacy_context_revoked" for e in self.ledger.audit()),2)
        self.assertFalse(self.consume(self.ledger.records()[0]).allowed)

    def test_review_preview_never_changes_grant_or_audit_on_its_own(self):
        request=self.request()
        self.assertTrue(self.approve(request).allowed)
        before=self.ledger.audit()
        visible=self.ledger.review_preview(request.request_id,run_id="r",task_id="t")
        self.assertEqual((visible.state,visible.remaining_uses,visible.reason),
                         ("candidate",1,"local_review_candidate_only"))
        self.assertFalse(visible.authorized)
        mismatched=self.ledger.review_preview(request.request_id,run_id="other",task_id="t")
        self.assertIsNone(mismatched)
        self.assertIsNone(self.ledger.review_preview("unknown"))
        self.assertEqual(self.ledger.audit(),before)
        self.time+=20
        expired=self.ledger.review_preview(request.request_id,run_id="r",task_id="t")
        self.assertEqual((expired.request.status,expired.state,expired.remaining_uses),
                         ("approved","expired",0))
        self.assertEqual(self.ledger.audit(),before)

    def test_review_preview_stale_context_never_looks_active(self):
        request=self.request()
        self.assertTrue(self.approve(request).allowed)
        before=self.ledger.audit()
        with GrantLedger(self.db,self.key,clock=lambda:self.time) as unbound:
            uncertain=unbound.review_preview(request.request_id,run_id="r",task_id="t")
            self.assertEqual((uncertain.reason,uncertain.remaining_uses),
                             ("inactive_or_changed_context",0))
        self.decisions.finish("t","r","succeeded","finish-r")
        preview=self.ledger.review_preview(request.request_id,run_id="r",task_id="t")
        self.assertEqual((preview.state,preview.source,preview.remaining_uses),
                         ("unavailable","local_context",0))
        self.assertEqual(self.ledger.audit(),before)

    def test_observed_expiry_never_revives_on_clock_rollback_or_reopen(self):
        request=self.request()
        waiting=self.request("waiting",ttl_seconds=25)
        self.assertTrue(self.approve(request,expiry=self.time+20).allowed)
        before=self.ledger.audit()
        self.time+=25
        expired=self.ledger.review_preview(request.request_id,run_id="r",task_id="t")
        self.assertEqual((expired.state,expired.remaining_uses,expired.clock_floor),
                         ("expired",0,self.time))
        waiting_expired=self.ledger.review_preview(waiting.request_id,run_id="r",task_id="t")
        self.assertEqual((waiting_expired.state,waiting_expired.remaining_uses),("expired",0))
        self.assertEqual(self.ledger.audit(),before)
        self.ledger.close()
        self.ledger=self.open()
        self.time-=15  # before both deadlines, after the old mutation floor
        rollback=self.ledger.review_preview(request.request_id,run_id="r",task_id="t")
        self.assertEqual((rollback.state,rollback.remaining_uses,rollback.clock_floor),
                         ("expired",0,self.time+15))
        self.assertEqual(self.consume(request).reason,"clock_rollback")
        self.assertFalse(self.approve(waiting,expiry=self.time+10).allowed)
        self.time+=15
        self.assertFalse(self.consume(request).allowed)
        records={r.request_id:r.status for r in self.ledger.records()}
        self.assertEqual(records[request.request_id],"expired")
        self.assertEqual(records[waiting.request_id],"expired")

    def test_mismatched_preview_is_redacted_and_does_not_advance_clock(self):
        request=self.request()
        self.assertTrue(self.approve(request).allowed)
        before=self.ledger.audit()
        self.time+=100
        for kwargs in ({"run_id":"other","task_id":"t"},
                       {"run_id":"r","task_id":"other"},
                       {"run_id":"r"},{"task_id":"t"},
                       {"run_id":True,"task_id":"t"},{}):
            with self.subTest(kwargs=kwargs):
                self.assertIsNone(self.ledger.review_preview(request.request_id,**kwargs))
        self.assertEqual(self.ledger.audit(),before)
        # A foreign scoped lookup must not poison the valid grant time floor.
        self.time-=100
        self.assertTrue(self.consume(request).allowed)
        self.assertIsNone(self.ledger.review_preview(request.request_id,run_id="other",task_id="t"))


if __name__ == "__main__":
    unittest.main()
