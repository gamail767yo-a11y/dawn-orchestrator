"""Event-ledger scheduler for a trusted local supervisor.

A DecisionStore has the normal Store task creation/listing API, but owns a
separate lifecycle: legacy Store.claim_next/transition/recover cannot operate
on its tasks. Dependencies may belong to either lifecycle. DecisionStore runs
are attempts, not provider sessions: every dispatch requires a new run_id and
event_id. Call claim once per trusted scheduling event. It never starts a
process, polls a model, waits for provider quota, or infers a permission.

claim(run_id,event_id) -> RunClaim or None. An exact duplicate event never
returns a second dispatch (including a previous empty claim). A reused event
ID with different inputs raises; a second event using an old claim run ID also
raises. park(task_id,run_id,question_id,kind,question_ref,event_id) -> bool
atomically records a question and closes the active run. Further questions
for that same parked run may be recorded while it still awaits review.
checkpoint(task_id,run_id,checkpoint_ref,event_id) -> bool records a reference
to *observed* progress, not permission to repeat a command. finish() closes a
matching active run with terminal state; external verification is the caller's
responsibility.

resolve(question_id,choice,event_id,answer_ref=None) -> bool records a human
decision: "answered" for project questions, "skip" to abandon the blocked step,
"defer" leaves the question open. Provider approval questions only accept skip
or defer; native provider permission checks remain in force. The method is a
trusted-supervisor bookkeeping API, not an authenticator or remote action.
Recovery questions only accept "reconciled" or "defer". A non-defer choice
requires answer_ref. No method approves, executes or retries the original
command.

reconcile_stopped(task_id,run_id,proof_ref,event_id,workers_stopped=True)
records a trusted supervisor's explicit out-of-band verification that the old
worker (including a native session) has terminated and can no longer act.
Its proof reference is not itself authentication or provider approval. In the
absence of this observation, keep the task blocked. A local skip, grant,
question resolution, provider awaiting-review state, or controller restart
does not establish worker termination. No method stops a worker or checks a
live provider. A real adapter must establish that external fact first.

resume(task_id,run_id,checkpoint_ref,event_id) -> bool explicitly requeues a
parked/interrupted run once every question is closed AND worker termination
has been reconciled, with a reviewed progress reference. The next claim gets a *new* run ID and that checkpoint reference,
so an adapter must resume from observed state instead of blind replay.
recover(event_id,workers_stopped=True) -> int is for exclusive supervisor
restart **after** independently ensuring no old worker can still act. It
parks active runs and creates recovery questions, never queues/replays them.

Duplicate successful mutation events return False (duplicate recover returns
zero). All state changes and receipts share a SQLite transaction; only the
supervisor may call these methods. IDs and references are bounded opaque labels
pointing to locally reviewed, separately stored data. Never put credentials,
raw provider text, commands, personal data or secret material into them.
No shell, model provider, network, release, or integration action is included.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path

from .core import Store, Task, _ID


QUESTION_KINDS = frozenset(("requirements", "product_decision", "ambiguous_scope", "provider_approval"))
CHOICES = frozenset(("answered", "skip", "defer", "reconciled"))
_SQL = """
CREATE TABLE IF NOT EXISTS decision_runs (
    run_id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES managed_tasks(task_id),
    phase TEXT NOT NULL CHECK(phase IN ('running','parked','interrupted','succeeded','failed')),
    checkpoint_ref TEXT,
    resume_ref TEXT,
    stopped_ref TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS decision_one_active_run
    ON decision_runs(task_id) WHERE phase='running';
CREATE INDEX IF NOT EXISTS decision_runs_task ON decision_runs(task_id);
CREATE TABLE IF NOT EXISTS questions (
    question_id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES managed_tasks(task_id),
    run_id TEXT NOT NULL REFERENCES decision_runs(run_id),
    kind TEXT NOT NULL,
    question_ref TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('open','resolved')),
    choice TEXT,
    answer_ref TEXT
);
CREATE INDEX IF NOT EXISTS questions_run_state ON questions(run_id,state);
CREATE TABLE IF NOT EXISTS decision_events (
    seq INTEGER PRIMARY KEY,
    event_id TEXT NOT NULL UNIQUE,
    op TEXT NOT NULL,
    signature TEXT NOT NULL,
    task_id TEXT REFERENCES managed_tasks(task_id),
    run_id TEXT,
    question_id TEXT,
    outcome TEXT NOT NULL,
    at TEXT NOT NULL DEFAULT(strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);
CREATE UNIQUE INDEX IF NOT EXISTS decision_claim_id
    ON decision_events(run_id) WHERE op='claim';
"""


@dataclass(frozen=True)
class RunClaim:
    task: Task
    run_id: str
    predecessor_run_id: str | None
    resume_checkpoint_ref: str | None


@dataclass(frozen=True)
class Question:
    question_id: str
    task_id: str
    run_id: str
    kind: str
    question_ref: str
    state: str
    choice: str | None
    answer_ref: str | None


def _label(value: str, field: str) -> str:
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise ValueError(f"invalid {field}: expected an opaque ID")
    return value


def _signature(op: str, args: tuple) -> str:
    return hashlib.sha256(json.dumps((op, args), separators=(",", ":")).encode()).hexdigest()


class DecisionStore(Store):
    _owns_decision_lifecycle = True

    def __init__(self, path: str | Path):
        super().__init__(path)
        try:
            self._db.executescript(_SQL)
            # Additive migration for stores created before stop reconciliation.
            with self._write():
                columns = {r["name"] for r in self._db.execute("PRAGMA table_info(decision_runs)")}
                if "stopped_ref" not in columns:
                    self._db.execute("ALTER TABLE decision_runs ADD COLUMN stopped_ref TEXT")
                    # Legacy requeued attempts lack a termination witness. Park
                    # them instead of either dispatching or wedging other work.
                    legacy = list(self._db.execute(
                        """SELECT t.id FROM tasks t JOIN managed_tasks m ON m.task_id=t.id
                           WHERE t.status='pending' AND EXISTS
                             (SELECT 1 FROM decision_runs r WHERE r.task_id=t.id)"""))
                    for row in legacy:
                        tid = row["id"]
                        run = self._latest(tid)
                        self._db.execute("UPDATE decision_runs SET resume_ref=NULL WHERE run_id=?",
                                         (run["run_id"],))
                        self._state(tid, "blocked", "needs_review")
        except BaseException:
            self.close()
            raise

    def _new_event(self, event_id, op, args):
        _label(event_id, "event_id")
        fingerprint = _signature(op, args)
        old = self._db.execute("SELECT signature FROM decision_events WHERE event_id=?", (event_id,)).fetchone()
        if old is not None:
            if old["signature"] != fingerprint:
                raise ValueError("event ID already used for a different operation")
            return None
        return fingerprint

    def _receipt(self, event_id, op, signature, *, task_id=None, run_id=None,
                 question_id=None, outcome):
        self._db.execute(
            """INSERT INTO decision_events(event_id,op,signature,task_id,run_id,question_id,outcome)
               VALUES(?,?,?,?,?,?,?)""",
            (event_id, op, signature, task_id, run_id, question_id, outcome))

    def _state(self, task_id, status, reason=None):
        self._db.execute("UPDATE tasks SET status=? WHERE id=?", (status, task_id))
        self._append(task_id, "state", status)
        if reason is not None:
            self._append(task_id, "reason", reason)

    def _latest(self, task_id):
        return self._db.execute(
            "SELECT * FROM decision_runs WHERE task_id=? ORDER BY rowid DESC LIMIT 1",
            (task_id,)).fetchone()

    def _current(self, task_id, run_id, phases, status):
        task = self._task(_label(task_id, "task_id"))
        _label(run_id, "run_id")
        run = self._latest(task_id)
        if run is None or run["run_id"] != run_id or run["phase"] not in phases or task.status != status:
            raise ValueError("stale or inactive run")
        return run

    @contextmanager
    def active_run(self, task_id, run_id, worktree: str):
        """Trusted grant supervisor guard: hold scheduler write lock for checks.

        Caller must separately validate actual Git provenance and OS isolation.
        Only exact canonical worktree path and current active attempt qualify;
        do not call another scheduler mutation from inside this context.
        """
        if not isinstance(worktree, str):
            raise ValueError("canonical worktree path required")
        try:
            observed = Path(worktree).resolve(strict=True)
        except (OSError, RuntimeError, ValueError) as exc:
            raise ValueError("worktree unavailable") from exc
        if str(observed) != worktree or not observed.is_dir():
            raise ValueError("canonical worktree directory required")
        with self._write():
            self._current(task_id, run_id, {"running"}, "running")
            task = self._task(task_id)
            if task.worktree != worktree:
                raise ValueError("worktree does not match pinned task")
            yield task

    def claim_next(self, *, run_id, event_id) -> RunClaim | None:
        return self.claim(run_id, event_id)

    def claim(self, run_id, event_id) -> RunClaim | None:
        _label(run_id, "run_id")
        with self._write():
            sig = self._new_event(event_id, "claim", (run_id,))
            if sig is None:
                return None
            if self._db.execute("SELECT 1 FROM decision_events WHERE op='claim' AND run_id=?", (run_id,)).fetchone():
                raise ValueError("run ID already submitted")
            row = self._db.execute(
                """SELECT t.id FROM tasks t JOIN managed_tasks m ON m.task_id=t.id
                   WHERE t.status='pending' AND NOT EXISTS
                     (SELECT 1 FROM deps d JOIN tasks p ON p.id=d.parent_id
                      WHERE d.task_id=t.id AND p.status<>'succeeded')
                   ORDER BY t.rowid LIMIT 1""").fetchone()
            if row is None:
                self._receipt(event_id, "claim", sig, run_id=run_id, outcome="empty")
                return None
            task_id = row["id"]
            old = self._latest(task_id)
            checkpoint = None if old is None else old["resume_ref"]
            if old is not None and (checkpoint is None or old["stopped_ref"] is None):
                raise RuntimeError("previous attempt lacks reviewed progress and stopped-worker proof")
            self._db.execute(
                "INSERT INTO decision_runs(run_id,task_id,phase) VALUES(?,?,'running')",
                (run_id, task_id))
            self._state(task_id, "running")
            self._receipt(event_id, "claim", sig, task_id=task_id, run_id=run_id, outcome="dispatched")
            return RunClaim(self._task(task_id), run_id, old["run_id"] if old else None, checkpoint)

    def checkpoint(self, task_id, run_id, checkpoint_ref, event_id) -> bool:
        _label(task_id, "task_id")
        _label(run_id, "run_id")
        _label(checkpoint_ref, "checkpoint_ref")
        with self._write():
            sig = self._new_event(event_id, "checkpoint", (task_id, run_id, checkpoint_ref))
            if sig is None:
                return False
            self._current(task_id, run_id, {"running"}, "running")
            self._db.execute("UPDATE decision_runs SET checkpoint_ref=? WHERE run_id=?",
                             (checkpoint_ref, run_id))
            self._append(task_id, "checkpoint", "checked")
            self._receipt(event_id, "checkpoint", sig, task_id=task_id, run_id=run_id, outcome="recorded")
            return True

    def _question(self, question_id, task_id, run_id, kind, ref):
        if self._db.execute("SELECT 1 FROM questions WHERE question_id=?", (question_id,)).fetchone():
            raise ValueError("question ID already used")
        self._db.execute(
            """INSERT INTO questions(question_id,task_id,run_id,kind,question_ref,state)
               VALUES(?,?,?,?,?,'open')""", (question_id, task_id, run_id, kind, ref))

    def park(self, task_id, run_id, question_id, kind, question_ref, event_id) -> bool:
        _label(task_id, "task_id")
        _label(run_id, "run_id")
        _label(question_id, "question_id")
        if question_id.startswith("recovery-"):
            raise ValueError("reserved question ID prefix")
        _label(question_ref, "question_ref")
        if kind not in QUESTION_KINDS:
            raise ValueError("unknown question kind")
        with self._write():
            sig = self._new_event(event_id, "park", (task_id, run_id, question_id, kind, question_ref))
            if sig is None:
                return False
            task = self._task(task_id)
            if task.status == "running":
                self._current(task_id, run_id, {"running"}, "running")
                self._db.execute("UPDATE decision_runs SET phase='parked' WHERE run_id=?", (run_id,))
                self._state(task_id, "blocked", "human_review")
            else:
                self._current(task_id, run_id, {"parked"}, "blocked")
            self._question(question_id, task_id, run_id, kind, question_ref)
            self._append(task_id, "blocked_action", "awaiting_approval" if kind == "provider_approval" else "human_review")
            self._receipt(event_id, "park", sig, task_id=task_id, run_id=run_id, question_id=question_id, outcome="open")
            return True

    def resolve(self, question_id, choice, event_id, answer_ref=None) -> bool:
        _label(question_id, "question_id")
        if choice not in CHOICES:
            raise ValueError("unknown decision choice")
        if choice == "defer":
            if answer_ref is not None:
                raise ValueError("defer has no answer")
        else:
            _label(answer_ref, "answer_ref")
        with self._write():
            sig = self._new_event(event_id, "resolve", (question_id, choice, answer_ref))
            if sig is None:
                return False
            q = self._db.execute("SELECT * FROM questions WHERE question_id=?", (question_id,)).fetchone()
            if q is None:
                raise KeyError(question_id)
            if q["state"] != "open":
                raise ValueError("question already resolved")
            self._current(q["task_id"], q["run_id"], {"parked", "interrupted"}, "blocked")
            legal = ({"skip", "defer"} if q["kind"] == "provider_approval" else
                     {"reconciled", "defer"} if q["kind"] == "recovery" else
                     {"answered", "skip", "defer"})
            if choice not in legal:
                raise ValueError("choice is not permitted for this question")
            if choice != "defer":
                self._db.execute("UPDATE questions SET state='resolved',choice=?,answer_ref=? WHERE question_id=?",
                                 (choice, answer_ref, question_id))
            self._append(q["task_id"], "policy_decision", "deferred" if choice == "defer" else "checked")
            self._receipt(event_id, "resolve", sig, task_id=q["task_id"], run_id=q["run_id"],
                          question_id=question_id, outcome=choice)
            return True

    def reconcile_stopped(self, task_id, run_id, proof_ref, event_id, *, workers_stopped=False) -> bool:
        """Record an independently verified stopped worker; never stops it.

        Trusted supervisor API. False/missing observation cannot clear a
        blocker. Provider-native review and permissions remain independent.
        """
        if workers_stopped is not True:
            raise ValueError("independent observation of worker termination required")
        _label(task_id, "task_id")
        _label(run_id, "run_id")
        _label(proof_ref, "proof_ref")
        with self._write():
            sig = self._new_event(event_id, "reconcile_stopped", (task_id, run_id, proof_ref))
            if sig is None:
                return False
            run = self._current(task_id, run_id, {"parked", "interrupted"}, "blocked")
            if run["stopped_ref"] is not None:
                raise ValueError("worker termination already reconciled")
            self._db.execute("UPDATE decision_runs SET stopped_ref=? WHERE run_id=?", (proof_ref, run_id))
            self._append(task_id, "checkpoint", "checked")
            self._receipt(event_id, "reconcile_stopped", sig, task_id=task_id,
                          run_id=run_id, outcome="stopped_verified")
            return True

    def resume(self, task_id, run_id, checkpoint_ref, event_id) -> bool:
        _label(task_id, "task_id")
        _label(run_id, "run_id")
        _label(checkpoint_ref, "checkpoint_ref")
        with self._write():
            sig = self._new_event(event_id, "resume", (task_id, run_id, checkpoint_ref))
            if sig is None:
                return False
            run = self._current(task_id, run_id, {"parked", "interrupted"}, "blocked")
            if run["stopped_ref"] is None:
                raise ValueError("old worker termination must be independently reconciled first")
            if self._db.execute("SELECT 1 FROM questions WHERE run_id=? AND state='open'", (run_id,)).fetchone():
                raise ValueError("open decisions must be reviewed first")
            self._db.execute("UPDATE decision_runs SET resume_ref=? WHERE run_id=?", (checkpoint_ref, run_id))
            self._state(task_id, "pending", "retry")
            self._receipt(event_id, "resume", sig, task_id=task_id, run_id=run_id, outcome="requeued")
            return True

    def finish(self, task_id, run_id, status, event_id) -> bool:
        _label(task_id, "task_id")
        _label(run_id, "run_id")
        if status not in {"succeeded", "failed"}:
            raise ValueError("finish requires terminal status")
        with self._write():
            sig = self._new_event(event_id, "finish", (task_id, run_id, status))
            if sig is None:
                return False
            self._current(task_id, run_id, {"running"}, "running")
            self._db.execute("UPDATE decision_runs SET phase=? WHERE run_id=?", (status, run_id))
            self._state(task_id, status)
            self._receipt(event_id, "finish", sig, task_id=task_id, run_id=run_id, outcome=status)
            return True

    def recover(self, event_id, *, workers_stopped=False) -> int:
        if workers_stopped is not True:
            raise ValueError("exclusive recovery requires independently stopped workers")
        with self._write():
            sig = self._new_event(event_id, "recover", ())
            if sig is None:
                return 0
            rows = list(self._db.execute("SELECT * FROM decision_runs WHERE phase='running' ORDER BY rowid"))
            for row in rows:
                tid, rid = row["task_id"], row["run_id"]
                self._current(tid, rid, {"running"}, "running")
                self._db.execute("UPDATE decision_runs SET phase='interrupted' WHERE run_id=?", (rid,))
                self._state(tid, "blocked", "interrupted")
                qid = "recovery-" + hashlib.sha256(rid.encode()).hexdigest()
                self._question(qid, tid, rid, "recovery", qid)
            self._receipt(event_id, "recover", sig, outcome=str(len(rows)))
            return len(rows)

    def blocked_questions(self, task_id=None, *, include_resolved=False) -> list[Question]:
        query = "SELECT * FROM questions WHERE 1=1"
        args = ()
        if task_id is not None:
            query += " AND task_id=?"
            args = (_label(task_id, "task_id"),)
        if not include_resolved:
            query += " AND state='open'"
        return [Question(**dict(r)) for r in self._db.execute(query + " ORDER BY rowid", args)]

    def runs(self, task_id=None) -> list[dict]:
        if task_id is None:
            rows = self._db.execute("SELECT * FROM decision_runs ORDER BY rowid")
        else:
            rows = self._db.execute("SELECT * FROM decision_runs WHERE task_id=? ORDER BY rowid",
                                    (_label(task_id, "task_id"),))
        return [dict(r) for r in rows]

    def decision_events(self) -> list[dict]:
        rows = self._db.execute(
            "SELECT seq,event_id,op,task_id,run_id,question_id,outcome,at FROM decision_events ORDER BY seq")
        return [dict(r) for r in rows]
