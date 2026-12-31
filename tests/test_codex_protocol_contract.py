"""Actual installed generated schema bytes, invented native frames only."""
from dataclasses import replace
from pathlib import Path
import json
import os
import shutil
import subprocess
import tempfile
import unittest

from dawn import codex_protocol_contract as c
from dawn.provider import Binding,ProviderStore,ProviderError,codex_preview
from dawn.workspace import create_worktree

SCHEMA=Path(__file__).resolve().parents[1]/"qa/native-schema-diagnostic/generated-schema"

class SchemaTests(unittest.TestCase):
    def test_exact_actual_schema_inventory(self):
        r=c.inspect_schema(SCHEMA)
        self.assertEqual((r["selected_schema_files"],r["selected_schema_bytes"]),(16,757107))
        self.assertEqual((r["server_request_count"],r["server_notification_count"],r["client_request_count"]),(10,87,110))
        self.assertIn("account/chatgptAuthTokens/refresh",r["unmapped_server_requests"])
        self.assertIn("mcpServer/elicitation/request",r["unmapped_server_requests"])
        self.assertTrue(r["native_notification_timestamp_present_in_schema"])
        self.assertFalse(r["live_ready"]);self.assertFalse(r["authorized"]);self.assertFalse(r["live_session_observed"]);self.assertFalse(r["full_protocol_validated"])
    def test_exact_schema_digest_and_symlink_fail(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d)/"schema";root.mkdir()
            for n in c._SCHEMA_FILES:
                f=root/n;f.parent.mkdir(parents=True,exist_ok=True);f.write_bytes((SCHEMA/n).read_bytes())
            self.assertEqual(c.inspect_schema(root),c.inspect_schema(SCHEMA))
            target=root/"ServerRequest.json";raw=target.read_bytes()
            target.write_bytes(raw[:-1]+bytes([raw[-1]^1]))
            with self.assertRaises(c.ContractHold):c.inspect_schema(root)
            target.unlink();target.symlink_to(SCHEMA/"ServerRequest.json")
            with self.assertRaises(c.ContractHold):c.inspect_schema(root)
    def test_actual_cli_schema_preflight(self):
        p=subprocess.run(["python3","-m","dawn.codex_protocol_contract","--schema-dir",str(SCHEMA)],capture_output=True,check=True,timeout=10)
        self.assertEqual(json.loads(p.stdout),c.inspect_schema(SCHEMA))

class FrameTests(unittest.TestCase):
    def setUp(self):
        self.scratch=tempfile.TemporaryDirectory();self.addCleanup(self.scratch.cleanup)
        self.root=Path(self.scratch.name);repo=self.root/"repo";repo.mkdir()
        git=shutil.which("git",path=os.defpath)
        def run(*args):
            return subprocess.run([git,"-C",str(repo),"-c","core.hooksPath=/dev/null",*args],
              env={"PATH":os.defpath,"LC_ALL":"C","GIT_CONFIG_NOSYSTEM":"1","GIT_CONFIG_GLOBAL":"/dev/null","GIT_ALLOW_PROTOCOL":""},
              check=True,capture_output=True,timeout=10).stdout
        run("init","-b","main");(repo/"note.txt").write_text("fixture\n");run("add","--","note.txt")
        run("-c","user.name=Fixture","-c","user.email=fixture@example.invalid","commit","-m","fixture")
        head=run("rev-parse","HEAD").decode().strip()
        w=create_worktree(repo,self.root/"pool","task",head)
        self.binding=Binding(w,head,"run-1","codex-app-server-preview","thread-1","turn-1")
    def lifecycle(self,method="turn/started",status="inProgress"):
        return {"method":method,"emittedAtMs":1000,"params":{"threadId":"thread-1","turn":{"id":"turn-1","status":status,"items":[]}}}
    def approve(self,method="item/commandExecution/requestApproval",**extra):
        p={"threadId":"thread-1","turnId":"turn-1","itemId":"item-1","startedAtMs":1001}
        p.update(extra)
        return {"id":4,"method":method,"params":p}
    def project(self,frame,seq=1,binding=None):
        raw=frame if isinstance(frame,(bytes,str)) else json.dumps(frame)
        return c.project_selected_frame(SCHEMA,self.binding if binding is None else binding,seq,raw)
    def test_generated_timestamp_bridge_and_native_approval_parks(self):
        start=self.lifecycle()
        with self.assertRaises(ProviderError):codex_preview(self.binding,1,json.dumps(start))
        frame=self.project(start)
        self.assertEqual(json.loads(frame)["kind"],"started")
        app=self.approve(command="echo harmless_fixture_marker",cwd=str(self.binding.worktree.path))
        event=self.project(app,2)
        self.assertNotIn("harmless_fixture_marker",event)
        self.assertEqual(json.loads(event)["approval"],"command")
        with ProviderStore(self.root/"store.sqlite") as store:
            store.register(self.binding);store.ingest(self.binding,frame)
            result=store.ingest(self.binding,event)
            self.assertTrue(result.state.requires_native_review);self.assertTrue(result.state.dry_run)
            self.assertEqual(result.action,"park_and_show_native_approval")
    def test_generated_complete_requires_items_and_matching_turn(self):
        msg=self.lifecycle("turn/completed","completed")
        msg["params"]["turn"]["items"]=[{"type":"agentMessage","id":"item-2","text":"private_fixture_content"}]
        result=self.project(msg)
        self.assertNotIn("private_fixture_content",result);self.assertEqual(json.loads(result)["kind"],"completed")
        for bad in ({"id":"turn-1","status":"completed"},{"id":"turn-2","status":"completed","items":[]},
                    {"id":"turn-1","status":"completed","items":[{"type":"unknown","id":"bad"}]},
                    {"id":"turn-1","status":"completed","items":[1]}):
            msg["params"]["turn"]=bad
            with self.assertRaises(c.ContractHold):self.project(msg)
    def test_required_native_request_shape_and_unknown_methods(self):
        app=self.approve()
        app["params"].pop("startedAtMs")
        with self.assertRaises(c.ContractHold):self.project(app)
        for x in (self.approve(startedAtMs=True),self.approve(cwd="/wrong"),
                  self.approve(method="account/chatgptAuthTokens/refresh"),
                  {"method":"item/started","params":{"threadId":"thread-1"}}):
            with self.assertRaises(c.ContractHold):self.project(x)
    def test_distinct_human_callbacks_and_scope_expansion_never_collapsed(self):
        for fields in ({"kind":"humanCommand","approvalId":"approval-1"},{"kind":"writeStdin","approvalId":"approval-2"},
                       {"kind":"command","approvalId":"subcommand-1"},{"environmentId":"external-env"}):
            with self.assertRaises(c.ContractHold):self.project(self.approve(**fields))
        with self.assertRaises(c.ContractHold):self.project(self.approve(method="item/fileChange/requestApproval",grantRoot="/foreign"))
    def test_permissions_and_user_input_are_native_handoff_only(self):
        r=self.project(self.approve(method="item/permissions/requestApproval",cwd=str(self.binding.worktree.path),permissions={"network":{"enabled":True}}))
        self.assertEqual(json.loads(r)["approval"],"permissions");self.assertNotIn("enabled",r)
        p={"threadId":"thread-1","turnId":"turn-1","itemId":"item-1","isBlocking":True,
           "questions":[{"header":"Question","id":"question-1","question":"fixture question"}]}
        req={"id":5,"method":"item/tool/requestUserInput","params":p}
        r=self.project(req);self.assertNotIn("fixture question",r);self.assertEqual(json.loads(r)["approval"],"user_input")
        p["questions"][0]["isSecret"]=True
        with self.assertRaises(c.ContractHold):self.project(req)
    def test_bad_timestamp_duplicate_nonfinite_wrong_binding(self):
        msg=self.lifecycle();msg["emittedAtMs"]=True
        with self.assertRaises(c.ContractHold):self.project(msg)
        raw=json.dumps(self.lifecycle()).replace('"emittedAtMs": 1000','"emittedAtMs": 1e999')
        with self.assertRaises(c.ContractHold):self.project(raw)
        with self.assertRaises(c.ContractHold):self.project('{"method":"turn/started","method":"turn/completed"}')
        with self.assertRaises(c.ContractHold):self.project(b"x"*65537)
        with self.assertRaises(c.ContractHold):self.project(self.lifecycle(),binding=replace(self.binding,head="0"*40))
