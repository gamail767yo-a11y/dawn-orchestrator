"""Public evidence/digest protocol: unittest, no network or external credentials."""
import hashlib
from datetime import datetime, timezone
import subprocess
import sys
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from dawn.evidence import ActionRegistry, build_report, format_digest, mock_report, telegram_preview
from dawn import acceptance
from dawn.workspace import create_worktree, inspect_worktree, _git


class EvidenceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.ident = dict(run_id="run-42", task_id="feature", worktree_id="worktree/feature", commit="a"*40)
        self.task = dict(self.ident, state="completed", required_checks=["acceptance"])
        self.man = dict(self.ident, changed_files=["assets/a", "app/b", "assets/a"])
        self.result = dict(self.ident, name="acceptance", outcome="passed", exit_code=0)
        self.record()

    def record(self):
        data = json.dumps(self.result).encode()
        (self.root/"result.json").write_bytes(data)
        self.ref = dict(name="acceptance", path="result.json", sha256=hashlib.sha256(data).hexdigest(),
                        outcome=self.result["outcome"], exit_code=self.result["exit_code"])
        self.man["checks"] = [self.ref]

    def report(self, **kw):
        kwargs = dict(started_at="2026-01-03T02:01:00+02:00", ended_at="2026-01-03T00:02:31Z",
                      evidence_root=self.root)
        kwargs.update(kw)
        return build_report("run-42", [self.task], [self.man], **kwargs)

    def video(self, **kw):
        # Opaque recorder artifact fixture; this is NOT a rendered or decodable video.
        data = b"separately supplied opaque recorder artifact, not a real recording"
        (self.root/"artifact").write_bytes(data)
        media = dict(self.ident, kind="demo_video", duration_s=15.0, source="local_playwright",
                     path="artifact", sha256=hashlib.sha256(data).hexdigest())
        media.update(kw)
        self.man["media"] = [media]

    def test_verified_and_missing_cost(self):
        r = self.report()
        self.assertEqual((r["completed"], r["requested"]), (1, 1))
        self.assertEqual(r["elapsed_wall_seconds"], 91)
        self.assertEqual(r["changes"]["paths"], ["app/b", "assets/a"])
        self.assertIsNone(r["cost"]["usd"])
        self.assertEqual(r["tasks"][0]["checks"]["acceptance"]["exit_code"], 0)
        self.assertIn("неизвестны", format_digest(r))

    def test_measured_cost_and_no_false_free(self):
        self.assertEqual(self.report(cost_usd=0, cost_source="provider_usage")["cost"]["status"], "measured")
        for bad in [-1, float("nan"), float("inf"), True, "1"]:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.report(cost_usd=bad, cost_source="actual")
        with self.assertRaises(ValueError):
            self.report(cost_usd=0)

    def test_no_metrics_not_zero(self):
        del self.man["changed_files"]
        r = self.report()
        self.assertIsNone(r["changes"]["count"])
        self.assertEqual(r["changes"]["unknown_tasks"], ["feature"])

    def test_no_test_requirements_unverified(self):
        self.task["required_checks"] = []
        self.assertEqual(self.report()["counts"]["unverified"], 1)

    def test_mismatched_manifest_and_noncanonical_head(self):
        for key, wrong in (("worktree_id","other"), ("commit","b"*40), ("run_id","other"), ("task_id","other")):
            with self.subTest(key=key):
                self.man[key] = wrong
                self.assertEqual(self.report()["completed"], 0)
                self.man[key] = self.ident[key]
        self.task["commit"] = "HEAD"
        with self.assertRaises(ValueError):
            self.report()

    def test_stale_evidence_even_when_hash_and_manifest_match(self):
        self.result["commit"] = "b"*40
        self.record()
        self.assertIn("identity mismatch", str(self.report()["tasks"][0]["problems"]))

    def test_outcome_conflict_fails_closed(self):
        self.result["outcome"], self.result["exit_code"] = "failed", 1
        self.record()
        self.ref["outcome"] = "passed"
        self.ref["exit_code"] = 0
        self.assertEqual(self.report()["counts"]["unverified"], 1)

    def test_actual_failure_and_skip(self):
        for outcome, code, status in [("failed", 3, "failed"), ("skipped", None, "unverified"),
                                       ("passed", False, "unverified"), ("passed", 1, "unverified")]:
            with self.subTest(outcome=outcome, code=code):
                self.result.update(outcome=outcome, exit_code=code)
                self.record()
                self.assertEqual(self.report()["tasks"][0]["status"], status)

    def test_optional_media_cannot_prove_missing_check(self):
        self.video()
        self.man["checks"] = []
        row = self.report()["tasks"][0]
        self.assertEqual(row["status"], "unverified")
        self.assertEqual(row["media"][0]["kind"], "demo_video")

    def test_invalid_optional_recording_omitted(self):
        for field in [dict(commit="b"*40), dict(duration_s=1), dict(source="unknown"), dict(kind="claims")]:
            with self.subTest(field=field):
                self.video(**field)
                row = self.report()["tasks"][0]
                self.assertEqual(row["media"], [])
                self.assertTrue(row["media_warnings"])
                self.assertEqual(row["status"], "verified")
        self.video(kind="playwright_trace")
        self.assertEqual(self.report()["tasks"][0]["media"][0]["kind"], "playwright_trace")

    def test_changed_file_or_symlink_not_valid(self):
        (self.root/"result.json").write_bytes(b"changed")
        self.assertEqual(self.report()["completed"], 0)
        self.record()
        (self.root/"sym").symlink_to(self.root/"result.json")
        for p in ("sym", "bad/missing", "../result.json", "/tmp/x", "C:/unsafe"):
            with self.subTest(path=p):
                self.ref["path"] = p
                self.assertEqual(self.report()["completed"], 0)

    def test_scheduler_state_not_overridden_by_evidence(self):
        self.task["state"] = "blocked"
        self.assertEqual(self.report()["counts"]["blocked"], 1)
        self.task["state"] = "running"
        self.assertEqual(self.report()["counts"]["unverified"], 1)

    def test_duplicate_check_and_negative_duration(self):
        self.man["checks"].append(dict(self.ref))
        self.assertEqual(self.report()["completed"], 0)
        with self.assertRaises(ValueError):
            self.report(ended_at="2020-01-03T02:00:00Z")

    def test_unknown_and_ambiguous_manifests(self):
        task = dict(self.task, task_id="other")
        m = dict(self.man, task_id="extra")
        r = build_report("run-42", [self.task,task], [self.man,self.man,m], evidence_root=self.root,
                         started_at="2026-08-01T00:00:00Z", ended_at="2026-08-01T01:00:00Z")
        self.assertEqual(r["counts"]["unverified"], 2)
        self.assertEqual(r["unrequested_manifest_ids"], ["extra"])

    def test_reject_incomplete_proof_names(self):
        self.task["required_checks"] = ["acceptance.test"]
        self.assertEqual(self.report()["completed"], 0)

    def test_telegram_actions_scoped_single_use(self):
        r = self.report()
        registry = ActionRegistry()
        payload = telegram_preview(r, registry, "feature", owner_id="alice")
        self.assertNotIn("chat_id", payload)
        buttons = [entry[0] for entry in payload["reply_markup"]["inline_keyboard"]]
        self.assertEqual(len(buttons), 2) # Legacy manifests do not authorize a merge intent.
        self.assertNotIn("Смержить", [b["text"] for b in buttons])
        self.assertTrue(all(1 <= len(b["callback_data"].encode()) <= 64 for b in buttons))
        token = buttons[0]["callback_data"]
        for target in (dict(owner_id="bob"), dict(commit="b"*40), dict(task_id="other"),
                       dict(run_id="other"),dict(worktree_id="other")):
            with self.subTest(target=target), self.assertRaises(ValueError):
                registry.redeem(token, **{**self.ident,"owner_id":"alice",**target})
        intent = registry.redeem(token, **self.ident, owner_id="alice")
        self.assertEqual(intent["action"], "revise")
        self.assertFalse(intent["executed"])
        for b in buttons:
            with self.assertRaises(ValueError):
                registry.redeem(b["callback_data"], **self.ident, owner_id="alice")

    def test_expired_action_fails_closed_and_unverified_cannot_merge(self):
        now = [42.]
        registry = ActionRegistry(1, clock=lambda: now[0])
        self.task["state"] = "blocked"
        b = registry.buttons(self.report()["tasks"][0], "alice")
        self.assertEqual(len(b), 2)
        now[0] = 43.
        with self.assertRaisesRegex(ValueError, "expired"):
            registry.redeem(b[0]["callback_data"], **self.ident, owner_id="alice")

    def test_demo_fixture(self):
        report = mock_report(self.root)
        self.assertEqual(report["completed"], 1)
        self.assertEqual(report["counts"]["blocked"], 1)
        self.assertTrue(format_digest(report).startswith("☕"))
        with self.assertRaises(FileExistsError):
            mock_report(self.root)


class StrictAcceptanceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.repo = self.root/"repo"
        self.repo.mkdir()
        self.logs = self.root/"evidence"
        self.logs.mkdir(mode=0o700)
        _git(self.repo, "init", "--initial-branch=main")
        (self.repo/"note.txt").write_text("base")
        self.commit_at(self.repo, "base")
        base = _git(self.repo, "rev-parse", "HEAD").decode().strip()
        self.handle = create_worktree(self.repo, self.root/"pool", "feature", base)
        self.started = datetime.now(timezone.utc).isoformat()
        self.argv = acceptance.file_sha256_argv("note.txt",hashlib.sha256(b"complete").hexdigest())
        self.criteria = [{"name": "feature.behavior", "description": "Reader sees complete",
                          "argv": self.argv}]
        self.run_id="real"
        self.plan_ref = acceptance.declare_acceptance(self.logs, self.handle, run_id=self.run_id,
                                                       builder_id="builder", verifier_id="verifier",
                                                       criteria=self.criteria)

    @staticmethod
    def commit_at(path, message):
        _git(path, "add", "--", "note.txt")
        _git(path, "-c", "user.name=Test Fixture", "-c", "user.email=test@example.invalid",
             "commit", "-m", message)

    def change(self, value):
        (self.handle.path/"note.txt").write_text(value)
        self.commit_at(self.handle.path, value)

    def proof(self):
        # Real fixed sandboxed read-only check in a disposable fixture.
        receipt = acceptance.run_declared_check(self.logs,self.plan_ref,self.handle,
                          name="feature.behavior",verifier_id="verifier",supervisor_argv=self.argv)
        rec=json.loads((self.logs/receipt["path"]).read_text())
        ident = dict(run_id=self.run_id, task_id="feature", worktree_id=self.handle.branch, commit=rec["commit"])
        self.man = dict(ident, changed_files=["note.txt"], checks=[receipt])
        return receipt

    def report(self, **task_update):
        obs = inspect_worktree(self.handle)
        task = dict(task_id="feature", worktree_id=self.handle.branch, commit=obs.head,
                    state="completed", required_checks=["feature.behavior"])
        task.update(task_update)
        return build_report(self.run_id, [task], [self.man], evidence_root=self.logs,
                            acceptance_plans={"feature": self.plan_ref}, worktrees={"feature":self.handle},
                            started_at=self.started, ended_at=datetime.now(timezone.utc).isoformat())

    def test_real_independent_pass_and_exact_base_action(self):
        self.change("complete")
        receipt = self.proof()
        report = self.report()
        self.assertEqual(report["independently_verified"], 1)
        self.assertEqual(report["completed"], 1)
        self.assertEqual(report["tasks"][0]["checks"]["feature.behavior"]["verification_level"],"independent_record")
        self.assertEqual(report["changes"]["paths"], ["note.txt"])
        self.assertEqual(report["tasks"][0]["checks"]["feature.behavior"]["sha256"], receipt["sha256"])
        registry = ActionRegistry(revalidate=lambda target:self.report()["tasks"][0])
        row = report["tasks"][0]
        buttons = registry.buttons(row, "owner")
        self.assertEqual(len(buttons), 3)
        self.assertEqual(buttons[0]["text"], "Смержить")
        self.assertEqual(len(registry.buttons({**row,"simulated":True}, "owner")),2)
        token = buttons[0]["callback_data"]
        args = {k:row[k] for k in ("run_id","task_id","worktree_id","commit")}
        with self.assertRaises(ValueError):
            registry.redeem(token, **args, owner_id="owner", base_commit="b"*40)
        self.assertFalse(registry.redeem(token, **args, owner_id="owner",
                                         base_commit=self.handle.base)["executed"])

    def test_genuine_failed_process_reported_failed(self):
        self.change("wrong")
        receipt = self.proof()
        self.assertNotEqual(receipt["exit_code"],0)
        report = self.report()
        self.assertEqual(report["counts"]["failed"], 1)
        self.assertEqual(report["independently_verified"], 0)

    def test_stale_after_git_head_moves(self):
        self.change("complete")
        self.proof()
        old = self.man["commit"]
        self.change("new change")
        self.assertEqual(self.report()["completed"], 0)
        self.assertEqual(self.report(commit=old)["completed"], 0)

    def test_dirty_head_same_sha_invalidates_proof(self):
        self.change("complete")
        self.proof()
        (self.handle.path/"note.txt").write_text("changed")
        self.assertEqual(self.report()["completed"], 0)
        self.assertIn("dirty worktree",str(self.report()["tasks"][0]["problems"]))

    def test_plan_frozen_and_not_same_verifier(self):
        with self.assertRaises(ValueError):
            acceptance.begin_check(self.logs, self.plan_ref, self.handle, name="feature.behavior",
                                   verifier_id="builder")
        with self.assertRaises(FileExistsError):
            acceptance.declare_acceptance(self.logs, self.handle, run_id="real", builder_id="builder",
                                          verifier_id="verifier", criteria=self.criteria)
        self.change("complete")
        with self.assertRaises(ValueError):
            acceptance.declare_acceptance(self.logs, self.handle, run_id="late", builder_id="builder",
                                          verifier_id="verifier", criteria=self.criteria)

    def test_result_not_agent_self_report_or_mismatched_check(self):
        self.change("complete")
        ref = self.proof()
        original = json.loads((self.logs/ref["path"]).read_text())
        # Even a correctly hashed legacy test-pass JSON is not the independent proof.
        legacy = {k: original[k] for k in ["run_id","task_id","worktree_id","commit","name","outcome","exit_code"]}
        data = json.dumps(legacy).encode()
        fake = self.logs/"fake.json"
        fake.write_bytes(data)
        fake.chmod(0o600)
        bad_ref = dict(ref, path=fake.name, sha256=hashlib.sha256(data).hexdigest())
        self.man["checks"] = [bad_ref]
        self.assertEqual(self.report()["completed"],0)
        self.man["checks"] = [ref]
        self.assertEqual(self.report(required_checks=["unrelated"])["completed"],0)

    def test_changed_log_or_plan_rejected(self):
        self.change("complete")
        ref = self.proof()
        doc = json.loads((self.logs/ref["path"]).read_text())
        (self.logs/doc["stdout"]["path"]).write_bytes(b"altered evidence")
        self.assertEqual(self.report()["completed"],0)
        (self.logs/self.plan_ref["path"]).write_text("{}")
        self.assertEqual(self.report()["completed"],0)

    def test_changed_command_or_head_during_check_fails_closed(self):
        self.change("complete")
        started = acceptance.begin_check(self.logs,self.plan_ref,self.handle, name="feature.behavior",
                                         verifier_id="verifier")
        with self.assertRaises(ValueError):
            acceptance.finish_check(self.logs,started,self.handle,argv=["other"],exit_code=0,stdout=b"",stderr=b"")
        self.change("new state")
        with self.assertRaises(ValueError):
            acceptance.finish_check(self.logs,started,self.handle,argv=self.argv,exit_code=0,stdout=b"",stderr=b"")

    def test_scope_and_synthetic_status(self):
        self.change("complete")
        self.proof()
        # No forged inventory: strict mode checks Git, not manifest.
        self.man["changed_files"] = ["agent-claimed.txt"]
        report = self.report()
        self.assertEqual(report["changes"]["paths"], ["note.txt"])
        self.assertFalse(report["simulated"])
        demo_root = self.root/"other"; demo_root.mkdir()
        example = mock_report(demo_root)
        self.assertTrue(example["simulated"])
        self.assertEqual(example["independently_verified"],0)
        self.assertIn("СИМУЛЯЦИЯ",format_digest(example))


    def test_strict_media_requires_real_format_and_current_receipt(self):
        self.change("complete")
        ref = self.proof()
        data = b"NOT a recorded browser video or trace"
        p = self.logs/"not-recording.webm"
        p.write_bytes(data)
        p.chmod(0o600)
        media = {**{k:self.man[k] for k in ("run_id","task_id","worktree_id","commit")},
                 "plan_sha256":self.plan_ref["sha256"],"verifier_id":"verifier",
                 "source":"local_playwright","path":p.name,"sha256":hashlib.sha256(data).hexdigest(),
                 "check_name":ref["name"],"check_sha256":ref["sha256"],"kind":"demo_video","duration_s":15}
        for bogus in [dict(), dict(kind="playwright_trace"), dict(check_sha256="f"*64),
                     dict(commit="f"*40), dict(source="mock"), dict(verifier_id="builder")]:
            with self.subTest(bogus=bogus):
                self.man["media"] = [{**media, **bogus}]
                row = self.report()["tasks"][0]
                self.assertEqual(row["media"],[])
                self.assertTrue(row["media_warnings"])
                self.assertEqual(row["status"],"verified")


    def test_assume_unchanged_does_not_hide_different_bytes(self):
        self.change("complete")
        self.proof()
        _git(self.handle.path, "update-index", "--assume-unchanged", "--", "note.txt")
        (self.handle.path/"note.txt").write_text("tampered")
        self.assertEqual(_git(self.handle.path, "status", "--porcelain"),b"")
        self.assertEqual(self.report()["completed"],0)
        self.assertIn("index flags",str(self.report()["tasks"][0]["problems"]))

    def test_skip_worktree_does_not_hide_different_bytes(self):
        self.change("complete")
        self.proof()
        _git(self.handle.path, "update-index", "--skip-worktree", "--", "note.txt")
        (self.handle.path/"note.txt").write_text("tampered")
        self.assertEqual(_git(self.handle.path,"status","--porcelain"),b"")
        self.assertEqual(self.report()["completed"],0)
        self.assertIn("index flags",str(self.report()["tasks"][0]["problems"]))

    def test_head_literal_hash_rejects_different_bytes(self):
        self.change("complete")
        self.proof()
        head = inspect_worktree(self.handle).head
        (self.handle.path/"note.txt").write_text("tampered")
        with self.assertRaisesRegex(ValueError,"file bytes differ"):
            acceptance._verify_head_bytes(self.handle,head)


    def test_latest_receipt_failure_cannot_be_hidden_by_prior_success(self):
        self.change("complete")
        first = self.proof()
        self.assertEqual(self.report()["completed"], 1)
        check = acceptance.begin_check(self.logs,self.plan_ref,self.handle,name="feature.behavior",
                                      verifier_id="verifier")
        failed = acceptance.finish_check(self.logs,check,self.handle,argv=self.argv,exit_code=1,
                                        stdout=b"",stderr=b"supervisor reports failure")
        r=self.report()
        self.assertEqual(r["completed"],0)
        self.assertIn("stale receipt",str(r["tasks"][0]["problems"]))
        self.man["checks"]=[failed]
        self.assertEqual(self.report()["counts"]["failed"],1)
        newest=self.proof()
        self.assertEqual(self.report()["independently_verified"],1)
        self.assertTrue(all((self.logs/r["path"]).is_file() for r in [first,failed,newest]))

    def test_wrong_cwd_caller_record_cannot_certify(self):
        self.change("complete")
        other=self.root/"other-cwd";other.mkdir()
        (other/"note.txt").write_text("complete")
        started=acceptance.begin_check(self.logs,self.plan_ref,self.handle,name="feature.behavior",
                                     verifier_id="verifier")
        proc=subprocess.run(self.argv,cwd=other,capture_output=True,check=True,timeout=10)
        ref=acceptance.finish_check(self.logs,started,self.handle,argv=proc.args,exit_code=proc.returncode,
                                    stdout=proc.stdout,stderr=proc.stderr)
        self.man={"run_id":"real","task_id":"feature","worktree_id":self.handle.branch,
                  "commit":started.commit,"checks":[ref],"changed_files":["note.txt"]}
        r=self.report()
        self.assertEqual(r["completed"],0)
        self.assertEqual(r["tasks"][0]["checks"]["feature.behavior"]["verification_level"],
                         "trusted_caller_record")
        self.assertEqual(len(ActionRegistry().buttons(r["tasks"][0],"owner")),2)

    def test_builtin_runner_rejects_arbitrary_supervisor_command(self):
        self.change("complete")
        with self.assertRaises(ValueError):
            acceptance.run_declared_check(self.logs,self.plan_ref,self.handle,name="feature.behavior",
                                         verifier_id="verifier",supervisor_argv=[sys.executable,"-V"])


    def new_policy(self, **kw):
        self.run_id="scoped"
        self.started=datetime.now(timezone.utc).isoformat()
        self.plan_ref=acceptance.declare_acceptance(self.logs,self.handle,run_id=self.run_id,
                             builder_id="builder",verifier_id="verifier",criteria=self.criteria,**kw)

    def add_extra_commit(self,name):
        (self.handle.path/name).write_text("unplanned")
        _git(self.handle.path,"add","--",name)
        _git(self.handle.path,"-c","user.name=Fixture","-c","user.email=test@example.invalid",
             "commit","-m","extra")
    
    def test_exact_predeclared_scope_blocks_green_test_with_unasked_edit(self):
        self.new_policy(allowed_changed_paths=["note.txt"])
        self.change("complete")
        self.add_extra_commit("extra.txt")
        self.proof()
        report=self.report()
        self.assertEqual(report["completed"],0)
        self.assertEqual(report["tasks"][0]["scope"]["unexpected_paths"],["extra.txt"])
        self.assertEqual(report["tasks"][0]["checks"]["feature.behavior"]["outcome"],"passed")
        self.assertEqual(len(ActionRegistry().buttons(report["tasks"][0],"owner")),2)
        self.assertIn("scope violated",format_digest(report))

    def test_predeclared_protected_baseline_cannot_be_changed(self):
        self.new_policy(allowed_changed_paths=["note.txt","baseline.png"],protected_paths=["baseline.png"])
        self.change("complete")
        self.add_extra_commit("baseline.png")
        self.proof()
        report=self.report()
        self.assertEqual(report["completed"],0)
        self.assertEqual(report["tasks"][0]["scope"]["protected_changed_paths"],["baseline.png"])
        self.assertEqual(report["tasks"][0]["scope"]["unexpected_paths"],[])

    def test_scope_path_traversal_denied(self):
        with self.assertRaises(ValueError):
            self.new_policy(allowed_changed_paths=["../outside"])

    def _reported_failure(self):
        started=acceptance.begin_check(self.logs,self.plan_ref,self.handle,name="feature.behavior",
                                     verifier_id="verifier")
        return acceptance.finish_check(self.logs,started,self.handle,argv=self.argv,exit_code=1,
                                       stdout=b"",stderr=b"supervisor reported failure")

    def test_predeclared_two_repasses_blocks_single_green_after_failure(self):
        self.new_policy(min_attested_repasses=2)
        self.change("complete")
        self.proof()
        self._reported_failure()
        self.proof()
        report=self.report()
        check=report["tasks"][0]["checks"]["feature.behavior"]
        self.assertEqual(check["outcome"],"passed")
        self.assertEqual(check["attempt_history"]["attempts"],3)
        self.assertEqual(check["attempt_history"]["failed_attempts"],1)
        self.assertEqual(check["attempt_history"]["stability"],"needs_recheck")
        self.assertEqual(report["independently_verified"],0)
        self.assertEqual(len(ActionRegistry().buttons(report["tasks"][0],"owner")),2)
        self.proof()
        report=self.report()
        self.assertEqual(report["independently_verified"],1)
        self.assertEqual(report["tasks"][0]["checks"]["feature.behavior"]["attempt_history"]["stability"],"recovered")
        self.assertIn("1 неудачных",format_digest(report))

    def test_tampered_prior_recovery_pass_log_blocks_streak(self):
        self.new_policy(min_attested_repasses=2)
        self.change("complete")
        self._reported_failure()
        previous=self.proof()
        doc=json.loads((self.logs/previous["path"]).read_text())
        (self.logs/doc["stdout"]["path"]).write_bytes(b"tampered prior log")
        self.proof()
        self.assertEqual(self.report()["completed"],0)

    def test_concurrent_receipt_inventory_change_blocks_promotion(self):
        from unittest.mock import patch
        self.change("complete")
        self.proof()
        with patch.object(acceptance,"receipt_inventory_id",side_effect=["first","changed"]):
            r=self.report()
        self.assertEqual(r["completed"],0)
        self.assertIn("inventory changed",str(r["tasks"][0]["problems"]))

    def test_digest_prioritizes_late_blocker_and_discloses_hidden_tasks(self):
        self.change("complete");self.proof()
        report=self.report()
        row=report["tasks"][0]
        report["tasks"]=[{**row,"task_id":f"first-{i}"} for i in range(12)]+[
            {**row,"task_id":"last-blocker","status":"blocked","problems":["owner decision needed"]}]
        text=format_digest(report)
        self.assertIn("last-blocker",text)
        self.assertIn("owner decision needed",text)
        self.assertLess(text.index("last-blocker"),text.index("first-0"))


    def test_overlapping_verifier_attempts_serialized_before_execution(self):
        self.change("complete")
        first=acceptance.begin_check(self.logs,self.plan_ref,self.handle,name="feature.behavior",
                                    verifier_id="verifier")
        with self.assertRaisesRegex(ValueError,"unresolved verifier"):
            self._reported_failure()
        # Complete the original exact durable attempt (no automatic replay).
        proc=subprocess.run(first.argv,cwd=self.handle.path,capture_output=True,check=True,timeout=10)
        terminal=acceptance._finish_check(self.logs,first,self.handle,argv=first.argv,exit_code=0,
                                        stdout=proc.stdout,stderr=proc.stderr,
                                        runtime="builtin_file_sha256",observed_cwd=str(self.handle.path))
        self.man={"run_id":self.run_id,"task_id":"feature","worktree_id":self.handle.branch,
                  "commit":first.commit,"checks":[terminal],"changed_files":["note.txt"]}
        self.assertEqual(self.report()["completed"],1)

    def test_interrupted_newer_begin_cannot_resurrect_prior_pass(self):
        self.change("complete")
        self.proof()
        self.assertEqual(self.report()["completed"],1)
        interrupted=acceptance.begin_check(self.logs,self.plan_ref,self.handle,name="feature.behavior",
                                           verifier_id="verifier")
        self.assertTrue(interrupted.attempt_id)
        blocked=self.report() # New read after unclosed durable marker.
        self.assertEqual(blocked["completed"],0)
        self.assertIn("unresolved verifier attempt",str(blocked["tasks"][0]["problems"]))
        with self.assertRaisesRegex(ValueError,"unresolved verifier"):
            self.proof()
        # Original exact attempt can report a genuine terminal result, but
        # unexecuted attempts cannot be silently replayed.
        proc=subprocess.run(interrupted.argv,cwd=self.handle.path,capture_output=True,check=True,timeout=10)
        ref=acceptance._finish_check(self.logs,interrupted,self.handle,argv=proc.args,
                                      exit_code=proc.returncode,stdout=proc.stdout,stderr=proc.stderr,
                                      runtime="builtin_file_sha256",observed_cwd=str(self.handle.path))
        self.man["checks"]=[ref]
        self.assertEqual(self.report()["completed"],1)
        with self.assertRaises(ValueError):
            acceptance._finish_check(self.logs,interrupted,self.handle,argv=proc.args,
                                      exit_code=0,stdout=proc.stdout,stderr=proc.stderr,
                                      runtime="builtin_file_sha256",observed_cwd=str(self.handle.path))

    def test_concurrent_redemption_same_token_allows_only_one_intent(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Event
        self.change("complete")
        self.proof()
        row=self.report()["tasks"][0]
        entered,release=Event(),Event()
        def callback(target):
            entered.set()
            if not release.wait(5): raise ValueError("test wait expired")
            return row
        registry=ActionRegistry(revalidate=callback)
        token=registry.buttons(row,"owner")[0]["callback_data"]
        args={k:row[k] for k in ("run_id","task_id","worktree_id","commit","base_commit")}
        def redeem():
            return registry.redeem(token,owner_id="owner",**args)
        with ThreadPoolExecutor(max_workers=2) as pool:
            first=pool.submit(redeem)
            self.assertTrue(entered.wait(3))
            try:
                second=pool.submit(redeem)
                with self.assertRaises(ValueError): second.result(timeout=3)
            finally:
                release.set()
            self.assertFalse(first.result(timeout=3)["executed"])

    def test_same_head_approval_invalidates_on_later_failure(self):
        self.change("complete")
        self.proof()
        row=self.report()["tasks"][0]
        self.assertEqual(len(ActionRegistry().buttons(row,"owner")),2)
        registry=ActionRegistry(revalidate=lambda target:self.report()["tasks"][0])
        token=registry.buttons(row,"owner")[0]["callback_data"]
        self.assertEqual(registry.buttons(row,"owner")[0]["text"],"Смержить")
        self._reported_failure()
        args={k:row[k] for k in ("run_id","task_id","worktree_id","commit","base_commit")}
        with self.assertRaisesRegex(ValueError,"invalidated"):
            registry.redeem(token,owner_id="owner",**args)
        with self.assertRaises(ValueError):
            registry.redeem(token,owner_id="owner",**args)

    def test_truncated_latest_failure_cannot_resurrect_former_pass(self):
        self.change("complete"); self.proof()
        failed=self._reported_failure()
        (self.logs/failed["path"]).unlink()
        report=self.report()
        self.assertEqual(report["completed"],0)
        self.assertIn("ledger",str(report["tasks"][0]["problems"]))
        # The writer must not reuse the missing sequence or silently reset.
        with self.assertRaises(ValueError):
            self.proof()

    def test_missing_seal_with_existing_receipt_fails_closed(self):
        self.change("complete");self.proof()
        (self.logs/acceptance._LEDGER_HEAD).unlink()
        self.assertEqual(self.report()["completed"],0)
        with self.assertRaises(ValueError):
            self.proof()

    def test_changed_existing_receipt_fails_sealed_chain(self):
        self.change("complete")
        receipt=self.proof()
        f=self.logs/receipt["path"]
        raw=f.read_bytes()
        f.write_bytes(raw+b" ")
        self.assertEqual(self.report()["completed"],0)


if __name__ == "__main__":
    unittest.main()
