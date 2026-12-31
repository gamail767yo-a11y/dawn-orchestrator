"""Operator-controlled acceptance plans and immutable check records.

These APIs do not execute commands. The trusted scheduler declares the
criteria before dispatch, the trusted verifier begins/finishes each check
around its actual test process, and reporting re-observes Git. Keep this
directory outside all task worktrees in an owner-only directory. A hash
detects changed bytes; it is not authentication against same-UID malicious
writers. The caller must separately enforce execution isolation, verifier
identity, command authority and write-exclusion. Tracked regular-file bytes and executable bits must exactly match the Git
commit. Index flags that suppress status checks, symlinks, submodules and
over-limit inventories are unsupported and fail closed. Ignored files,
external services, environment/toolchain inputs and test quality are not
attested.

See tests/test_evidence.py for running an actual fixed local Git verification
with begin_check / finish_check. No dependency, deployment or model calls.
"""
from __future__ import annotations

from dataclasses import dataclass
from contextlib import contextmanager
import fcntl
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import subprocess
import sys
from uuid import uuid4

from .workspace import Worktree, WorkspaceError, inspect_worktree, _git

_ID = re.compile(r"[A-Za-z0-9_.:/-]{1,200}\Z")
_OID = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")
_SHA = re.compile(r"[0-9a-f]{64}\Z")
_FILENAME = re.compile(r"[A-Za-z0-9_.-]{1,200}\Z")
_MAX_JSON = 256 * 1024
_MAX_LOG = 16 * 1024 * 1024


def _now():
    return datetime.now(timezone.utc).isoformat()


def _date(value):
    if not isinstance(value, str):
        raise ValueError("timestamp missing")
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.utcoffset() is None:
        raise ValueError("timezone required")
    return dt


def _id(value):
    return isinstance(value, str) and _ID.fullmatch(value) is not None


def _digest(data):
    return hashlib.sha256(data).hexdigest()


def _root(directory, worktree=None):
    raw = Path(directory).absolute()
    path = raw.resolve(strict=True)
    s = path.stat()
    if (path != raw or not path.is_dir() or s.st_uid != os.getuid() or
            s.st_mode & 0o077):
        raise ValueError("canonical owner-only evidence directory required")
    if worktree is not None:
        for x in (worktree.repo, worktree.pool, worktree.path):
            x = Path(x).resolve(strict=True)
            if path.is_relative_to(x) or x.is_relative_to(path):
                raise ValueError("evidence directory must be separate from worktrees and repo")
    return path


def _fetch_private(root, name, limit):
    if not isinstance(name, str) or not _FILENAME.fullmatch(name) or name in (".", ".."):
        raise ValueError("artifact path invalid")
    with os.fdopen(os.open(root / name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as f:
        st = os.fstat(f.fileno())
        if (not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or
                st.st_mode & 0o077 or st.st_nlink != 1 or st.st_size > limit):
            raise ValueError("private regular artifact required")
        data = f.read(limit + 1)
    if len(data) > limit:
        raise ValueError("artifact exceeds limit")
    return data


def _private_bytes(root, ref, *, limit=_MAX_JSON):
    if not isinstance(ref, dict):
        raise ValueError("artifact reference required")
    name, sha = ref.get("path"), ref.get("sha256")
    if not isinstance(sha, str) or not _SHA.fullmatch(sha):
        raise ValueError("artifact SHA-256 invalid")
    data = _fetch_private(root, name, limit)
    if _digest(data) != sha:
        raise ValueError("artifact digest mismatch")
    return data

def _pairs(pairs):
    out = {}
    for k, v in pairs:
        if k in out:
            raise ValueError("duplicate JSON property")
        out[k] = v
    return out


def _read(root, ref):
    data = json.loads(_private_bytes(root, ref), object_pairs_hook=_pairs)
    if not isinstance(data, dict):
        raise ValueError("expected JSON object")
    return data


def _write(root, name, data):
    ref = {"path": name, "sha256": _digest(data)}
    with os.fdopen(os.open(root / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                           0o600), "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    # Flush directory entry too. Durable under the usual local POSIX semantics.
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
    return ref


def _write_json(root, name, doc):
    data = json.dumps(doc, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), allow_nan=False).encode()
    if len(data) > _MAX_JSON:
        raise ValueError("JSON artifact exceeds size limit")
    return _write(root, name, data)


_LEDGER_HEAD="receipt-ledger-head.json"
_LEDGER_LOCK="receipt-ledger.lock"
_LEDGER_EMPTY=_digest(b"dawn-receipt-ledger-v1")


def _chain_next(chain,sequence,sha):
    return _digest(f"{chain}:{sequence}:{sha}".encode("ascii"))


def _raw_receipt_names(root):
    names=sorted(x.name for x in root.iterdir() if re.fullmatch(r"receipt-[0-9]{20}\.json",x.name))
    if len(names)>2048 or any(re.fullmatch(r"check-[0-9a-f]{32}\.json",x.name) for x in root.iterdir()):
        raise ValueError("receipt inventory exceeds limit or contains unsealed legacy proofs")
    return names


@contextmanager
def _ledger_guard(root, *, initialize=False):
    """Supervisor-only permanent lock and high-water seal. Never repair silently."""
    lock=root/_LEDGER_LOCK
    if not os.path.lexists(lock):
        if (not initialize or os.path.lexists(root/_LEDGER_HEAD) or _raw_receipt_names(root)
            or any(x.name.startswith("plan-") for x in root.iterdir())):
            raise ValueError("durable receipt lock missing; fresh supervised run required")
        try:
            fd=os.open(lock,os.O_RDWR|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
        except FileExistsError:
            fd=os.open(lock,os.O_RDWR|os.O_NOFOLLOW|os.O_NONBLOCK)
    else:
        fd=os.open(lock,os.O_RDWR|os.O_NOFOLLOW|os.O_NONBLOCK)
    with os.fdopen(fd,"r+b") as f:
        st=os.fstat(f.fileno())
        if not stat.S_ISREG(st.st_mode) or st.st_uid!=os.getuid() or st.st_mode&0o077 or st.st_nlink!=1:
            raise ValueError("invalid permanent receipt lock")
        fcntl.flock(f.fileno(),fcntl.LOCK_EX)
        try:
            if not os.path.lexists(root/_LEDGER_HEAD):
                if not initialize or _raw_receipt_names(root) or any(x.name.startswith("plan-") for x in root.iterdir()):
                    raise ValueError("receipt ledger high-water seal missing")
                _write_json(root,_LEDGER_HEAD,{"schema_version":1,"high_water":0,"chain":_LEDGER_EMPTY})
            yield
        finally:
            fcntl.flock(f.fileno(),fcntl.LOCK_UN)


def _sealed_receipts_locked(root):
    head=json.loads(_fetch_private(root,_LEDGER_HEAD,_MAX_JSON),object_pairs_hook=_pairs)
    n=head.get("high_water") if isinstance(head,dict) else None
    chain=head.get("chain") if isinstance(head,dict) else None
    if (not isinstance(head,dict) or type(head.get("schema_version")) is not int or head["schema_version"]!=1
        or type(n) is not int or not 0<=n<=2048 or not isinstance(chain,str) or not _SHA.fullmatch(chain)):
        raise ValueError("receipt ledger high-water seal invalid")
    names=_raw_receipt_names(root)
    if names!=[f"receipt-{i:020d}.json" for i in range(1,n+1)]:
        raise ValueError("receipt ledger truncated, incomplete or beyond its durable high-water seal")
    expected=_LEDGER_EMPTY
    records=[]
    for seq,filename in enumerate(names,1):
        data=_fetch_private(root,filename,_MAX_JSON)
        sha=_digest(data)
        expected=_chain_next(expected,seq,sha)
        records.append((filename,data,sha))
    if expected!=chain:
        raise ValueError("receipt ledger sealed content changed")
    return n,chain,records


def _replace_ledger_head(root, sequence, chain):
    # Receipt first, atomic head replacement second. A crash between them
    # leaves a detectable mismatch; no automatic reconciliation/truncation.
    temp="ledger-head-pending-"+uuid4().hex+".json"
    _write_json(root,temp,{"schema_version":1,"high_water":sequence,"chain":chain})
    os.replace(root/temp,root/_LEDGER_HEAD)
    fd=os.open(root,os.O_RDONLY|os.O_DIRECTORY)
    try: os.fsync(fd)
    finally: os.close(fd)


_ATTEMPT=re.compile(r"[0-9a-f]{32}\Z")
_ATTEMPT_FIELDS=("run_id","task_id","worktree_id","base_commit","commit","started_head",
                 "plan_sha256","verifier_id","name","argv","started_at")


def _attempt_states(records):
    """Validate sealed begin/terminal pairings, keeping interrupted attempts visible."""
    begins={}
    closed=set()
    for index,(filename,data,sha) in enumerate(records,1):
        r=json.loads(data,object_pairs_hook=_pairs)
        aid=r.get("attempt_id") if isinstance(r,dict) else None
        if (not isinstance(r,dict) or type(r.get("receipt_sequence")) is not int
            or r["receipt_sequence"]!=index or not isinstance(aid,str) or not _ATTEMPT.fullmatch(aid)):
            raise ValueError("unpaired or invalid sealed verifier attempt")
        kind=r.get("kind")
        if kind=="check_begin":
            if aid in begins or any(k not in r for k in _ATTEMPT_FIELDS):
                raise ValueError("invalid duplicate verifier begin")
            begins[aid]=(r,sha)
        elif kind=="independent_check_record":
            begin=begins.get(aid)
            if (begin is None or aid in closed or r.get("begin_sequence")!=begin[0]["receipt_sequence"]
                or r.get("begin_sha256")!=begin[1] or any(r.get(k)!=begin[0].get(k) for k in _ATTEMPT_FIELDS)):
                raise ValueError("terminal verifier receipt lacks exact durable begin or was replayed")
            closed.add(aid)
        else:
            raise ValueError("unknown sealed verifier event")
    return begins,closed


def _append_verifier_event(root, result):
    """Append either a durable start marker or its unique terminal receipt."""
    with _ledger_guard(root):
        high,chain,records=_sealed_receipts_locked(root)
        begins,closed=_attempt_states(records)
        aid=result["attempt_id"]
        if result["kind"]=="check_begin":
            if aid in begins:
                raise ValueError("verifier attempt ID already used")
            # Serialize the same criterion for this task/run; another task
            # may continue independently. Old unresolved HEAD blocks this
            # criterion as well until explicitly reconciled by supervisor.
            for existing,(previous,_) in begins.items():
                if existing not in closed and all(
                    previous[k]==result[k] for k in ("run_id","task_id","worktree_id","plan_sha256","name")):
                    raise ValueError("unresolved verifier attempt; no automatic replay")
        elif result["kind"]=="independent_check_record":
            begin=begins.get(aid)
            if (begin is None or aid in closed or result.get("begin_sequence")!=begin[0]["receipt_sequence"]
                or result.get("begin_sha256")!=begin[1]
                or any(result.get(k)!=begin[0].get(k) for k in _ATTEMPT_FIELDS)):
                raise ValueError("verifier terminal already consumed or missing durable begin")
        else:
            raise ValueError("unknown verifier event")
        if high>=2048:
            raise ValueError("receipt ledger limit reached; new supervised run required")
        seq=high+1
        result["receipt_sequence"]=seq
        ref=_write_json(root,f"receipt-{seq:020d}.json",result)
        _replace_ledger_head(root,seq,_chain_next(chain,seq,ref["sha256"]))
        return {**ref,"receipt_sequence":seq}


def _criteria(criteria):
    if not isinstance(criteria, list) or not 1 <= len(criteria) <= 100:
        raise ValueError("1–100 predeclared criteria required")
    names = set()
    clean = []
    for c in criteria:
        if not isinstance(c, dict):
            raise ValueError("invalid criterion")
        name, description, argv = c.get("name"), c.get("description"), c.get("argv")
        if (not _id(name) or name in names or not isinstance(description, str) or
            not description.strip() or len(description) > 1000 or
            not isinstance(argv, (tuple, list)) or not 1 <= len(argv) <= 128 or
            any(not isinstance(x, str) or "\0" in x or len(x) > 4096 for x in argv)
            or not argv[0]):
            raise ValueError("duplicate/invalid criterion, description or exact argv")
        names.add(name)
        clean.append({"name": name, "description": description, "argv": list(argv)})
    return clean


def _verify_head_bytes(worktree, head):
    """Check the index inventory/flags and literal tracked bytes at exact HEAD.

    Do not rely on Git stat-cache heuristics alone. Git repositories with
    transformed checkout bytes (e.g. EOL conversion/filters) may intentionally
    fail this conservative first prototype; do not disable checks to pass.
    """
    flagged = [x for x in _git(worktree.path, "ls-files", "-v", "-z", "--").split(b"\0") if x]
    if len(flagged) > 10000 or any(not x.startswith(b"H ") for x in flagged):
        raise ValueError("unsupported index flags or size (assume-unchanged/skip-worktree)")
    index_paths = [x[2:] for x in flagged]
    tree_raw = _git(worktree.path, "ls-tree", "-r", "-z", "--full-tree", head, "--")
    entries = {}
    for item in tree_raw.split(b"\0"):
        if not item:
            continue
        meta, path = item.split(b"\t", 1)
        mode, kind, oid = meta.split(b" ")
        if mode not in (b"100644", b"100755") or kind != b"blob" or path in entries:
            raise ValueError("unsupported non-regular or duplicate tracked path")
        if len(oid) != len(head) or not _OID.fullmatch(oid.decode("ascii")):
            raise ValueError("invalid Git object id")
        entries[path] = (mode, oid)
    if len(index_paths) != len(entries) or set(index_paths) != set(entries):
        raise ValueError("index and exact commit inventory disagree")
    root = worktree.path
    total = 0
    for rawpath,(mode, oid) in entries.items():
        relative = Path(os.fsdecode(rawpath))
        if relative.is_absolute() or not relative.parts or ".." in relative.parts:
            raise ValueError("unsafe tracked path")
        path = root / relative
        if path.resolve(strict=True) != path:
            raise ValueError("tracked path traverses a symlink")
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as f:
            initial = os.fstat(f.fileno())
            total += initial.st_size
            if (not stat.S_ISREG(initial.st_mode) or initial.st_size > 256*1024*1024
                    or total > 512*1024*1024):
                raise ValueError("tracked byte inventory unsupported or over proof limit")
            if bool(initial.st_mode & stat.S_IXUSR) != (mode == b"100755"):
                raise ValueError("tracked executable bit differs from exact commit")
            hasher = hashlib.new("sha1" if len(head) == 40 else "sha256", usedforsecurity=False)
            hasher.update(b"blob " + str(initial.st_size).encode("ascii") + b"\0")
            count = 0
            for data in iter(lambda: f.read(65536), b""):
                count += len(data)
                if count > initial.st_size:
                    raise ValueError("tracked file grew while hashing")
                hasher.update(data)
            after = os.fstat(f.fileno())
            if (count != initial.st_size or initial.st_mtime_ns != after.st_mtime_ns
                    or initial.st_ctime_ns != after.st_ctime_ns
                    or initial.st_size != after.st_size or hasher.hexdigest().encode() != oid):
                raise ValueError("tracked file bytes differ from exact commit")
    # A concurrent same-UID writer is outside the trust boundary; do not
    # attempt to establish race-resistant isolation here.


def observe(worktree):
    """Re-observe exact registered worktree, rejecting any visible dirty index/tree."""
    observed = inspect_worktree(worktree)
    status = _git(worktree.path, "status", "--porcelain=v1", "-z", "--untracked-files=all",
                  "--ignore-submodules=none")
    if status or observed.untracked_paths:
        raise ValueError("dirty worktree cannot certify a commit")
    _verify_head_bytes(worktree, observed.head)
    # Ensure the status was not read across an obvious concurrent HEAD switch.
    second = inspect_worktree(worktree)
    if second != observed:
        raise ValueError("worktree changed while observing")
    return observed


def _scope_paths(values, *, allow_none=False):
    if values is None and allow_none:
        return None
    if not isinstance(values,(list,tuple)) or len(values)>1000:
        raise ValueError("invalid declared file scope")
    out=[]
    for path in values:
        if (not isinstance(path,str) or not path or len(path)>1024
            or any(ord(c)<32 or ord(c)==127 for c in path) or "\\" in path
            or PurePosixPath(path).is_absolute() or re.match(r"^[A-Za-z]:",path)
            or any(x in ("",".","..") for x in path.split("/")) or path in out):
            raise ValueError("invalid or duplicate exact scope path")
        out.append(path)
    return sorted(out)


def _review_policy(value=None):
    if value is None:
        value={}
    if not isinstance(value,dict) or set(value)-{"allowed_changed_paths","protected_paths","min_attested_repasses"}:
        raise ValueError("unknown review policy")
    n=value.get("min_attested_repasses",1)
    if type(n) is not int or not 1<=n<=5:
        raise ValueError("min_attested_repasses must be 1–5")
    return {"allowed_changed_paths":_scope_paths(value.get("allowed_changed_paths"),allow_none=True),
            "protected_paths":_scope_paths(value.get("protected_paths",[])),
            "min_attested_repasses":n}


def assess_scope(plan, observed_paths):
    """Exact, predeclared Git changed-path scope; not model-authored inventory."""
    policy=_review_policy(plan.get("review_policy"))
    actual=set(observed_paths)
    allowed=policy["allowed_changed_paths"]
    protected=sorted(actual.intersection(policy["protected_paths"]))
    unexpected=[] if allowed is None else sorted(actual-set(allowed))
    status=("violated" if unexpected or protected else
            "not_declared" if allowed is None and not policy["protected_paths"] else "matched")
    return {"status":status,"unexpected_paths":unexpected,"protected_changed_paths":protected}


def declare_acceptance(directory, worktree, *, run_id, builder_id, verifier_id, criteria,
                       allowed_changed_paths=None, protected_paths=(), min_attested_repasses=1):
    """Exclusive-create a plan at pristine base before dispatch. One plan/run/task."""
    root = _root(directory, worktree)
    if not all(_id(x) for x in (run_id, builder_id, verifier_id)) or builder_id == verifier_id:
        raise ValueError("distinct builder and verifier identities required")
    checks = _criteria(criteria)
    policy=_review_policy({"allowed_changed_paths":allowed_changed_paths,
                           "protected_paths":protected_paths,"min_attested_repasses":min_attested_repasses})
    observed = observe(worktree)
    if observed.head != worktree.base:
        raise ValueError("acceptance must be declared before the task changes its base")
    doc = {"schema_version": 1, "kind": "acceptance_plan", "declared_at": _now(),
           "run_id": run_id, "task_id": worktree.task_id, "worktree_id": worktree.branch,
           "base_commit": worktree.base, "repo": str(worktree.repo),
           "checkout": str(worktree.path),
           "builder_id": builder_id, "verifier_id": verifier_id, "criteria": checks, "review_policy":policy}
    name = "plan-" + _digest(json.dumps([run_id, worktree.task_id]).encode()) + ".json"
    with _ledger_guard(root,initialize=True):
        _sealed_receipts_locked(root)
        return _write_json(root,name,doc)


def load_plan(directory, plan_ref, worktree):
    root = _root(directory, worktree)
    plan = _read(root, plan_ref)
    actual = {"task_id": worktree.task_id, "worktree_id": worktree.branch,
              "base_commit": worktree.base, "repo": str(worktree.repo),
              "checkout": str(worktree.path)}
    if (plan.get("schema_version") != 1 or plan.get("kind") != "acceptance_plan"
            or any(plan.get(k) != v for k, v in actual.items()) or
            not all(_id(plan.get(k)) for k in ("run_id", "builder_id", "verifier_id")) or
            plan["builder_id"] == plan["verifier_id"]):
        raise ValueError("acceptance plan identity mismatch")
    expected = "plan-" + _digest(json.dumps([plan["run_id"], plan["task_id"]]).encode()) + ".json"
    if plan_ref["path"] != expected:
        raise ValueError("plan file identity mismatch")
    _date(plan["declared_at"])
    plan["criteria"] = _criteria(plan["criteria"])
    plan["review_policy"]=_review_policy(plan.get("review_policy"))
    return plan


@dataclass(frozen=True)
class CheckStart:
    plan_path: str
    plan_sha256: str
    run_id: str
    task_id: str
    worktree_id: str
    base_commit: str
    commit: str
    verifier_id: str
    name: str
    argv: tuple[str, ...]
    started_at: str
    attempt_id: str
    begin_sequence: int
    begin_sha256: str


def begin_check(directory, plan_ref, worktree, *, name, verifier_id):
    plan = load_plan(directory, plan_ref, worktree)
    if verifier_id != plan["verifier_id"]:
        raise ValueError("independent verifier identity mismatch")
    criterion = next((c for c in plan["criteria"] if c["name"] == name), None)
    if criterion is None:
        raise ValueError("no such predeclared acceptance check")
    head = observe(worktree).head
    start = _now()
    if _date(start) < _date(plan["declared_at"]):
        raise ValueError("clock moved backwards")
    aid=uuid4().hex
    marker={"schema_version":1,"kind":"check_begin","attempt_id":aid,
            "run_id":plan["run_id"],"task_id":worktree.task_id,"worktree_id":worktree.branch,
            "base_commit":worktree.base,"commit":head,"started_head":head,
            "plan_sha256":plan_ref["sha256"],"verifier_id":verifier_id,
            "name":name,"argv":criterion["argv"],"started_at":start}
    # File and high-water seal are durable before returning to the executor.
    begin=_append_verifier_event(_root(directory,worktree),marker)
    return CheckStart(plan_ref["path"], plan_ref["sha256"], plan["run_id"],
                      worktree.task_id, worktree.branch, worktree.base, head,
                      verifier_id, name, tuple(criterion["argv"]), start,
                      aid,begin["receipt_sequence"],begin["sha256"])


def finish_check(directory, check, worktree, *, argv, exit_code, stdout, stderr):
    """Persist trusted caller records, not independently attested execution.

    This compatibility API does not itself observe the process or its cwd.
    It cannot produce an independently verified/merge-eligible report.
    """
    return _finish_check(directory, check, worktree, argv=argv, exit_code=exit_code,
                         stdout=stdout, stderr=stderr, runtime="trusted_caller",
                         observed_cwd=None)


def _finish_check(directory, check, worktree, *, argv, exit_code, stdout, stderr,
                  runtime, observed_cwd):
    """Record a trusted verifier's actual test result, not a model's narrative.

    The caller owns the subprocess execution and stdout/stderr collection. A
    timeout/missing process must not be converted into successful exit code 0.
    Logs are private; only references and SHA-256 are exposed in receipts.
    """
    if not isinstance(check, CheckStart) or tuple(argv) != check.argv:
        raise ValueError("observed command differs from predeclared exact argv")
    if type(exit_code) is not int or any(type(x) is not bytes or len(x) > _MAX_LOG for x in (stdout, stderr)):
        raise ValueError("explicit integer exit code and bounded byte logs required")
    ref = {"path": check.plan_path, "sha256": check.plan_sha256}
    root = _root(directory, worktree)
    plan = load_plan(directory, ref, worktree)
    if (plan["verifier_id"] != check.verifier_id or plan["run_id"] != check.run_id
            or worktree.task_id != check.task_id or worktree.branch != check.worktree_id
            or worktree.base != check.base_commit):
        raise ValueError("check identity mismatch")
    criterion = next((c for c in plan["criteria"] if c["name"] == check.name), None)
    if not criterion or tuple(criterion["argv"]) != check.argv:
        raise ValueError("check no longer matches predeclared criterion")
    observed = observe(worktree)
    ended = _now()
    if observed.head != check.commit or not _date(plan["declared_at"]) <= _date(check.started_at) <= _date(ended):
        raise ValueError("HEAD or time changed while testing")
    token = "check-" + uuid4().hex
    output = _write(root, token + ".stdout", stdout)
    errors = _write(root, token + ".stderr", stderr)
    result = {"schema_version": 1, "kind": "independent_check_record",
              "attempt_id":check.attempt_id,"begin_sequence":check.begin_sequence,
              "begin_sha256":check.begin_sha256,
              "run_id": check.run_id, "task_id": check.task_id, "worktree_id": check.worktree_id,
              "base_commit": check.base_commit, "commit": observed.head, "started_head": check.commit,
              "plan_sha256": check.plan_sha256, "verifier_id": check.verifier_id,
              "name": check.name, "argv": list(check.argv),
              "outcome": "passed" if exit_code == 0 else "failed",
              "exit_code": exit_code, "started_at": check.started_at, "ended_at": ended,
              "stdout": output, "stderr": errors,
              "runtime_attestation": runtime, "observed_cwd": observed_cwd}
    path=_append_verifier_event(root,result)
    return {k:path[k] for k in ("path","sha256")} | {"name":check.name,"outcome":result["outcome"],"exit_code":exit_code}




# Only this built-in, hermetic-ish read-only fixture/check command can be run.
# There is no general shell or application execution API in this module.
_FILE_PROGRAM = """import hashlib,json,os,sys
from pathlib import Path, PurePosixPath
cwd=os.getcwd()
p=Path(sys.argv[1])
digest=hashlib.sha256()
size=0
try:
    with p.open('rb') as f:
        for b in iter(lambda:f.read(65536),b''):
            size+=len(b)
            if size>256*1024*1024: raise ValueError('limit')
            digest.update(b)
    actual=digest.hexdigest()
except (OSError,ValueError):
    actual=None
print(json.dumps({'cwd':cwd,'sha256':actual}))
sys.exit(0 if actual==sys.argv[2] else 1)
"""


def file_sha256_argv(relative_path, expected_sha256):
    if (not isinstance(relative_path,str) or not re.fullmatch(r"[A-Za-z0-9_./-]{1,4096}",relative_path)
        or any(x in ("",".","..") for x in relative_path.split("/"))
        or not isinstance(expected_sha256,str) or not _SHA.fullmatch(expected_sha256)):
        raise ValueError("safe relative path and expected SHA-256 required")
    return [sys.executable,"-I","-S","-c",_FILE_PROGRAM,relative_path,expected_sha256]


def run_declared_check(directory, plan_ref, worktree, *, name, verifier_id, supervisor_argv):
    """Actually execute an independently preselected, built-in file hash check.

    argv must be exactly the built-in helper produced by file_sha256_argv and
    exactly the command declared before task dispatch. No shell, no app code
    execution, no external network, no arbitrary supervisor-supplied program.
    """
    plan=load_plan(directory,plan_ref,worktree)
    criterion=next((c for c in plan["criteria"] if c["name"]==name),None)
    argv=tuple(criterion["argv"]) if criterion else ()
    if (len(argv)!=7 or tuple(supervisor_argv)!=argv or
            tuple(file_sha256_argv(argv[-2],argv[-1]))!=argv):
        raise ValueError("only the predeclared built-in read-only file check may run")
    relative=argv[-2]
    if os.fsencode(relative) not in _git(worktree.path,"ls-files","-z","--").split(b"\0"):
        raise ValueError("built-in check target must be a tracked file")
    path = worktree.path/relative
    if not path.is_file() or path.resolve(strict=True)!=path:
        raise ValueError("built-in check path must be a regular file in worktree")
    check=begin_check(directory,plan_ref,worktree,name=name,verifier_id=verifier_id)
    if check.argv!=argv:
        raise ValueError("predeclared command changed before verifier start")
    try:
        proc = subprocess.run(check.argv, cwd=worktree.path, stdin=subprocess.DEVNULL,
                              capture_output=True, shell=False, timeout=30, check=False,
                              env={"PATH":os.defpath,"LC_ALL":"C","PYTHONIOENCODING":"utf-8"})
        observed = json.loads(proc.stdout)
    except (OSError,subprocess.TimeoutExpired,ValueError) as exc:
        raise ValueError("built-in verifier did not return a runtime receipt") from exc
    if (not isinstance(observed,dict) or observed.get("cwd") != str(worktree.path)
        or proc.returncode not in (0,1)
        or bool(proc.returncode==0) != (observed.get("sha256")==check.argv[-1])):
        raise ValueError("built-in verifier reported wrong cwd/outcome")
    return _finish_check(directory,check,worktree,argv=check.argv,exit_code=proc.returncode,
                         stdout=proc.stdout,stderr=proc.stderr,
                         runtime="builtin_file_sha256",observed_cwd=observed["cwd"])


def receipt_inventory_id(root):
    """Verified durable high-water hash; reject lost/truncated/mutated receipts."""
    with _ledger_guard(root):
        _,chain,_=_sealed_receipts_locked(root)
    return chain


def _receipt_history(root, plan_ref, plan, worktree, name, head):
    with _ledger_guard(root):
        _,_,records=_sealed_receipts_locked(root)
    begins,closed=_attempt_states(records)
    for aid,(marker,_) in begins.items():
        if (aid not in closed and
            (marker["run_id"],marker["task_id"],marker["worktree_id"],marker["plan_sha256"],marker["name"])==
            (plan["run_id"],worktree.task_id,worktree.branch,plan_ref["sha256"],name)):
            raise ValueError("unresolved verifier attempt blocks promotion; terminal evidence or supervisor reconciliation required")
    candidates=[]
    last_ended=None
    identity={"run_id":plan["run_id"],"task_id":worktree.task_id,"worktree_id":worktree.branch,
              "base_commit":worktree.base,"commit":head,"plan_sha256":plan_ref["sha256"],
              "name":name,"verifier_id":plan["verifier_id"]}
    criterion=next(c for c in plan["criteria"] if c["name"]==name)
    for filename,data,sha in records:
        r=json.loads(data,object_pairs_hook=_pairs)
        seq=int(filename[len("receipt-"):-len(".json")])
        if not isinstance(r,dict) or type(r.get("receipt_sequence")) is not int or r["receipt_sequence"]!=seq or seq<1:
            raise ValueError("invalid durable check receipt sequence")
        if r.get("kind")=="check_begin" or any(r.get(k)!=v for k,v in identity.items()):
            continue
        code=r.get("exit_code")
        if (r.get("kind")!="independent_check_record" or r.get("schema_version")!=1
            or r.get("started_head")!=head or r.get("argv")!=criterion["argv"] or
            type(code) is not int or r.get("outcome")!=("passed" if code==0 else "failed") or
            r.get("runtime_attestation") not in ("trusted_caller","builtin_file_sha256")):
            raise ValueError("invalid matching historical receipt")
        started,ended=_date(r.get("started_at")),_date(r.get("ended_at"))
        if started>ended or (last_ended is not None and started<last_ended):
            raise ValueError("overlapping or inverted same-criterion receipt chronology; fresh supervised run required")
        last_ended=ended
        candidates.append((seq,filename,sha,r))
    if not candidates:
        raise ValueError("no authoritative receipt on current HEAD")
    return candidates


def _latest_check(root, plan_ref, plan, worktree, name, head):
    _,filename,sha,_ = _receipt_history(root,plan_ref,plan,worktree,name,head)[-1]
    return filename,sha


def _attempt_summary(root, history, plan, worktree, *, started_at, ended_at):
    """Report durable attempt headers; validate every proof in the required recovery streak.

    Older receipt headers are descriptive; only latest and required streak
    are read back including logs. Caller-only successes never count toward
    a verified recovery streak. No forced additional test executions.
    """
    required=_review_policy(plan.get("review_policy"))["min_attested_repasses"]
    failures=sum(r["outcome"]=="failed" for _,_,_,r in history)
    streak=0
    for _,_,_,r in reversed(history):
        if r["outcome"]!="passed" or r["runtime_attestation"]!="builtin_file_sha256":
            break
        streak+=1
    last=history[-1][3]
    if last["outcome"]=="failed":
        stability="failed"
    elif failures and streak<required:
        stability="needs_recheck"
    else:
        stability="recovered" if failures else "no_failure_recorded"
        # Only the required recent recovery passes are relied on.
        if failures:
            for _,_,_,r in history[-required:]:
                if not max(_date(plan["declared_at"]),_date(started_at))<=_date(r["started_at"])<=_date(r["ended_at"])<=_date(ended_at):
                    raise ValueError("recovery receipt timestamp outside run")
                stdout=_private_bytes(root,r["stdout"],limit=_MAX_LOG)
                _private_bytes(root,r["stderr"],limit=_MAX_LOG)
                rt=json.loads(stdout)
                if (not isinstance(rt,dict) or r["observed_cwd"]!=str(worktree.path)
                    or rt.get("cwd")!=str(worktree.path) or rt.get("sha256")!=r["argv"][-1]
                    or file_sha256_argv(r["argv"][-2],r["argv"][-1])!=r["argv"]):
                    raise ValueError("recovery receipt runtime mismatch")
    return {"attempts":len(history),"failed_attempts":failures,
            "consecutive_attested_passes":streak,"required_repasses_after_failure":required,
            "stability":stability,
            "recent":[{"sequence":seq,"outcome":r["outcome"],"origin":r["runtime_attestation"]}
                      for seq,_,_,r in history[-10:]]}


def validate_record(directory, plan_ref, plan, worktree, ref, *, head, started_at, ended_at):
    """Validate all durable proof fields against the trusted plan and observed head."""
    root = _root(directory, worktree)
    rec = _read(root, ref)
    criteria = {c["name"]: c for c in plan["criteria"]}
    name = ref.get("name")
    if not isinstance(name, str) or name not in criteria:
        raise ValueError("unexpected acceptance check")
    history=_receipt_history(root,plan_ref,plan,worktree,name,head)
    if history[-1][1:3] != (ref.get("path"),ref.get("sha256")):
        raise ValueError("stale receipt selected; latest independent recheck required")
    expected = {"schema_version": 1, "kind": "independent_check_record", "run_id": plan["run_id"],
                "task_id": worktree.task_id, "worktree_id": worktree.branch,
                "base_commit": worktree.base, "commit": head, "started_head": head,
                "plan_sha256": plan_ref["sha256"], "verifier_id": plan["verifier_id"],
                "name": name, "argv": criteria[name]["argv"]}
    if any(rec.get(k) != v for k, v in expected.items()):
        raise ValueError("independent record does not match plan/worktree/commit/argv")
    code = rec.get("exit_code")
    if (type(code) is not int or type(ref.get("exit_code")) is not int
            or ref["exit_code"] != code or rec.get("outcome") != ref.get("outcome")
            or rec["outcome"] != ("passed" if code == 0 else "failed")):
        raise ValueError("wrong recorded outcome or exit code")
    if not max(_date(plan["declared_at"]), _date(started_at)) <= _date(rec.get("started_at")) <= _date(rec.get("ended_at")) <= _date(ended_at):
        raise ValueError("proof time is outside acceptance/run timeline")
    output = _private_bytes(root, rec.get("stdout"), limit=_MAX_LOG)
    _private_bytes(root, rec.get("stderr"), limit=_MAX_LOG)
    origin = rec.get("runtime_attestation")
    if origin == "builtin_file_sha256":
        argv = rec["argv"]
        if len(argv)!=7 or file_sha256_argv(argv[-2],argv[-1])!=argv:
            raise ValueError("unsupported runtime attestation command")
        runtime = json.loads(output)
        if (not isinstance(runtime,dict) or rec.get("observed_cwd")!=str(worktree.path)
            or runtime.get("cwd")!=str(worktree.path) or code not in (0,1)
            or (code==0)!=(runtime.get("sha256")==argv[-1])):
            raise ValueError("runtime cwd/outcome mismatch")
    elif origin != "trusted_caller" or rec.get("observed_cwd") is not None:
        raise ValueError("unknown runtime provenance")
    rec["attempt_history"]=_attempt_summary(root,history,plan,worktree,started_at=started_at,ended_at=ended_at)
    return rec


def validate_media(directory, plan_ref, plan, worktree, ref, *, head, receipts):
    """Validate a real-format local trace/video against an independent check.

    No extraction, replay, screen capture or upload. Genuine-looking bytes
    alone cannot establish who recorded the UI or what behavior was tested.
    The trusted recorder must supply the original capture, never a synthetic
    animation. An optional local ffprobe binary checks a video's container
    duration/stream metadata; without it video stays unvalidated.
    """
    import io
    import math
    import shutil
    import subprocess
    import zipfile

    root = _root(directory, worktree)
    expected = {"run_id": plan["run_id"], "task_id": worktree.task_id,
                "worktree_id": worktree.branch, "commit": head,
                "plan_sha256": plan_ref["sha256"], "verifier_id": plan["verifier_id"],
                "source": "local_playwright"}
    if not isinstance(ref, dict) or any(ref.get(k) != v for k, v in expected.items()):
        raise ValueError("media provenance mismatch")
    check_name = ref.get("check_name")
    if not isinstance(check_name, str):
        raise ValueError("media must identify an independently recorded check")
    proof = receipts.get(check_name, {})
    if (proof.get("verification_level") != "independent_record" or not proof.get("sha256")
            or proof["sha256"] != ref.get("check_sha256")):
        raise ValueError("media not bound to a validated test receipt")
    data = _private_bytes(root, ref, limit=64 * 1024 * 1024)
    path = root / ref["path"]
    kind = ref.get("kind")
    item = {"kind": kind, "path": ref["path"], "sha256": ref["sha256"],
            "source": ref["source"], "check_name": check_name, "check_sha256": proof["sha256"],
            "verification_level": "recording_format_validated", "proves_acceptance": False}
    if kind == "playwright_trace":
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as z:
                members = z.infolist()
                if (len(members) > 2000 or sum(x.file_size for x in members) > 128 * 1024 * 1024
                        or len(z.namelist()) != len(set(z.namelist()))):
                    raise ValueError("trace ZIP exceeds limits or contains duplicate names")
                traces = [m for m in members if m.filename.endswith(".trace") and m.file_size <= 8*1024*1024]
                if not traces:
                    raise ValueError("no trace event stream")
                types = set()
                for m in traces:
                    with z.open(m) as f:
                        for line in f:
                            event = json.loads(line)
                            if isinstance(event, dict) and isinstance(event.get("type"), str):
                                types.add(event["type"])
                if not {"context-options", "before", "after"}.issubset(types):
                    raise ValueError("no recorded browser actions in trace")
        except (zipfile.BadZipFile, UnicodeDecodeError, RuntimeError) as exc:
            raise ValueError("invalid local trace archive") from exc
    elif kind == "demo_video":
        tool = shutil.which("ffprobe", path=os.defpath)
        if not tool:
            raise ValueError("no local ffprobe; actual duration/stream unverified")
        try:
            metadata = subprocess.run([tool, "-v", "error", "-protocol_whitelist", "file",
                "-show_entries", "format=duration,format_name:stream=codec_type,codec_name",
                "-of", "json", str(path)], stdin=subprocess.DEVNULL, capture_output=True,
                timeout=10, check=True, env={"PATH":os.defpath, "LC_ALL":"C"})
            info = json.loads(metadata.stdout)
            duration = float(info["format"]["duration"])
            claimed = ref.get("duration_s")
            if (type(claimed) not in (int,float) or not math.isfinite(claimed)
                or not 14.5 <= duration <= 15.5 or abs(claimed-duration) > .25
                or not any(s.get("codec_type") == "video" and s.get("codec_name") in ("vp8","vp9","av1","h264")
                           for s in info.get("streams", []))):
                raise ValueError("not a valid 15-second video stream matching manifest")
            if _digest(_private_bytes(root,ref,limit=64*1024*1024)) != ref["sha256"]:
                raise ValueError("video changed during probe")
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired, KeyError, OSError, TypeError) as exc:
            raise ValueError("video format/duration not established") from exc
        item["duration_s"] = duration
    else:
        raise ValueError("unknown recording type")
    return item
