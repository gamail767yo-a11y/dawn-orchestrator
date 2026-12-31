"""One-shot, expiring reviews for *Dawn-owned local requests*, not native gates.

Trust boundary: run this ledger and its HMAC owner-control secret only on a
trusted supervisor, outside workers' worktrees and inaccessible to untrusted
agents. A trusted owner-facing control surface must show the exact local
request (run/task/action, argv and canonical cwd/root) and obtain the owner's
explicit decision before signing. Signatures authenticate that control
surface, not the person by themselves. Never expose the signing key or
owner-signing methods as tools to an agent. A private Unix directory alone is
not isolation from another process running as the same UID.

This module stores hashes, not raw commands, output, keys or signatures. It
returns local policy receipts only. It does not execute, authorize provider
permissions, alter native approval modes, send terminal input, sandbox, or
decide whether an actual tool invocation may proceed. A future runner still
needs all applicable provider/user approval, OS isolation, trusted executable
and environment handling, and path/identity race protections. A worktree is
not an OS sandbox. A consumed grant reserves one local review; it is not an
execution success receipt or reusable bearer token.

All timestamps are UTC Unix seconds; max one-shot lifetime is eight hours.
A backward system clock fails closed until it catches up. A consumed request
cannot be restored/reapproved after a crash. Resubmitting its action ID
returns the same record, not a new opportunity to execute. Workers cannot
approve or revoke from terminal text or their own event stream.

V2 also requires a trusted DecisionStore and supervisor-supplied Worktree
handles. Request, owner approval and consumption each verify the actual Git
HEAD and hold the active scheduler run transaction; parked, finished and
recovered attempts cannot issue or spend grants. Old unbound grants are
revoked on migration. Worktree checks are still not atomic OS execution.
"""
from __future__ import annotations

from contextlib import contextmanager, ExitStack
from dataclasses import dataclass
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import time
import uuid

from .policy import POLICY_VERSION, evaluate
from .decisions import DecisionStore
from .workspace import Worktree, inspect_worktree

MAX_TTL_SECONDS = 8 * 60 * 60
_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,95}\Z")
_REQUEST_ID = re.compile(r"[0-9a-f]{32}\Z")
_SIGNATURE = re.compile(r"[0-9a-f]{64}\Z")
_DOMAIN = "dawn.local-grant.v2"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS grant_clock (
    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
    last_seen INTEGER NOT NULL
);
INSERT OR IGNORE INTO grant_clock VALUES(1,0);
CREATE TABLE IF NOT EXISTS grant_requests (
    request_id TEXT PRIMARY KEY,
    action_scope TEXT NOT NULL UNIQUE,
    fingerprint TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    deadline INTEGER NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('pending','approved','consumed','revoked','expired')),
    expires_at INTEGER,
    run_id TEXT,
    task_id TEXT,
    context_fingerprint TEXT
);
CREATE TABLE IF NOT EXISTS grant_audit (
    seq INTEGER PRIMARY KEY,
    request_id TEXT REFERENCES grant_requests(request_id),
    event TEXT NOT NULL,
    at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS grant_audit_request ON grant_audit(request_id,seq);
"""


@dataclass(frozen=True)
class GrantRequest:
    request_id: str
    fingerprint: str
    created_at: int
    deadline: int
    status: str
    expires_at: int | None = None


@dataclass(frozen=True)
class GrantResult:
    allowed: bool
    reason: str
    request_id: str | None = None


@dataclass(frozen=True)
class LocalReviewPreview:
    """Observation of a local review only, never a grant or execution token."""
    request: GrantRequest
    observed_at: int | None
    state: str
    reason: str
    source: str
    remaining_uses: int
    clock_floor: int | None = None
    authorized: bool = False


def _encode(*parts) -> bytes:
    return json.dumps(parts, ensure_ascii=True, separators=(",", ":")).encode("ascii")


def _digest(*parts) -> str:
    return hashlib.sha256(_encode(*parts)).hexdigest()


def _valid_key(key: bytes) -> None:
    if type(key) is not bytes or len(key) < 32:
        raise ValueError("owner-control key must be at least 32 random bytes")


def _signature(key, operation, request_id, fingerprint, expires_at) -> str:
    _valid_key(key)
    return hmac.digest(key, _encode(_DOMAIN, operation, request_id,
                                     fingerprint, expires_at), "sha256").hex()


def sign_approval(key: bytes, request: GrantRequest, expires_at: int) -> str:
    """Owner-side signing helper. Call only after a trusted explicit decision."""
    if type(expires_at) is not int:
        raise ValueError("integer expiration required")
    return _signature(key, "approve", request.request_id, request.fingerprint, expires_at)


def sign_revocation(key: bytes, request: GrantRequest) -> str:
    """Owner-side signing helper. A revocation signature cannot be an approval."""
    return _signature(key, "revoke", request.request_id, request.fingerprint, None)


def _binding(run_id, task_id, action_id, argv, cwd, root, context_fingerprint):
    """Only a structured request classified 'review' can be locally reviewed."""
    if not all(type(value) is str and _ID.fullmatch(value)
               for value in (run_id, task_id, action_id)):
        return None
    decision = evaluate(argv, cwd, root)
    if decision.verdict != "review" or decision.fingerprint is None:
        return None
    try:
        worktree = Path(root).resolve(strict=True)
        directory = Path(decision.canonical_cwd).resolve(strict=True)
        if not directory.is_relative_to(worktree) or str(directory) != decision.canonical_cwd:
            return None
        rt, dr = worktree.stat(), directory.stat()
        # Directory identity catches routine checkout replacement. It is not an
        # atomic filesystem handle or an executable/code-content integrity check.
        identity = [str(worktree), rt.st_dev, rt.st_ino,
                    str(directory), dr.st_dev, dr.st_ino]
        scope = _digest(_DOMAIN, "scope", run_id, task_id, action_id)
        fp = _digest(_DOMAIN, "request", scope, decision.fingerprint, identity, context_fingerprint)
        return scope, fp, worktree
    except (OSError, RuntimeError, ValueError, TypeError):
        return None


class _InactiveContext(ValueError):
    """Missing, stale or changed trusted execution context."""


def _scheduler_identity(store):
    """Bind to the actual file-backed DecisionStore, not arbitrary run labels."""
    if not isinstance(store, DecisionStore):
        raise _InactiveContext("Trusted DecisionStore required")
    main = next((r["file"] for r in store._db.execute("PRAGMA database_list")
                 if r["name"] == "main"), None)
    if not main:
        raise _InactiveContext("File-backed scheduler required")
    path = Path(main).resolve(strict=True)
    st = path.stat()
    if not stat.S_ISREG(st.st_mode):
        raise _InactiveContext("Unavailable scheduler")
    return path, st.st_dev, st.st_ino


class GrantLedger:
    """Trusted local service, one connection per thread/process.

    The file's immediate directory must already be private and owner-owned
    (mode 0700 on Unix). Put it OUTSIDE all worker access, independently of
    their Git worktrees. The caller is responsible for that OS boundary.
    The default clock is the supervisor system clock; inject only in tests.
    Supply a live DecisionStore connection (caller owns/closes it) and a
    supervisor-owned mapping of task IDs to exact Worktree handles; the copies
    of these contexts must never be derived from worker/provider requests.
    The scheduler and grant DBs must be independent, protected supervisor
    files. Lock order is scheduler then grants; do not enter from inside an
    already-open scheduler transaction. Contextless instances are read/revoke
    only. A receipt never overrides any native provider decision.
    """
    def __init__(self, path, owner_key: bytes, *, decisions=None, worktrees=None,
                 clock=None):
        _valid_key(owner_key)
        self._key = owner_key
        self._clock = clock or (lambda: time.time_ns() // 1_000_000_000)
        self._decisions = decisions
        self._worktrees = dict(worktrees or {})
        self._scheduler = _scheduler_identity(decisions) if decisions is not None else None
        p = Path(path)
        if not p.is_absolute():
            raise ValueError("ledger path must be absolute")
        parent = p.parent.resolve(strict=True)
        st = parent.stat()
        if not stat.S_ISDIR(st.st_mode) or st.st_mode & 0o077 or st.st_uid != os.getuid():
            raise ValueError("ledger requires a private owner-controlled directory")
        self.path = parent / p.name
        if self._scheduler is not None and self.path == self._scheduler[0]:
            raise ValueError("Use separate protected scheduler and grant databases")
        try:
            fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY |
                         os.O_NOFOLLOW, 0o600)
        except FileExistsError:
            pass
        else:
            os.close(fd)
        st = self.path.lstat()
        if (not stat.S_ISREG(st.st_mode) or st.st_mode & 0o077
                or st.st_uid != os.getuid() or st.st_nlink != 1):
            raise ValueError("ledger file must be private, owner-owned and have no additional links")
        self._db = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        try:
            self._db.execute("PRAGMA foreign_keys=ON")
            self._db.execute("PRAGMA synchronous=FULL")
            self._db.executescript(_SCHEMA)
            self._migrate_context()
        except BaseException:
            self.close()
            raise

    def close(self):
        self._db.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    @contextmanager
    def _write(self):
        self._db.execute("BEGIN IMMEDIATE")
        try:
            yield
            self._db.execute("COMMIT")
        except BaseException:
            self._db.rollback()
            raise

    def _migrate_context(self):
        """Fail closed for existing v1 ledgers, never infer missing context."""
        with self._write():
            columns = {r["name"] for r in self._db.execute("PRAGMA table_info(grant_requests)")}
            for column in ("run_id", "task_id", "context_fingerprint"):
                if column not in columns:
                    self._db.execute(f"ALTER TABLE grant_requests ADD COLUMN {column} TEXT")
            old = list(self._db.execute(
                """SELECT * FROM grant_requests
                   WHERE status IN ('pending','approved') AND
                   (run_id IS NULL OR task_id IS NULL OR context_fingerprint IS NULL)"""))
            if old:
                now, _ = self._now()
                for row in old:
                    self._db.execute("UPDATE grant_requests SET status='revoked' WHERE request_id=?",
                                     (row["request_id"],))
                    self._record(row, "legacy_context_revoked", now)

    @contextmanager
    def _active_context(self, run_id, task_id):
        """Hold the trusted scheduler write lock until the grant transaction commits."""
        if not all(type(v) is str and _ID.fullmatch(v) for v in (run_id, task_id)):
            raise _InactiveContext("Malformed run/task identity")
        handle = self._worktrees.get(task_id)
        if self._scheduler is None or not isinstance(handle, Worktree) or handle.task_id != task_id:
            raise _InactiveContext("Trusted worktree and scheduler context required")
        with ExitStack() as stack:
            try:
                if _scheduler_identity(self._decisions) != self._scheduler:
                    raise _InactiveContext("Scheduler identity changed")
                root = Path(handle.path).resolve(strict=True)
                if (self.path.is_relative_to(root) or self._scheduler[0].is_relative_to(root)):
                    raise _InactiveContext("Supervisor files must be outside the worktree")
                stack.enter_context(self._decisions.active_run(task_id, run_id, str(root)))
                stack.enter_context(self._write())
                # Verify the checkout after acquiring both locks, not while
                # waiting for the grant writer.
                evidence = inspect_worktree(handle)
                st = root.stat()
                # Immutable Worktree identity is checked by inspect_worktree.
                # Bind its actual HEAD, canonical path, directory identity and
                # scheduler file identity into the local action fingerprint.
                fingerprint = _digest(_DOMAIN, "context", POLICY_VERSION,
                    [str(self._scheduler[0]), *self._scheduler[1:]],
                    run_id, task_id, str(root), st.st_dev, st.st_ino,
                    evidence.base, evidence.branch, evidence.head,
                    handle.identity.linked_gitdir, handle.identity.nodes)
            except (KeyError, OSError, RuntimeError, ValueError, TypeError, sqlite3.Error) as exc:
                raise _InactiveContext("Inactive or changed trusted run/worktree") from exc
            yield root, fingerprint

    def _context_denial(self, request_id):
        with self._write():
            now, ok = self._now()
            row = self._row(request_id)
            return self._record(row, "inactive_or_changed_context" if ok else "clock_rollback", now)

    def _now(self):
        now = self._clock()
        if type(now) is not int or not 0 <= now < 2**62:
            raise ValueError("invalid supervisor clock")
        last = self._db.execute("SELECT last_seen FROM grant_clock").fetchone()[0]
        if now < last:
            return last, False
        self._db.execute("UPDATE grant_clock SET last_seen=? WHERE singleton=1", (now,))
        return now, True

    def _row(self, request_id):
        if type(request_id) is not str or not _REQUEST_ID.fullmatch(request_id):
            return None
        return self._db.execute("SELECT * FROM grant_requests WHERE request_id=?",
                                (request_id,)).fetchone()

    def _record(self, row, event, now, allowed=False):
        request_id = row["request_id"] if row is not None else None
        self._db.execute("INSERT INTO grant_audit(request_id,event,at) VALUES(?,?,?)",
                         (request_id, event, now))
        return GrantResult(allowed, event, request_id)

    @staticmethod
    def _view(row):
        return GrantRequest(row["request_id"], row["fingerprint"], row["created_at"],
                            row["deadline"], row["status"], row["expires_at"])

    def _expire(self, row, now):
        if row is None or row["status"] not in ("pending", "approved"):
            return row
        cutoff = row["expires_at"] if row["status"] == "approved" else row["deadline"]
        if now >= cutoff:
            self._db.execute("UPDATE grant_requests SET status='expired' WHERE request_id=?",
                             (row["request_id"],))
            self._record(row, "expired", now)
            return self._row(row["request_id"])
        return row

    def _matches(self, row, request, signature, operation, expires_at):
        return (
            row is not None and isinstance(request, GrantRequest) and
            request.fingerprint == row["fingerprint"] and
            type(signature) is str and bool(_SIGNATURE.fullmatch(signature)) and
            hmac.compare_digest(signature, _signature(
                self._key, operation, row["request_id"], row["fingerprint"], expires_at)))

    def request(self, run_id, task_id, action_id, argv, cwd, root, *,
                ttl_seconds=MAX_TTL_SECONDS) -> GrantRequest:
        """Register a review while the trusted task-run is active."""
        if type(ttl_seconds) is not int or not 1 <= ttl_seconds <= MAX_TTL_SECONDS:
            raise ValueError("invalid request lifetime")
        with self._active_context(run_id, task_id) as (trusted_root, context_fp):
            binding = _binding(run_id, task_id, action_id, argv, cwd, root, context_fp)
            if binding is None or binding[2] != trusted_root:
                raise ValueError("only valid review requests in the trusted worktree can be granted")
            scope, fp, worktree = binding
            now, clock_ok = self._now()
            if not clock_ok:
                raise RuntimeError("supervisor clock moved backward")
            row = self._db.execute("SELECT * FROM grant_requests WHERE action_scope=?",
                                   (scope,)).fetchone()
            if row is not None:
                if row["fingerprint"] != fp or row["context_fingerprint"] != context_fp:
                    raise ValueError("action identifier already binds a different request")
                return self._view(self._expire(row, now))
            request_id = uuid.uuid4().hex
            self._db.execute(
                """INSERT INTO grant_requests(request_id,action_scope,fingerprint,created_at,
                   deadline,status,expires_at,run_id,task_id,context_fingerprint)
                   VALUES(?,?,?,?,?,'pending',NULL,?,?,?)""",
                (request_id, scope, fp, now, now + ttl_seconds, run_id, task_id, context_fp))
            row = self._row(request_id)
            self._record(row, "requested", now)
            return self._view(row)

    def owner_approve(self, request: GrantRequest, expires_at: int,
                      signature: str) -> GrantResult:
        """Record a trusted owner decision for the original active context."""
        request_id = request.request_id if isinstance(request, GrantRequest) else None
        initial = self._row(request_id)
        # The row's context identifiers are immutable; re-read under both locks.
        if initial is None:
            return self._context_denial(request_id)
        try:
            with self._active_context(initial["run_id"], initial["task_id"]) as (_, context_fp):
                now, clock_ok = self._now()
                row = self._row(request_id)
                if not clock_ok:
                    return self._record(row, "clock_rollback", now)
                row = self._expire(row, now)
                if row is None or row["context_fingerprint"] != context_fp:
                    return self._record(row, "inactive_or_changed_context", now)
                if type(expires_at) is not int or not 0 <= expires_at < 2**62:
                    return self._record(row, "invalid_expiry", now)
                if not self._matches(row, request, signature, "approve", expires_at):
                    return self._record(row, "invalid_owner_signature", now)
                if row["status"] != "pending":
                    return self._record(row, "not_pending", now)
                if not now < expires_at <= row["deadline"]:
                    return self._record(row, "invalid_expiry", now)
                self._db.execute(
                    "UPDATE grant_requests SET status='approved', expires_at=? WHERE request_id=?",
                    (expires_at, row["request_id"]))
                return self._record(row, "approved", now, True)
        except _InactiveContext:
            return self._context_denial(request_id)

    def owner_revoke(self, request: GrantRequest, signature: str) -> GrantResult:
        """Invalidate a pending/approved grant, never resurrect an old one."""
        with self._write():
            now, clock_ok = self._now()
            row = self._row(request.request_id) if isinstance(request, GrantRequest) else None
            # An authenticated revocation stays safe even during clock rollback.
            if not self._matches(row, request, signature, "revoke", None):
                return self._record(row, "invalid_owner_signature", now)
            row = self._expire(row, now)
            if row["status"] not in ("pending", "approved"):
                return self._record(row, "not_revocable", now)
            self._db.execute("UPDATE grant_requests SET status='revoked' WHERE request_id=?",
                             (row["request_id"],))
            return self._record(row, "revoked", now, True)

    def consume(self, request_id: str, run_id, task_id, action_id, argv, cwd,
                root) -> GrantResult:
        """Claim one exact active local review; no execution or native approval."""
        try:
            with self._active_context(run_id, task_id) as (trusted_root, context_fp):
                now, clock_ok = self._now()
                row = self._row(request_id)
                if not clock_ok:
                    return self._record(row, "clock_rollback", now)
                row = self._expire(row, now)
                if row is None:
                    return self._record(None, "unknown_request", now)
                if row["status"] != "approved":
                    return self._record(row, "not_approved", now)
                if (row["run_id"], row["task_id"], row["context_fingerprint"]) != (
                        run_id, task_id, context_fp):
                    return self._record(row, "inactive_or_changed_context", now)
                binding = _binding(run_id, task_id, action_id, argv, cwd, root, context_fp)
                if (binding is None or binding[2] != trusted_root or
                        (row["action_scope"], row["fingerprint"]) != binding[:2]):
                    return self._record(row, "scope_or_policy_mismatch", now)
                self._db.execute("UPDATE grant_requests SET status='consumed' WHERE request_id=?",
                                 (row["request_id"],))
                return self._record(row, "consumed", now, True)
        except _InactiveContext:
            return self._context_denial(request_id)

    def review_preview(self, request_id: str, *, run_id=None, task_id=None) -> LocalReviewPreview | None:
        """Observe a scoped receipt; never approve, consume or renew it.

        Valid trusted clock observations advance the durable high-water mark
        even for display-only calls. This prevents a grant shown as expired
        from becoming usable if the wall clock subsequently moves backward.
        No grant state or grant audit event is changed by this preview. Missing
        or mismatched identifiers return None without exposing a foreign receipt
        or touching the clock. A positive observation is still non-authoritative:
        exact action, current native gate and atomic consume checks must pass.
        """
        if not all(type(value) is str and _ID.fullmatch(value)
                   for value in (run_id,task_id)):
            return None

        def matches(row):
            return row is not None and (row["run_id"],row["task_id"]) == (run_id,task_id)

        initial = self._row(request_id)
        if not matches(initial):
            return None

        def describe(row, context_matches=None):
            if not matches(row):
                return None
            request = self._view(row)
            try:
                now = self._clock()
            except (OSError, RuntimeError, ValueError, TypeError):
                now = None
            valid_clock = type(now) is int and 0 <= now < 2**62
            floor = self._db.execute("SELECT last_seen FROM grant_clock WHERE singleton=1").fetchone()[0]
            clock_ok = valid_clock and now >= floor
            if clock_ok and now > floor:
                # This method always runs under the grant write transaction.
                # Persist before returning the observation across reopen.
                self._db.execute("UPDATE grant_clock SET last_seen=? WHERE singleton=1",(now,))
                floor = now

            def observation(state,reason,source,remaining=0):
                return LocalReviewPreview(request,now if valid_clock else None,state,
                    reason,source,remaining,clock_floor=floor)

            if request.status in ("revoked","consumed","expired"):
                # Irreversible ledger facts remain visible with an invalid
                # clock. Do not assert a human rejected from a status alone.
                return observation(request.status,request.status,"local_ledger")
            cutoff = request.expires_at if request.status == "approved" else request.deadline
            if type(cutoff) is not int or cutoff <= floor:
                # Once a trusted observation reached the deadline, it remains
                # expired in the effective preview even on clock rollback.
                return observation("expired","expiry_elapsed","clock")
            if not valid_clock:
                return observation("unavailable","clock_unavailable","clock")
            if not clock_ok:
                return observation("unavailable","clock_rollback","clock")
            if not context_matches:
                return observation("unavailable","inactive_or_changed_context","local_context")
            if request.status == "pending":
                return observation("pending","awaiting_owner_signature","local_ledger")
            return observation("candidate","local_review_candidate_only","local_ledger",1)

        if initial["status"] in ("revoked","consumed","expired"):
            with self._write():
                return describe(self._row(request_id))
        try:
            with self._active_context(initial["run_id"],initial["task_id"]) as (_,fingerprint):
                row = self._row(request_id)
                return describe(row,row is not None and row["context_fingerprint"] == fingerprint)
        except _InactiveContext:
            # Missing current context cannot enable a review. Still serialize
            # the trusted time observation so an expired/stale receipt cannot
            # regain time merely because its scheduler is unavailable.
            with self._write():
                return describe(self._row(request_id))

    def records(self) -> list[GrantRequest]:
        """Local supervisor UI inventory; effective expiration is settled on read."""
        with self._write():
            now, clock_ok = self._now()
            rows = list(self._db.execute("SELECT * FROM grant_requests ORDER BY rowid"))
            # Even a valid record is not effective permission until consume
            # successfully checks clock, policy and binding in its transaction.
            if not clock_ok:
                raise RuntimeError("supervisor clock moved backward")
            return [self._view(self._expire(row, now)) for row in rows]

    def audit(self) -> list[dict]:
        """Append-only, redacted decision history. Not tamper-proof against host owner."""
        return [dict(row) for row in self._db.execute("SELECT * FROM grant_audit ORDER BY seq")]
