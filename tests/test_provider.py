"""No live provider or credentials are used; repositories are temporary fixtures."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import json
from pathlib import Path
import os
import shutil
import sqlite3
import subprocess
import tempfile
import unittest

from dawn.provider import (Binding, FixtureTransport, ProviderError, ProviderStore,
                           codex_preview, readiness)
from dawn.workspace import create_worktree


@unittest.skipUnless(shutil.which("git", path=os.defpath), "system git required")
class ProviderTests(unittest.TestCase):
    def setUp(self):
        self.scratch = tempfile.TemporaryDirectory()
        self.addCleanup(self.scratch.cleanup)
        self.root = Path(self.scratch.name).resolve()
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.git(self.repo, "init", "-b", "main")
        (self.repo / "file.txt").write_text("fixture\n")
        self.git(self.repo, "add", "--", "file.txt")
        self.commit(self.repo)
        self.base = self.git(self.repo, "rev-parse", "HEAD").strip().decode()
        self.handle = create_worktree(self.repo, self.root / "pool", "task", self.base)
        self.binding = Binding(self.handle, self.base, "run-1", "fixture", "thread-1", "turn-1")
        self.db = self.root / "provider.sqlite"

    @staticmethod
    def git(path, *args):
        return subprocess.run([shutil.which("git", path=os.defpath), "-C", str(path),
                               "-c", f"core.hooksPath={os.devnull}", *args], check=True,
                              env={"PATH": os.defpath, "LC_ALL": "C", "GIT_CONFIG_NOSYSTEM": "1",
                                   "GIT_CONFIG_GLOBAL": os.devnull, "GIT_ALLOW_PROTOCOL": ""},
                              capture_output=True).stdout

    def commit(self, path):
        self.git(path, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                 "commit", "-m", "fixture")

    def frame(self, seq, kind, **kw):
        return FixtureTransport.event(self.binding, seq, kind, **kw)

    def test_readiness_exact_head_only_and_no_live_mode(self):
        self.assertTrue(readiness(self.handle, self.base).dry_run_ready)
        self.assertFalse(readiness(self.handle, self.base).live_ready)
        self.assertFalse(readiness(self.handle, self.base, live=True).dry_run_ready)
        self.assertFalse(readiness(self.handle, self.base, "custom").dry_run_ready)
        self.assertFalse(readiness(self.handle, "0" * len(self.base)).dry_run_ready)
        self.assertFalse(readiness(replace(self.handle, path=self.repo), self.base).dry_run_ready)
        self.assertFalse(readiness(None, self.base).dry_run_ready)

    def test_actual_ingress_completion_is_not_verified_success(self):
        with ProviderStore(self.db) as store:
            self.assertEqual(store.register(self.binding).status, "registered")
            self.assertEqual(store.ingest(self.binding, self.frame(1, "started")).state.status, "running")
            self.assertEqual(store.ingest(self.binding, self.frame(2, "progress")).state.last_seq, 2)
            r = store.ingest(self.binding, self.frame(3, "completed"))
            self.assertEqual(r.state.status, "provider_reported_complete")
            self.assertEqual(r.action, "verify_independent_evidence")
            self.assertFalse(r.state.requires_native_review)
            with self.assertRaises(ProviderError):
                store.ingest(self.binding, self.frame(4, "progress"))

    def test_dedup_persists_across_restart_and_replays_do_not_roll_back_state(self):
        f1 = self.frame(1, "started")
        f2 = self.frame(2, "progress")
        with ProviderStore(self.db) as store:
            store.register(self.binding)
            store.ingest(self.binding, f1)
            store.ingest(self.binding, f2)
        with ProviderStore(self.db) as store:
            self.assertEqual(store.register(self.binding).last_seq, 2)
            duplicate = store.ingest(self.binding, f1)
            self.assertTrue(duplicate.duplicate)
            self.assertEqual(duplicate.action, "no_action")
            self.assertEqual(duplicate.state.last_seq, 2)
            self.assertTrue(store.ingest(self.binding, f2).duplicate)
            for bad in (
                self.frame(2, "progress", event_id="new-id"),
                self.frame(3, "completed", event_id="fixture-2"),
                self.frame(4, "completed"),
            ):
                with self.subTest(bad=bad), self.assertRaises(ProviderError):
                    store.ingest(self.binding, bad)
            self.assertEqual(store.state(self.binding.run_id).last_seq, 2)
            self.assertEqual(store.ingest(self.binding, self.frame(3, "completed")).state.last_seq, 3)

    def test_approval_park_is_persistent_and_cannot_be_advanced_by_agent(self):
        f1 = self.frame(1, "started")
        f2 = self.frame(2, "approval_required", approval="command")
        with ProviderStore(self.db) as store:
            store.register(self.binding)
            store.ingest(self.binding, f1)
            decision = store.ingest(self.binding, f2)
            self.assertEqual(decision.action, "park_and_show_native_approval")
            self.assertTrue(decision.state.requires_native_review)
        with ProviderStore(self.db) as store:
            self.assertTrue(store.state(self.binding.run_id).requires_native_review)
            duplicate = store.ingest(self.binding, f2)
            self.assertTrue(duplicate.duplicate)
            self.assertEqual(duplicate.action, "no_action")
            for bad in (self.frame(3, "completed"), self.frame(3, "started"),
                        self.frame(3, "progress"), f2.replace("command", "permissions")):
                with self.subTest(bad=bad), self.assertRaises(ProviderError):
                    store.ingest(self.binding, bad)
            self.assertEqual(store.state(self.binding.run_id).approval, "command")

    def test_malformed_and_foreign_frames_leave_state_unchanged(self):
        good = self.frame(1, "started")
        obj = json.loads(good)
        modifications = [
            {"version": True}, {"seq": True}, {"seq": 0}, {"kind": "approve_everything"},
            {"provider": "codex-app-server-preview"}, {"worktree": str(self.repo)},
            {"head": "0" * len(self.base)}, {"task_id": "other"}, {"run_id": "other"},
            {"turn_id": "another-turn"}, {"thread_id": "another-thread"},
            {"event_id": "bad/identifier"}, {"kind": ["started"]}, {"raw": "a secret log"},
            {"kind": "approval_required", "approval": "approve-all"},
        ]
        frames = [json.dumps({**obj, **change}) for change in modifications]
        frames += ["{}","{", "[]", "null", b"\xff", "x" * (65537),
                   good.replace('"version":1', '"version":1,"version":1'),
                   good.replace('"version":1', '"version":NaN')]
        with ProviderStore(self.db) as store:
            with self.assertRaises(ProviderError):
                store.ingest(self.binding, good)  # unregistered
            store.register(self.binding)
            for frame in frames:
                with self.subTest(frame=str(frame)[:100]), self.assertRaises(ProviderError):
                    store.ingest(self.binding, frame)
                self.assertEqual(store.state(self.binding.run_id).last_seq, 0)
            store.ingest(self.binding, good)
            self.assertEqual(store.state(self.binding.run_id).last_seq, 1)

    def test_stale_head_rejected_before_accepting_new_or_replayed_event(self):
        f1 = self.frame(1, "started")
        with ProviderStore(self.db) as store:
            store.register(self.binding)
            store.ingest(self.binding, f1)
            (self.handle.path / "file.txt").write_text("changed commit")
            self.git(self.handle.path, "add", "file.txt")
            self.commit(self.handle.path)
            for bad in (self.frame(2, "completed"), f1):
                with self.assertRaisesRegex(ProviderError, "HEAD"):
                    store.ingest(self.binding, bad)
            self.assertEqual(store.state(self.binding.run_id).last_seq, 1)
            fresh_head = self.git(self.handle.path, "rev-parse", "HEAD").strip().decode()
            with self.assertRaises(ProviderError):
                store.register(replace(self.binding, head=fresh_head))  # same run id
            fresh = replace(self.binding, head=fresh_head, run_id="fresh", turn_id="fresh-turn")
            self.assertEqual(store.register(fresh).status, "registered")

    def test_binding_reuse_and_out_of_order_start(self):
        with ProviderStore(self.db) as store:
            store.register(self.binding)
            with self.assertRaises(ProviderError):
                store.register(replace(self.binding, thread_id="different"))
            with self.assertRaises(ProviderError):
                store.ingest(self.binding, self.frame(1, "completed"))
            store.ingest(self.binding, self.frame(1, "started"))
            with self.assertRaises(ProviderError):
                store.ingest(self.binding, self.frame(2, "started"))

    def native_start(self, b):
        return json.dumps({"method": "turn/started", "params": {"threadId": b.thread_id,
                           "turn": {"id": b.turn_id, "status": "inProgress"}}})

    def native_request(self, b, method, **params):
        return json.dumps({"method": method, "id": 42, "params": {
            "threadId": b.thread_id, "turnId": b.turn_id, "itemId": "item-1", **params}})

    def test_codex_preview_handoff_drops_sensitive_payload_and_has_no_live_response(self):
        b = replace(self.binding, provider="codex-app-server-preview")
        marker = "SENSITIVE_FIXTURE_LOG_MUST_NOT_PERSIST"
        methods = {"item/commandExecution/requestApproval": "command",
                   "item/fileChange/requestApproval": "file_change",
                   "item/permissions/requestApproval": "permissions",
                   "item/tool/requestUserInput": "user_input"}
        with ProviderStore(self.db) as store:
            for i, (method, kind) in enumerate(methods.items()):
                run = replace(b, run_id=f"preview-{i}", turn_id=f"preview-turn-{i}")
                store.register(run)
                store.ingest(run, codex_preview(run, 1, self.native_start(run)))
                request = self.native_request(run, method, command=marker)
                normalized = codex_preview(run, 2, request)
                self.assertNotIn(marker, normalized)
                outcome = store.ingest(run, normalized)
                self.assertEqual(outcome.state.approval, kind)
                self.assertTrue(outcome.state.requires_native_review)
                self.assertTrue(store.ingest(run, normalized).duplicate)
        self.assertNotIn(marker.encode(), self.db.read_bytes())

    def test_native_turn_cannot_rebind_after_approval_or_completion_and_restart(self):
        b = replace(self.binding, provider="codex-app-server-preview")
        with ProviderStore(self.db) as store:
            store.register(b)
            store.ingest(b, codex_preview(b, 1, self.native_start(b)))
            approval = self.native_request(b, "item/commandExecution/requestApproval")
            store.ingest(b, codex_preview(b, 2, approval))
            self.assertTrue(store.state_for(b).requires_native_review)
            with self.assertRaisesRegex(ProviderError, "different run"):
                store.register(replace(b, run_id="replay-approval"))
        with ProviderStore(self.db) as store:
            self.assertTrue(store.state_for(b).requires_native_review)
            with self.assertRaises(ProviderError):
                store.register(replace(b, run_id="later-replay"))
            b2 = replace(b, run_id="fresh", turn_id="fresh-turn")
            store.register(b2)
            store.ingest(b2, codex_preview(b2, 1, self.native_start(b2)))
            completed = json.dumps({"method": "turn/completed", "params": {
                "threadId": b2.thread_id, "turn": {"id": b2.turn_id, "status": "completed"}}})
            store.ingest(b2, codex_preview(b2, 2, completed))
            with self.assertRaisesRegex(ProviderError, "different run"):
                store.register(replace(b2, run_id="replay-completion"))
            with self.assertRaises(ProviderError):
                store.state_for(replace(b2, thread_id="wrong-thread"))

    def test_racing_native_turn_registration_has_one_owner(self):
        b = self.binding
        def register(i):
            with ProviderStore(self.db) as store:
                try:
                    store.register(replace(b, run_id=f"race-{i}"))
                    return True
                except ProviderError:
                    return False
        with ProviderStore(self.db):
            with ThreadPoolExecutor(max_workers=4) as pool:
                self.assertEqual(sum(pool.map(register, range(8))), 1)

    def test_existing_turns_reserved_on_legacy_db_reopen(self):
        b = self.binding
        with ProviderStore(self.db) as store:
            store.register(b)
        # Simulate old schema containing a registered run before reservations
        # existed, but do not alter any project or externally owned database.
        with sqlite3.connect(self.db) as db:
            db.execute("DROP TABLE provider_native_turn")
        with ProviderStore(self.db) as store:
            self.assertEqual(store.state_for(b).status, "registered")
            with self.assertRaisesRegex(ProviderError, "different run"):
                store.register(replace(b, run_id="after-migration-replay"))

    def test_replaced_checkout_rejected_before_ingest_or_bound_state(self):
        b = self.binding
        with ProviderStore(self.db) as store:
            store.register(b)
            store.ingest(b, self.frame(1, "started"))
            old = self.handle.path.with_name(self.handle.path.name + "-original")
            self.handle.path.rename(old)
            shutil.copytree(old, self.handle.path)
            self.assertFalse(readiness(self.handle, self.base).dry_run_ready)
            with self.assertRaises(ProviderError):
                store.state_for(b)
            with self.assertRaises(ProviderError):
                store.ingest(b, self.frame(2, "completed"))
            self.assertEqual(store.state(b.run_id).last_seq, 1)
            self.assertFalse(readiness(replace(self.handle, identity=None), self.base).dry_run_ready)

    def test_codex_preview_rejects_foreign_turn_unrecognized_request_and_wrong_cwd(self):
        b = replace(self.binding, provider="codex-app-server-preview")
        for payload in (
            self.native_request(b, "item/commandExecution/requestApproval", cwd=str(self.repo)),
            self.native_request(b, "item/fileChange/requestApproval", turnId="another-turn"),
            self.native_request(b, "item/fileChange/requestApproval", threadId="another-thread"),
            self.native_request(b, "unknown/requestApproval"),
            self.native_request(b, "item/permissions/requestApproval", itemId=None),
            json.dumps({**json.loads(self.native_start(b)), "result": {"decision": "accept"}}),
        ):
            with self.assertRaises(ProviderError):
                codex_preview(b, 2, payload)
        for status, expected in (("completed", "completed"), ("failed", "failed"),
                                 ("interrupted", "interrupted")):
            native = json.dumps({"method": "turn/completed", "params": {"threadId": b.thread_id,
                           "turn": {"id": b.turn_id, "status": status}}})
            self.assertEqual(json.loads(codex_preview(b, 2, native))["kind"], expected)
