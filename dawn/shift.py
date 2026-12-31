"""Durable offline DAWN shift CLI. No model, external action or live provider.

  python -m dawn.shift init /tmp/dawn-my-shift [--config tasks.json]
  python -m dawn.shift status /tmp/dawn-my-shift
  python -m dawn.shift step /tmp/dawn-my-shift [--event-id my-stable-id]
  python -m dawn.shift recover /tmp/dawn-my-shift

Init exclusively creates a disposable fixture repo and owner-only state. Older
shift schemas without per-store binding seals cannot reopen or be silently
migrated; inspect them separately. Config
is a JSON object: max_fixture_units (positive integer), tasks (in dependency
order), each with id/title/deps/fixture ("verify", "approval", "fail-check") and
units (positive synthetic budget units). No commands, user checkout, secrets,
or provider credentials are accepted. Start with the default three-task demo.

Each step persists its intent before any dispatch. Duplicate event IDs never
dispatch twice. Recovery reconciles native-review metadata and parks other
interrupted fixture attempts, never continues their commands. An interrupted
budget reservation remains unresolved. A local Unix advisory lock excludes
concurrent instances of this trusted CLI, but is NOT an OS sandbox or an
atomic transaction across provider/queue/budget/journal DBs. Live execution
remains unavailable until those gates and actual dispatch can be serialized.
Only fixed local Git setup/identity calls and the built-in read-only file-hash
verifier run. No native permissions are answered, and no live grants issued.
"""
from __future__ import annotations

import argparse
from contextlib import ExitStack, contextmanager
from dataclasses import asdict
from datetime import datetime, timezone
import fcntl
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import uuid

from . import acceptance
from .budget import BudgetLedger
from .decisions import DecisionStore
from .demo import _git
from .evidence import build_report
from .provider import Binding, FixtureTransport, ProviderError, ProviderStore
from .queue_insight import inspect_queue, QueueInspectionLimit
from .supervisor import preview_local_admission, reconcile_offline_native_approval
from .workspace import CheckoutIdentity, Worktree, create_worktree, inspect_worktree

_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}\Z")
_LAYOUT = ("queue.sqlite3", "providers.sqlite3", "budget.sqlite3", "controller.sqlite3")
_PAYLOAD = b"DAWN offline acceptance fixture\n"
_HASH = sha256(_PAYLOAD).hexdigest()
_MAX_JSON = 512 * 1024
_SCHEMA = """
CREATE TABLE IF NOT EXISTS manifest_seal (
    singleton INTEGER PRIMARY KEY CHECK(singleton=1), digest TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS operations (
    seq INTEGER PRIMARY KEY, event_id TEXT NOT NULL UNIQUE, kind TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('started','done','interrupted')),
    run_id TEXT, result TEXT
);
"""


def _now():
    return datetime.now(timezone.utc).isoformat()


def _id(value, field="id"):
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise ValueError(f"invalid {field}: use a short alphanumeric ID")
    return value


def _integer(value, max_value=10**9):
    if type(value) is not int or not 1 <= value <= max_value:
        raise ValueError("positive integer outside allowed range")
    return value


def default_config():
    return {"max_fixture_units": 20, "tasks": [
        {"id": "needs-review", "title": "Native permission request", "deps": [], "fixture": "approval", "units": 4},
        {"id": "verify-note", "title": "Verify pinned fixture file", "deps": [], "fixture": "verify", "units": 4},
        {"id": "dependent", "title": "Wait for earlier decision", "deps": ["needs-review"], "fixture": "verify", "units": 4}]}


def validate_config(raw):
    if not isinstance(raw, dict) or set(raw) != {"max_fixture_units", "tasks"}:
        raise ValueError("config requires only max_fixture_units and tasks")
    cap = _integer(raw["max_fixture_units"])
    tasks = raw["tasks"]
    if not isinstance(tasks, list) or not 1 <= len(tasks) <= 100:
        raise ValueError("configure 1–100 fixture tasks")
    seen, clean = set(), []
    for task in tasks:
        if not isinstance(task, dict) or set(task) != {"id", "title", "deps", "fixture", "units"}:
            raise ValueError("each task requires id/title/deps/fixture/units only")
        tid = _id(task["id"], "task id")
        title, deps, mode = task["title"], task["deps"], task["fixture"]
        if (tid in seen or not isinstance(title, str) or not title.strip() or
                len(title) > 160 or not title.isprintable()):
            raise ValueError("duplicate task ID or invalid title")
        if (not isinstance(deps, list) or not all(isinstance(d, str) and d in seen for d in deps)
                or len(set(deps)) != len(deps)):
            raise ValueError("dependencies must reference earlier tasks, without duplicates")
        if mode not in ("verify", "approval", "fail-check"):
            raise ValueError("unsupported fixture type")
        units = _integer(task["units"])
        seen.add(tid)
        clean.append({"id": tid, "title": title, "deps": deps[:], "fixture": mode, "units": units})
    return {"max_fixture_units": cap, "tasks": clean}


def _read_json(path, *, private=False):
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(path, flags), "rb") as stream:
        st = os.fstat(stream.fileno())
        if not stat.S_ISREG(st.st_mode) or st.st_size > _MAX_JSON:
            raise ValueError("bounded regular JSON file required")
        if private and (st.st_uid != os.getuid() or st.st_mode & 0o077 or st.st_nlink != 1):
            raise ValueError("shift metadata must be owner-only")
        data = stream.read(_MAX_JSON+1)
    if len(data) > _MAX_JSON:
        raise ValueError("JSON exceeds limit")
    def pairs(items):
        obj = {}
        for key, value in items:
            if key in obj:
                raise ValueError("duplicate JSON field")
            obj[key] = value
        return obj
    return json.loads(data, object_pairs_hook=pairs)


def _write_json(path, data):
    raw = json.dumps(data, sort_keys=True, indent=2).encode()
    if len(raw) > _MAX_JSON:
        raise ValueError("state manifest exceeds limit")
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600), "wb") as f:
        f.write(raw)
        f.flush()
        os.fsync(f.fileno())


def _canonical_root(value, *, create=False):
    root = Path(value).absolute()
    if root != root.resolve(strict=not create):
        raise ValueError("use a canonical directory, not a link")
    if create:
        root.mkdir(mode=0o700, exist_ok=False)
    st = root.lstat()
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
        raise ValueError("owner-only shift directory required")
    return root


def _secure_db(path, *, create=False):
    if create:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
        os.close(fd)
    st = path.lstat()
    if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077 or st.st_nlink != 1:
        raise ValueError("owner-only database required")


def _schema_digest(db):
    rows = db.execute(
        "SELECT type,name,tbl_name,sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' ORDER BY type,name"
    ).fetchall()
    return _manifest_digest([list(r) for r in rows])


def _bind_component(path, shift_id, role):
    # Init must finish this before publishing the manifest. A staged/incomplete
    # shift cannot open. Every existing DB will be read-only validated first.
    db = sqlite3.connect(path, isolation_level=None)
    try:
        db.execute("PRAGMA synchronous=FULL")
        db.execute("CREATE TABLE dawn_shift_binding(singleton INTEGER PRIMARY KEY CHECK(singleton=1),shift_id TEXT NOT NULL,role TEXT NOT NULL)")
        db.execute("INSERT INTO dawn_shift_binding VALUES(1,?,?)",(shift_id,role))
        return _schema_digest(db)
    finally:
        db.close()


def _readonly_component(path, shift_id, role, expected_schema):
    db = sqlite3.connect(path.as_uri()+"?mode=ro",uri=True,timeout=5)
    db.row_factory=sqlite3.Row
    try:
        db.execute("PRAGMA query_only=ON")
        if (db.execute("PRAGMA quick_check").fetchall()[0][0] != "ok"
                or db.execute("PRAGMA foreign_key_check").fetchone() is not None):
            raise ValueError("shift database failed integrity check")
        if _schema_digest(db) != expected_schema:
            raise ValueError("shift database schema missing or changed; no reset")
        marker = db.execute("SELECT shift_id,role FROM dawn_shift_binding WHERE singleton=1").fetchone()
        if marker is None or (marker["shift_id"],marker["role"]) != (shift_id,role):
            raise ValueError("shift database binding missing or changed")
        return db
    except BaseException:
        db.close()
        raise


def _preflight_components(root, doc, cfg):
    """Refuse missing/truncated or inconsistent stores BEFORE opening writable APIs.

    This detects accidental loss and cross-store inconsistencies, not a former
    trusted owner who can deliberately rewrite all records and seals together.
    A partially committed step is expected and remains recoverable: enforce the
    direction of the causal chain, then stricter checks only for done steps.
    """
    schemas=doc["db_schemas"]
    if not isinstance(schemas,dict) or set(schemas)!=set(_LAYOUT):
        raise ValueError("shift database schema seals missing")
    with ExitStack() as stack:
        dbs={}
        for name in _LAYOUT:
            db=_readonly_component(root/name,doc["shift_id"],name,schemas[name])
            stack.callback(db.close)
            dbs[name]=db
        ctrl,queue,providers,budget=(dbs[n] for n in
            ("controller.sqlite3","queue.sqlite3","providers.sqlite3","budget.sqlite3"))
        seal=ctrl.execute("SELECT digest FROM manifest_seal WHERE singleton=1").fetchone()
        if seal is None or seal["digest"]!=_manifest_digest(doc):
            raise ValueError("shift manifest differs from initialized config; use a new shift")
        steps={r["run_id"]:r for r in ctrl.execute("SELECT * FROM operations WHERE kind='step'")}
        if any(rid!=_attempt(r["event_id"]) for rid,r in steps.items()):
            raise ValueError("controller event/run identity mismatch")
        claims={r["run_id"]:r for r in queue.execute("SELECT run_id,task_id,outcome FROM decision_events WHERE op='claim'")}
        runs={r["run_id"]:r for r in queue.execute("SELECT run_id,task_id,phase FROM decision_runs")}
        native={r["run_id"]:r for r in providers.execute("SELECT run_id,binding,status FROM provider_run")}
        metered={r["request"]:r for r in budget.execute("SELECT * FROM dawn_budget_requests")}
        request_ids={rid:sha256(rid.encode()).hexdigest() for rid in steps}
        if (not set(claims)<=set(steps) or not set(runs)<=set(claims)
                or not set(native)<=set(runs) or not set(metered)<=set(request_ids.values())
                or any(request_ids[rid] in metered and rid not in runs for rid in steps)):
            raise ValueError("orphan queue, provider or budget records; no recovery replay")
        tasks={r["id"]:r["status"] for r in queue.execute("SELECT id,status FROM tasks")}
        spec={r["id"]:r for r in cfg["tasks"]}
        phase_status={"running":"running","parked":"blocked","interrupted":"blocked",
                      "succeeded":"succeeded","failed":"failed"}
        known_tasks=set()
        for rid,run in runs.items():
            tid=run["task_id"]
            if (tid in known_tasks or claims[rid]["task_id"]!=tid or claims[rid]["outcome"]!="dispatched"
                    or tasks.get(tid)!=phase_status[run["phase"]]):
                raise ValueError("queue run and task/claim state disagree")
            known_tasks.add(tid)
            request=metered.get(request_ids[rid])
            if request is not None and request["token_bound"]!=str(spec[tid]["units"]):
                raise ValueError("fixture budget reservation differs from task config")
            if rid in native:
                if request is None:
                    raise ValueError("provider attempt lacks durable budget reservation")
                ident=json.loads(native[rid]["binding"])
                if (ident.get("run_id"),ident.get("task_id"),ident.get("provider"),
                        ident.get("worktree"),ident.get("head"))!=(rid,tid,"fixture",
                         doc["handles"][tid]["path"], doc["handles"][tid]["base"]):
                    raise ValueError("provider and queue binding mismatch")
        if any(tid not in known_tasks and state!="pending" for tid,state in tasks.items()):
            raise ValueError("task status lacks durable attempt")
        for rid,claim in claims.items():
            if (claim["outcome"]=="dispatched") != (rid in runs):
                raise ValueError("dispatch event is missing its durable run")
        for rid,op in steps.items():
            if op["state"]!="done":
                continue
            if rid not in claims:
                raise ValueError("completed controller operation lacks durable claim")
            result=json.loads(op["result"])
            outcome=result.get("outcome")
            if result.get("run_id")!=rid or result.get("event_id")!=op["event_id"]:
                raise ValueError("controller result identity mismatch")
            if outcome=="no_ready_task":
                if rid in runs or claims[rid]["outcome"]!="empty":
                    raise ValueError("empty operation contradicts queue")
                continue
            if rid not in runs or result.get("task_id")!=runs[rid]["task_id"]:
                raise ValueError("completed controller operation is missing its task attempt")
            phase=runs[rid]["phase"]
            if outcome=="blocked" and "reason" in result:
                if phase!="parked" or rid in native or request_ids[rid] in metered:
                    raise ValueError("budget-blocked operation contradicts durable gate")
                continue
            expected={"verified_fixture":("succeeded","provider_reported_complete"),
                      "failed_fixture_check":("failed","provider_reported_complete"),
                      "blocked":("parked","awaiting_native_review")}
            if outcome not in expected or rid not in native or request_ids[rid] not in metered:
                raise ValueError("completed fixture operation lacks provider/budget proof")
            if (phase,native[rid]["status"])!=expected[outcome]:
                raise ValueError("completed fixture outcome contradicts durable stores")
            m=metered[request_ids[rid]]
            if (m["reported"]!=1 or m["actual_tokens"]!=str(spec[runs[rid]["task_id"]]["units"])
                    or m["actual_cost"]!="0"):
                raise ValueError("completed fixture usage settlement missing or inconsistent")


def _controller(path):
    db = sqlite3.connect(path, isolation_level=None, timeout=5)
    db.row_factory = sqlite3.Row
    try:
        db.execute("PRAGMA synchronous=FULL")
        db.executescript(_SCHEMA)
        return db
    except BaseException:
        db.close()
        raise


def _handle_json(handle):
    doc = asdict(handle)
    for field in ("repo", "pool", "path"):
        doc[field] = str(doc[field])
    return doc


def _handle(doc, root, tid):
    if not isinstance(doc, dict) or set(doc) != {"repo","pool","path","task_id","base","branch","identity"}:
        raise ValueError("invalid stored worktree")
    repo, pool, path = (Path(doc[k]) for k in ("repo","pool","path"))
    if (repo != root/"fixture" or pool != root/"pool" or path.parent != pool or doc["task_id"] != tid):
        raise ValueError("stored worktree escapes fixture")
    ident = doc["identity"]
    if not isinstance(ident, dict) or set(ident) != {"linked_gitdir","nodes"} or not isinstance(ident["nodes"],list):
        raise ValueError("immutable worktree identity required")
    return Worktree(repo, pool, path, tid, doc["base"], doc["branch"],
                    CheckoutIdentity(ident["linked_gitdir"], tuple(tuple(n) for n in ident["nodes"])))


def _clock_scope():
    # Shift IDs belong to our local journal, not native provider sessions.
    return "shift-" + uuid.uuid4().hex


def init_shift(directory, config=None):
    config = validate_config(default_config() if config is None else config)
    root = _canonical_root(directory, create=True)
    # Any setup interruption leaves an incomplete exclusive directory; no
    # automatic recursive removal, reuse or overwrite.
    for db in _LAYOUT:
        _secure_db(root/db, create=True)
    _secure_db(root/"controller.lock", create=True)
    repo = root/"fixture"
    repo.mkdir(mode=0o700)
    evidence = root/"evidence"
    evidence.mkdir(mode=0o700)
    _git(repo, "init", "--initial-branch=main")
    (repo/"note.txt").write_bytes(_PAYLOAD)
    _git(repo, "add", "--", "note.txt")
    _git(repo, "commit", "-m", "Offline fixture seed")
    base = _git(repo, "rev-parse", "HEAD").decode().strip()
    shift, started = _clock_scope(), _now()
    handles, plans = {}, {}
    with ExitStack() as stack:
        q = stack.enter_context(DecisionStore(root/"queue.sqlite3"))
        stack.enter_context(ProviderStore(root/"providers.sqlite3"))
        stack.enter_context(BudgetLedger(root/"budget.sqlite3", max_tokens=config["max_fixture_units"]))
        ctrl = _controller(root/"controller.sqlite3")
        stack.callback(ctrl.close)
        for item in config["tasks"]:
            tid = item["id"]
            h = create_worktree(repo, root/"pool", tid, base)
            handles[tid] = _handle_json(h)
            q.add_task(item["title"], task_id=tid, deps=item["deps"], worktree=str(h.path))
            if item["fixture"] != "approval":
                argv = acceptance.file_sha256_argv("note.txt", "0"*64 if item["fixture"] == "fail-check" else _HASH)
                plans[tid] = acceptance.declare_acceptance(
                    evidence, h, run_id=shift, builder_id="fixture-builder",
                    verifier_id="fixture-verifier", criteria=[{"name":"fixture.note",
                    "description":"Check committed fixture file hash","argv":argv}])
        db_nodes = {}
        for name in _LAYOUT + ("controller.lock",):
            st = (root/name).stat()
            db_nodes[name] = [st.st_dev,st.st_ino]
        schemas={name:_bind_component(root/name,shift,name) for name in _LAYOUT}
        manifest = {"schema":2,"mode":"offline_fixture","shift_id":shift,
                    "started_at":started,"config":config,"handles":handles,"plans":plans,
                    "db_nodes":db_nodes,"db_schemas":schemas}
        ctrl.execute("INSERT INTO manifest_seal VALUES(1,?)",(_manifest_digest(manifest),))
    _write_json(root/"shift.json",manifest)
    return shift_status(root)


@contextmanager
def _open(directory):
    root = _canonical_root(directory)
    # Open only pre-existing owner-created state, never a substitute empty DB.
    for name in _LAYOUT + ("controller.lock",):
        _secure_db(root/name)
    with os.fdopen(os.open(root/"controller.lock", os.O_RDWR | os.O_NOFOLLOW), "rb+") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError("another shift command is active") from exc
        doc = _read_json(root/"shift.json", private=True)
        if (not isinstance(doc, dict) or set(doc) != {"schema","mode","shift_id","started_at","config","handles","plans","db_nodes","db_schemas"}
                or doc["schema"] != 2 or doc["mode"] != "offline_fixture"):
            raise ValueError("incomplete or unsupported shift")
        db_nodes = {}
        for name in _LAYOUT + ("controller.lock",):
            st = (root/name).stat()
            db_nodes[name] = [st.st_dev,st.st_ino]
        if doc["db_nodes"] != db_nodes:
            raise ValueError("shift database identity changed; no automatic reset")
        if not isinstance(doc["plans"],dict):
            raise ValueError("invalid receipt plan manifest")
        cfg = validate_config(doc["config"])
        ids = {t["id"] for t in cfg["tasks"]}
        if not isinstance(doc["handles"], dict) or set(doc["handles"]) != ids:
            raise ValueError("stored task configuration differs from worktrees")
        handles = {i: _handle(doc["handles"][i],root,i) for i in ids}
        _preflight_components(root,doc,cfg)
        with ExitStack() as stack:
            q = stack.enter_context(DecisionStore(root/"queue.sqlite3"))
            p = stack.enter_context(ProviderStore(root/"providers.sqlite3"))
            budget = stack.enter_context(BudgetLedger(root/"budget.sqlite3",max_tokens=cfg["max_fixture_units"]))
            ctrl = _controller(root/"controller.sqlite3")
            stack.callback(ctrl.close)
            seal = ctrl.execute("SELECT digest FROM manifest_seal WHERE singleton=1").fetchone()
            if seal is None or seal["digest"] != _manifest_digest(doc):
                raise ValueError("shift manifest differs from initialized config; use a new shift")
            rows = q.list_tasks()
            expected = [(t["id"], t["title"], tuple(t["deps"]), str(handles[t["id"]].path)) for t in cfg["tasks"]]
            if [(t.id,t.title,t.dependencies,t.worktree) for t in rows] != expected:
                raise ValueError("durable queue differs from initialized task definitions")
            yield root, doc, cfg, handles, q, p, budget, ctrl


def _manifest_digest(value):
    # Detect accidental replacement/edits, not malicious owner DB rewriting.
    return sha256(_json_result(value).encode()).hexdigest()


def _json_result(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _summary(doc,cfg,q,budget,ctrl):
    tasks = q.list_tasks()
    states = {t.id:t.status for t in tasks}
    counts = {k:sum(t.status==k for t in tasks) for k in
              ("pending","running","blocked","succeeded","failed")}
    review = q.blocked_questions()
    ready = [t.id for t in tasks if t.status == "pending"
             and all(states[x] == "succeeded" for x in t.dependencies)]
    # The caller holds the existing trusted controller lock. Use the full
    # Task/Question snapshot, not the already-truncated UI review payload.
    # A diagnostic size bound must not hide basic queue status or mutate it.
    try:
        view = inspect_queue(tasks, review, review_preview_limit=10)
    except QueueInspectionLimit:
        insight = {"available":False, "reason":"diagnostic_budget_exceeded"}
    else:
        if list(view.ready_task_ids) != ready or view.open_questions != len(review):
            raise ValueError("queue diagnostics and scheduler snapshot disagree")
        insight = {"available":True, **asdict(view)}
    snap = budget.snapshot()
    recent = [dict(r) for r in ctrl.execute(
        "SELECT event_id,kind,state,run_id,result FROM operations ORDER BY seq DESC LIMIT 10")]
    for r in recent:
        r["result"] = None if r["result"] is None else json.loads(r["result"])
    return {"mode":"offline_fixture","live_ready":False,"shift_id":doc["shift_id"],
            "requested":len(tasks),"counts":counts,"provider_calls":0,
            "fixture_budget":{"cap_units":cfg["max_fixture_units"],
                              "known_used_units":snap.known_tokens_spent,
                              "reserved_units":snap.reserved_tokens,
                              "pending_reservations":snap.pending,
                              "unreconciled":snap.unreconciled},
            "real_provider_cost":"not incurred by offline fixture",
            "success_semantics":"historical built-in fixture check; not current live acceptance",
            "ready":ready, "queue_insight":insight,
            "tasks":[{"id":t.id,"title":t.title,"status":t.status,"deps":list(t.dependencies)} for t in tasks],
            "review_count":len(review),"review_queue":[asdict(r) for r in review[:10]],
            "recovery_required":(counts["running"] > 0 or
               ctrl.execute("SELECT 1 FROM operations WHERE state='started'").fetchone() is not None),
            "recent_operations":recent}


def shift_status(directory):
    with _open(directory) as (_,doc,cfg,_,q,_,budget,ctrl):
        return _summary(doc,cfg,q,budget,ctrl)


def _previous(ctrl,event_id,kind):
    row = ctrl.execute("SELECT * FROM operations WHERE event_id=?", (event_id,)).fetchone()
    if row is not None and row["kind"] != kind:
        raise ValueError("event ID belongs to another operation")
    return row


def _replay(row):
    result = json.loads(row["result"]) if row["result"] is not None else {"outcome":"interrupted"}
    return {**result,"replayed":True}


def _mark(ctrl,event_id,result,state="done"):
    ctrl.execute("UPDATE operations SET state=?,result=? WHERE event_id=?",
                 (state,_json_result(result),event_id))
    return result


def _attempt(event_id):
    return "run-" + sha256(event_id.encode()).hexdigest()


def _binding(h, run_id):
    # Persisted run ID defines fixture-only thread/turn identifiers. Same run
    # never registers another provider attempt; head is pinned at fixture base.
    return Binding(h,h.base,run_id,"fixture","thread-"+run_id[4:],"turn-"+run_id[4:])


def shift_step(directory,event_id=None):
    event_id = _id(uuid.uuid4().hex if event_id is None else event_id,"event ID")
    with _open(directory) as (root,doc,cfg,handles,q,p,budget,ctrl):
        previous = _previous(ctrl,event_id,"step")
        if previous is not None:
            if previous["state"] == "started":
                raise RuntimeError("event interrupted; recover before further work")
            return _replay(previous)
        if (ctrl.execute("SELECT 1 FROM operations WHERE state='started'").fetchone()
                or any(t.status=="running" for t in q.list_tasks())):
            raise RuntimeError("interrupted shift requires recover")
        run_id = _attempt(event_id)
        # Autocommit durable intent. Never automatically replay a started event.
        ctrl.execute("INSERT INTO operations(event_id,kind,state,run_id) VALUES(?,'step','started',?)",
                     (event_id,run_id))
        claim = q.claim(run_id,"claim-"+run_id[4:])
        base = {"mode":"offline_fixture","event_id":event_id,"run_id":run_id,"live_ready":False,"replayed":False}
        if claim is None:
            return _mark(ctrl,event_id,{**base,"outcome":"no_ready_task"})
        tid = claim.task.id
        item = next(t for t in cfg["tasks"] if t["id"]==tid)
        base["task_id"] = tid
        reserved = budget.reserve(run_id,tokens=item["units"])
        if not reserved.admitted:
            q.park(tid,run_id,"budget-"+run_id[4:],"ambiguous_scope","fixture-budget","budget-park-"+run_id[4:])
            return _mark(ctrl,event_id,{**base,"outcome":"blocked","reason":reserved.reason})
        binding = _binding(handles[tid],run_id)
        p.register(binding)
        p.ingest(binding,FixtureTransport.event(binding,1,"started"))
        if not preview_local_admission(q,p,binding).eligible_for_local_review:
            raise RuntimeError("fixture identity or provider state unavailable; recover without replay")
        if item["fixture"] == "approval":
            p.ingest(binding,FixtureTransport.event(binding,2,"approval_required",approval="command"))
            review = reconcile_offline_native_approval(q,p,binding)
            if review.outcome != "native_review":
                raise RuntimeError("native fixture review not reconciled")
            budget.settle(run_id,tokens=item["units"],cost_usd="0")
            return _mark(ctrl,event_id,{**base,"outcome":"blocked","question_id":review.question_id})
        p.ingest(binding,FixtureTransport.event(binding,2,"completed"))
        h,ref = handles[tid],doc["plans"][tid]
        argv = acceptance.file_sha256_argv("note.txt","0"*64 if item["fixture"]=="fail-check" else _HASH)
        receipt = acceptance.run_declared_check(root/"evidence",ref,h,name="fixture.note",
                      verifier_id="fixture-verifier",supervisor_argv=argv)
        identity = {"task_id":tid,"worktree_id":h.branch,"commit":inspect_worktree(h).head}
        report = build_report(doc["shift_id"],[{**identity,"state":"completed","required_checks":["fixture.note"]}],
                  [{**identity,"run_id":doc["shift_id"],"changed_files":[],"checks":[receipt]}],
                  started_at=doc["started_at"],ended_at=_now(),evidence_root=root/"evidence",
                  acceptance_plans={tid:ref},worktrees={tid:h},simulated=True)
        status = report["tasks"][0]["status"]
        if status not in ("verified","failed"):
            raise RuntimeError("independent fixture receipt not validated; recover without replay")
        q.finish(tid,run_id,"succeeded" if status=="verified" else "failed","finish-"+run_id[4:])
        budget.settle(run_id,tokens=item["units"],cost_usd="0")
        return _mark(ctrl,event_id,{**base,"outcome":"verified_fixture" if status=="verified" else "failed_fixture_check",
                                  "receipt":receipt})


def shift_recover(directory,event_id=None):
    event_id = _id(uuid.uuid4().hex if event_id is None else event_id,"event ID")
    with _open(directory) as (_,doc,_,handles,q,p,_,ctrl):
        old = _previous(ctrl,event_id,"recover")
        if old is not None and old["state"] != "started":
            return _replay(old)
        if old is None:
            ctrl.execute("INSERT INTO operations(event_id,kind,state) VALUES(?,'recover','started')",(event_id,))
        # The fixture-only controller has no persistent workers or live
        # transports. The lock rules out another running controller. Recover
        # from durable review state, then park unknown interrupted attempts.
        # Neither action supplies native stop proof or requeues the task.
        reconciled = 0
        for row in q.runs():
            if row["phase"] != "running":
                continue
            rid,tid = row["run_id"],row["task_id"]
            try:
                state = p.state(rid)
            except ProviderError:
                continue
            if state.requires_native_review:
                result = reconcile_offline_native_approval(q,p,_binding(handles[tid],rid))
                reconciled += int(result.changed)
        interrupted = q.recover("recover-"+sha256(event_id.encode()).hexdigest(),workers_stopped=True)
        abandoned = [r["event_id"] for r in ctrl.execute(
            "SELECT event_id FROM operations WHERE state='started' AND event_id<>?",(event_id,))]
        for abandoned_id in abandoned:
            _mark(ctrl,abandoned_id,{"mode":"offline_fixture","event_id":abandoned_id,
                  "outcome":"interrupted","replayed":False},state="interrupted")
        return _mark(ctrl,event_id,{"mode":"offline_fixture","event_id":event_id,"outcome":"recovered",
                      "native_review_reconciled":reconciled,"interrupted_attempts":interrupted,
                      "counts_scope":"changes observed by this invocation",
                      "abandoned_events":abandoned,"replayed":False,"live_ready":False})


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command",required=True)
    for verb in ("init","status","step","recover"):
        p = sub.add_parser(verb)
        p.add_argument("directory",type=Path)
        if verb=="init":
            p.add_argument("--config",type=Path)
        if verb in ("step","recover"):
            p.add_argument("--event-id")
    args = parser.parse_args(argv)
    try:
        if args.command=="init":
            result=init_shift(args.directory,None if args.config is None else _read_json(args.config))
        elif args.command=="status":
            result=shift_status(args.directory)
        elif args.command=="step":
            result=shift_step(args.directory,args.event_id)
        else:
            result=shift_recover(args.directory,args.event_id)
    except (OSError,ValueError,RuntimeError,sqlite3.Error) as exc:
        parser.exit(2,f"DAWN offline shift: {exc}\n")
    print(json.dumps(result,ensure_ascii=False,indent=2))


if __name__=="__main__":
    main()
