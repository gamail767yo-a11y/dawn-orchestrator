"""Offline API/transport tests; all network calls use explicit doubles."""
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
import json
import sqlite3
import unittest
from unittest.mock import patch, Mock

from dawn.telegram import Binding, TelegramHTTP, TelegramTransport, TelegramError

BOT = 1234
OWNER = 9876
SECRET = "fixture_webhook_secret_" + "x"*32
FAKE_TOKEN = str(BOT)+":"+"x"*32
UID = {"id":OWNER,"is_bot":False}
BOT_USER = {"id":BOT,"is_bot":True}
CHAT = {"id":OWNER,"type":"private"}
IDENT = {"run_id":"night-fixture", "task_id":"feature","worktree_id":"wt/feature","commit":"a"*40,
         "base_commit":"b"*40}


def fixture_report(*, strict=True):
    row = {**IDENT,"simulated":False,"status":"verified","verification_level":"independent_record",
           "acceptance_plan_sha256":"c"*64,"receipt_inventory_id":"d"*64,
           "acceptance_criteria":[{"name":"unit"}],
           "checks":{"unit":{"verification_level":"independent_record","sha256":"e"*64,
                            "receipt_sequence":1,"outcome":"passed",
                            "attempt_history":{"stability":"stable"}}}}
    blocker = {"run_id":IDENT["run_id"],"task_id":"blocker","simulated":False,
               "status":"blocked","problems":["SENSITIVE UNTRUSTED LOG"]}
    return {"run_id":IDENT["run_id"],"simulated":False,
            "verification_mode":"independent_records" if strict else "legacy_manifest",
            "independently_verified":1,"requested":2,"counts":{"verified":1,"blocked":1,"failed":0,"unverified":0},
            "tasks":[row,blocker],"changes":{"count":12,"paths":["private/file"]},
            "elapsed_wall_seconds":27000,
            "cost":{"status":"measured","usd":1.25,"source":"PRIVATE SOURCE TOKEN"}}


class MockBot:
    bot_id = BOT

    def __init__(self):
        self.calls=[]
        self.send_fault=None
        self.chat=CHAT
        self.bot=BOT_USER
        self.result={"message_id":777,"chat":CHAT,"from":BOT_USER}
        self.ack_fault=False

    def call(self,method,fields):
        self.calls.append((method,deepcopy(fields)))
        if method=="getMe": return self.bot
        if method=="getChat": return self.chat
        if method=="sendMessage":
            if self.send_fault: raise self.send_fault
            return self.result
        if method=="answerCallbackQuery":
            if self.ack_fault: raise TimeoutError()
            return True
        raise AssertionError("unexpected network method")

    @property
    def sends(self):
        return [p for m,p in self.calls if m=="sendMessage"]

    @property
    def acks(self):
        return [p for m,p in self.calls if m=="answerCallbackQuery"]


class TelegramTests(unittest.TestCase):
    def setUp(self):
        self.temp=TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory=Path(self.temp.name).resolve()
        self.now=1000
        self.bot=MockBot()
        self.report=fixture_report()
        self.fresh=deepcopy(self.report["tasks"][0])
        self.revalidations=[]
        self.binding=Binding(BOT,OWNER,OWNER,True)
        self.t=self.open(initialize=True)
        self.addCleanup(lambda: self.t.close())

    def revalidate(self,target):
        self.revalidations.append(target)
        return deepcopy(self.fresh)

    def open(self,**kw):
        opts={"webhook_secret":SECRET, "clock":lambda:self.now,
              "revalidate":self.revalidate, "ttl_seconds":100}
        opts.update(kw)
        return TelegramTransport(self.directory,self.binding,self.bot,**opts)

    def send(self):
        return self.t.send_digest(self.report,task_id=IDENT["task_id"])

    def button(self,i):
        return self.bot.sends[-1]["reply_markup"]["inline_keyboard"][i][0]["callback_data"]

    def update(self,token,*,uid=1,qid="query-one"):
        return {"update_id":uid,"callback_query":{
            "id":qid,"from":deepcopy(UID),"data":token,
            "message":{"message_id":777,"date":999,"chat":deepcopy(CHAT),"from":deepcopy(BOT_USER)}
        }}

    def callback(self,token=None,*,doc=None,secret=SECRET,uid=1,qid="query-one"):
        return self.t.handle_webhook(json.dumps(doc if doc is not None else
            self.update(token,uid=uid,qid=qid)).encode(),secret_header=secret)

    def reopen(self,**kw):
        self.t.close()
        self.t=self.open(**kw)

    def test_opt_in_preflight_digest_and_exact_duplicates(self):
        self.assertEqual(self.bot.calls,[])
        self.assertEqual(self.send().status,"sent")
        payload=self.bot.sends[0]
        self.assertEqual(payload["chat_id"],OWNER)
        self.assertTrue(payload["protect_content"])
        self.assertNotIn("parse_mode",payload)
        self.assertNotIn("allow_paid_broadcast",payload)
        self.assertIn("1/2",payload["text"])
        self.assertIn("12",payload["text"])
        self.assertIn("$1.25",payload["text"])
        self.assertIn("7ч 30м",payload["text"])
        for sensitive in ("SENSITIVE","PRIVATE SOURCE","private/file",FAKE_TOKEN):
            self.assertNotIn(sensitive,str(payload))
        self.assertEqual(len(payload["reply_markup"]["inline_keyboard"]),3)
        self.assertTrue(all(1<=len(self.button(i).encode())<=64 for i in range(3)))
        self.assertTrue(self.send().duplicate)
        self.reopen()
        receipt=self.send()
        self.assertEqual((receipt.status,receipt.message_id,receipt.duplicate),("sent",777,True))
        self.assertEqual(len(self.bot.sends),1)
        self.report["elapsed_wall_seconds"]+=86400
        with self.assertRaisesRegex(TelegramError,"different content"):
            self.send()

    def test_raw_ids_never_leave_host_but_exact_callback_target_revalidated(self):
        run_id="123456789:fakecredential_"+"Z"*32
        task_id="/Users/example/.aws/credentials"
        other_id="/private/etc/secret"
        self.report["run_id"]=run_id
        self.report["tasks"][0].update(run_id=run_id,task_id=task_id)
        self.report["tasks"][1].update(run_id=run_id,task_id=other_id)
        self.fresh=deepcopy(self.report["tasks"][0])
        self.assertEqual(self.t.send_digest(self.report,task_id=task_id).status,"sent")
        text=self.bot.sends[-1]["text"]
        for raw in (run_id,task_id,other_id,"credentials","fakecredential","/private/etc",
                    self.report["tasks"][0]["worktree_id"],self.report["tasks"][0]["commit"]):
            self.assertNotIn(raw,text)
        self.assertRegex(text,r"Смена: run-[a-f0-9]{20}")
        self.assertRegex(text,r"Требуют внимания: task-[a-f0-9]{20}")
        self.assertRegex(text,r"Решение для задачи: task-[a-f0-9]{20}")
        first=self.callback(self.button(0))
        self.assertEqual(first.intent["run_id"],run_id)
        self.assertEqual(first.intent["task_id"],task_id)
        self.assertEqual(self.revalidations[0]["task_id"],task_id)
        self.assertTrue(self.t.send_digest(self.report,task_id=task_id).duplicate)

    def test_strict_count_requires_verified_plan_inventory_and_checks(self):
        row=self.report["tasks"][0]
        for field in ("acceptance_plan_sha256","receipt_inventory_id","checks",
                      "acceptance_criteria","base_commit","commit","worktree_id"):
            with self.subTest(field=field):
                saved=row.pop(field)
                with self.assertRaisesRegex(TelegramError,"independent verification counter"):
                    self.send()
                row[field]=saved
        self.assertFalse(self.bot.sends)
        row["checks"]["unit"]["attempt_history"]["stability"]="needs_recheck"
        with self.assertRaisesRegex(TelegramError,"independent verification counter"):
            self.send()
        self.report["independently_verified"]=0
        self.assertEqual(self.send().status,"sent")
        self.assertIn("Независимо подтверждено: 0/2",self.bot.sends[0]["text"])
        self.assertIn("Без строгой аттестации среди отмеченных проверенными: 1",self.bot.sends[0]["text"])
        self.assertIn("Без подтверждения: 1",self.bot.sends[0]["text"])
        self.assertRegex(self.bot.sends[0]["text"],r"Требуют внимания: task-[a-f0-9]{20}, task-[a-f0-9]{20}")
        self.assertEqual(len(self.bot.sends[0]["reply_markup"]["inline_keyboard"]),2)

    def test_preflight_wrong_bot_or_private_chat(self):
        for bad in ({"id":OWNER,"type":"group"},{"id":OWNER+1,"type":"private"}):
            self.bot.chat=bad
            with self.assertRaises(TelegramError): self.send()
        self.bot.chat=CHAT
        self.bot.bot={"id":BOT+1,"is_bot":True}
        with self.assertRaises(TelegramError): self.send()
        self.assertFalse(self.bot.sends)
        self.bot.bot=BOT_USER
        self.assertEqual(self.send().status,"sent")

    def test_simulated_unknown_and_invalid_report(self):
        self.report["simulated"]=True
        with self.assertRaises(TelegramError): self.send()
        self.report["simulated"]=False
        self.report["counts"]["verified"]=0
        with self.assertRaises(TelegramError): self.send()
        self.report["counts"]["verified"]=1
        self.report["cost"]={"status":"unknown","usd":0}
        self.assertEqual(self.send().status,"sent")
        self.assertIn("Расходы: неизвестны",self.bot.sends[0]["text"])

    def test_timeout_no_retry_and_no_buttons_after_ambiguity(self):
        self.bot.send_fault=TimeoutError("sensitive upstream URL")
        self.assertEqual(self.send().status,"uncertain")
        token=self.button(0)
        self.bot.send_fault=None
        self.reopen()
        result=self.send()
        self.assertTrue(result.duplicate)
        self.assertEqual(result.status,"uncertain")
        self.assertEqual(len(self.bot.sends),1)
        self.assertIsNone(self.callback(token).intent)

    def test_crash_after_request_before_receipt_commit(self):
        self.bot.send_fault=KeyboardInterrupt()
        with self.assertRaises(KeyboardInterrupt): self.send()
        self.bot.send_fault=None
        self.reopen()
        self.assertEqual(self.send().status,"uncertain")
        self.assertEqual(len(self.bot.sends),1)

    def test_crash_during_callback_revalidation_stays_uncertain(self):
        self.send()
        token=self.button(1)
        def interrupted(_):
            raise KeyboardInterrupt()
        self.reopen(revalidate=interrupted)
        with self.assertRaises(KeyboardInterrupt):
            self.callback(token)
        self.reopen()
        self.assertEqual(self.t.review_status(IDENT["run_id"])["status"],"uncertain")
        self.assertIsNone(self.callback(token).intent)
        self.assertEqual(self.t.delivery_status(IDENT["run_id"]).status,"sent")

    def test_independent_verification_count_must_match(self):
        self.report["independently_verified"]=2
        with self.assertRaises(TelegramError): self.send()
        self.assertFalse(self.bot.sends)

    def test_response_mismatch_not_confirmed(self):
        self.bot.result={"message_id":777,"chat":{"id":999,"type":"private"},"from":BOT_USER}
        self.assertEqual(self.send().status,"uncertain")
        self.assertEqual(self.send().status,"uncertain")
        self.assertEqual(len(self.bot.sends),1)

    def test_foreign_forged_inline_or_inaccessible_callback(self):
        self.send()
        token=self.button(0)
        self.assertEqual(self.callback(token,secret="x"*32).status,"denied")
        for change in ("from","chat","bot","mid","inaccessible","inline","game","bool"):
            with self.subTest(change=change):
                d=self.update(token);q=d["callback_query"];msg=q["message"]
                if change=="from": q["from"]["id"]+=1
                elif change=="chat": msg["chat"]["type"]="group"
                elif change=="bot": msg["from"]["id"]+=1
                elif change=="mid": msg["message_id"]+=1
                elif change=="inaccessible": msg["date"]=0
                elif change=="inline": q["inline_message_id"]="abc"
                elif change=="game": q["game_short_name"]="game"
                elif change=="bool": q["from"]["id"]=True
                self.assertIsNone(self.callback(doc=d).intent)
        self.assertEqual(self.revalidations,[])
        # Wrong-owner/chat/bot/inaccessible requests never send an ack; wrong
        # message id from authenticated owner gets only a generic no-effect ack.
        self.assertEqual(len(self.bot.acks),1)
        final=self.callback(token)
        self.assertEqual(final.status,"intent")
        self.assertEqual(final.intent["action"],"merge")
        self.assertTrue(final.acknowledged)
        self.assertFalse(final.executed)
        self.assertFalse(final.intent["executed"])
        self.assertEqual(final.intent["authorization"],"intent_only")
        self.assertTrue(final.intent["confirmation_required"])

    def test_replay_consumes_entire_choice_survives_restart(self):
        self.send()
        merge,revise,discard=[self.button(i) for i in range(3)]
        result=self.callback(revise)
        self.assertEqual(result.intent["action"],"revise")
        self.reopen()
        for i,token in enumerate((revise,merge,discard)):
            self.assertIsNone(self.callback(token,uid=10+i,qid=f"query-{i}").intent)
        self.assertEqual(len(self.revalidations),1)
        audit=self.t.review_status(IDENT["run_id"])
        self.assertEqual((audit["status"],audit["action"],audit["authorization"]),("intent","revise","audit_only"))
        self.assertNotIn("dt1:",str(audit))

    def test_update_and_query_replay_across_two_sent_runs(self):
        self.send()
        self.assertIsNotNone(self.callback(self.button(1)).intent)
        self.report["run_id"]="night-two"
        for row in self.report["tasks"]: row["run_id"]="night-two"
        self.fresh=deepcopy(self.report["tasks"][0])
        self.bot.result=dict(self.bot.result,message_id=778)
        self.send()
        token=self.button(1)
        d=self.update(token);d["callback_query"]["message"]["message_id"]=778
        self.assertEqual(self.callback(doc=d).status,"replay")
        d["update_id"]=9
        self.assertEqual(self.callback(doc=d).status,"replay")
        d["callback_query"]["id"]="new-query"
        self.assertIsNotNone(self.callback(doc=d).intent)

    def test_expiry_irreversible_observed_and_restart(self):
        self.send()
        token=self.button(1)
        self.now=1100
        self.assertIsNone(self.callback(token).intent)
        self.now=1090
        self.reopen()
        self.assertEqual(self.callback(token).status,"clock_error")
        self.now=1101
        self.assertIsNone(self.callback(token).intent)
        self.assertFalse(self.revalidations)

    def test_stale_head_or_new_acceptance_inventory_fails_closed(self):
        self.send()
        self.fresh["receipt_inventory_id"]="f"*64
        token=self.button(0)
        self.assertEqual(self.callback(token).status,"stale")
        self.fresh=deepcopy(self.report["tasks"][0])
        self.assertIsNone(self.callback(token).intent)

    def test_stale_head_for_non_merge_and_ack_failure_never_undoes_intent(self):
        self.send()
        self.fresh["commit"]="f"*40
        self.assertEqual(self.callback(self.button(1)).status,"stale")
        self.assertIsNone(self.callback(self.button(2)).intent)
        # Separate run required to see ack failure semantics.
        self.report["run_id"]="night-two"
        for row in self.report["tasks"]: row["run_id"]="night-two"
        self.fresh=deepcopy(self.report["tasks"][0])
        self.bot.result=dict(self.bot.result,message_id=778)
        self.send()
        self.bot.ack_fault=True
        d=self.update(self.button(1),uid=8,qid="new-query")
        d["callback_query"]["message"]["message_id"]=778
        result=self.callback(doc=d)
        self.assertEqual(result.status,"intent")
        self.assertFalse(result.acknowledged)
        self.assertIsNotNone(result.intent)
        self.assertIsNone(self.callback(doc=d).intent)

    def test_legacy_no_merge_and_without_revalidator_no_buttons(self):
        self.report["verification_mode"]="legacy_manifest"
        self.send()
        self.assertEqual(len(self.bot.sends[0]["reply_markup"]["inline_keyboard"]),2)
        self.report["run_id"]="no-revalidator"
        for row in self.report["tasks"]: row["run_id"]="no-revalidator"
        self.bot.result=dict(self.bot.result,message_id=778)
        self.reopen(revalidate=None)
        self.send()
        self.assertNotIn("reply_markup",self.bot.sends[-1])

    def test_malformed_and_oversized_body_ignored(self):
        self.send()
        for body in (b"x"*300000,b'{"update_id":1,"update_id":2}',
                     b'{"a":NaN}',b'\xff'):
            self.assertEqual(self.t.handle_webhook(body,secret_header=SECRET).status,"denied")
        self.assertFalse(self.bot.acks)
        self.assertFalse(self.revalidations)

    def test_missing_history_or_binding_mismatch_never_reinitializes(self):
        self.send()
        self.t.close()
        different=Binding(BOT,OWNER+1,OWNER+1,True)
        with self.assertRaises(TelegramError):
            TelegramTransport(self.directory,different,self.bot,webhook_secret=SECRET)
        with self.assertRaises(TelegramError): self.open(initialize=True)
        p=self.directory/"delivery.db"
        p.rename(p.with_suffix(".backup"))
        with self.assertRaises(OSError): self.open()
        with self.assertRaises(TelegramError): self.open(initialize=True)

    def test_reentrant_authority_lock_and_tampering(self):
        with self.assertRaises(BlockingIOError): self.open()
        self.send()
        self.t.close()
        with sqlite3.connect(self.directory/"delivery.db") as db:
            db.execute("CREATE TABLE altered(value TEXT)")
        with self.assertRaises(TelegramError): self.open()

    def test_disabled_binding(self):
        with self.assertRaises(TelegramError):
            TelegramTransport(self.directory,Binding(BOT,OWNER,OWNER),self.bot,webhook_secret=SECRET)


class HTTPTests(unittest.TestCase):
    @patch("http.client.HTTPSConnection")
    def test_live_default_is_disabled_before_any_network(self, constructor):
        api=TelegramHTTP(FAKE_TOKEN)
        with self.assertRaisesRegex(TelegramError,"live Telegram disabled"):
            api.call("sendMessage",{"chat_id":OWNER,"text":"fixture"})
        with self.assertRaisesRegex(TelegramError,"live Telegram disabled"):
            api.call("getMe",{})
        constructor.assert_not_called()

    @patch("http.client.HTTPSConnection")
    def test_default_transport_entry_cannot_prepare_or_send(self, constructor):
        with TemporaryDirectory() as directory:
            api=TelegramHTTP(FAKE_TOKEN)
            with TelegramTransport(Path(directory).resolve(),Binding(BOT,OWNER,OWNER,True),
                                   api,webhook_secret=SECRET,initialize=True) as transport:
                with self.assertRaisesRegex(TelegramError,"preflight not confirmed"):
                    transport.send_digest(fixture_report(),task_id=IDENT["task_id"])
                self.assertIsNone(transport.delivery_status(IDENT["run_id"]))
        constructor.assert_not_called()

    def test_fixed_tls_host_post_no_redirect_or_secret_echo(self):
        constructor=Mock()
        connection=constructor.return_value
        response=connection.getresponse.return_value
        response.status=200
        response.read.return_value=b'{"ok":true,"result":true}'
        api=TelegramHTTP(FAKE_TOKEN,fixture_connection=constructor)
        self.assertTrue(api.call("answerCallbackQuery",{"callback_query_id":"fixture"}))
        self.assertEqual(constructor.call_args.args,("api.telegram.org",443))
        self.assertIsNotNone(constructor.call_args.kwargs["context"])
        self.assertEqual(connection.request.call_args.args[:2],
                         ("POST",f"/bot{FAKE_TOKEN}/answerCallbackQuery"))
        response.status=302
        with self.assertRaises(TelegramError) as ctx:
            api.call("getMe",{})
        self.assertNotIn(FAKE_TOKEN,str(ctx.exception))
        connection.request.side_effect=OSError("token "+FAKE_TOKEN)
        with self.assertRaises(TelegramError) as ctx:
            api.call("getMe",{})
        self.assertNotIn(FAKE_TOKEN,str(ctx.exception))
        self.assertEqual(constructor.call_count,3)


if __name__=="__main__":
    unittest.main()
