"""Durable SINGLE-SUPERVISOR admission simulation; never dispatches a process.

The protected owner directory is the authority's scope. One live instance
holds an exclusive OS file lock for its entire lifetime. Its queue/provider/
grant stores are private to this trusted supervisor; all ingress, reconciliation
and admission must go through this facade. Legacy component methods are still
software APIs, NOT an OS security boundary: same-UID or otherwise privileged
writers can break these assumptions. This is not a distributed lock, native
provider controller, authenticated remote API or permission bypass.

Every eligible dispatch *attempt* is durably journaled BEFORE spending the
one-shot local review. The result is committed separately. These are distinct
SQLite databases, NOT an atomic cross-database transaction. A crash at any
point after preparing an attempt leaves it uncertain; on reopening, no replay
or automatic retry is possible. Affected runs remain quarantined for admission
until a trusted human reviews and retires the uncertain attempt. Retirement
does not prove worker termination, release a provider approval, restore a
grant or requeue a run. Even a successful receipt denotes a consumed LOCAL
review in an offline simulation, never authorization to execute.

Only local metadata and a command digest are stored; terminal text, credentials
and raw commands are not audit evidence. Worktrees do not sandbox a worker.
"""
from __future__ import annotations

from contextlib import closing, contextmanager, ExitStack
from dataclasses import dataclass
import fcntl
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import threading
import time

from .decisions import DecisionStore
from .grants import GrantLedger, GrantRequest, GrantResult, MAX_TTL_SECONDS
from .policy import evaluate
from .provider import Binding, ProviderError, ProviderStore
from .supervisor import preview_local_admission, reconcile_offline_native_approval
from .workspace import Worktree


_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,95}\Z")
_GRANT_ID = re.compile(r"[0-9a-f]{32}\Z")
_SCHEMA = """
CREATE TABLE IF NOT EXISTS authority (
    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
    stores TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS review_links (
    grant_id TEXT PRIMARY KEY,
    scope_digest TEXT NOT NULL UNIQUE,
    action_digest TEXT NOT NULL,
    binding_digest TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS admission_attempts (
    attempt_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    grant_id TEXT NOT NULL,
    scope_digest TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    claimed INTEGER NOT NULL CHECK(claimed IN (0,1)),
    state TEXT NOT NULL CHECK(state IN ('prepared','blocked','review_consumed','uncertain','retired')),
    reason TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    review_ref TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS one_reserved_action
    ON admission_attempts(scope_digest) WHERE claimed=1;
CREATE UNIQUE INDEX IF NOT EXISTS one_reserved_grant
    ON admission_attempts(grant_id) WHERE claimed=1;
CREATE INDEX IF NOT EXISTS admission_run_state ON admission_attempts(run_id,state);
CREATE TABLE IF NOT EXISTS admission_events (
    seq INTEGER PRIMARY KEY,
    attempt_id TEXT NOT NULL REFERENCES admission_attempts(attempt_id),
    event TEXT NOT NULL,
    at INTEGER NOT NULL
);
"""


class AdmissionError(ValueError):
    """Invalid or unavailable offline supervisor authority/context."""


@dataclass(frozen=True)
class AdmissionReceipt:
    attempt_id: str
    state: str
    reason: str
    duplicate: bool = False
    review_consumed: bool = False
    # No receipt here is a dispatch/authorization capability.
    authorized: bool = False
    executed: bool = False
    offline: bool = True


@dataclass(frozen=True)
class ReviewInventoryItem:
    """Scoped display metadata; exact action must be reconstructed for review."""
    request_id: str
    run_id: str
    task_id: str
    scope_digest: str
    action_digest: str
    stored_state: str
    state: str
    reason: str
    source: str
    deadline: int | None
    expires_at: int | None
    observed_at: int | None
    remaining_uses: int
    max_uses: int = 1
    run_admission_blocked: bool = False
    native_blocker: str | None = None
    clock_floor: int | None = None
    authorized: bool = False
    executed: bool = False
    offline: bool = True


def _label(value, name):
    if type(value) is not str or not _ID.fullmatch(value):
        raise AdmissionError(f"invalid {name}")
    return value


def _grant_id(value):
    if type(value) is not str or not _GRANT_ID.fullmatch(value):
        raise AdmissionError("invalid local grant ID")
    return value


def _digest(*data):
    return sha256(json.dumps(data, ensure_ascii=True, separators=(",", ":"),
                             allow_nan=False).encode("ascii")).hexdigest()


def _private_file(path: Path):
    """Create/open an ordinary owner-only file without following links."""
    flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC
    fd = os.open(path, flags, 0o600)
    try:
        st = os.fstat(fd)
        actual = path.lstat()
        if (not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid()
                or st.st_mode & 0o077 or st.st_nlink != 1
                or (st.st_dev, st.st_ino) != (actual.st_dev, actual.st_ino)):
            raise AdmissionError("owner-controlled private file required")
    except BaseException:
        os.close(fd)
        raise
    return fd


def _schema_stamp(path: Path):
    """Read-only integrity and exact user-schema fingerprint, no migrations."""
    try:
        with closing(sqlite3.connect(path.as_uri()+"?mode=ro",uri=True,timeout=10)) as db:
            if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                raise AdmissionError("component database integrity check failed")
            if db.execute("PRAGMA foreign_key_check").fetchone() is not None:
                raise AdmissionError("component database references inconsistent")
            rows = db.execute(
                """SELECT type,name,tbl_name,sql FROM sqlite_schema
                   WHERE name NOT LIKE 'sqlite_%' ORDER BY type,name""").fetchall()
            if not rows:
                raise AdmissionError("component database schema missing")
            return _digest("schema-v1",rows)
    except sqlite3.Error as exc:
        raise AdmissionError("component database unavailable; manual review required") from exc


def _read_marker(path: Path):
    try:
        fd = os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_CLOEXEC|os.O_NONBLOCK)
        try:
            st = os.fstat(fd)
            if (not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid()
                    or st.st_mode & 0o077 or st.st_nlink != 1):
                raise AdmissionError("private authority marker required")
            data = os.read(fd,66)
            if not re.fullmatch(rb"[0-9a-f]{64}\n",data):
                raise AdmissionError("authority marker incomplete")
            return (st.st_dev,st.st_ino),data
        finally:
            os.close(fd)
    except OSError as exc:
        raise AdmissionError("authority marker unavailable") from exc


def _create_marker(path: Path,stamp: str):
    flags=os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW|os.O_CLOEXEC
    fd=os.open(path,flags,0o600)
    with os.fdopen(fd,"wb") as stream:
        stream.write((stamp+"\n").encode("ascii"))
        stream.flush()
        os.fsync(stream.fileno())
    fd=os.open(path.parent,os.O_RDONLY|os.O_DIRECTORY|os.O_CLOEXEC)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
    return _read_marker(path)


class OfflineAdmissionBarrier:
    """Single-threaded authority; create before any fixture-store operations.

    Owner directory (0700) must be canonical, outside all worker access.
    First use requires a pristine dedicated directory. Reopen requires the
    complete pinned store set, unchanged schema/integrity and separate marker.
    This object owns queue.db, provider.db, grant.db and admission.db. Do NOT
    open/mutate those component stores separately or delete the lock file.
    Use one protected authority per owner directory. Owner key and immutable
    worktree map come from the trusted supervisor, never from a provider frame.
    """
    def __init__(self, owner_dir, owner_key, worktrees, *, clock=None):
        given = Path(owner_dir)
        if not given.is_absolute():
            raise AdmissionError("absolute owner directory required")
        self.directory = given.resolve(strict=True)
        st = self.directory.stat()
        if (given != self.directory or not stat.S_ISDIR(st.st_mode)
                or st.st_uid != os.getuid() or st.st_mode & 0o077):
            raise AdmissionError("canonical private owner directory required")
        self._worktrees = dict(worktrees)
        for task_id, h in self._worktrees.items():
            _label(task_id, "task ID")
            if not isinstance(h, Worktree) or h.task_id != task_id or h.identity is None:
                raise AdmissionError("sealed supervisor worktree required")
            if self.directory.is_relative_to(h.path) or h.path.is_relative_to(self.directory):
                raise AdmissionError("supervisor and worktrees must be disjoint")
        self._thread = threading.get_ident()
        self._clock = clock or (lambda: time.time_ns() // 1_000_000_000)
        self._closed = False
        stack = ExitStack()
        self._stack = stack
        try:
            self._lock_path = self.directory / ".dawn-admission.lock"
            self._marker_path = self.directory / ".dawn-admission.authority"
            old_lock = os.path.lexists(self._lock_path)
            old_marker = os.path.lexists(self._marker_path)
            if old_marker and not old_lock:
                raise AdmissionError("authority lock missing; manual review required")
            self._lock_fd = _private_file(self._lock_path)
            stack.callback(os.close, self._lock_fd)
            try:
                fcntl.flock(self._lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise AdmissionError("another offline supervisor owns this directory") from exc
            self._lock_identity = (os.fstat(self._lock_fd).st_dev, os.fstat(self._lock_fd).st_ino)
            paths = [self.directory / name for name in ("queue.db","provider.db","grant.db","admission.db")]
            present = [os.path.lexists(path) for path in paths]
            if any(present) and not all(present):
                raise AdmissionError("partial supervisor store set; manual review required")
            fresh = not any(present)
            if fresh:
                if old_lock or old_marker or any(p != self._lock_path for p in self.directory.iterdir()):
                    raise AdmissionError("initialization requires a pristine dedicated owner directory")
            elif not old_marker or not old_lock:
                raise AdmissionError("existing stores lack authority marker/lock; manual review required")
            for path in paths:
                os.close(_private_file(path))
            identities = tuple((str(path), path.stat().st_dev, path.stat().st_ino) for path in paths)
            if len({(d,i) for _,d,i in identities}) != len(paths):
                raise AdmissionError("component stores must be distinct")
            self._identities = identities
            self._db = sqlite3.connect(paths[3], isolation_level=None, timeout=10)
            stack.callback(self._db.close)
            self._db.row_factory = sqlite3.Row
            self._db.execute("PRAGMA foreign_keys=ON")
            self._db.execute("PRAGMA synchronous=FULL")
            if not fresh:
                # Validate the passive marker + ALL existing schemas before
                # any component constructor can silently recreate a table.
                self._marker_identity,self._marker_data = _read_marker(self._marker_path)
                stamp = _digest("dawn-admission-authority-v2", self._identities,
                                self._lock_identity,[_schema_stamp(p) for p in paths])
                if self._marker_data != (stamp+"\n").encode("ascii"):
                    raise AdmissionError("component store identity/schema changed")
                try:
                    old = self._db.execute("SELECT stores FROM authority WHERE singleton=1").fetchone()
                except sqlite3.Error as exc:
                    raise AdmissionError("admission history unavailable; manual review required") from exc
                if old is None or old["stores"] != stamp:
                    raise AdmissionError("component store identity/history changed")
            self._db.executescript(_SCHEMA)
            self._queue = stack.enter_context(DecisionStore(paths[0]))
            self._providers = stack.enter_context(ProviderStore(paths[1]))
            self._grants = stack.enter_context(GrantLedger(
                paths[2],owner_key, decisions=self._queue, worktrees=self._worktrees,clock=self._clock))
            if fresh:
                stamp = _digest("dawn-admission-authority-v2", self._identities,
                                self._lock_identity,[_schema_stamp(p) for p in paths])
            with self._write():
                if fresh:
                    self._db.execute("INSERT INTO authority VALUES(1,?)",(stamp,))
                # In-flight preparations are ambiguous across a crash,
                # regardless of whether the downstream grant committed.
                for row in self._db.execute("SELECT attempt_id FROM admission_attempts WHERE state='prepared'").fetchall():
                    self._db.execute(
                        "UPDATE admission_attempts SET state='uncertain',reason='interrupted_admission' WHERE attempt_id=?",
                        (row["attempt_id"],))
                    self._append(row["attempt_id"],"recovered_uncertain")
            if fresh:
                # Crash before this final durable marker is a failed bootstrap,
                # not a reason to reuse a partially initialized set.
                self._marker_identity,self._marker_data = _create_marker(self._marker_path,stamp)
        except BaseException:
            self._closed = True
            stack.close()
            raise

    def __enter__(self):
        return self

    def __exit__(self,*_):
        self.close()

    def close(self):
        if not self._closed:
            if threading.get_ident() != self._thread:
                raise AdmissionError("wrong supervisor thread")
            self._closed = True
            self._stack.close()

    def _guard(self):
        if self._closed or threading.get_ident() != self._thread:
            raise AdmissionError("single live supervisor thread required")
        try:
            lock = self._lock_path.lstat()
            if _read_marker(self._marker_path) != (self._marker_identity,self._marker_data):
                raise AdmissionError("authority marker changed")
            if (not stat.S_ISREG(lock.st_mode) or lock.st_nlink != 1
                    or lock.st_uid != os.getuid() or lock.st_mode & 0o077
                    or (lock.st_dev,lock.st_ino) != self._lock_identity):
                raise AdmissionError("supervisor lock identity changed")
            for name,d,i in self._identities:
                st = Path(name).lstat()
                if (not stat.S_ISREG(st.st_mode) or st.st_nlink != 1
                        or st.st_uid != os.getuid() or st.st_mode & 0o077
                        or (st.st_dev,st.st_ino)!=(d,i)):
                    raise AdmissionError("component store identity changed")
        except OSError as exc:
            raise AdmissionError("supervisor storage unavailable") from exc

    @contextmanager
    def _write(self):
        self._db.execute("BEGIN IMMEDIATE")
        try:
            yield
            self._db.execute("COMMIT")
        except BaseException:
            self._db.rollback()
            raise

    def _now(self):
        value = self._clock()
        if type(value) is not int or not 0 <= value < 2**62:
            raise AdmissionError("invalid supervisor clock")
        return value

    def _append(self, attempt_id, event):
        self._db.execute("INSERT INTO admission_events(attempt_id,event,at) VALUES(?,?,?)",
                         (attempt_id,event,self._now()))

    def _binding(self, binding):
        self._guard()
        if (not isinstance(binding, Binding) or not isinstance(binding.worktree, Worktree)
                or binding.provider not in {"fixture","codex-app-server-preview"}):
            raise AdmissionError("offline binding required")
        h = binding.worktree
        _label(h.task_id, "task ID")
        _label(binding.run_id, "run ID")
        _label(binding.thread_id, "thread ID")
        _label(binding.turn_id, "turn ID")
        if self._worktrees.get(h.task_id) != h or h.identity is None:
            raise AdmissionError("binding does not match supervisor worktree")
        return _digest("binding-v1", binding.provider, binding.run_id, h.task_id,
                       binding.thread_id, binding.turn_id,
                       str(h.path), h.branch, h.base, binding.head,
                       h.identity.linked_gitdir,h.identity.nodes)

    def _action(self,binding,action_id,argv,cwd):
        binding_digest = self._binding(binding)
        _label(action_id,"action ID")
        decision = evaluate(argv,cwd,binding.worktree.path)
        if decision.verdict != "review" or decision.fingerprint is None:
            raise AdmissionError("not a valid local review request")
        scope = _digest("scope-v1",binding.run_id,binding.worktree.task_id,action_id)
        fingerprint = _digest("action-v1",scope,binding_digest,decision.fingerprint)
        return binding_digest,scope,fingerprint

    def _pending(self, run_id):
        return self._db.execute(
            "SELECT 1 FROM admission_attempts WHERE run_id=? AND state IN ('prepared','uncertain')",
            (run_id,)).fetchone() is not None

    def _gate(self,binding):
        self._binding(binding)
        if self._pending(binding.run_id):
            return "uncertain_attempt_requires_review"
        state = preview_local_admission(self._queue,self._providers,binding)
        return None if state.eligible_for_local_review else state.reason

    def add_task(self, title, *, task_id, deps=()):
        self._guard()
        _label(task_id,"task ID")
        handle = self._worktrees.get(task_id)
        if handle is None:
            raise AdmissionError("trusted task worktree not found")
        return self._queue.add_task(title,task_id=task_id, deps=deps, worktree=str(handle.path))

    def claim(self, run_id, event_id):
        """Claim offline queue metadata only; never launches a worker."""
        self._guard()
        return self._queue.claim(run_id,event_id)

    def register(self,binding):
        self._binding(binding)
        with self._queue.active_run(binding.worktree.task_id,binding.run_id,str(binding.worktree.path)):
            return self._providers.register(binding)

    def reconcile(self,binding):
        """Apply persisted gate if provider committed before the queue park."""
        self._binding(binding)
        return reconcile_offline_native_approval(self._queue,self._providers,binding)

    def ingest(self,binding,frame):
        """Serialized native metadata ingress then persisted-gate reconciliation."""
        self._binding(binding)
        result = self._providers.ingest(binding,frame)
        reconciliation = self.reconcile(binding) if result.state.requires_native_review else None
        return result,reconciliation

    def request_review(self,binding,action_id,argv,cwd,*,ttl_seconds=MAX_TTL_SECONDS):
        binding_digest,scope,fingerprint = self._action(binding,action_id,argv,cwd)
        reason = self._gate(binding)
        if reason is not None:
            raise AdmissionError(reason)
        if self._db.execute("SELECT 1 FROM admission_attempts WHERE scope_digest=? AND claimed=1",
                            (scope,)).fetchone():
            raise AdmissionError("action already attempted")
        h = binding.worktree
        request = self._grants.request(binding.run_id,h.task_id,action_id,argv,cwd,h.path,
                                       ttl_seconds=ttl_seconds)
        with self._write():
            link = self._db.execute("SELECT * FROM review_links WHERE grant_id=?",
                                    (request.request_id,)).fetchone()
            if link is None:
                if request.status != "pending":
                    raise AdmissionError("unlinked review must not be reused")
                self._db.execute("INSERT INTO review_links VALUES(?,?,?,?)",
                                 (request.request_id,scope,fingerprint,binding_digest))
            elif (link["scope_digest"],link["action_digest"],link["binding_digest"]) != (
                    scope,fingerprint,binding_digest):
                raise AdmissionError("review link conflicts with trusted action")
        return request

    def approve(self,binding,request,expires_at,signature):
        """Owner-signed local review only; a native gate cannot be cleared here."""
        binding_digest = self._binding(binding)
        if not isinstance(request,GrantRequest):
            raise AdmissionError("local review object required")
        link = self._db.execute("SELECT binding_digest FROM review_links WHERE grant_id=?",
                                (request.request_id,)).fetchone()
        reason = self._gate(binding)
        if link is None or link["binding_digest"] != binding_digest:
            return GrantResult(False,"review_binding_mismatch")
        if reason is not None:
            return GrantResult(False,reason,request.request_id)
        return self._grants.owner_approve(request,expires_at,signature)

    def revoke(self,request,signature):
        self._guard()
        return self._grants.owner_revoke(request,signature)

    def _attempt_row(self,attempt_id):
        return self._db.execute("SELECT * FROM admission_attempts WHERE attempt_id=?",
                                (attempt_id,)).fetchone()

    def _receipt(self,row,duplicate=False):
        return AdmissionReceipt(row["attempt_id"],row["state"],row["reason"],
                                duplicate=duplicate,
                                review_consumed=row["state"]=="review_consumed" and not duplicate)

    def _prepared_result(self,attempt_id,state,reason):
        with self._write():
            row = self._attempt_row(attempt_id)
            if row is None or row["state"]!="prepared":
                raise AdmissionError("prepared attempt no longer available")
            self._db.execute("UPDATE admission_attempts SET state=?,reason=? WHERE attempt_id=?",
                             (state,reason,attempt_id))
            self._append(attempt_id,state)
            return self._receipt(self._attempt_row(attempt_id))

    def attempt(self,binding,attempt_id,grant_id,action_id,argv,cwd):
        """Journal one attempt, consume local grant once, return only offline receipt."""
        _label(attempt_id,"attempt ID")
        _grant_id(grant_id)
        binding_digest,scope,action_digest = self._action(binding,action_id,argv,cwd)
        fingerprint = _digest("dispatch-preview-v1",action_digest,grant_id)
        old = self._attempt_row(attempt_id)
        if old is not None:
            if old["fingerprint"] != fingerprint:
                raise AdmissionError("attempt ID reused with different action")
            return self._receipt(old,duplicate=True)
        link = self._db.execute("SELECT * FROM review_links WHERE grant_id=?",(grant_id,)).fetchone()
        reason = None
        if link is None or (link["binding_digest"],link["scope_digest"],link["action_digest"]) != (
                binding_digest,scope,action_digest):
            reason = "review_binding_mismatch"
        elif self._db.execute("SELECT 1 FROM admission_attempts WHERE claimed=1 AND (scope_digest=? OR grant_id=?)",
                             (scope,grant_id)).fetchone():
            reason = "action_or_grant_already_attempted"
        else:
            reason = self._gate(binding)
        claimed = reason is None
        with self._write():
            self._db.execute(
                """INSERT INTO admission_attempts(attempt_id,run_id,task_id,grant_id,
                   scope_digest,fingerprint,claimed,state,reason,created_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?)""",
                (attempt_id,binding.run_id,binding.worktree.task_id,grant_id,scope,fingerprint,
                 int(claimed),"prepared" if claimed else "blocked",reason or "prepared",self._now()))
            self._append(attempt_id,"prepared" if claimed else "blocked")
            if not claimed:
                return self._receipt(self._attempt_row(attempt_id))
        # Crash here leaves a durable intent, never a repeatable authorization.
        # Recheck persisted provider state, not an old transport reply.
        gate = preview_local_admission(self._queue,self._providers,binding)
        if not gate.eligible_for_local_review:
            return self._prepared_result(attempt_id,"blocked",gate.reason)
        h = binding.worktree
        receipt = self._grants.consume(grant_id,binding.run_id,h.task_id,action_id,argv,cwd,h.path)
        # A crash after consume but before this commit remains ambiguous. Do
        # not claim the review is reusable, even if no actual work ran.
        return self._prepared_result(attempt_id,
                    "review_consumed" if receipt.allowed else "blocked",
                    "offline_review_consumed" if receipt.allowed else "local_review_unavailable")

    def retire_uncertain(self,attempt_id,review_ref,*,reviewed=False):
        """Mark human-inspected attempt permanently retired, never retry it."""
        self._guard()
        _label(attempt_id,"attempt ID")
        _label(review_ref,"review reference")
        if reviewed is not True:
            raise AdmissionError("trusted uncertainty review required")
        with self._write():
            row = self._attempt_row(attempt_id)
            if row is None or row["state"] not in ("prepared","uncertain"):
                raise AdmissionError("no unresolved attempt")
            self._db.execute(
                "UPDATE admission_attempts SET state='retired',reason='reviewed_without_replay',review_ref=? WHERE attempt_id=?",
                (review_ref,attempt_id))
            self._append(attempt_id,"retired")
            return self._receipt(self._attempt_row(attempt_id))

    def attempts(self):
        self._guard()
        return [self._receipt(r,duplicate=True) for r in self._db.execute(
            "SELECT * FROM admission_attempts ORDER BY rowid")]

    def audit(self):
        self._guard()
        return [dict(r) for r in self._db.execute("SELECT * FROM admission_events ORDER BY seq")]

    def review_inventory(self,binding):
        """Owner-facing local review observations for one exact native binding.

        No gate is cleared and no grant is consumed or renewed. Trusted time
        observations can advance the durable anti-rollback floor. An expired
        stored approval, a stale checkout, a native approval, or an uncertain
        admission must never be displayed as an available local review.
        Reasons are fixed observations, not guesses about the human or model.
        """
        binding_digest = self._binding(binding)
        links = list(self._db.execute(
            "SELECT * FROM review_links WHERE binding_digest=? ORDER BY rowid",
            (binding_digest,)))
        pending = self._pending(binding.run_id)
        provider_block = None
        try:
            native = self._providers.state_for(binding)
            if not native.dry_run:
                provider_block = "offline_state_required"
            elif native.requires_native_review:
                provider_block = "native_review_required"
            elif native.status != "running":
                provider_block = "provider_not_running"
        except ProviderError:
            provider_block = "provider_identity_unavailable"
        rows = []
        for link in links:
            preview = self._grants.review_preview(link["grant_id"],
                run_id=binding.run_id,task_id=binding.worktree.task_id)
            if preview is None:
                rows.append(ReviewInventoryItem(link["grant_id"],binding.run_id,
                    binding.worktree.task_id,link["scope_digest"],link["action_digest"],
                    "missing","unavailable","missing_local_review","local_ledger",
                    None,None,None,0,run_admission_blocked=pending,native_blocker=provider_block))
                continue
            request = preview.request
            state,reason,source,remaining = (
                preview.state,preview.reason,preview.source,preview.remaining_uses)
            # Keep irreversible local receipt facts visible. On an unspent
            # receipt, report the independently observed native/admission gate
            # before any local-context ambiguity. Neither source implies that
            # the user personally declined the action.
            if state not in ("revoked","consumed","expired") and source != "clock":
                if pending:
                    state,reason,source,remaining = (
                        "blocked","uncertain_attempt_requires_review","admission_journal",0)
                elif self._db.execute(
                    """SELECT 1 FROM admission_attempts WHERE claimed=1 AND
                       (scope_digest=? OR grant_id=?)""",
                    (link["scope_digest"],link["grant_id"])).fetchone() is not None:
                    state,reason,source,remaining = (
                        "blocked","action_or_grant_already_attempted","admission_journal",0)
                elif provider_block is not None:
                    state,reason,source,remaining = (
                        "blocked",provider_block,"native_provider",0)
            rows.append(ReviewInventoryItem(request.request_id,binding.run_id,
                binding.worktree.task_id,link["scope_digest"],link["action_digest"],
                request.status,state,reason,source,request.deadline,request.expires_at,
                preview.observed_at,remaining,run_admission_blocked=pending,
                native_blocker=provider_block,clock_floor=preview.clock_floor))
        return rows

    def grant_records(self):
        self._guard()
        return self._grants.records()

    def tasks(self):
        self._guard()
        return self._queue.list_tasks()

    def provider_state(self,binding):
        self._binding(binding)
        return self._providers.state_for(binding)
