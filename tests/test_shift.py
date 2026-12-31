"""Actual CLI and local crash/reconnect tests for the fixture-only coordinator."""
import json
from contextlib import closing
import fcntl
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from dawn.shift import default_config, init_shift, shift_status, shift_step, shift_recover


@unittest.skipUnless(shutil.which("git", path=os.defpath), "system Git required")
class ShiftTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.directory = self.root/"shift"

    def cli(self, verb, *args, success=True):
        result = subprocess.run([sys.executable,"-m","dawn.shift",verb,str(self.directory),*args],
                                text=True,capture_output=True,timeout=30)
        if not success:
            self.assertEqual(result.returncode,2,result.stderr)
            return result.stderr
        self.assertEqual(result.returncode,0,result.stderr)
        return json.loads(result.stdout)

    def test_actual_cli_default_shift_replays_without_duplicate_dispatch(self):
        state = self.cli("init")
        self.assertEqual(state["requested"],3)
        self.assertFalse(state["live_ready"])
        self.assertEqual(state["ready"],["needs-review","verify-note"])
        first = self.cli("step","--event-id","one")
        self.assertEqual((first["task_id"],first["outcome"]),("needs-review","blocked"))
        repeat = self.cli("step","--event-id","one")
        self.assertTrue(repeat["replayed"])
        self.assertEqual(repeat["run_id"],first["run_id"])
        self.assertEqual(repeat["question_id"],first["question_id"])
        second = self.cli("step","--event-id","two")
        self.assertEqual((second["task_id"],second["outcome"]),("verify-note","verified_fixture"))
        self.assertEqual(second["receipt"]["exit_code"],0)
        self.assertEqual(self.cli("step","--event-id","three")["outcome"],"no_ready_task")
        final = self.cli("status")
        self.assertEqual(final["counts"],{"pending":1,"running":0,"blocked":1,"succeeded":1,"failed":0})
        self.assertEqual(final["fixture_budget"]["known_used_units"],8)
        self.assertEqual(final["provider_calls"],0)
        self.assertEqual(final["review_count"],1)
        self.assertEqual(final["review_queue"][0]["kind"],"provider_approval")
        self.assertFalse(final["recovery_required"])
        self.assertIn("not incurred",final["real_provider_cost"])
        self.cli("init",success=False)

    def test_custom_config_fail_and_budget_block_without_executing_arbitrary_input(self):
        cfg = {"max_fixture_units":3,"tasks":[
            {"id":"fail","title":"Wrong fixture hash","deps":[],"fixture":"fail-check","units":3},
            {"id":"verify","title":"Budget exhausted","deps":[],"fixture":"verify","units":1},
            {"id":"dep","title":"Depends on failed task","deps":["fail"],"fixture":"verify","units":1}]}
        config = self.root/"tasks.json"
        config.write_text(json.dumps(cfg))
        self.cli("init","--config",str(config))
        bad = self.cli("step","--event-id","bad")
        self.assertEqual(bad["outcome"],"failed_fixture_check")
        self.assertEqual(bad["receipt"]["exit_code"],1)
        second = self.cli("step","--event-id","budget")
        self.assertEqual(second["outcome"],"blocked")
        self.assertEqual(second["reason"],"token_limit")
        state = self.cli("status")
        self.assertEqual({t["id"]:t["status"] for t in state["tasks"]},
                         {"fail":"failed","verify":"blocked","dep":"pending"})
        self.assertEqual(state["fixture_budget"]["known_used_units"],3)
        self.assertEqual(state["ready"],[])
        with sqlite3.connect(self.directory/"providers.sqlite3") as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM provider_run").fetchone()[0],1)

    def test_invalid_config_does_not_create_directory(self):
        bad = default_config()
        bad["tasks"][0]["argv"] = ["npm","install"]
        with self.assertRaises(ValueError):
            init_shift(self.directory,bad)
        self.assertFalse(self.directory.exists())
        bad = default_config()
        bad["tasks"][0]["deps"] = ["dependent"]
        with self.assertRaises(ValueError):
            init_shift(self.directory,bad)
        self.assertFalse(self.directory.exists())

    def test_crash_after_provider_approval_reconciles_without_replaying(self):
        init_shift(self.directory)
        with patch("dawn.shift.reconcile_offline_native_approval",side_effect=RuntimeError("controller crash")):
            with self.assertRaisesRegex(RuntimeError,"controller crash"):
                shift_step(self.directory,"crash")
        broken = self.cli("status")
        self.assertTrue(broken["recovery_required"])
        self.assertEqual(broken["counts"]["running"],1)
        self.assertEqual(broken["fixture_budget"]["pending_reservations"],1)
        self.assertIn("recover",self.cli("step","--event-id","another",success=False))
        recovered = self.cli("recover","--event-id","repair")
        self.assertEqual(recovered["native_review_reconciled"],1)
        self.assertEqual(recovered["abandoned_events"],["crash"])
        self.assertEqual(recovered["interrupted_attempts"],0)
        self.assertTrue(self.cli("recover","--event-id","repair")["replayed"])
        old = self.cli("step","--event-id","crash")
        self.assertTrue(old["replayed"])
        self.assertEqual(old["outcome"],"interrupted")
        state = self.cli("status")
        self.assertEqual(state["review_count"],1)
        self.assertFalse(state["recovery_required"])
        self.assertEqual(state["fixture_budget"]["pending_reservations"],1)
        worked = self.cli("step","--event-id","independent")
        self.assertEqual(worked["task_id"],"verify-note")
        self.assertEqual(worked["outcome"],"verified_fixture")
        self.assertEqual(self.cli("status")["fixture_budget"]["pending_reservations"],1)

    def test_crash_before_provider_registration_parks_unknown_attempt(self):
        init_shift(self.directory)
        with patch("dawn.shift.BudgetLedger.reserve",side_effect=RuntimeError("interrupted before reservation")):
            with self.assertRaises(RuntimeError):
                shift_step(self.directory,"cut")
        out = shift_recover(self.directory,"recover")
        self.assertEqual(out["interrupted_attempts"],1)
        state = shift_status(self.directory)
        self.assertFalse(state["recovery_required"])
        self.assertEqual(state["review_queue"][0]["kind"],"recovery")
        self.assertEqual(state["counts"]["blocked"],1)
        self.assertEqual(shift_step(self.directory,"next")["outcome"],"verified_fixture")

    def test_review_queue_is_bounded_and_controller_lock_excludes_overlap(self):
        cfg={"max_fixture_units":20,"tasks":[
            {"id":f"q{i}","title":f"Fixture approval {i}","deps":[],"fixture":"approval","units":1}
            for i in range(11)]}
        init_shift(self.directory,cfg)
        with (self.directory/"controller.lock").open("rb+") as lock:
            fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
            self.assertIn("another shift command is active",self.cli("step","--event-id","overlap",success=False))
        for i in range(11):
            self.assertEqual(shift_step(self.directory,f"fixture-event-{i}")["outcome"],"blocked")
        status=shift_status(self.directory)
        self.assertEqual(status["review_count"],11)
        self.assertEqual(len(status["review_queue"]),10)
        self.assertEqual(len(status["recent_operations"]),10)
        self.assertEqual(status["fixture_budget"]["known_used_units"],11)
        self.assertEqual(status["ready"],[])

    def test_same_inode_truncated_stores_fail_before_initializing_any_schema(self):
        init_shift(self.directory)
        self.assertEqual(shift_step(self.directory,"first")["outcome"],"blocked")
        self.assertEqual(shift_status(self.directory)["fixture_budget"]["known_used_units"],4)
        for name in ("budget.sqlite3","providers.sqlite3","queue.sqlite3","controller.sqlite3"):
            with self.subTest(db=name):
                db=self.directory/name
                original=db.read_bytes()
                inode=db.stat().st_ino
                # Simulate corruption/accidental truncate, keeping exactly the
                # same path, owner, mode and inode that the older check trusted.
                db.write_bytes(b"")
                self.assertEqual(db.stat().st_ino,inode)
                try:
                    with self.assertRaises(ValueError):
                        shift_status(self.directory)
                    with self.assertRaises(ValueError):
                        shift_step(self.directory,"must-not-replay")
                    with self.assertRaises(ValueError):
                        shift_recover(self.directory,"must-not-reset")
                    self.assertEqual(db.read_bytes(),b"")
                finally:
                    db.write_bytes(original)  # disposable test fixture only
            state=shift_status(self.directory)
            self.assertEqual(state["fixture_budget"]["known_used_units"],4)
            self.assertEqual(state["counts"]["blocked"],1)

    def test_missing_binding_and_completed_reservation_are_detected(self):
        init_shift(self.directory)
        shift_step(self.directory,"first")
        db=self.directory/"budget.sqlite3"
        original=db.read_bytes()
        with closing(sqlite3.connect(db)) as edit:
            edit.execute("DELETE FROM dawn_shift_binding")
            edit.commit()
        with self.assertRaisesRegex(ValueError,"binding missing"):
            shift_status(self.directory)
        db.write_bytes(original)
        with closing(sqlite3.connect(db)) as edit:
            edit.execute("DELETE FROM dawn_budget_requests")
            edit.commit()
        with self.assertRaisesRegex(ValueError,"durable budget reservation"):
            shift_status(self.directory)

    def test_missing_schema_is_rejected_before_create_on_open(self):
        init_shift(self.directory)
        db=self.directory/"budget.sqlite3"
        with closing(sqlite3.connect(db)) as edit:
            edit.execute("DROP TABLE dawn_budget_requests")
            edit.commit()
        with self.assertRaisesRegex(ValueError,"schema missing"):
            shift_status(self.directory)
        with closing(sqlite3.connect(db)) as edit:
            tables={r[0] for r in edit.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertNotIn("dawn_budget_requests",tables)

    def test_queue_insight_cli_uses_full_question_snapshot_before_truncation(self):
        approvals=[{"id":f"q{i}","title":f"Fixture review {i}","deps":[],"fixture":"approval","units":1}
                   for i in range(11)]
        tasks=approvals+[{"id":"child","title":"Depends on last review","deps":["q10"],
                         "fixture":"verify","units":1},
                         {"id":"ready","title":"Independent","deps":[],"fixture":"verify","units":1}]
        init_shift(self.directory,{"max_fixture_units":20,"tasks":tasks})
        for i in range(11):
            self.assertEqual(shift_step(self.directory,f"review-{i}")["outcome"],"blocked")
        status=self.cli("status")
        insight=status["queue_insight"]
        self.assertTrue(insight["available"])
        self.assertEqual(insight["ready_task_ids"],status["ready"])
        self.assertEqual(status["ready"],["ready"])
        self.assertEqual(status["review_count"],11)
        # Legacy list remains unchanged, while the new list ranks q10 first
        # using the full review snapshot (not the first ten displayed rows).
        self.assertNotIn("q10",[r["task_id"] for r in status["review_queue"]])
        self.assertEqual(insight["review_preview"][0]["task_id"],"q10")
        self.assertEqual(insight["review_preview"][0]["pending_tasks_also_waiting"],1)
        self.assertEqual(insight["hidden_questions"],1)
        child=next(t for t in insight["tasks"] if t["task_id"]=="child")
        self.assertEqual(child["explanation"],"dependency_blocked")
        self.assertEqual(child["frontier"],[{"task_id":"q10","state":"blocked"}])
        self.assertEqual(self.cli("status")["queue_insight"],insight)

    def test_queue_insight_complexity_limit_is_explicit_not_a_dispatch(self):
        from dawn.queue_insight import QueueInspectionLimit
        init_shift(self.directory)
        with patch("dawn.shift.inspect_queue",side_effect=QueueInspectionLimit("bounded")):
            status=shift_status(self.directory)
        self.assertEqual(status["queue_insight"],{"available":False,"reason":"diagnostic_budget_exceeded"})
        self.assertEqual(status["counts"]["running"],0)
        self.assertEqual(status["ready"],["needs-review","verify-note"])
        self.assertFalse(status["live_ready"])

    def test_modified_configuration_and_replaced_db_are_not_silently_reset(self):
        init_shift(self.directory)
        manifest = self.directory/"shift.json"
        doc = json.loads(manifest.read_text())
        doc["config"]["tasks"][0]["fixture"] = "verify"
        manifest.write_text(json.dumps(doc))
        with self.assertRaisesRegex(ValueError,"manifest differs"):
            shift_status(self.directory)
        doc["config"]["tasks"][0]["fixture"] = "approval"
        manifest.write_text(json.dumps(doc))
        self.assertEqual(shift_status(self.directory)["requested"],3)
        db = self.directory/"budget.sqlite3"
        db.rename(self.directory/"old-budget.sqlite3")
        db.touch(mode=0o600)
        with self.assertRaisesRegex(ValueError,"database identity changed"):
            shift_status(self.directory)


if __name__=="__main__":
    unittest.main()
