import copy
from datetime import datetime, time, timezone, timedelta
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from dawn.control import QuietHours, notification_preview, preview_command


class ControlTests(unittest.TestCase):
    def setUp(self):
        self.report = {
            "run_id": "shift", "mode": "demo", "requested": 2,
            "elapsed_wall_seconds": 7200, "cost": {"status": "unknown", "usd": 0},
            "changes": {"count": None, "known_count": 3}, "tasks": [
                {"task_id": "copy", "status": "verified", "worktree_id": "wt/copy", "commit": "f"*40,
                 "title": "DO_NOT_LEAK", "problems": ["PRIVATE"]},
                {"task_id": "bill", "status": "blocked", "worktree_id": "wt/bill", "commit": "a"*40}]}

    def cmd(self, text, sender=123, owner=123):
        return preview_command(self.report, text, sender_id=sender, owner_id=owner)

    def test_status_deterministic_private_read_only(self):
        one = self.cmd("/status")
        self.assertEqual(one, self.cmd("/status shift"))
        self.assertFalse(one["sent"])
        self.assertFalse(one["authenticated"])
        self.assertFalse(one["executed"])
        self.assertTrue(one["simulated"])
        for want in ("SIMULATED", "Verified: 1 / 2", "Blocked: 1", "at least 3", "Spend: Unknown", "bill"):
            self.assertIn(want, one["payload"]["text"])
        self.assertNotIn("DO_NOT_LEAK", str(one))
        self.assertNotIn("PRIVATE", str(one))
        self.assertNotIn("parse_mode", str(one))
        self.assertEqual(one["suggestions"][0]["preview_command"], "/stop shift")
        self.assertIn("/task shift bill", str(one["suggestions"]))

    def test_owner_claims_mismatch_no_disclosure(self):
        for owner, sender in ((1,2),(True,True),("123","123"),(-1,-1),(0,0),(2**53,2**53)):
            result = self.cmd("/status", sender=sender, owner=owner)
            self.assertEqual(result["status"], "denied")
            self.assertNotIn("shift", str(result))
            self.assertNotIn("intent", result)

    def test_stop_and_decisions_are_pure_previews(self):
        original = copy.deepcopy(self.report)
        stop = self.cmd("/stop shift")
        self.assertEqual(stop["intent"], {"action":"stop","run_id":"shift"})
        self.assertTrue(stop["confirmation_required"])
        task = self.cmd("/task shift copy")
        self.assertEqual(len(task["suggestions"]), 3)
        for label, choice in zip(("merge","revise","discard"), task["suggestions"]):
            with patch("socket.socket", side_effect=AssertionError("No networking")), patch(
                    "subprocess.run", side_effect=AssertionError("No execution")):
                result = self.cmd(choice["preview_command"])
                self.assertEqual(result["status"], "preview")
                self.assertEqual(result["intent"]["action"], label)
                self.assertEqual(result["intent"]["commit"], "f"*40)
                self.assertFalse(result["executed"])
                self.assertFalse(result["authenticated"])
                self.assertTrue(result["confirmation_required"])
        self.assertEqual(original, self.report)

    def test_denies_stale_target_and_merge_unverified(self):
        self.assertEqual(self.cmd("/stop previous")["status"], "stale")
        self.assertEqual(self.cmd("/rollback shift copy wt/copy " + "a"*40)["status"], "stale")
        self.assertEqual(self.cmd("/improve shift copy other " + "f"*40)["status"], "stale")
        self.assertEqual(self.cmd("/merge shift bill wt/bill " + "a"*40)["status"], "blocked")
        self.assertEqual(len(self.cmd("/task shift bill")["suggestions"]), 2)
        self.report["tasks"].append(copy.deepcopy(self.report["tasks"][0]))
        self.assertEqual(self.cmd("/task shift copy")["status"], "stale")

    def test_strict_grammar_no_injection(self):
        for command in (None, "", "/stop", "/rm -rf", "/status\n/stop shift",
                        "/status  shift", "/status; cat /etc/passwd", "/merge shift copy wt/copy ffff",
                        "/status@otherbot", "/status\x00", "/stop shift ", "/status\tshift", "/status ß"):
            with self.subTest(command=command):
                out = self.cmd(command)
                self.assertEqual(out["status"], "invalid")
                self.assertNotIn("intent", out)
                self.assertFalse(out["executed"])

    def test_wrong_report_counts_and_cost_not_reassuring(self):
        self.report["requested"] = 10
        text = self.cmd("/status")["payload"]["text"]
        self.assertIn("Verified: Unknown / 10", text)
        self.report["cost"] = {"status":"measured","usd":0,"source":"meter"}
        self.assertIn("Spend: $0",self.cmd("/status")["payload"]["text"])

    def test_cli_only_reads_local_input(self):
        cmd = [sys.executable, "-B", "-m", "dawn.control"]
        with TemporaryDirectory() as d:
            path = Path(d)/"report.json"
            path.write_text(json.dumps(self.report))
            result = subprocess.run(cmd+[str(path),"/status","--owner-id","123","--sender-id","123"],
                                    capture_output=True,text=True,check=True)
            self.assertEqual(json.loads(result.stdout), self.cmd("/status"))
            result = subprocess.run(cmd+[str(path)+".absent","/status","--owner-id","123","--sender-id","124"],
                                    capture_output=True,text=True,check=True)
            self.assertEqual(json.loads(result.stdout)["status"], "denied")


class QuietHoursTests(unittest.TestCase):
    @staticmethod
    def at(hour, minute=0):
        return datetime(2026, 12, 31, hour, minute, tzinfo=timezone(timedelta(hours=-5)))

    def test_cross_midnight_and_boundaries(self):
        for hour, minute, queued in ((21,59,False),(22,0,True),(1,0,True),(6,59,True),(7,0,False)):
            result = notification_preview("blocked", at=self.at(hour,minute))
            self.assertEqual(result["quiet_hours"], queued)
            self.assertEqual(result["disposition"], "queue_digest" if queued else "deliver_preview")
            self.assertFalse(result["sent"])

    def test_safety_default_quiet_only_opt_in_interrupts(self):
        self.assertEqual(notification_preview("security_stop",at=self.at(23))["disposition"], "queue_digest")
        quiet = QuietHours(allow_critical_interrupt=True)
        for kind in ("security_stop","safety_stop"):
            self.assertEqual(notification_preview(kind,at=self.at(1),quiet=quiet)["disposition"],"deliver_preview")
        for kind in ("failed","blocked","loop_detected","budget_limit"):
            self.assertEqual(notification_preview(kind,at=self.at(1),quiet=quiet)["disposition"],"queue_digest")
        self.assertEqual(notification_preview("urgent!!!",at=self.at(14),quiet=quiet)["disposition"],"local_only")

    def test_invalid_time_configuration_rejected(self):
        for args in ({"start":time(5),"end":time(5)},{"start":time(7,tzinfo=timezone.utc)},{"allow_critical_interrupt":1}):
            with self.assertRaises(ValueError):
                QuietHours(**args)
        with self.assertRaises(ValueError):
            notification_preview("completed",at=datetime(2030,1,1))
        q=QuietHours(time(9),time(17))
        self.assertEqual(notification_preview("progress",at=self.at(10),quiet=q)["disposition"], "queue_digest")
        self.assertEqual(notification_preview("progress",at=self.at(20),quiet=q)["disposition"], "deliver_preview")
