"""Portable, interactive Dawn product shell. Offline and read-only.

python -m dawn.app_preview --demo --output preview.html
python -m dawn.app_preview --report report.json --output preview.html
python -m dawn.app_preview --status shift-status.json --output preview.html

Use --demo for the actual local synthetic scheduler/Evidence run, not a
hard-coded mock dashboard. The optional shift-status JSON is a snapshot from
the CLI, not a live connection. The generated HTML runs without a server.
Navigation, filtering and exact-target previews happen only in page memory.
No command execution, repository actions, provider connection or message send.
"""
from __future__ import annotations

import argparse
import base64
from hashlib import sha256
from collections import Counter
import json
import math
from pathlib import Path
import re
import sys
from tempfile import TemporaryDirectory

from .dashboard import _review_note

STATIC = Path(__file__).with_name("static")
MAX_JSON = 8 * 1024 * 1024
VALID_ID = re.compile(r"[A-Za-z0-9_.:/-]{1,200}\Z")
OPAQUE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,95}\Z")
OID = re.compile(r"(?:[a-f0-9]{40}|[a-f0-9]{64})\Z")


def _dict(v):
    return v if isinstance(v, dict) else {}


def _list(v):
    return v if isinstance(v, (list, tuple)) else []


def _txt(v, fallback="", limit=240):
    return "".join(c for c in v if c.isprintable())[:limit].strip() or fallback if isinstance(v, str) else fallback


def _id(v):
    return v if isinstance(v, str) and VALID_ID.fullmatch(v) else None


def _opaque(v):
    return v if isinstance(v,str) and OPAQUE_ID.fullmatch(v) else None


def _oid(v):
    return v if isinstance(v, str) and OID.fullmatch(v) else None


def _num(v):
    return v if type(v) in (int, float) and 0 <= v <= 10**15 and (type(v) is int or math.isfinite(v)) else None


def _int(v):
    return v if type(v) is int and 0 <= v <= 10**9 else None


def _sim(report):
    return (report.get("simulated") is True or report.get("fixture") is True
            or report.get("mode") in ("demo", "sample", "fixture", "simulated", "offline_fixture"))


def _source_rows(snapshot):
    rows = snapshot.get("tasks", snapshot.get("queue"))
    if not isinstance(rows, (list, tuple)):
        return [], False
    if len(rows) > 1000:
        raise ValueError("preview limited to 1000 tasks")
    result, ids = [], set()
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("invalid task row")
        tid = _id(row.get("task_id", row.get("id")))
        if tid is None or tid in ids:
            raise ValueError("missing or duplicate task identity")
        ids.add(tid)
        result.append(row)
    return result, True


def _state(value):
    value = _txt(value).lower()
    return value if value in {"verified", "blocked", "pending", "running", "succeeded", "completed", "failed", "unverified"} else "unknown"


REVIEW_LABELS = {
    "provider_approval": ("provider", "Provider-native approval"),
    "requirements": ("human", "Requirements question"),
    "product_decision": ("human", "Product decision"),
    "ambiguous_scope": ("human", "Scope question"),
    "recovery": ("recovery", "Recovery review"),
}


def _open_reviews(rows, tid, q, current):
    """Presentation only. No answer/approval capability from review metadata."""
    if current != "blocked" or not q:
        return []
    counts = Counter(_opaque(x.get("question_id")) for x in rows if isinstance(x, dict))
    result = []
    for x in rows:
        if (not isinstance(x,dict) or x.get("task_id") != tid or x.get("state") != "open"
                or x.get("choice") is not None or x.get("answer_ref") is not None):
            continue
        question, attempt, ref = (_opaque(x.get(k)) for k in ("question_id","run_id","question_ref"))
        kind = x.get("kind")
        if not question or not attempt or not ref or counts[question] != 1 or not isinstance(kind,str) or kind not in REVIEW_LABELS:
            continue
        observed_attempt = q.get("current_run_id",q.get("run_id"))
        if observed_attempt is not None and _opaque(observed_attempt) != attempt:
            continue
        category,label = REVIEW_LABELS[kind]
        result.append(dict(question_id=question, attempt_id=attempt, reference=ref,
                           category=category,label=label))
    return result[:10]


def _status_dependencies(row, index):
    deps = row.get("dependencies",row.get("deps"))
    if not isinstance(deps,(list,tuple)) or len(deps)>1000:
        return None
    if any(not _id(d) or d not in index for d in deps) or len(set(deps))!=len(deps):
        return None
    return tuple(deps)


def _scheduler_readiness(s, index):
    """No ready claim based solely on an array supplied by a snapshot."""
    reported=s.get("ready")
    if not isinstance(reported,(list,tuple)) or len(reported)>len(index):
        return set(), False
    if any(not _id(i) or i not in index for i in reported) or len(set(reported))!=len(reported):
        return set(), False
    expected=set(); degree={}; children={tid:[] for tid in index}; edge_count=0
    for tid, row in index.items():
        if not isinstance(row.get("status",row.get("state")),str) or row.get("status",row.get("state")) not in {"pending","running","blocked","succeeded","failed"}:
            return set(),False
        deps=_status_dependencies(row,index)
        if deps is None or tid in deps:
            return set(),False
        edge_count+=len(deps)
        if edge_count>10000:
            return set(),False
        degree[tid]=len(deps)
        for dep in deps:children[dep].append(tid)
        fulfilled=all(index[d].get("status",index[d].get("state"))=="succeeded" for d in deps)
        state=row.get("status",row.get("state"))
        if state in ("running","succeeded") and not fulfilled:
            return set(),False
        if state=="pending" and fulfilled:
            expected.add(tid)
    roots=[tid for tid in index if not degree[tid]];pos=0
    while pos<len(roots):
        for child in children[roots[pos]]:
            degree[child]-=1
            if degree[child]==0:roots.append(child)
        pos+=1
    if len(roots)!=len(index):
        return set(),False
    return (expected,True) if set(reported)==expected else (set(),False)


def _validated_queue_insight(s, index, expected_ready, ready_consistent, exact_reviews):
    """Validate an advisory diagnostic against its own full status snapshot.

    Diagnostic review IDs do not contain an attempt or native reference and
    can never establish an answerable request. Reject foreign, inconsistent,
    truncated, malformed or contradictory priority metadata as a group.
    """
    diag=_dict(s.get("queue_insight"))
    if diag.get("available") is not True or not ready_consistent:
        return None
    rows=diag.get("tasks")
    if not isinstance(rows,(list,tuple)) or len(rows)!=len(index) or len(rows)>1000:
        return None
    if not isinstance(diag.get("ready_task_ids"),(list,tuple)) or tuple(diag["ready_task_ids"])!=tuple(i for i in index if i in expected_ready):
        return None
    total=_int(s.get("review_count"))
    reviews=diag.get("review_preview")
    hidden=_int(diag.get("hidden_questions"))
    if (total is None or _int(diag.get("open_questions"))!=total or hidden is None or
            not isinstance(reviews,(list,tuple)) or len(reviews)>100 or hidden+len(reviews)!=total):
        return None
    # Check the actual dependency graph rather than trusting claimed frontiers.
    # Iterative bounded topological evaluation (no recursive graph walk).
    deps_by_id={}; children={tid:[] for tid in index}; degree={}; edges=0
    for tid,row in index.items():
        deps=_status_dependencies(row,index)
        if deps is None:
            return None
        edges+=len(deps)
        if edges>10000:
            return None
        deps_by_id[tid]=deps;degree[tid]=len(deps)
        for dep in deps:children[dep].append(tid)
    pending=[tid for tid in index if not degree[tid]]
    computed={}; entry_work=0; merge_work=0; pos=0
    while pos<len(pending):
        tid=pending[pos];pos+=1
        state=index[tid].get("status",index[tid].get("state"))
        unmet=[dep for dep in deps_by_id[tid] if index[dep].get("status",index[dep].get("state"))!="succeeded"]
        roots={tid} if state in ("blocked","failed","running") or (state=="pending" and not unmet) else set()
        if state in ("pending","blocked"):
            for dep in unmet:
                merge_work+=len(computed[dep])
                if merge_work>50000:
                    return None
                roots.update(computed[dep])
        entry_work+=len(roots)
        if entry_work>10000:
            return None
        computed[tid]=roots
        for child in children[tid]:
            degree[child]-=1
            if degree[child]==0:pending.append(child)
    if len(computed)!=len(index):
        return None
    seen=set(); pending_roots=Counter(); edges=0; frontier_entries=0
    allowed={"ready","dependency_failed","dependency_blocked","dependency_wait",
             "awaiting_review","blocked_requires_reconciliation","running","failed","historical_success"}
    for x in rows:
        if not isinstance(x,dict):
            return None
        tid=_id(x.get("task_id"))
        if not tid or tid in seen or tid not in index:
            return None
        seen.add(tid)
        state=index[tid].get("status",index[tid].get("state"))
        if x.get("state")!=state or not isinstance(x.get("explanation"),str) or x["explanation"] not in allowed:
            return None
        deps=_status_dependencies(index[tid],index)
        if deps is None:
            return None
        edges+=len(deps)
        if edges>10000:
            return None
        unmet=tuple(d for d in deps if index[d].get("status",index[d].get("state"))!="succeeded")
        if not isinstance(x.get("dependencies_waiting"),(list,tuple)) or tuple(x["dependencies_waiting"])!=unmet:
            return None
        frontier=x.get("frontier")
        if not isinstance(frontier,(list,tuple)) or len(frontier)>1000:
            return None
        frontier_entries+=len(frontier)
        if frontier_entries>10000:
            return None
        roots=set()
        for b in frontier:
            if not isinstance(b,dict):
                return None
            root=_id(b.get("task_id"))
            if not root or root in roots or root not in index:
                return None
            rs=index[root].get("status",index[root].get("state"))
            expected="ready" if root in expected_ready else rs
            if expected not in {"ready","blocked","running","failed"} or b.get("state")!=expected:
                return None
            roots.add(root)
            if state=="pending" and expected=="blocked":
                pending_roots[root]+=1
        if frontier and (state not in ("pending","blocked") or not unmet):
            return None
        if roots!=(computed[tid] if state in ("pending","blocked") and unmet else set()):
            return None
    if seen!=set(index):
        return None
    exact={}
    for x in exact_reviews:
        if not isinstance(x,dict) or not _opaque(x.get("question_id")) or x["question_id"] in exact:
            return None
        exact[x["question_id"]]=x
    valid={}; ids=set()
    for item in reviews:
        if not isinstance(item,dict):
            return None
        tid,qid=_opaque(item.get("task_id")),_opaque(item.get("question_id"))
        kind=item.get("kind"); impact=_int(item.get("pending_tasks_also_waiting"))
        if (not tid or tid not in index or index[tid].get("status",index[tid].get("state"))!="blocked"
                or not qid or qid in ids or not isinstance(kind,str) or kind not in REVIEW_LABELS
                or impact is None or impact!=pending_roots[tid]):
            return None
        if qid in exact:
            x=exact[qid]
            if (x.get("task_id")!=tid or x.get("kind")!=kind or x.get("state")!="open"
                    or x.get("choice") is not None or x.get("answer_ref") is not None):
                return None
        ids.add(qid)
        valid.setdefault(tid,[]).append(dict(question_id=qid,category=REVIEW_LABELS[kind][0],
            label=REVIEW_LABELS[kind][1],pending_tasks_also_waiting=impact))
    return valid


def _attention_kind(state, questions, waiting_dependency, advisory=()):
    if questions:
        return "recorded_review"
    if advisory:
        return "diagnostic_review"
    if state in {"blocked","failed","unverified","unknown"}:
        return "inspect"
    if state == "pending" and waiting_dependency:
        return "dependency"
    return "none"


def make_view_model(report=None, status=None):
    """Reduce reports to bounded UI presentation data.

    Both inputs may exist only for the same explicit shift ID. The status
    snapshot contributes queue state/dependencies; acceptance always comes
    from the report. It does not verify receipts or infer current provider
    state. App data is rendered only through safe text-node DOM APIs.
    """
    r, s = _dict(report), _dict(status)
    if not r and not s:
        raise ValueError("provide a report or an explicit status snapshot")
    run = _id(r.get("run_id", r.get("shift_id"))) or _id(s.get("shift_id", s.get("run_id")))
    if run is None:
        raise ValueError("missing valid shift identity")
    if r and s and (_id(r.get("run_id", r.get("shift_id"))) != run or
                    _id(s.get("shift_id", s.get("run_id"))) != run):
        raise ValueError("report and status are from different or unknown shifts")
    rr, known_report = _source_rows(r)
    ss, known_status = _source_rows(s)
    rm = {_id(t.get("task_id", t.get("id"))):t for t in rr}
    sm = {_id(t.get("task_id", t.get("id"))):t for t in ss}
    order = list(sm) + [k for k in rm if k not in sm]
    synthetic = _sim(r) or _sim(s) or any(t.get("simulated") is True or t.get("fixture") is True for t in rr + ss)
    level = r.get("verification_mode")
    tasks = []
    events = _list(s.get("events", r.get("events")))
    raw_reviews = _list(s.get("review_queue"))
    reviews = raw_reviews[:100]
    ready,ready_consistent = _scheduler_readiness(s,sm)
    ready_known=isinstance(s.get("ready"),(list,tuple))
    recovery_required=s.get("recovery_required") is True
    recovery_known=type(s.get("recovery_required")) is bool
    declared_reviews = _int(s.get("review_count"))
    review_index_consistent = len(raw_reviews) <= 100 and (declared_reviews is None or declared_reviews >= len(reviews))
    if not review_index_consistent:
        reviews = []
    advisory_map=_validated_queue_insight(s,sm,ready,ready_consistent,reviews) if review_index_consistent else None
    for tid in order:
        a, q = rm.get(tid, {}), sm.get(tid, {})
        rs, qs = _state(a.get("status")), _state(q.get("status", q.get("state")))
        current = qs if q else rs
        # Report may predate the status snapshot; an observed mismatch is
        # never independently-verified in this UI.
        independent = (rs == "verified" and level == "independent_records"
                       and a.get("verification_level") == "independent_record"
                       and not synthetic and _oid(a.get("commit")) is not None
                       and _id(a.get("worktree_id")) is not None
                       and (not s or (bool(q) and qs in ("verified", "completed", "succeeded")
                                      and _oid(q.get("commit")) == _oid(a.get("commit"))
                                      and _id(q.get("worktree_id")) == _id(a.get("worktree_id")))))
        if current in ("verified", "completed", "succeeded"):
            current = "verified" if independent else "reported"
        if current == "unverified" and not q:
            current = "unverified"
        combined = {**a, **q, "task_id":tid}
        combined["status"] = current
        task_events = [x for x in events if isinstance(x, dict) and x.get("task_id") == tid][-15:]
        note, hint = _review_note(combined, task_events)
        if current == "reported":
            note = ("Matched fixture records" if synthetic and rs == "verified" else
                    ("Manifest matches, not independently verified" if rs == "verified" else "Completion reported"))
            hint = "Read the evidence; no live merge authorization."
        questions = _open_reviews(reviews, tid, q, current)
        advisory=(advisory_map or {}).get(tid,[])
        for question in questions:
            entry=next((x for x in advisory if x["question_id"]==question["question_id"]),None)
            if entry:
                question["pending_tasks_also_waiting"]=entry["pending_tasks_also_waiting"]
        known_ids={x["question_id"] for x in questions}
        diagnostic_only=[x for x in advisory if x["question_id"] not in known_ids]
        if current == "blocked" and questions:
            labels = list(dict.fromkeys(x["label"] for x in questions))
            note = " · ".join(labels) + " recorded open"
            hint = "Inspect the recorded request; no live state or ability to answer from this snapshot."
        elif current == "blocked" and diagnostic_only:
            note="Prioritized review reference"
            hint="Diagnostic only: exact native attempt/reference not attached. Inspect the provider; no reply capability."
        elif current == "blocked":
            hint = "No validated open question in this snapshot. " + hint
        dependency_ids = [d for d in _list(q.get("dependencies", q.get("deps", a.get("dependencies"))))[:30] if _id(d)]
        dependency_wait = (current == "pending" and bool(q) and bool(dependency_ids) and
                           any(_state(_dict(sm.get(dep)).get("status",_dict(sm.get(dep)).get("state"))) not in
                               ("succeeded","verified","completed") for dep in dependency_ids))
        if current == "pending" and q:
            note = ("Recovery review required before dispatch" if recovery_required else
                    "Readiness metadata inconsistent" if ready_known and not ready_consistent else
                    "Recovery status unknown; no dispatch readiness claim" if ready_consistent and tid in ready and not recovery_known else
                    "Ready to run" if ready_consistent and tid in ready and not dependency_wait else
                    "Waiting for dependencies" if dependency_wait else
                    "Pending; readiness not established")
            hint = "Local fixture readiness only; no live dispatch from the UI."
        if independent:
            note, hint = "Independently checked in this report", "Re-check live identity before authorizing anything."
        checks = []
        for name,c in list(_dict(a.get("checks")).items())[:30]:
            c = _dict(c)
            outcome = _txt(c.get("outcome"), "Unknown")
            if outcome not in ("passed","failed","skipped"):
                outcome = "Unknown"
            provenance = ("Fixture record" if synthetic else
                          "Independent record" if c.get("verification_level") == "independent_record" else
                          "Manifest record only")
            checks.append({"name": _txt(name, "Unnamed check"), "outcome":outcome,
                           "provenance":provenance, "exit":_int(c.get("exit_code"))})
        branch = _id(q.get("worktree_id")) if q else _id(a.get("worktree_id"))
        commit = _oid(q.get("commit")) if q else _oid(a.get("commit"))
        target_match = not (a and q) or (
            _id(a.get("worktree_id")) == branch and _oid(a.get("commit")) == commit)
        target_preview = bool(branch and commit and target_match and (not s or bool(q)))
        target_note = ("Exact snapshot revision" if target_preview else
                       "Task absent from current status snapshot" if s and not q else
                       "Report and status targets differ or current identity is missing" if a and q else
                       "Exact target unavailable")
        task_events = [{"at": _txt(e.get("at", e.get("timestamp")), "Time unknown"),
                        "kind": _txt(e.get("kind", e.get("type")), "Event"),
                        "detail": _txt(e.get("detail"), "Not recorded")} for e in task_events]
        files = a.get("changed_files")
        tasks.append({"id":tid,"title":_txt(q.get("title",a.get("title")),tid), "status":current,
                      "note":_txt(note), "hint":_txt(hint),
                      "worktree":branch, "commit":commit, "checks":checks,
                      "events":task_events, "dependencies":dependency_ids,
                      "review_questions":questions,
                      "diagnostic_reviews":diagnostic_only,
                      "review_impact":max((x["pending_tasks_also_waiting"] for x in advisory),default=None),
                      "attention":_attention_kind(current,questions,dependency_wait,diagnostic_only),
                      "target_note":target_note,
                      "changed":len(files) if isinstance(files,list) else None,
                      "problems":[_txt(w) for w in _list(a.get("problems"))[:20] if _txt(w)],
                      "video_reported":sum(1 for m in _list(a.get("media")) if _dict(m).get("kind")=="demo_video"),
                      "decision_preview":target_preview, "merge_preview":independent and target_preview})
    # A report explicitly contradicting its own independent count cannot be
    # presented as verified. Keep evidence visible, but disable merge preview.
    expected = _int(r.get("independently_verified"))
    observed = sum(t["merge_preview"] for t in tasks)
    if level == "independent_records" and (expected is None or expected != observed):
        for task in tasks:
            if task["merge_preview"]:
                task["status"] = "reported"
                task["note"] = "Independent count missing or inconsistent with current snapshot"
                task["hint"] = "Rebuild the evidence report before authorizing."
                task["merge_preview"] = False
    for task in tasks:
        task["dependency_states"] = []
        for dep in task["dependencies"]:
            match = sm.get(dep)
            if not match:
                status_label = "unknown"
            else:
                status_label = _state(match.get("status",match.get("state")))
            task["dependency_states"].append(dict(id=dep, status=status_label))
    complete_inventory = known_status or known_report
    requested = _int(r.get("requested",s.get("requested")))
    if requested is not None and requested != len(tasks):
        complete_inventory = False
    if known_report and known_status and set(rm) != set(sm):
        complete_inventory = False
    cnt = lambda st: sum(t["status"] == st for t in tasks) if complete_inventory else None
    cost = _dict(r.get("cost"))
    amount = (_num(cost.get("usd")) if cost.get("status") == "measured" and _txt(cost.get("source"))
              else None)
    changes = _dict(r.get("changes"))
    usage = _dict(s.get("budget", s.get("usage")))
    fixture_budget = _dict(s.get("fixture_budget"))
    return {"schema":"dawn-offline-app-v1","run":run, "simulated":synthetic,
            "status_snapshot":bool(s), "verification_mode":_txt(level,"Not available"),
            "elapsed":_num(r.get("elapsed_wall_seconds")),"started":_txt(r.get("started_at")),
            "ended":_txt(r.get("ended_at")),"cost":amount,
            "budget_limit":_num(usage.get("max_cost_usd",usage.get("cost_limit_usd"))),
            "fixture_cap":_num(fixture_budget.get("cap_units")),
            "fixture_used":_num(fixture_budget.get("known_used_units")),
            "fixture_reserved":_num(fixture_budget.get("reserved_units")),
            "recovery_required":recovery_required,
            "recovery_known":recovery_known,
            "readiness_consistent":ready_consistent,
            "queue_insight_valid":advisory_map is not None,
            "review_count":declared_reviews,
            "review_index_consistent":review_index_consistent,
            "recorded_reviews":sum(len(t["review_questions"]) for t in tasks),
            "diagnostic_reviews":sum(len(t["diagnostic_reviews"]) for t in tasks),
            "captured_at":_txt(s.get("captured_at",s.get("snapshot_at"))) if s else _txt(r.get("generated_at",r.get("ended_at"))),
            "capture_source":"Status snapshot" if s else "Evidence report",
            "inventory_complete":complete_inventory,
            "changed":_int(changes.get("count")), "known_changed":_int(changes.get("known_count")),
            "total":len(tasks) if complete_inventory else requested,
            "verified":cnt("verified"),"reported":cnt("reported"),
            "blocked":cnt("blocked"),"failed":cnt("failed"), "running":cnt("running"),
            "tasks":tasks}


def render_app(report=None, status=None) -> str:
    model = make_view_model(report, status)
    payload = json.dumps(model, ensure_ascii=True, separators=(",", ":"), allow_nan=False)
    payload = payload.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")
    script = (STATIC / "app.js").read_text(encoding="utf-8")
    css = (STATIC / "app.css").read_text(encoding="utf-8")
    template = (STATIC / "app.html").read_text(encoding="utf-8")
    # Exact script bytes allowed by CSP. No inline handler, external load or
    # connect-src, file browsing, frame, form submission, or eval is needed.
    digest = base64.b64encode(sha256(script.encode()).digest()).decode()
    return template.replace("{{SCRIPT_HASH}}", digest).replace("{{STYLE}}", css).replace("{{SCRIPT}}", script).replace("{{DATA}}", payload)


def read_snapshot(path):
    with Path(path).open("rb") as stream:
        data = stream.read(MAX_JSON + 1)
    if len(data)>MAX_JSON:
        raise ValueError("snapshot exceeds 8 MiB")
    record=json.loads(data)
    if not isinstance(record,dict):
        raise ValueError("snapshot must be an object")
    return record


def main(argv=None):
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--report",type=Path)
    p.add_argument("--status",type=Path)
    p.add_argument("--demo",action="store_true")
    p.add_argument("--output",type=Path,required=True,help="new file; existing files never overwritten")
    a=p.parse_args(argv)
    if a.demo and (a.report or a.status) or not (a.demo or a.report or a.status):
        p.error("use --demo alone or --report/--status")
    try:
        if a.output.exists():
            raise ValueError("output already exists")
        if a.demo:
            from .demo import run_demo
            with TemporaryDirectory(prefix="dawn-app-fixture-") as d:
                r=run_demo(Path(d)/"shift")
                r["simulated"]=True
                html=render_app(r)
        else:
            html=render_app(read_snapshot(a.report) if a.report else None,
                            read_snapshot(a.status) if a.status else None)
        with a.output.open("x",encoding="utf-8") as f:
            f.write(html)
    except (OSError,ValueError) as err:
        p.exit(2, f"dawn.app_preview: {err}\n")
    print("Offline preview written:",a.output)
    return 0


if __name__ == "__main__":
    sys.exit(main())
