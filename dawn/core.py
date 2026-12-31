"""Durable local scheduler. Metadata only: no command execution or transcript storage.

Store(path) owns one SQLite connection; use one Store per thread/process. Call
close(), or use it as a context manager. add_task(title, deps=(), worktree=None,
*, task_id=None) creates and returns a Task. Dependencies must already exist.
A supplied ID makes an identical submission idempotent. Titles/worktree labels
are user-visible local metadata; never put a credential or command in them.

claim_next() atomically picks the earliest pending task whose dependencies all
succeeded, or returns None. list_tasks() is in insertion order. transition(id,
status, reason='') saves state and audit in one transaction. Repeating the same
state is a no-op. Only claim_next() starts work. Explicitly moving blocked or
failed work to pending retries it; succeeded work cannot be retried.

recover() is for *exclusive supervisor restart*, after ensuring the old workers
are no longer running. It moves interrupted work to blocked for inspection,
does not repeat side effects and returns the number changed. Don't call this
against a live supervisor. The store is not a sandbox or OS process manager. Tasks owned by the
DecisionStore lifecycle are deliberately skipped by the legacy claim/recover
methods, and legacy transition cannot change their status.

record_event(id,kind,detail='') and events(task_id=None) are an append-only
metadata audit. Only fixed vocabulary is persisted (unrecognized kind -> note,
unrecognized detail -> omitted); raw text, terminal output and tokens are never
copied into audit fields. events() returns dictionaries with seq/task_id/kind/
detail/at. Audit controls are an application property, not tamper-proof storage.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
import re
import sqlite3
import uuid


STATES = frozenset(("pending", "running", "blocked", "succeeded", "failed"))
_ALLOWED = {
    "pending": {"blocked", "failed"},
    "running": {"blocked", "failed", "succeeded"},
    "blocked": {"pending", "failed"},
    "failed": {"pending"},
    "succeeded": set(),
}
_KINDS = frozenset(("note", "policy", "approval", "budget", "loop", "evidence",
                    "check", "review", "checkpoint", "worktree", "verification",
                    "policy_decision", "blocked_action", "limit", "receipt"))
_DETAILS = STATES | frozenset((
    "", "omitted", "allowed", "denied", "deferred", "allow", "deny", "defer",
    "needs_review", "awaiting_approval", "human_review", "approval_required",
    "blocked_by_policy", "budget_exhausted", "time_limit", "token_limit",
    "loop_detected", "no_progress", "checked", "verified", "unverified",
    "passed", "failed_check", "partial", "retry", "test_failed", "tests_passed",
    "interrupted", "manual", "user_request", "cancelled", "error",
))
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,95}\Z")
_SQL = """
CREATE TABLE IF NOT EXISTS tasks (
    id TEXT NOT NULL UNIQUE,
    title TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('pending','running','blocked','succeeded','failed')),
    worktree TEXT
);
CREATE TABLE IF NOT EXISTS deps (
    task_id TEXT NOT NULL REFERENCES tasks(id),
    parent_id TEXT NOT NULL REFERENCES tasks(id),
    PRIMARY KEY (task_id,parent_id),
    CHECK(task_id <> parent_id)
);
-- A durable ownership marker prevents legacy Store APIs from accidentally
-- claiming, retrying, or recovering an event-ledger-managed task.
CREATE TABLE IF NOT EXISTS managed_tasks (
    task_id TEXT PRIMARY KEY REFERENCES tasks(id)
);
CREATE TABLE IF NOT EXISTS audit (
    seq INTEGER PRIMARY KEY, task_id TEXT NOT NULL REFERENCES tasks(id),
    kind TEXT NOT NULL, detail TEXT NOT NULL,
    at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);
CREATE INDEX IF NOT EXISTS queue_state ON tasks(status);
CREATE INDEX IF NOT EXISTS audit_task_seq ON audit(task_id,seq);
"""


@dataclass(frozen=True)
class Task:
    id: str
    title: str
    status: str
    dependencies: tuple[str, ...]
    worktree: str | None


def _meta(value: str, name: str, max_length: int) -> str:
    if (not isinstance(value, str) or not value.strip()
            or len(value) > max_length or not value.isprintable()):
        raise ValueError(f"invalid {name}")
    return value


def _only(value, options, fallback):
    return value if isinstance(value, str) and value in options else fallback


class Store:
    _owns_decision_lifecycle = False

    def _managed(self, task_id):
        return self._db.execute("SELECT 1 FROM managed_tasks WHERE task_id=?", (task_id,)).fetchone() is not None

    def __init__(self, path: str | Path):
        self._db = sqlite3.connect(path, isolation_level=None, timeout=10.0)
        self._db.row_factory = sqlite3.Row
        try:
            self._db.execute("PRAGMA foreign_keys=ON")
            self._db.execute("PRAGMA journal_mode=WAL")
            self._db.execute("PRAGMA synchronous=FULL")
            self._db.executescript(_SQL)
        except BaseException:
            self.close()
            raise

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def close(self):
        self._db.close()

    @contextmanager
    def _write(self):
        self._db.execute("BEGIN IMMEDIATE")
        try:
            yield
            self._db.execute("COMMIT")
        except BaseException:
            self._db.rollback()
            raise

    def _task(self, task_id: str) -> Task:
        row = self._db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        if row is None:
            raise KeyError(task_id)
        deps = self._db.execute(
            "SELECT parent_id FROM deps WHERE task_id=? ORDER BY rowid", (task_id,))
        return Task(row["id"], row["title"], row["status"], tuple(d[0] for d in deps), row["worktree"])

    def _append(self, task_id, kind, detail):
        self._db.execute("INSERT INTO audit(task_id,kind,detail) VALUES(?,?,?)", (task_id, kind, detail))

    def add_task(self, title, deps=(), worktree=None, *, task_id=None) -> Task:
        title = _meta(title, "title", 240)
        if worktree is not None:
            worktree = _meta(str(worktree), "worktree", 1024)
        if task_id is None:
            task_id = uuid.uuid4().hex
        if not isinstance(task_id, str) or not _ID.fullmatch(task_id):
            raise ValueError("invalid task id")
        if isinstance(deps, (str, Task)):
            deps = (deps,)
        parents = tuple(dict.fromkeys(d.id if isinstance(d, Task) else d for d in deps))
        if any(not isinstance(p, str) or not _ID.fullmatch(p) for p in parents):
            raise ValueError("invalid dependency id")
        if task_id in parents:
            raise ValueError("task cannot depend on itself")
        with self._write():
            exists = self._db.execute("SELECT 1 FROM tasks WHERE id=?", (task_id,)).fetchone()
            if exists:
                if self._managed(task_id) != self._owns_decision_lifecycle:
                    raise ValueError("task already belongs to a different scheduler lifecycle")
                task = self._task(task_id)
                if (task.title, set(task.dependencies), task.worktree) != (title, set(parents), worktree):
                    raise ValueError("task id already used for a different definition")
                return task
            for dep in parents:
                self._task(dep)
            self._db.execute("INSERT INTO tasks(id,title,status,worktree) VALUES(?,?,'pending',?)",
                             (task_id, title, worktree))
            if self._owns_decision_lifecycle:
                self._db.execute("INSERT INTO managed_tasks(task_id) VALUES(?)", (task_id,))
            self._db.executemany("INSERT INTO deps(task_id,parent_id) VALUES(?,?)",
                                 ((task_id, dep) for dep in parents))
            self._append(task_id, "created", "pending")
            return self._task(task_id)

    def list_tasks(self) -> list[Task]:
        return [self._task(row[0]) for row in self._db.execute("SELECT id FROM tasks ORDER BY rowid")]

    def claim_next(self) -> Task | None:
        with self._write():
            row = self._db.execute(
                """SELECT t.id FROM tasks AS t WHERE t.status='pending' AND NOT EXISTS
                   (SELECT 1 FROM deps AS d JOIN tasks AS p ON p.id=d.parent_id
                    WHERE d.task_id=t.id AND p.status<>'succeeded')
                   AND NOT EXISTS (SELECT 1 FROM managed_tasks m WHERE m.task_id=t.id)
                   ORDER BY t.rowid LIMIT 1""").fetchone()
            if not row:
                return None
            task_id = row["id"]
            self._db.execute("UPDATE tasks SET status='running' WHERE id=?", (task_id,))
            self._append(task_id, "claimed", "running")
            return self._task(task_id)

    def transition(self, task_id, status, reason="") -> Task:
        if status not in STATES:
            raise ValueError("unknown task status")
        with self._write():
            current = self._task(task_id)
            if self._managed(task_id):
                raise ValueError("decision-managed task requires lifecycle event")
            if current.status == status:
                return current
            if status not in _ALLOWED[current.status]:
                raise ValueError(f"invalid transition: {current.status} -> {status}")
            self._db.execute("UPDATE tasks SET status=? WHERE id=?", (status, task_id))
            self._append(task_id, "state", status)
            if reason:
                self._append(task_id, "reason", _only(reason, _DETAILS, "omitted"))
            return self._task(task_id)

    def record_event(self, task_id, kind, detail="") -> None:
        with self._write():
            self._task(task_id)
            self._append(task_id, _only(kind, _KINDS, "note"), _only(detail, _DETAILS, "omitted"))

    def events(self, task_id=None) -> list[dict]:
        if task_id is None:
            rows = self._db.execute("SELECT * FROM audit ORDER BY seq")
        else:
            rows = self._db.execute("SELECT * FROM audit WHERE task_id=? ORDER BY seq", (task_id,))
        return [dict(row) for row in rows]

    def recover(self) -> int:
        with self._write():
            ids = [r["id"] for r in self._db.execute(
                """SELECT id FROM tasks WHERE status='running'
                   AND id NOT IN (SELECT task_id FROM managed_tasks) ORDER BY rowid""")]
            self._db.executemany("UPDATE tasks SET status='blocked' WHERE id=?",
                                 ((task_id,) for task_id in ids))
            for task_id in ids:
                self._append(task_id, "state", "blocked")
                self._append(task_id, "reason", "interrupted")
            return len(ids)
