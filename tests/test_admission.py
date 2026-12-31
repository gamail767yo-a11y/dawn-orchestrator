"""Offline supervisor fixture tests: never start a provider or requested action."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import os
from pathlib import Path
import secrets
import sqlite3
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from dawn.admission import AdmissionError, OfflineAdmissionBarrier
from dawn.grants import sign_approval, sign_revocation
from dawn.provider import Binding, FixtureTransport
from dawn.workspace import create_worktree


class SimulatedCrash(RuntimeError):
    pass


@unittest.skipUnless(shutil.which("git", path=os.defpath), "system Git required")
class AdmissionTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name).resolve()
        repo = self.root/"repo"
        repo.mkdir()
        self.owner = self.root/"owner"
        self.owner.mkdir(mode=0o700)
        self.git(repo,"init","-b","main")
        (repo/"note").write_text("fixture only")
        self.git(repo,"add","note")
        self.git(repo,"-c","user.name=Fixture","-c","user.email=fixture@example.invalid","commit","-m","fixture")
        self.head = self.git(repo,"rev-parse","HEAD").strip().decode()
        self.worktrees = {task:create_worktree(repo,self.root/"pool",task,self.head)
                          for task in ("a","b")}
        self.a = Binding(self.worktrees["a"],self.head,"run-a","fixture","thread-a","turn-a")
        self.b = Binding(self.worktrees["b"],self.head,"run-b","fixture","thread-b","turn-b")
        self.key = secrets.token_bytes(32)
        self.time = 1000
        self.argv = ("git","status","--short")

    @staticmethod
    def git(path,*args):
        return subprocess.run([shutil.which("git",path=os.defpath),"-C",str(path),
                               "-c","core.hooksPath="+os.devnull,*args],
                              check=True,capture_output=True,
                              env={"PATH":os.defpath,"LC_ALL":"C","GIT_CONFIG_NOSYSTEM":"1",
                                   "GIT_CONFIG_GLOBAL":os.devnull,"GIT_ALLOW_PROTOCOL":""}).stdout

    def open(self):
        return OfflineAdmissionBarrier(self.owner,self.key,self.worktrees,clock=lambda:self.time)

    def setup_runs(self,s):
        for b in (self.a,self.b):
            s.add_task(b.worktree.task_id,task_id=b.worktree.task_id)
            claim=s.claim(b.run_id,"claim-"+b.run_id)
            self.assertEqual(claim.task.id,b.worktree.task_id)
            s.register(b)
            s.ingest(b,FixtureTransport.event(b,1,"started"))

    def review(self,s,b,action="local"):
        req=s.request_review(b,action,self.argv,b.worktree.path)
        expiry=self.time+100
        sig=sign_approval(self.key,req,expiry)
        self.assertTrue(s.approve(b,req,expiry,sig).allowed)
        return req

    def attempt(self,s,b,req,attempt_id="attempt",action="local",argv=None):
        return s.attempt(b,attempt_id,req.request_id,action,
                         argv if argv is not None else self.argv,b.worktree.path)

    def assert_offline(self,receipt):
        self.assertFalse(receipt.authorized)
        self.assertFalse(receipt.executed)
        self.assertTrue(receipt.offline)

    def test_single_owner_lock_and_thread_authority(self):
        with self.open() as first:
            with self.assertRaises(AdmissionError):
                self.open()
            def other():
                with self.assertRaises(AdmissionError):
                    self.open()
                with self.assertRaises(AdmissionError):
                    first.tasks()
            with ThreadPoolExecutor(max_workers=1) as executor:
                executor.submit(other).result(timeout=10)
        with self.open() as second:
            self.assertEqual(second.tasks(),[])

    def test_lock_replacement_and_authority_store_identity_fail_closed(self):
        with self.open() as authority:
            lock=self.owner/".dawn-admission.lock"
            lock.rename(self.owner/"old-lock")
            lock.touch(mode=0o600)
            with self.assertRaises(AdmissionError):
                authority.tasks()
            with self.assertRaises(AdmissionError):
                self.open()
        with self.assertRaises(AdmissionError):
            self.open()  # lock path identity was pinned, no silent takeover

    def test_lost_or_truncated_attempt_history_never_becomes_fresh_authority(self):
        with self.open() as s:
            self.setup_runs(s)
            req=self.review(s,self.a)
            with patch.object(s._grants,"consume",side_effect=SimulatedCrash):
                with self.assertRaises(SimulatedCrash):
                    self.attempt(s,self.a,req)
        journal=self.owner/"admission.db"
        saved=self.owner/"saved-admission.db"
        journal.rename(saved)
        with self.assertRaises(AdmissionError):
            self.open()
        saved.rename(journal)
        # Even if the inode is unchanged, an erased authority table is not a
        # new clean slate for the still-existing queue/provider/grant stores.
        journal.write_bytes(b"")
        with self.assertRaises(AdmissionError):
            self.open()

    def test_missing_marker_and_complete_store_loss_fail_closed(self):
        with self.open() as s:
            self.setup_runs(s)
        marker=self.owner/".dawn-admission.authority"
        saved=self.root/"saved-marker"
        marker.rename(saved)
        with self.assertRaises(AdmissionError):
            self.open()
        saved.rename(marker)
        with self.open() as s:
            self.assertEqual(len(s.tasks()),2)
        for name in ("queue.db","provider.db","grant.db","admission.db"):
            (self.owner/name).rename(self.root/name)
        with self.assertRaises(AdmissionError):
            self.open()  # marker prevents bootstrap after complete store loss

    def test_schema_drop_is_not_automatically_recreated(self):
        with self.open() as s:
            self.setup_runs(s)
        with sqlite3.connect(self.owner/"queue.db") as db:
            db.execute("DROP INDEX decision_one_active_run")
        with self.assertRaises(AdmissionError):
            self.open()
        with sqlite3.connect(self.owner/"queue.db") as db:
            self.assertIsNone(db.execute(
                "SELECT 1 FROM sqlite_schema WHERE name='decision_one_active_run'").fetchone())

    def test_admission_index_drop_cannot_weaken_replay_guard(self):
        with self.open() as s:
            self.setup_runs(s)
        with sqlite3.connect(self.owner/"admission.db") as db:
            db.execute("DROP INDEX one_reserved_action")
        with self.assertRaises(AdmissionError):
            self.open()
        with sqlite3.connect(self.owner/"admission.db") as db:
            self.assertIsNone(db.execute(
                "SELECT 1 FROM sqlite_schema WHERE name='one_reserved_action'").fetchone())

    def test_review_consumption_is_exact_and_replay_metadata_only(self):
        with self.open() as s:
            self.setup_runs(s)
            review=self.review(s,self.a)
            wrong=self.attempt(s,self.b,review,"wrong-run")
            self.assertEqual(wrong.state,"blocked")
            self.assertEqual(wrong.reason,"review_binding_mismatch")
            self.assertEqual(s.grant_records()[0].status,"approved")
            wrong_action=self.attempt(s,self.a,review,"wrong-argv",argv=("git","status"))
            self.assertEqual(wrong_action.state,"blocked")
            self.assertEqual(s.grant_records()[0].status,"approved")
            with self.assertRaises(AdmissionError):
                self.attempt(s,self.a,review,"wrong-argv")
            result=self.attempt(s,self.a,review)
            self.assertEqual(result.state,"review_consumed")
            self.assertTrue(result.review_consumed)
            replay=self.attempt(s,self.a,review)
            self.assertTrue(replay.duplicate)
            self.assertFalse(replay.review_consumed)
            another=self.attempt(s,self.a,review,"replay-new-id")
            self.assertEqual(another.state,"blocked")
            self.assertEqual(another.reason,"action_or_grant_already_attempted")
            for x in (wrong,wrong_action,result,replay,another):
                self.assert_offline(x)
        with self.open() as s:
            duplicate=self.attempt(s,self.a,review)
            self.assertTrue(duplicate.duplicate)
            self.assertFalse(duplicate.review_consumed)
            self.assertEqual(sum(row["event"]=="review_consumed" for row in s.audit()),1)

    def test_stale_native_gate_crash_before_queue_park(self):
        with self.open() as s:
            self.setup_runs(s)
            review=self.review(s,self.a)
            waiting=s.request_review(self.a,"pending",self.argv,self.a.worktree.path)
            # Real persisted provider ingress but simulated controller crash
            # before the queue park. No provider or worker is running.
            with patch.object(s,"reconcile",side_effect=SimulatedCrash):
                with self.assertRaises(SimulatedCrash):
                    s.ingest(self.a,FixtureTransport.event(
                        self.a,2,"approval_required",approval="command"))
            self.assertEqual(s.tasks()[0].status,"running")
        with self.open() as s:
            self.assertTrue(s.provider_state(self.a).requires_native_review)
            self.assertEqual(s.tasks()[0].status,"running")
            denied=self.attempt(s,self.a,review)
            self.assertEqual(denied.state,"blocked")
            self.assertEqual(denied.reason,"provider_not_running")
            self.assertFalse(denied.review_consumed)
            exp=self.time+100
            self.assertFalse(s.approve(self.a,waiting,exp,
                sign_approval(self.key,waiting,exp)).allowed)
            with self.assertRaises(AdmissionError):
                s.request_review(self.a,"new",self.argv,self.a.worktree.path)
            self.assertEqual(next(r for r in s.grant_records()
                                  if r.request_id==review.request_id).status,"approved")
            reconciliation=s.reconcile(self.a)
            self.assertTrue(reconciliation.changed)
            self.assertEqual(s.tasks()[0].status,"blocked")
            self.assertFalse(s.reconcile(self.a).changed)
            independent=self.review(s,self.b)
            result=self.attempt(s,self.b,independent,"independent")
            self.assertTrue(result.review_consumed)
            self.assert_offline(result)

    def test_crash_after_preparation_before_grant_consume(self):
        with self.open() as s:
            self.setup_runs(s)
            review=self.review(s,self.a)
            other=self.review(s,self.a,"other")
            with patch.object(s._grants,"consume",side_effect=SimulatedCrash):
                with self.assertRaises(SimulatedCrash):
                    self.attempt(s,self.a,review)
            self.assertEqual(s.attempts()[0].state,"prepared")
            self.assertEqual(s.grant_records()[0].status,"approved")
        with self.open() as s:
            self.assertEqual(s.attempts()[0].state,"uncertain")
            duplicate=self.attempt(s,self.a,review)
            self.assertTrue(duplicate.duplicate)
            self.assertFalse(duplicate.review_consumed)
            later=self.attempt(s,self.a,other,"other-while-uncertain","other")
            self.assertEqual(later.reason,"uncertain_attempt_requires_review")
            with self.assertRaises(AdmissionError):
                s.request_review(self.a,"third",self.argv,self.a.worktree.path)
            independent=self.review(s,self.b)
            self.assertTrue(self.attempt(s,self.b,independent,"unrelated").review_consumed)
            with self.assertRaises(AdmissionError):
                s.retire_uncertain("attempt","review-ref")
            self.assertEqual(s.retire_uncertain("attempt","review-ref",reviewed=True).state,"retired")
            self.assertEqual(self.attempt(s,self.a,review,"replay-after-retire").reason,
                             "action_or_grant_already_attempted")
            # Separate already-reviewed action can proceed after explicit local
            # reconciliation; the old action and grant can never be replayed.
            self.assertTrue(self.attempt(s,self.a,other,"other-after-retire","other").review_consumed)
            self.assertEqual(next(r for r in s.grant_records()
                                  if r.request_id==review.request_id).status,"approved")

    def test_crash_after_grant_commit_before_attempt_result(self):
        with self.open() as s:
            self.setup_runs(s)
            review=self.review(s,self.a)
            with patch.object(s,"_prepared_result",side_effect=SimulatedCrash):
                with self.assertRaises(SimulatedCrash):
                    self.attempt(s,self.a,review)
            self.assertEqual(s.attempts()[0].state,"prepared")
            self.assertEqual(s.grant_records()[0].status,"consumed")
        with self.open() as s:
            self.assertEqual(s.attempts()[0].state,"uncertain")
            self.assertFalse(self.attempt(s,self.a,review).review_consumed)
            self.assertEqual(s.retire_uncertain("attempt","review-ref",reviewed=True).state,"retired")
            self.assertEqual(self.attempt(s,self.a,review,"replay-after-retire").reason,
                             "action_or_grant_already_attempted")
            self.assertEqual(s.grant_records()[0].status,"consumed")

    def test_changed_provider_binding_and_head_fail_closed(self):
        with self.open() as s:
            self.setup_runs(s)
            review=self.review(s,self.a)
            stale=replace(self.a,turn_id="other-turn")
            denied=self.attempt(s,stale,review,"foreign-native-turn")
            self.assertEqual(denied.reason,"review_binding_mismatch")
            (self.a.worktree.path/"note").write_text("new fixture commit")
            self.git(self.a.worktree.path,"add","note")
            self.git(self.a.worktree.path,"-c","user.name=Fixture","-c","user.email=fixture@example.invalid","commit","-m","update")
            self.assertEqual(self.attempt(s,self.a,review).state,"blocked")
            self.assertEqual(s.grant_records()[0].status,"approved")

    def test_no_requested_commands_executed_and_no_raw_argv_persisted(self):
        original=subprocess.run
        git=shutil.which("git",path=os.defpath)
        def guard(argv,*args,**kwargs):
            self.assertEqual(argv[0],git)
            self.assertNotEqual(tuple(argv[-3:]),self.argv)
            self.assertFalse(kwargs.get("shell",False))
            self.assertEqual(kwargs.get("env",{}).get("GIT_ALLOW_PROTOCOL"),"")
            return original(argv,*args,**kwargs)
        with patch("subprocess.run",side_effect=guard), patch("socket.socket",
                                                            side_effect=AssertionError("no network")):
            with self.open() as s:
                self.setup_runs(s)
                review=self.review(s,self.a)
                result=self.attempt(s,self.a,review)
                self.assert_offline(result)
                with self.assertRaises(AdmissionError):
                    s.request_review(self.a,"provider-launch",["codex","exec"],self.a.worktree.path)
        raw=(self.owner/"admission.db").read_bytes()
        self.assertNotIn(b"--short",raw)
        self.assertNotIn(self.key,raw)

    def test_inventory_scoped_count_expiry_and_distinct_terminal_receipts(self):
        with self.open() as s:
            self.setup_runs(s)
            live=self.review(s,self.a,"live")
            pending=s.request_review(self.a,"pending",self.argv,self.a.worktree.path)
            revoked=self.review(s,self.a,"revoked")
            self.assertTrue(s.revoke(revoked,sign_revocation(self.key,revoked)).allowed)
            spent=self.review(s,self.a,"spent")
            self.assertTrue(self.attempt(s,self.a,spent,"spend","spent").review_consumed)
            other=self.review(s,self.b,"other")
            before=(s.audit(),s._grants.audit(),s._queue.decision_events())
            values={item.request_id:item for item in s.review_inventory(self.a)}
            self.assertEqual(set(values),{live.request_id,pending.request_id,revoked.request_id,spent.request_id})
            self.assertEqual(values[live.request_id].state,"candidate")
            self.assertEqual(values[live.request_id].remaining_uses,1)
            self.assertEqual(values[live.request_id].max_uses,1)
            self.assertEqual(values[live.request_id].expires_at,self.time+100)
            self.assertEqual(values[pending.request_id].reason,"awaiting_owner_signature")
            self.assertEqual(values[revoked.request_id].state,"revoked")
            self.assertEqual(values[spent.request_id].state,"consumed")
            self.assertEqual(s.review_inventory(self.b)[0].request_id,other.request_id)
            for item in values.values():
                self.assert_offline(item)
                self.assertEqual(item.run_id,self.a.run_id)
                self.assertEqual(item.task_id,self.a.worktree.task_id)
                self.assertEqual(len(item.scope_digest),64)
                self.assertEqual(len(item.action_digest),64)
            self.assertEqual(before,(s.audit(),s._grants.audit(),s._queue.decision_events()))
            self.time+=100
            expired={item.request_id:item for item in s.review_inventory(self.a)}[live.request_id]
            self.assertEqual((expired.stored_state,expired.state,expired.source,expired.remaining_uses),
                             ("approved","expired","clock",0))
            self.assertEqual(before,(s.audit(),s._grants.audit(),s._queue.decision_events()))

    def test_inventory_native_block_even_if_queue_still_active(self):
        with self.open() as s:
            self.setup_runs(s)
            req=self.review(s,self.a)
            with patch.object(s,"reconcile",side_effect=SimulatedCrash):
                with self.assertRaises(SimulatedCrash):
                    s.ingest(self.a,FixtureTransport.event(
                        self.a,2,"approval_required",approval="command"))
            self.assertEqual(s.tasks()[0].status,"running")
        with self.open() as s:
            before=(s.audit(),s._grants.audit(),s._queue.decision_events())
            result=s.review_inventory(self.a)[0]
            self.assertEqual(result.request_id,req.request_id)
            self.assertEqual((result.stored_state,result.state,result.reason,result.source,result.remaining_uses),
                             ("approved","blocked","native_review_required","native_provider",0))
            self.assertEqual(result.native_blocker,"native_review_required")
            self.assertFalse(result.run_admission_blocked)
            self.assert_offline(result)
            self.assertEqual(before,(s.audit(),s._grants.audit(),s._queue.decision_events()))
            self.assertTrue(s.reconcile(self.a).changed)
            self.assertEqual(s.review_inventory(self.a)[0].source,"native_provider")

    def test_inventory_uncertainty_is_visible_even_with_consumed_receipt(self):
        with self.open() as s:
            self.setup_runs(s)
            req=self.review(s,self.a)
            second=self.review(s,self.a,"second")
            with patch.object(s,"_prepared_result",side_effect=SimulatedCrash):
                with self.assertRaises(SimulatedCrash):
                    self.attempt(s,self.a,req)
        with self.open() as s:
            before=(s.audit(),s._grants.audit(),s._queue.decision_events())
            rows={item.request_id:item for item in s.review_inventory(self.a)}
            self.assertEqual(rows[req.request_id].state,"consumed")
            self.assertTrue(rows[req.request_id].run_admission_blocked)
            self.assertEqual(rows[second.request_id].reason,"uncertain_attempt_requires_review")
            self.assertEqual(rows[second.request_id].source,"admission_journal")
            self.assertEqual(rows[second.request_id].remaining_uses,0)
            self.assertEqual(before,(s.audit(),s._grants.audit(),s._queue.decision_events()))
            s.retire_uncertain("attempt","audit-review",reviewed=True)
            after={item.request_id:item for item in s.review_inventory(self.a)}
            self.assertEqual(after[req.request_id].remaining_uses,0)
            self.assertEqual(after[second.request_id].remaining_uses,1)

    def test_inventory_stale_commit_and_rollback_are_not_available(self):
        with self.open() as s:
            self.setup_runs(s)
            req=self.review(s,self.a)
            self.time-=1
            backwards=s.review_inventory(self.a)[0]
            self.assertEqual((backwards.state,backwards.reason,backwards.remaining_uses),
                             ("unavailable","clock_rollback",0))
            self.time+=1
            (self.a.worktree.path/"note").write_text("changed")
            self.git(self.a.worktree.path,"add","note")
            self.git(self.a.worktree.path,"-c","user.name=Fixture","-c","user.email=fixture@example.invalid","commit","-m","update")
            stale=s.review_inventory(self.a)[0]
            self.assertEqual(stale.request_id,req.request_id)
            self.assertEqual(stale.stored_state,"approved")
            self.assertEqual(stale.reason,"provider_identity_unavailable")
            self.assertEqual(stale.remaining_uses,0)
            self.assert_offline(stale)

    def test_inventory_observed_expiry_blocks_rollback_after_reopen(self):
        with self.open() as s:
            self.setup_runs(s)
            request=self.review(s,self.a)
            self.time += 100
            expired=s.review_inventory(self.a)[0]
            self.assertEqual((expired.state,expired.clock_floor,expired.remaining_uses),
                             ("expired",self.time,0))
        with self.open() as s:
            self.time -= 50
            rollback=s.review_inventory(self.a)[0]
            self.assertEqual((rollback.state,rollback.clock_floor,rollback.remaining_uses),
                             ("expired",self.time+50,0))
            result=self.attempt(s,self.a,request)
            self.assertFalse(result.review_consumed)
            self.assertEqual(result.state,"blocked")
            self.assert_offline(result)


if __name__=="__main__":
    unittest.main()
