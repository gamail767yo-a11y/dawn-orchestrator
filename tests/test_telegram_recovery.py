"""Only fixture transports and mock independent anchor; no network access."""
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
import json
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from dawn.telegram import Binding, TelegramHTTP
from dawn.telegram_recovery import (AnchorRecord, RecoveryRequired, TelegramRecoveryBoundary,
                                    recovery_scope, _transition)
from test_telegram import (BOT,OWNER,SECRET,FAKE_TOKEN,CHAT,BOT_USER,UID,IDENT,
                           MockBot,fixture_report)


class FixtureAnchor:
    """Models durable CAS across fixture controller instances in memory.

    This does NOT implement independent durable storage. A fault can occur
    before or after the mocked commit. Production must use external authority.
    """
    def __init__(self):
        self.records={}
        self.history=[]
        self.lock=threading.Lock()
        self.fault=None
        self.on_commit=None

    def read(self,scope):
        with self.lock:
            return self.records.get(scope)

    def compare_exchange(self,scope,expected,replacement):
        with self.lock:
            if self.records.get(scope)!=expected:
                return False
            _transition(expected,replacement)
            failure=self.fault(expected,replacement) if self.fault else None
            if failure=="before":
                raise TimeoutError("fixture CAS not committed")
            self.records[scope]=replacement
            self.history.append(replacement)
            if self.on_commit:
                self.on_commit(expected,replacement)
            if failure=="after":
                raise TimeoutError("fixture CAS committed but response lost")
            return True


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.tmp=TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name).resolve()
        self.p=self.new_directory("first")
        self.binding=Binding(BOT,OWNER,OWNER,True)
        self.bot=MockBot()
        self.anchor=FixtureAnchor()
        self.now=1000
        self.report=fixture_report()
        self.fresh=deepcopy(self.report["tasks"][0])
        self.scope=recovery_scope(self.binding)
        self.owner_reviews=[]
        self.t=self.open(initialize=True)
        self.addCleanup(self.safe_close)

    def safe_close(self):
        try: self.t.close()
        except RecoveryRequired: pass

    def new_directory(self,name):
        p=self.root/name
        p.mkdir(mode=0o700)
        return p

    def open(self,*,path=None,**kw):
        return TelegramRecoveryBoundary(path or self.p,self.binding,self.bot,self.anchor,
                webhook_secret=SECRET,clock=lambda:self.now,revalidate=lambda _:deepcopy(self.fresh),
                ttl_seconds=100,**kw)

    def record(self):
        return self.anchor.read(self.scope)

    def send(self):
        return self.t.send_digest(self.report,task_id=IDENT["task_id"])

    def authorize(self,record,path,ref):
        self.owner_reviews.append((record.version,record.phase,path,ref))
        return True  # Mock owner-supervisor evidence, NOT real fencing/approval.

    def recover(self,*,path=None,authorize=None,ref="fixture-owner-recovery"):
        self.p=path or self.new_directory("rotate-"+str(self.record().epoch+1))
        self.t=TelegramRecoveryBoundary.recover(self.p,self.binding,self.bot,self.anchor,
                webhook_secret=SECRET,clock=lambda:self.now,revalidate=lambda _:deepcopy(self.fresh),
                ttl_seconds=100,approval_ref=ref,
                authorize_recovery=self.authorize if authorize is None else authorize)
        return self.t

    def callback_doc(self,index=1,uid=1):
        token=self.bot.sends[-1]["reply_markup"]["inline_keyboard"][index][0]["callback_data"]
        return json.dumps({"update_id":uid,"callback_query":{"id":f"query-{uid}","from":UID,
                "data":token, "message":{"message_id":777,"date":999,"chat":CHAT,
                                          "from":BOT_USER}}}).encode()

    def test_reservation_precedes_mock_bot_and_survives_restart(self):
        def on_send(method,fields):
            if method=="sendMessage":
                rec=self.record()
                self.assertEqual(rec.phase,"prepared")
                self.assertEqual(len(rec.reservations),1)
                self.assertIsNotNone(rec.operation)
            return original(method,fields)
        original=self.bot.call
        self.bot.call=on_send
        result=self.send()
        self.assertEqual(result.status,"sent")
        rec=self.record()
        self.assertEqual(rec.phase,"stable")
        self.assertEqual(len(rec.reservations),1)
        self.assertNotIn(IDENT["run_id"],str(rec))
        self.t.close()
        self.assertIsNone(self.record().holder)
        self.t=self.open()
        self.assertTrue(self.send().duplicate)
        self.assertEqual(len(self.bot.sends),1)
        self.assertEqual(self.record().reservations,rec.reservations)
        self.report["elapsed_wall_seconds"]+=60
        with self.assertRaisesRegex(RecoveryRequired,"different content"): self.send()

    def test_same_inode_restore_locks_and_rotation_keeps_reservations(self):
        db=self.p/"delivery.db"
        before=db.read_bytes()
        ino=db.stat().st_ino
        self.assertEqual(self.send().status,"sent")
        old_token_doc=self.callback_doc()
        self.t.close()
        # Same-inode historical bytes. Frozen transport alone accepts them.
        db.write_bytes(before)
        self.assertEqual(db.stat().st_ino,ino)
        with self.assertRaisesRegex(RecoveryRequired,"checkpoint"):
            self.t=self.open()
        rec=self.record()
        self.assertEqual(rec.phase,"restore_locked")
        self.assertEqual(len(rec.reservations),1)
        self.recover()
        self.assertEqual(self.record().epoch,2)
        self.assertEqual(self.record().reservations,rec.reservations)
        old=self.t.delivery_status(IDENT["run_id"])
        self.assertEqual((old.status,old.duplicate),("uncertain",True))
        self.assertEqual(self.send().status,"uncertain")
        self.assertEqual(len(self.bot.sends),1)
        self.assertIsNone(self.t.handle_webhook(old_token_doc,secret_header=SECRET).intent)
        self.report["run_id"]="new-shift"
        for row in self.report["tasks"]: row["run_id"]="new-shift"
        self.bot.result=dict(self.bot.result,message_id=778)
        self.fresh=deepcopy(self.report["tasks"][0])
        self.assertEqual(self.send().status,"sent")
        self.assertEqual(len(self.bot.sends),2)
        self.assertEqual(len(self.record().reservations),2)

    def test_same_inode_rollback_while_open_detected_before_send(self):
        self.send()
        # Direct mutation mimics an out-of-band restore. Journal has no active
        # writer. SQLite can cache pages on an open connection: force the same
        # actual logical restoration transaction to simulate changed contents.
        with self.t._transport._write():
            self.t._transport._db.execute("DELETE FROM buttons")
            self.t._transport._db.execute("DELETE FROM deliveries")
        self.report["run_id"]="other-run"
        for row in self.report["tasks"]: row["run_id"]="other-run"
        with self.assertRaisesRegex(RecoveryRequired,"rolled back or changed"): self.send()
        self.assertEqual(self.record().phase,"restore_locked")
        self.assertEqual(len(self.bot.sends),1)

    def test_uncertain_remote_result_burns_reservation_without_retry(self):
        self.bot.send_fault=TimeoutError("fixture")
        self.assertEqual(self.send().status,"uncertain")
        self.assertEqual(self.record().phase,"stable")
        self.t.close()
        self.bot.send_fault=None
        self.t=self.open()
        self.assertEqual(self.send().status,"uncertain")
        self.assertEqual(len(self.bot.sends),1)
        self.assertEqual(len(self.record().reservations),1)

    def test_fault_before_prepared_commit_no_dispatch(self):
        self.anchor.fault=lambda old,new:"before" if new.phase=="prepared" else None
        with self.assertRaises(RecoveryRequired): self.send()
        self.assertFalse(self.bot.sends)
        self.assertEqual(self.record().phase,"restore_locked")
        self.assertFalse(self.record().reservations)
        self.anchor.fault=None
        self.recover()
        self.assertEqual(self.send().status,"sent")

    def test_fault_after_prepared_commit_burns_even_before_dispatch(self):
        self.anchor.fault=lambda old,new:"after" if new.phase=="prepared" else None
        with self.assertRaises(RecoveryRequired): self.send()
        self.assertFalse(self.bot.sends)
        rec=self.record()
        self.assertEqual(rec.phase,"prepared")
        self.assertEqual(len(rec.reservations),1)
        self.anchor.fault=None
        self.recover()
        self.assertEqual(self.send().status,"uncertain")
        self.assertFalse(self.bot.sends)

    def test_crash_between_mock_send_and_anchor_commit(self):
        self.anchor.fault=lambda old,new:"before" if old and old.phase=="prepared" and new.phase=="stable" else None
        with self.assertRaises(RecoveryRequired): self.send()
        self.assertEqual(len(self.bot.sends),1)
        rec=self.record()
        self.assertEqual(rec.phase,"restore_locked")
        self.assertEqual(len(rec.reservations),1)
        self.anchor.fault=None
        self.recover()
        self.assertEqual(self.send().status,"uncertain")
        self.assertEqual(len(self.bot.sends),1)

    def test_ambiguous_final_anchor_commit_requires_recovery_no_duplicate(self):
        self.anchor.fault=lambda old,new:"after" if old and old.phase=="prepared" and new.phase=="stable" else None
        with self.assertRaises(RecoveryRequired): self.send()
        self.assertEqual(len(self.bot.sends),1)
        self.assertEqual(self.record().phase,"stable")
        self.assertIsNotNone(self.record().holder)
        self.anchor.fault=None
        with self.assertRaisesRegex(RecoveryRequired,"held"): self.open()
        self.recover()
        self.assertTrue(self.send().duplicate)
        self.assertEqual(len(self.bot.sends),1)

    def test_interrupted_mock_transport_uncertain_burn_and_rotate(self):
        self.bot.send_fault=KeyboardInterrupt()
        with self.assertRaises(KeyboardInterrupt): self.send()
        self.bot.send_fault=None
        self.assertEqual(self.record().phase,"restore_locked")
        self.recover()
        self.assertEqual(self.send().status,"uncertain")
        self.assertEqual(len(self.bot.sends),1)

    def test_recovery_requires_fresh_dir_owner_and_current_fence(self):
        self.send()
        old=self.t
        with self.assertRaisesRegex(RecoveryRequired,"pristine"):
            self.recover(path=self.p)
        p=self.new_directory("not-approved")
        self.p=p
        with self.assertRaisesRegex(RecoveryRequired,"not authorized"):
            self.recover(path=p,authorize=lambda *_:False)
        self.assertEqual(self.record().epoch,1)
        # Only fixture authorization attest; deployment MUST prove old process
        # terminated/fenced. An unclosed old fixture handle demonstrates stale
        # methods fail after epoch CAS, not a claim of real network fencing.
        self.recover(path=p)
        with self.assertRaisesRegex(RecoveryRequired,"not current"):
            old.send_digest(self.report,task_id=IDENT["task_id"])
        with self.assertRaises(RecoveryRequired): old.close()
        self.assertEqual(self.record().epoch,2)
        self.assertEqual(self.send().status,"uncertain")

    def test_concurrent_controller_and_concurrent_same_run(self):
        another=self.new_directory("another")
        with self.assertRaisesRegex(RecoveryRequired,"cannot be reset"):
            self.open(path=another,initialize=True)
        with self.assertRaisesRegex(RecoveryRequired,"held"):
            self.open()
        with ThreadPoolExecutor(max_workers=4) as pool:
            results=list(pool.map(lambda _:self.send(),range(4)))
        self.assertEqual(len(self.bot.sends),1)
        self.assertEqual(sum(not r.duplicate for r in results),1)
        self.assertEqual(len(self.record().reservations),1)

    def test_concurrent_initialization_only_one_anchor_holder(self):
        binding=Binding(BOT+1,OWNER,OWNER,True)
        bot=MockBot()
        bot.bot_id=BOT+1
        dirs=[self.new_directory("race-"+str(i)) for i in range(2)]
        def initialize(path):
            try:
                return TelegramRecoveryBoundary(path,binding,bot,self.anchor,
                     webhook_secret=SECRET,clock=lambda:self.now,initialize=True)
            except RecoveryRequired:
                return None
        with ThreadPoolExecutor(max_workers=2) as pool:
            results=list(pool.map(initialize,dirs))
        winners=[r for r in results if r is not None]
        self.assertEqual(len(winners),1)
        self.assertIsNotNone(self.anchor.read(recovery_scope(binding)).holder)
        winners[0].close()
        self.assertFalse(bot.sends)

    def test_cas_window_journal_change_can_never_release_old_callback(self):
        self.send()
        doc=self.callback_doc()
        self.assertIsNotNone(self.t.handle_webhook(doc,secret_header=SECRET).intent)
        def restore(old,new):
            if new.phase=="prepared":
                # An unauthorized logical restore injected between checkpoint
                # and prepared CAS. Real deployments must exclude all such
                # active writers; second snapshot detects this fixture window.
                with self.t._transport._write():
                    self.t._transport._db.execute("DELETE FROM callbacks")
                    self.t._transport._db.execute("UPDATE deliveries SET selected_action=NULL")
        self.anchor.on_commit=restore
        with self.assertRaisesRegex(RecoveryRequired,"changed during admission"):
            self.t.handle_webhook(doc,secret_header=SECRET)
        self.assertEqual(self.record().phase,"restore_locked")
        self.assertEqual(len(self.bot.acks),1)

    def test_callback_final_commit_loss_no_intent_released(self):
        self.send()
        doc=self.callback_doc()
        self.anchor.fault=lambda old,new:"before" if old and old.phase=="prepared" and new.phase=="stable" else None
        with self.assertRaises(RecoveryRequired):
            self.t.handle_webhook(doc,secret_header=SECRET)
        self.assertEqual(self.record().phase,"restore_locked")
        self.anchor.fault=None
        self.recover()
        self.assertIsNone(self.t.handle_webhook(doc,secret_header=SECRET).intent)
        self.assertEqual(len(self.bot.sends),1)

    def test_callback_once_and_restore_rejected_old_token(self):
        self.send()
        doc=self.callback_doc()
        before=(self.p/"delivery.db").read_bytes()
        r=self.t.handle_webhook(doc,secret_header=SECRET)
        self.assertIsNotNone(r.intent)
        self.assertFalse(r.executed)
        self.t.close()
        (self.p/"delivery.db").write_bytes(before)
        with self.assertRaises(RecoveryRequired): self.t=self.open()
        self.recover()
        result=self.t.handle_webhook(doc,secret_header=SECRET)
        self.assertIsNone(result.intent)
        self.assertEqual(result.status,"rejected")

    def test_forged_webhook_no_anchor_changes_and_clock_floor_preserved(self):
        self.send()
        old=self.record()
        result=self.t.handle_webhook(self.callback_doc(),secret_header="z"*32)
        self.assertEqual(result.status,"denied")
        self.assertEqual(old,self.record())
        self.now=1100
        self.assertIsNone(self.t.handle_webhook(self.callback_doc(),secret_header=SECRET).intent)
        self.assertEqual(self.record().clock_floor,1100)
        self.now=1050
        with self.assertRaisesRegex(RecoveryRequired,"clock"):
            self.t.delivery_status(IDENT["run_id"])
        self.assertEqual(self.record().phase,"restore_locked")
        p=self.new_directory("clock-recovery")
        with self.assertRaisesRegex(RecoveryRequired,"clock"): self.recover(path=p)
        self.now=1101
        self.recover(path=p)
        self.assertEqual(self.record().clock_floor,1101)

    def test_report_snapshot_not_mutated_by_anchor_observer(self):
        old_run=self.report["run_id"]
        def mutate(old,new):
            if new.phase=="prepared":
                self.report["run_id"]="changed-after-reservation"
                for row in self.report["tasks"]: row["run_id"]="changed-after-reservation"
        self.anchor.on_commit=mutate
        self.assertEqual(self.send().status,"sent")
        self.assertIsNotNone(self.t.delivery_status(old_run))
        self.assertIsNone(self.t.delivery_status("changed-after-reservation"))

    def test_missing_anchor_does_not_bootstrap_existing_journal(self):
        self.send()
        self.t.close()
        self.anchor=FixtureAnchor()
        with self.assertRaisesRegex(RecoveryRequired,"missing"):
            self.open()
        with self.assertRaisesRegex(RecoveryRequired,"pristine"):
            self.open(initialize=True)

    def test_invalid_external_anchor_denied(self):
        self.t.close()
        rec=self.record()
        self.anchor.records[self.scope]=replace(rec,version=True)
        with self.assertRaisesRegex(RecoveryRequired,"unavailable or invalid"): self.open()

    def test_default_http_cannot_activate_under_boundary(self):
        self.t.close()
        fresh_binding=Binding(BOT+1,OWNER,OWNER,True)
        with patch("http.client.HTTPSConnection") as constructor:
            api=TelegramHTTP(str(BOT+1)+":"+"x"*32)
            boundary=TelegramRecoveryBoundary(self.new_directory("no-network"),fresh_binding,api,self.anchor,
                    webhook_secret=SECRET,clock=lambda:self.now,initialize=True)
            with self.assertRaisesRegex(Exception,"preflight not confirmed"):
                boundary.send_digest(self.report,task_id=IDENT["task_id"])
            boundary.close()
            constructor.assert_not_called()


if __name__=="__main__":
    unittest.main()
