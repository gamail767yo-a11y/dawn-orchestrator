import base64
import hashlib
from html.parser import HTMLParser
import json
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from dawn.app_preview import make_view_model, render_app

class Parsed(HTMLParser):
    def __init__(self, text):
        super().__init__();self.scripts=[];self.attrs=[];self.current=None;self.feed(text)
    def handle_starttag(self, tag, attrs):
        self.attrs.append((tag,dict(attrs)))
        if tag=="script":
            self.current=[];self.scripts.append(self.current)
    def handle_data(self,d):
        if self.current is not None:self.current.append(d)
    def handle_endtag(self,tag):
        if tag=="script":self.current=None

def example():
    report={"run_id":"demo-night","requested":3,"mode":"demo","verification_mode":"legacy_manifest","tasks":[
        {"task_id":"copy","status":"verified","title":"Welcome copy","worktree_id":"wt/copy","commit":"b"*40,
         "checks":{"fixture.content":{"outcome":"passed","exit_code":0}},"changed_files":["copy.txt"]},
        {"task_id":"billing","status":"blocked","title":"Billing review","worktree_id":"wt/bill","commit":"a"*40},
        {"task_id":"deploy","status":"pending","title":"Deploy dependent task"}
    ],"cost":{"status":"unknown","usd":0}}
    return report

class AppTests(unittest.TestCase):
    def test_fixture_no_real_proof_and_complete_model(self):
        report=example();m=make_view_model(report)
        self.assertTrue(m["simulated"]);self.assertEqual(m["verified"],0);self.assertEqual(m["reported"],1)
        self.assertIsNone(m["cost"]);self.assertFalse(any(t["merge_preview"] for t in m["tasks"]))
        self.assertTrue(m["tasks"][0]["decision_preview"])

    def test_strict_mode_only_and_foreign_or_stale_identity(self):
        r=example();r["mode"]="local";r["verification_mode"]="independent_records"
        r["tasks"][0]["verification_level"]="independent_record";r["independently_verified"]=1
        m=make_view_model(r);self.assertTrue(m["tasks"][0]["merge_preview"])
        s={"shift_id":"demo-night","tasks":[{"id":"copy","status":"succeeded","commit":"a"*40,"worktree_id":"wt/copy"}]}
        m=make_view_model(r,s)
        self.assertFalse(m["tasks"][0]["merge_preview"])
        with self.assertRaises(ValueError):make_view_model(r,{**s,"shift_id":"other"})
        r["independently_verified"]=0
        self.assertFalse(make_view_model(r)["tasks"][0]["merge_preview"])

    def test_json_and_markup_safe_and_script_hash(self):
        report=example();payload='</script><img src=x onerror="alert(1)">'
        report["tasks"][0]["title"]=payload
        html=render_app(report);doc=Parsed(html)
        self.assertEqual(len(doc.scripts),2)
        self.assertEqual(json.loads("".join(doc.scripts[0]))["tasks"][0]["title"],payload)
        self.assertFalse(any(tag in ("img","iframe","form") for tag,attrs in doc.attrs))
        self.assertFalse(any("src" in attrs or any(k.startswith("on") for k in attrs) for tag,attrs in doc.attrs))
        script="".join(doc.scripts[1]);digest=base64.b64encode(hashlib.sha256(script.encode()).digest()).decode()
        self.assertIn("script-src 'sha256-"+digest+"'",html)
        self.assertIn("connect-src 'none'",html)

    def test_actual_shift_json_schema_and_fixture_budget(self):
        from dawn.shift import init_shift, shift_status, shift_step
        with TemporaryDirectory() as d:
            root=Path(d)/"shift";init_shift(root)
            initial=shift_status(root);m=make_view_model(status=initial)
            self.assertTrue(m["simulated"]);self.assertEqual(m["total"],3)
            self.assertIsNotNone(m["fixture_cap"])
            self.assertEqual(m["tasks"][0]["note"],"Ready to run")
            shift_step(root,event_id="app-test")
            model=make_view_model(status=shift_status(root))
            self.assertEqual(model["blocked"],1)
            self.assertTrue(any(t["status"]=="blocked" for t in model["tasks"]))
            self.assertEqual(model["recorded_reviews"],1)
            self.assertTrue(any(t["attention"]=="recorded_review" for t in model["tasks"]))
            self.assertFalse(any(t["merge_preview"] for t in model["tasks"]))

    def test_cli_actual_integrated_demo_no_overwrite(self):
        with TemporaryDirectory() as d:
            out=Path(d)/"preview.html"
            cmd=[sys.executable,"-B","-m","dawn.app_preview","--demo","--output",str(out)]
            subprocess.run(cmd,capture_output=True,text=True,check=True)
            doc=Parsed(out.read_text())
            m=json.loads("".join(doc.scripts[0]))
            self.assertTrue(m["simulated"])
            self.assertEqual(m["total"],5)
            self.assertEqual(m["blocked"],2)
            self.assertEqual(m["verified"],0)
            self.assertNotEqual(subprocess.run(cmd,capture_output=True).returncode,0)

    @unittest.skipUnless(shutil.which("node"),"Node not installed")
    def test_dom_harness(self):
        root=Path(__file__).resolve().parents[1]
        with TemporaryDirectory() as d:
            data=Path(d)/"data.json";data.write_text(json.dumps(make_view_model(example())))
            subprocess.run([shutil.which("node"),str(root/"tests/app_preview_dom_harness.js"),str(root/"dawn/static/app.js"),str(data)],capture_output=True,text=True,check=True)

    def test_recorded_open_review_is_typed_unique_and_bound_to_attempt(self):
        s={"shift_id":"shift","mode":"offline_fixture","tasks":[
            {"id":"a","status":"blocked","current_run_id":"attempt-a"},
            {"id":"b","status":"blocked","current_run_id":"attempt-b"},
            {"id":"c","status":"running"}], "review_count":4,
            "review_queue":[
                {"task_id":"a","question_id":"q1","run_id":"attempt-a","question_ref":"ref-a","state":"open","kind":"provider_approval"},
                {"task_id":"b","question_id":"q2","run_id":"old-b","question_ref":"ref-b","state":"open","kind":"requirements"},
                {"task_id":"b","question_id":"q3","run_id":"attempt-b","question_ref":"ref-c","state":"resolved","kind":"requirements"},
                {"task_id":"c","question_id":"q4","run_id":"attempt-c","question_ref":"ref-d","state":"open","kind":"requirements"}]}
        m=make_view_model(status=s)
        a,b,c=m["tasks"]
        self.assertEqual(m["recorded_reviews"],1)
        self.assertEqual(a["attention"],"recorded_review")
        self.assertEqual(a["review_questions"][0]["label"],"Provider-native approval")
        self.assertEqual(a["review_questions"][0]["attempt_id"],"attempt-a")
        self.assertEqual(b["review_questions"],[])
        self.assertIn("No validated open question",b["hint"])
        self.assertEqual(c["attention"],"none")
        s["review_queue"].append(dict(s["review_queue"][0]))
        s["review_count"]=5
        self.assertEqual(make_view_model(status=s)["recorded_reviews"],0)
        s["review_queue"]=s["review_queue"][:1];s["review_count"]=0
        m=make_view_model(status=s)
        self.assertFalse(m["review_index_consistent"])
        self.assertEqual(m["recorded_reviews"],0)

    def test_pending_dependencies_distinguished_without_guessing(self):
        s={"shift_id":"shift","mode":"offline_fixture","tasks":[
            {"id":"a","status":"blocked","deps":[]},
            {"id":"b","status":"pending","deps":["a"]},
            {"id":"c","status":"pending","deps":[]}],"ready":["c"],"recovery_required":False}
        m=make_view_model(status=s);a,b,c=m["tasks"]
        self.assertEqual(b["attention"],"dependency")
        self.assertEqual(b["dependency_states"],[{"id":"a","status":"blocked"}])
        self.assertEqual(c["note"],"Ready to run")
        del s["ready"]
        self.assertIn("not established",make_view_model(status=s)["tasks"][2]["note"])

    def test_mismatched_or_missing_current_target_disables_every_preview(self):
        r=example()
        for q in ({"id":"copy","status":"succeeded","commit":"a"*40,"worktree_id":"wt/copy"},
                  {"id":"copy","status":"succeeded"}):
            m=make_view_model(r,{"shift_id":"demo-night","tasks":[q]})
            self.assertFalse(m["tasks"][0]["decision_preview"])
            self.assertFalse(m["tasks"][0]["merge_preview"])
            self.assertIn("differ",m["tasks"][0]["target_note"])
        missing=make_view_model(r,{"shift_id":"demo-night","tasks":[]})
        self.assertFalse(missing["tasks"][0]["decision_preview"])
        self.assertFalse(missing["tasks"][0]["merge_preview"])
        self.assertIn("absent",missing["tasks"][0]["target_note"])
        self.assertFalse(missing["inventory_complete"])

    def test_snapshot_explicitly_unknown_and_accessible_controls(self):
        s={"shift_id":"shift","mode":"offline_fixture","tasks":[]}
        self.assertEqual(make_view_model(status=s)["captured_at"],"")
        html=render_app(status=s);doc=Parsed(html)
        attrs={a.get("id"):a for _,a in doc.attrs if a.get("id")}
        self.assertEqual(attrs["task-search"]["aria-controls"],"queue")
        self.assertEqual(attrs["preview"]["aria-labelledby"],"dialog-title")
        self.assertEqual(attrs["preview"]["aria-describedby"],"dialog-explanation")
        self.assertEqual(attrs["filter-notice"]["role"],"status")
        self.assertIn("Unsent digest preview",html)
        self.assertIn("min-height:44px",html)


    @unittest.skipUnless(shutil.which("node"),"Node not installed")
    def test_dom_renders_real_fixture_review_as_record_only(self):
        from dawn.shift import init_shift, shift_status, shift_step
        root=Path(__file__).resolve().parents[1]
        with TemporaryDirectory() as d:
            shift=Path(d)/"shift";init_shift(shift)
            shift_step(shift,event_id="dom-review")
            data=Path(d)/"data.json";data.write_text(json.dumps(make_view_model(status=shift_status(shift))))
            subprocess.run([shutil.which("node"),str(root/"tests/app_preview_dom_harness.js"),str(root/"dawn/static/app.js"),str(data),"review"],capture_output=True,text=True,check=True)

    def test_ready_array_must_match_dependencies_and_recovery(self):
        s={"shift_id":"shift","mode":"offline_fixture","tasks":[
            {"id":"a","status":"blocked","deps":[]},
            {"id":"b","status":"pending","deps":["a"]}],"ready":["b"],"recovery_required":False}
        m=make_view_model(status=s)
        self.assertFalse(m["readiness_consistent"])
        self.assertEqual(m["tasks"][1]["attention"],"dependency")
        self.assertEqual(m["tasks"][1]["note"],"Readiness metadata inconsistent")
        s["tasks"][0]["status"]="succeeded"
        self.assertTrue(make_view_model(status=s)["readiness_consistent"])
        self.assertEqual(make_view_model(status=s)["tasks"][1]["note"],"Ready to run")
        del s["recovery_required"]
        self.assertIn("Recovery status unknown",make_view_model(status=s)["tasks"][1]["note"])
        s["recovery_required"]=True
        self.assertEqual(make_view_model(status=s)["tasks"][1]["note"],"Recovery review required before dispatch")
        cycle={"shift_id":"shift","mode":"offline_fixture","ready":["c"],"recovery_required":False,
               "tasks":[{"id":"a","status":"pending","deps":["b"]},{"id":"b","status":"pending","deps":["a"]},{"id":"c","status":"pending","deps":[]}]}
        self.assertFalse(make_view_model(status=cycle)["readiness_consistent"])
        self.assertEqual(make_view_model(status=cycle)["tasks"][2]["note"],"Readiness metadata inconsistent")
        impossible={"shift_id":"shift","mode":"offline_fixture","ready":["c"],"recovery_required":False,
               "tasks":[{"id":"a","status":"blocked","deps":[]},{"id":"b","status":"succeeded","deps":["a"]},{"id":"c","status":"pending","deps":["b"]}]}
        self.assertFalse(make_view_model(status=impossible)["readiness_consistent"])
        self.assertEqual(make_view_model(status=impossible)["tasks"][2]["note"],"Readiness metadata inconsistent")
        impossible["tasks"][1]["status"]="running"
        self.assertFalse(make_view_model(status=impossible)["readiness_consistent"])

    def test_advisory_priority_outside_truncated_exact_reviews(self):
        s={"shift_id":"shift","mode":"offline_fixture","review_count":2,"ready":["ready"],
           "tasks":[{"id":"a","status":"blocked","deps":[]},{"id":"b","status":"blocked","deps":[]},
                    {"id":"child","status":"pending","deps":["b"]},{"id":"ready","status":"pending","deps":[]}],
           "review_queue":[{"task_id":"a","question_id":"qa","run_id":"ra","question_ref":"native-a","kind":"provider_approval","state":"open"}],
           "queue_insight":{"available":True,"ready_task_ids":["ready"],"open_questions":2,"hidden_questions":1,
              "review_preview":[{"task_id":"b","question_id":"qb","kind":"requirements","pending_tasks_also_waiting":1}],
              "tasks":[
                  {"task_id":"a","state":"blocked","explanation":"awaiting_review","dependencies_waiting":[],"frontier":[]},
                  {"task_id":"b","state":"blocked","explanation":"awaiting_review","dependencies_waiting":[],"frontier":[]},
                  {"task_id":"child","state":"pending","explanation":"dependency_blocked","dependencies_waiting":["b"],"frontier":[{"task_id":"b","state":"blocked"}]},
                  {"task_id":"ready","state":"pending","explanation":"ready","dependencies_waiting":[],"frontier":[]}]}}
        m=make_view_model(status=s);a,b,child,_=m["tasks"]
        self.assertTrue(m["queue_insight_valid"])
        self.assertEqual(m["recorded_reviews"],1)
        self.assertEqual(m["diagnostic_reviews"],1)
        self.assertEqual(a["attention"],"recorded_review")
        self.assertEqual(b["attention"],"diagnostic_review")
        self.assertEqual(b["review_impact"],1)
        self.assertEqual(b["review_questions"],[])
        self.assertNotIn("attempt_id",b["diagnostic_reviews"][0])
        self.assertFalse(b["decision_preview"])
        self.assertIn("exact native attempt/reference not attached",b["hint"])
        self.assertIn("pending task", render_app(status=s))
        # Mismatched diagnostic cannot invent a request or affected-task count.
        import copy
        for corrupt in ("foreign","wrong_impact","false_frontier","wrong_state","bad_count","wrong_ready"):
            with self.subTest(corrupt=corrupt):
                bad=copy.deepcopy(s)
                d=bad["queue_insight"]
                if corrupt=="foreign":d["review_preview"][0]["task_id"]="foreign"
                elif corrupt=="wrong_impact":d["review_preview"][0]["pending_tasks_also_waiting"]=99
                elif corrupt=="false_frontier":d["tasks"][2]["frontier"]=[{"task_id":"a","state":"blocked"}]
                elif corrupt=="wrong_state":d["tasks"][0]["state"]="running"
                elif corrupt=="bad_count":d["open_questions"]=99
                else:d["ready_task_ids"]=[]
                wrong=make_view_model(status=bad)
                self.assertFalse(wrong["queue_insight_valid"])
                self.assertEqual(wrong["diagnostic_reviews"],0)
                self.assertEqual(wrong["recorded_reviews"],1)
