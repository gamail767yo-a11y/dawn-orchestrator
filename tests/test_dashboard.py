import json
import subprocess
import sys
import unittest
from html.parser import HTMLParser
from pathlib import Path
from tempfile import TemporaryDirectory

from dawn.dashboard import demo_report, render_dashboard


class Markup(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.tags = []
        self.words = []
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        self.tags.append((tag, dict(attrs)))

    def handle_data(self, data):
        self.words.append(data)


class DashboardTests(unittest.TestCase):
    def test_untrusted_text_never_becomes_markup(self):
        payload = '"><img src=x onerror="alert(1)"> & <script>x</script>'
        report = {"run_id": payload, "tasks": [
            {"task_id": payload, "title": payload, "status": payload, "reason": payload,
             "checks": {payload: {"outcome": "passed", "exit_code": 0, "path": payload}},
             "events": [{"detail": payload}],
             "evidence": [{"name": payload, "status": payload}], "problems": [payload]}
        ]}
        doc = Markup(render_dashboard(report))
        self.assertTrue(any(payload in s for s in doc.words))
        for tag, attrs in doc.tags:
            self.assertNotIn(tag, {"img", "script", "a", "form", "iframe"})
            self.assertFalse(any(k.startswith("on") for k in attrs))
            self.assertNotIn("src", attrs)
            self.assertNotIn("href", attrs)

    def test_fixture_has_three_disabled_actions_no_connection(self):
        doc = Markup(render_dashboard(demo_report()))
        buttons = [a for t, a in doc.tags if t == "button"]
        self.assertEqual(len(buttons), 3)
        self.assertTrue(all("disabled" in b for b in buttons))
        text = " ".join(doc.words)
        for label in ("Simulated fixture", "Merge", "Improve", "Rollback", "Blocked", "Failed", "Unknown", "Not connected"):
            self.assertIn(label, text)
        self.assertNotIn("Verified by report", text)
        self.assertIn("default-src 'none'", str(doc.tags))
        self.assertIn("width=device-width", str(doc.tags))

    def test_canonical_evidence_is_visible_with_distinct_outcomes(self):
        report = {"tasks": [
            {"task_id": "readme", "worktree_id": "wt/readme", "commit":"a"*40,
             "status": "verified", "checks": {"ui.smoke": {"outcome": "passed", "exit_code": 0,
                                                         "path": "ui/result.json"}},
             "media": [{"kind": "demo_video", "path": "ui/brief.webm"}]},
            {"task_id":"pending-test", "status":"unverified",
             "problems":["missing required evidence"]}],
            "events":[{"task_id":"readme","kind":"approved","detail":"head matched"}],
            "elapsed_wall_seconds":665, "cost":{"status":"measured","usd":1.25,"source":"local meter"},
            "changes":{"count":None,"known_count":2}}
        text = " ".join(Markup(render_dashboard(report)).words)
        for key in ("1 / 2","Verified", "Unverified", "wt/readme", "aaaaaaa", "ui.smoke", "Passed check", "ui/result.json",
                    "ui/brief.webm", "missing required evidence", "head matched", "11 m 5 s",
                    "$1.25", "local meter", "At least 2"):
            self.assertIn(key, text)
        report["simulated"] = True
        text = " ".join(Markup(render_dashboard(report)).words)
        self.assertIn("Simulated fixture", text)
        self.assertNotIn("Passed check", text)

    def test_unknown_vs_measured_zero_aggregation(self):
        r = {"counts":{"verified":2,"blocked":1,"failed":1,"total":6},
             "cost":{"status":"unknown","usd":9},
             "tasks":"not a list"}
        text = " ".join(Markup(render_dashboard(r)).words)
        self.assertIn("2 / 6", text)
        self.assertIn("1 / 1", text)
        self.assertIn("Unknown", text)
        self.assertNotIn("$9", text)
        r["cost"]={"status":"measured", "source":"receipt","usd":0}
        self.assertIn("$0", Markup(render_dashboard(r)).words)

    def test_corrupt_and_empty_inputs_degrade_without_side_effects(self):
        for data in (None, [], {"tasks":[False,{},{"status":{"unsafe":1},"events":{}}]}, {}):
            doc = Markup(render_dashboard(data))
            self.assertIn("Morning brief.", doc.words)
            self.assertFalse(any(t in {"iframe","script","form"} for t,a in doc.tags))

    def test_cli_paths_and_demo_artifact(self):
        cmd=[sys.executable,"-B","-m","dawn.dashboard"]
        demo=subprocess.run(cmd+["--demo"],capture_output=True,text=True,check=True)
        path = Path(__file__).resolve().parents[1] / "dawn/static/morning-demo.html"
        self.assertEqual(path.read_text(encoding="utf-8"),demo.stdout)
        with TemporaryDirectory() as d:
            p=Path(d)/"report.json"
            p.write_text(json.dumps({"run_id":"cli-id"}))
            self.assertIn("cli-id",subprocess.run(cmd+[str(p)],capture_output=True,text=True,check=True).stdout)
            p.write_text("[]")
            self.assertNotEqual(subprocess.run(cmd+[str(p)],capture_output=True).returncode,0)

    def test_blockers_prioritized_and_evidence_not_inferred(self):
        data = {"run_id":"r", "requested": 3, "tasks":[
            {"task_id":"accepted","title":"Completed independent work","status":"verified"},
            {"task_id":"waiting","title":"Dependency hold","status":"blocked"},
            {"task_id":"claim","title":"Agent says done","status":"succeeded"}],
            "events":[{"task_id":"waiting","kind":"reason","detail":"awaiting_approval"}]}
        html = render_dashboard(data)
        text = " ".join(Markup(html).words)
        ledger = html.split("Task ledger",1)[1]
        self.assertLess(ledger.index("Dependency hold"), ledger.index("Completed independent work"))
        self.assertIn("Awaiting approval", text)
        self.assertIn("1 / 3", text)
        self.assertIn("1 completed claim(s) lack verified acceptance", text)
        self.assertIn("No demo recording attached", text)
        self.assertIn("Critical interrupts require opt-in", text)

    def test_mixed_fixture_and_small_nonzero_cost(self):
        data = {"requested": 1, "tasks":[{"status":"verified","simulated":True,
                "checks":{"x":{"outcome":"passed","exit_code":0}}}],
                "cost":{"status":"measured","usd":0.000001,"source":"receipt"}}
        text = " ".join(Markup(render_dashboard(data)).words)
        self.assertIn("Simulated fixture", text)
        self.assertIn("fixture only", text)
        self.assertNotIn("Passed check", text)
        self.assertIn("< $0.0001", text)

    def test_incomplete_inventory_does_not_masquerade_as_completion(self):
        r = {"requested": 5, "completed":5, "tasks":[{"status":"verified"}]}
        text = " ".join(Markup(render_dashboard(r)).words)
        self.assertNotIn("5 / 5", text)
        self.assertNotIn("1 / 5", text)
        self.assertIn("Unknown", text)

    def test_reason_from_previous_attempt_not_reported_as_current(self):
        r = {"tasks":[{"task_id":"task","status":"blocked","title":"Task"}],
             "events":[{"task_id":"task","kind":"reason","detail":"awaiting_approval"},
                       {"task_id":"task","kind":"claimed","detail":"running"},
                       {"task_id":"task","kind":"state","detail":"blocked"}]}
        html = render_dashboard(r)
        self.assertIn("Blocker not recorded",html)
        self.assertNotIn("Awaiting approval",html)

    def test_explicit_legacy_mode_does_not_claim_independent_completion(self):
        report={"verification_mode":"legacy_manifest","independently_verified":0,
                "tasks":[{"title":"A","status":"verified","verification_level":"legacy_manifest"}]}
        text=" ".join(Markup(render_dashboard(report)).words)
        self.assertIn("0 / 1",text)
        self.assertIn("Manifest matched",text)
        self.assertIn("no independent verification",text)
