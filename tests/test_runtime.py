"""No live provider, credentials, arbitrary tool execution or external traffic."""
from dataclasses import replace
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from dawn.runtime import SandboxCandidate, discover, readiness, _Process, _isolation_proof, _failure
from dawn.workspace import create_worktree, inspect_worktree


@unittest.skipUnless(shutil.which("git", path=os.defpath), "system Git is required")
class RuntimeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.git(self.repo, "init", "-b", "main")
        (self.repo / "note.txt").write_text("fixture\n")
        self.git(self.repo, "add", "--", "note.txt")
        self.git(self.repo, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                 "commit", "-m", "fixture")
        self.head = self.git(self.repo, "rev-parse", "HEAD").decode().strip()
        self.handle = create_worktree(self.repo, self.root / "pool", "runtime-task", self.head)

    @staticmethod
    def git(where, *args):
        return subprocess.run([shutil.which("git", path=os.defpath), "-C", str(where),
                               "-c", f"core.hooksPath={os.devnull}", *args],
                              env={"PATH": os.defpath, "LC_ALL": "C", "GIT_CONFIG_NOSYSTEM": "1",
                                   "GIT_CONFIG_GLOBAL": os.devnull, "GIT_ALLOW_PROTOCOL": ""},
                              check=True, capture_output=True, timeout=15, shell=False).stdout

    def test_actual_host_probe_produces_evidence_or_concrete_unavailability(self):
        # Real host attempt: no fake successes. On a restricted CI executor
        # bwrap may be installed but unable to create the required namespaces.
        before = inspect_worktree(self.handle)
        original_files = sorted(self.handle.path.iterdir())
        original_pool = sorted(self.handle.pool.iterdir())
        candidate = discover()
        self.assertIsInstance(candidate, SandboxCandidate)
        result = readiness(self.handle, self.head)
        self.assertFalse(result.live_ready)
        self.assertTrue(result.reason)
        if result.fixture_verified:
            self.assertEqual(result.status, "isolated_fixture")
            self.assertEqual(result.backend, "bubblewrap")
            self.assertEqual(result.exit_code, 0)
            self.assertGreater(result.wrapper_pid, 0)
            self.assertGreater(result.child_pid, 0)
            self.assertIn("outside_read_denied", result.checks)
            self.assertIn("outside_write_denied", result.checks)
            self.assertIn("host_loopback_denied", result.checks)
            self.assertIn("isolated_namespaces", result.checks)
            self.assertIn("clean_environment", result.checks)
            self.assertIn("read_only_runtime", result.checks)
        else:
            self.assertEqual(result.status, "unavailable")
            self.assertEqual(result.checks, ())
            self.assertIsNone(result.child_pid)
            if candidate.candidate_ready:
                self.assertIn("sandbox", result.reason.lower())
        self.assertEqual(inspect_worktree(self.handle), before)
        self.assertEqual(sorted(self.handle.path.iterdir()), original_files)
        self.assertEqual(sorted(self.handle.pool.iterdir()), original_pool)
        self.assertEqual((self.repo / "note.txt").read_text(), "fixture\n")

    def test_live_mode_and_wrong_head_never_launch_a_child(self):
        with patch("dawn.runtime._bounded_process", side_effect=AssertionError("must not launch")):
            for result in (
                readiness(self.handle, self.head, live=True),
                readiness(self.handle, "0" * len(self.head)),
                readiness(replace(self.handle, identity=None), self.head),
                readiness(None, self.head),
                readiness(self.handle, self.head, timeout_seconds=float("inf")),
                readiness(self.handle, self.head, timeout_seconds=100),
                readiness(self.handle, self.head, timeout_seconds=10**1000),
            ):
                self.assertEqual(result.status, "unavailable")
                self.assertFalse(result.fixture_verified)
                self.assertFalse(result.live_ready)
                self.assertIsNone(result.wrapper_pid)

    def test_missing_backend_has_no_host_execution_fallback(self):
        candidate = SandboxCandidate("bubblewrap", False, False, "No system sandbox")
        with patch("dawn.runtime.discover", return_value=candidate), \
                patch("dawn.runtime._bounded_process", side_effect=AssertionError("must not launch")):
            result = readiness(self.handle, self.head)
        self.assertEqual(result.status, "unavailable")
        self.assertEqual(result.reason, "No system sandbox")
        self.assertFalse(result.fixture_verified)

    def test_replaced_checkout_rejected_before_probe_or_temp_writes(self):
        old = self.handle.path.with_name(self.handle.path.name + "-original")
        self.handle.path.rename(old)
        shutil.copytree(old, self.handle.path)
        with patch("dawn.runtime._bounded_process", side_effect=AssertionError("must not launch")):
            result = readiness(self.handle, self.head)
        self.assertEqual(result.status, "unavailable")
        self.assertFalse(result.fixture_verified)
        self.assertIn("identity", result.reason.lower())
        self.assertFalse(any(p.name.startswith("dawn-runtime-fixture-") for p in self.handle.path.iterdir()))


class ProofValidationTests(unittest.TestCase):
    def test_synthetic_negative_proof_fields_are_rejected(self):
        # This only tests the validator with inert synthetic data. It does not
        # claim that any namespaces, network controls or mounts exist here.
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            inside = root / "inside"
            inside.mkdir()
            outside = root / "outside.txt"
            target = root / "absent.txt"
            token = "controlled-fixture-token"
            outside.write_text(token)
            (inside / "output.txt").write_text(token)
            names = ("user", "mnt", "net", "pid", "ipc", "uts")
            host = {name: f"{name}:[1]" for name in names}
            valid = {"cwd": "/work", "pid": 2, "uid": 1000,
                     "inside_read": True, "outside_read_denied": True,
                     "outside_write_denied": True, "host_loopback_denied": True,
                     "env_clean": True, "runtime_read_only": True,
                     "fixture_bind_writable": True, "interfaces": ["lo"],
                     "namespaces": {name: f"{name}:[2]" for name in names},
                     "cap_eff": "0000", "no_new_privs": "1"}
            def validate(obj, **kw):
                proc = replace(_Process(50, 0, json.dumps(obj).encode(), b"", "finished"), **kw)
                return _isolation_proof(proc, host, token=token, inside=inside,
                                        outside=outside, target=target)
            self.assertEqual(validate(valid), 2)
            for change in ({"cwd": "/tmp"}, {"pid": True}, {"uid": -1},
                           {"outside_read_denied": False}, {"outside_write_denied": False},
                           {"host_loopback_denied": False}, {"env_clean": False},
                           {"runtime_read_only": False}, {"fixture_bind_writable": False},
                           {"interfaces": ["eth0", "lo"]}, {"interfaces": []},
                           {"namespaces": host}, {"cap_eff": "0001"}, {"no_new_privs": "0"}):
                with self.subTest(change=change):
                    self.assertIsNone(validate({**valid, **change}))
            self.assertIsNone(validate(valid, exit_code=1))
            self.assertIsNone(validate(valid, condition="timeout"))
            target.write_text("the controlled canary should stay absent")
            self.assertIsNone(validate(valid))

    def test_unavailability_reason_is_bounded_and_does_not_copy_raw_output(self):
        raw = b"fixture-private-marker: bwrap: Failed to create NETLINK_ROUTE socket: Operation not permitted"
        result = _Process(1, 1, b"", raw, "finished")
        self.assertIn("NETLINK_ROUTE", _failure(result))
        self.assertNotIn("fixture-private-marker", _failure(result))
        self.assertIn("output limit", _failure(replace(result, condition="output_limit")))
        self.assertIn("time limit", _failure(replace(result, condition="timeout")))
