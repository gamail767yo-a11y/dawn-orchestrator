"""Offline provider ingress and approval handoff, not a live provider runner.

DAWN accepts a small metadata-only, sequenced protocol over a *trusted local*
transport. The fixture transport and Codex app-server preview normalizer never
start a process, contact a provider, read tokens, or answer native approvals.
Codex preview is a strict subset of the documented app-server JSON-RPC events:
https://github.com/openai/codex/blob/main/codex-rs/app-server/README.md
Unsupported frames must stop the caller for inspection, not silently dispatch.

The pinned run checks an actual Git worktree and its HEAD before each new event.
A HEAD change requires a new explicit binding. This is change provenance, not
a sandbox and not proof of filesystem isolation or successful tests.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import sha256
import json
from pathlib import Path
import re
import sqlite3

from .workspace import Worktree, WorkspaceError, inspect_worktree

_PROVIDERS = frozenset({"fixture", "codex-app-server-preview"})
_KINDS = frozenset({"started", "progress", "approval_required", "completed",
                    "failed", "interrupted"})
_APPROVALS = frozenset({"command", "file_change", "permissions", "user_input"})
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}\Z")
_OID = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")
_MAX_FRAME = 64 * 1024
_COMMON_KEYS = frozenset({"version", "provider", "run_id", "task_id", "worktree", "head",
                          "thread_id", "turn_id", "seq", "event_id", "kind"})
_NATIVE_REQUESTS = {
    "item/commandExecution/requestApproval": "command",
    "item/fileChange/requestApproval": "file_change",
    "item/permissions/requestApproval": "permissions",
    "item/tool/requestUserInput": "user_input",
}
_TERMINAL = frozenset({"awaiting_native_review", "provider_reported_complete",
                       "provider_reported_failure", "interrupted"})
_SCHEMA = """
CREATE TABLE IF NOT EXISTS provider_run (
    run_id TEXT PRIMARY KEY,
    binding TEXT NOT NULL,
    status TEXT NOT NULL,
    last_seq INTEGER NOT NULL DEFAULT 0,
    approval TEXT
);
-- Reserve a native turn for exactly one DAWN run permanently. Terminal
-- attempts cannot be rebound to old native messages under a fresh run ID.
CREATE TABLE IF NOT EXISTS provider_native_turn (
    provider TEXT NOT NULL,
    thread_id TEXT NOT NULL,
    turn_id TEXT NOT NULL,
    run_id TEXT NOT NULL UNIQUE REFERENCES provider_run(run_id),
    PRIMARY KEY(provider, thread_id, turn_id)
);
CREATE TABLE IF NOT EXISTS provider_event (
    run_id TEXT NOT NULL REFERENCES provider_run(run_id),
    event_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    fingerprint TEXT NOT NULL,
    kind TEXT NOT NULL,
    approval TEXT,
    PRIMARY KEY(run_id, event_id),
    UNIQUE(run_id, seq)
);
"""


class ProviderError(ValueError):
    """Invalid, unsupported, conflicting or stale provider metadata."""


@dataclass(frozen=True)
class Readiness:
    dry_run_ready: bool
    live_ready: bool
    reason: str


@dataclass(frozen=True)
class Binding:
    # Trusted supervisor input; never constructed from an incoming provider frame.
    worktree: Worktree
    head: str
    run_id: str
    provider: str
    thread_id: str
    turn_id: str


@dataclass(frozen=True)
class ProviderState:
    run_id: str
    status: str
    last_seq: int
    approval: str | None
    dry_run: bool = True
    # Native approval in this prototype can only be handed to the operator.
    # It can never be sent to the provider by this module.
    requires_native_review: bool = False


@dataclass(frozen=True)
class IngestResult:
    state: ProviderState
    duplicate: bool
    action: str


def _identifier(value, label: str) -> str:
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise ProviderError(f"Invalid {label}")
    return value


def _head(value: str) -> str:
    if not isinstance(value, str) or not _OID.fullmatch(value):
        raise ProviderError("Expected full lowercase commit id")
    return value


def readiness(worktree: Worktree, expected_head: str,
              provider: str = "fixture", *, live: bool = False) -> Readiness:
    """Check local identity only. No binary, account or model quota probing."""
    if live:
        return Readiness(False, False, "Live provider runtime is not implemented")
    if not isinstance(provider, str) or provider not in _PROVIDERS:
        return Readiness(False, False, "Unsupported provider")
    if not isinstance(worktree, Worktree):
        return Readiness(False, False, "Worktree handle required")
    try:
        _head(expected_head)
        actual = inspect_worktree(worktree)
    except (WorkspaceError, ProviderError, OSError, ValueError):
        return Readiness(False, False, "Worktree identity unavailable")
    if actual.head != expected_head:
        return Readiness(False, False, "Worktree HEAD differs from pinned commit")
    return Readiness(True, False, "Offline fixture only; exact worktree HEAD verified")


def _assert_binding(b: Binding) -> None:
    if not isinstance(b, Binding):
        raise ProviderError("Binding required")
    if not isinstance(b.provider, str) or b.provider not in _PROVIDERS:
        raise ProviderError("Unsupported provider")
    if not isinstance(b.worktree, Worktree):
        raise ProviderError("Worktree handle required")
    for value in (b.run_id, b.thread_id, b.turn_id, b.worktree.task_id):
        _identifier(value, "binding identifier")
    result = readiness(b.worktree, b.head, b.provider)
    if not result.dry_run_ready:
        raise ProviderError(result.reason)


def _canonical(obj: dict) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True,
                      allow_nan=False)


def _identity(b: Binding) -> dict:
    return {"provider": b.provider, "run_id": b.run_id, "task_id": b.worktree.task_id,
            "worktree": str(b.worktree.path), "head": b.head,
            "thread_id": b.thread_id, "turn_id": b.turn_id}


def _binding_record(b: Binding) -> str:
    # inspect_worktree has already required and compared the original seal.
    sealed = b.worktree.identity
    return _canonical({**_identity(b), "repo": str(b.worktree.repo),
                       "pool": str(b.worktree.pool), "branch": b.worktree.branch,
                       "base": b.worktree.base,
                       "checkout_identity": {"linked_gitdir": sealed.linked_gitdir,
                                             "nodes": sealed.nodes}})


def _load(line: bytes | str) -> dict:
    if isinstance(line, str):
        if len(line) > _MAX_FRAME:
            raise ProviderError("Frame exceeds metadata budget")
        try:
            line = line.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise ProviderError("Invalid UTF-8 frame") from exc
    if not isinstance(line, bytes) or len(line) > _MAX_FRAME:
        raise ProviderError("Frame must be bounded UTF-8 JSON")

    def object_pairs(pairs):
        obj = {}
        for key, value in pairs:
            if key in obj:
                raise ProviderError("Duplicate JSON key")
            obj[key] = value
        return obj

    def reject_constant(_):
        raise ProviderError("Invalid non-finite number")

    try:
        obj = json.loads(line.decode("utf-8"), object_pairs_hook=object_pairs,
                         parse_constant=reject_constant)
    except (UnicodeError, ValueError, RecursionError) as exc:
        raise ProviderError("Malformed JSON frame") from exc
    if type(obj) is not dict:
        raise ProviderError("JSON object required")
    return obj


def _seq(value) -> int:
    if type(value) is not int or not 1 <= value < 2**63:
        raise ProviderError("Invalid event sequence")
    return value


def _validate_frame(b: Binding, obj: dict) -> None:
    kind = obj.get("kind")
    if not isinstance(kind, str) or kind not in _KINDS:
        raise ProviderError("Unsupported event kind")
    keys = _COMMON_KEYS | ({"approval"} if kind == "approval_required" else set())
    if set(obj) != keys or type(obj["version"]) is not int or obj["version"] != 1:
        raise ProviderError("Invalid event fields or version")
    if any(obj[key] != value for key, value in _identity(b).items()):
        raise ProviderError("Event identity does not match pinned run")
    _seq(obj["seq"])
    _identifier(obj["event_id"], "event id")
    if kind == "approval_required":
        action = obj["approval"]
        if not isinstance(action, str) or action not in _APPROVALS:
            raise ProviderError("Unsupported native approval")


def _frame(b: Binding, seq: int, event_id: str, kind: str,
           approval: str | None = None) -> str:
    obj = {"version": 1, **_identity(b), "seq": seq, "event_id": event_id, "kind": kind}
    if approval is not None:
        obj["approval"] = approval
    _validate_frame(b, obj)
    return _canonical(obj)


class FixtureTransport:
    """Produce deterministic metadata for offline integration tests, never run commands."""

    @staticmethod
    def event(binding: Binding, seq: int, kind: str, *,
              approval: str | None = None, event_id: str | None = None) -> str:
        if binding.provider != "fixture":
            raise ProviderError("Fixture transport requires fixture binding")
        return _frame(binding, seq, f"fixture-{seq}" if event_id is None else event_id,
                      kind, approval)


def codex_preview(binding: Binding, seq: int, native_frame: str | bytes) -> str:
    """Translate a bounded subset of documented app-server frames for offline testing.

    Native request IDs and item IDs are correlated; commands, prompt text, choices,
    patches and credential-bearing data are discarded. Never replies to JSON-RPC.
    Only the pinned thread and turn are accepted; no fallback to another workspace.
    Every approval or request-user-input causes an operator handoff, not automatic
    execution. This is a normalizer, not a protocol connection or API entitlement.
    """
    if binding.provider != "codex-app-server-preview":
        raise ProviderError("Codex preview binding required")
    obj = _load(native_frame)
    if not set(obj) <= {"jsonrpc", "method", "params", "id"}:
        raise ProviderError("Ambiguous native frame envelope")
    if "jsonrpc" in obj and obj["jsonrpc"] != "2.0":
        raise ProviderError("Unsupported JSON-RPC version")
    method, params = obj.get("method"), obj.get("params")
    if not isinstance(method, str) or type(params) is not dict:
        raise ProviderError("Unsupported Codex frame")
    if params.get("threadId") != binding.thread_id:
        raise ProviderError("Foreign Codex thread")
    if method in _NATIVE_REQUESTS:
        if params.get("turnId") != binding.turn_id:
            raise ProviderError("Foreign Codex turn")
        item_id = _identifier(params.get("itemId"), "native item id")
        request_id = obj.get("id")
        if type(request_id) is int:
            if not 0 <= request_id < 2**63:
                raise ProviderError("Invalid RPC request id")
        else:
            _identifier(request_id, "RPC request id")
        cwd = params.get("cwd")
        # Never accept a command explicitly targeting a different location.
        # Missing cwd (some approval types) still requires human native review.
        if cwd is not None and cwd != str(binding.worktree.path):
            raise ProviderError("Native approval points outside pinned checkout")
        key = {"method": method, "request_id": request_id, "item_id": item_id}
        event_id = sha256(_canonical(key).encode()).hexdigest()
        return _frame(binding, seq, event_id, "approval_required", _NATIVE_REQUESTS[method])
    if method not in {"turn/started", "turn/completed"} or "id" in obj:
        raise ProviderError("Unsupported Codex frame; stop for inspection")
    turn = params.get("turn")
    if type(turn) is not dict or turn.get("id") != binding.turn_id:
        raise ProviderError("Foreign or malformed Codex turn")
    status = turn.get("status")
    if method == "turn/started" and status == "inProgress":
        kind = "started"
    elif method == "turn/completed":
        outcomes = {"completed": "completed", "failed": "failed", "interrupted": "interrupted"}
        if not isinstance(status, str) or status not in outcomes:
            raise ProviderError("Unsupported Codex turn status")
        kind = outcomes[status]
    else:
        raise ProviderError("Unsupported Codex turn status")
    event_id = sha256(method.encode()).hexdigest()
    return _frame(binding, seq, event_id, kind)


class ProviderStore:
    """Durable metadata ingress. Use one SQLite connection per local supervisor.

    The DB must be operator-controlled; this is not a tamper-proof audit service.
    Identical replays remain no-ops across reopen. Gaps, rewritten sequences, and
    conflicts reject. No read method contacts a provider. Registration does not
    launch work. Terminal status is provider-reported only, not verified success.
    A run waiting for approval cannot be advanced by subsequent provider events.
    Native (provider, thread, turn) identities are never rebound, even after
    completion. A later explicit binding must refer to a fresh native turn;
    a real supervisor would first verify the previous worker stopped.
    This fixture cannot establish that a live provider actually stopped.
    """

    def __init__(self, path: str | Path):
        self._db = sqlite3.connect(path, isolation_level=None, timeout=10.0)
        self._db.row_factory = sqlite3.Row
        try:
            self._db.execute("PRAGMA foreign_keys=ON")
            self._db.execute("PRAGMA journal_mode=WAL")
            self._db.execute("PRAGMA synchronous=FULL")
            self._db.executescript(_SCHEMA)
            self._reserve_existing_turns()
        except BaseException:
            self._db.close()
            raise

    def close(self):
        self._db.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    @contextmanager
    def _transaction(self):
        self._db.execute("BEGIN IMMEDIATE")
        try:
            yield
            self._db.execute("COMMIT")
        except BaseException:
            self._db.rollback()
            raise

    def _reserve_existing_turns(self) -> None:
        """Backfill old metadata without silently adopting or merging duplicates."""
        with self._transaction():
            rows = self._db.execute("SELECT run_id,binding FROM provider_run")
            for row in rows:
                record = _load(row["binding"])
                provider = record.get("provider")
                if not isinstance(provider, str) or provider not in _PROVIDERS:
                    raise ProviderError("Unrecognized previously registered provider")
                thread = _identifier(record.get("thread_id"), "registered thread id")
                turn = _identifier(record.get("turn_id"), "registered turn id")
                run = _identifier(row["run_id"], "registered run id")
                known = self._db.execute(
                    "SELECT provider,thread_id,turn_id FROM provider_native_turn WHERE run_id=?",
                    (run,)).fetchone()
                if known is not None:
                    if tuple(known) != (provider, thread, turn):
                        raise ProviderError("Inconsistent persisted native turn registration")
                    continue
                try:
                    self._db.execute(
                        "INSERT INTO provider_native_turn(provider,thread_id,turn_id,run_id) VALUES(?,?,?,?)",
                        (provider, thread, turn, run))
                except sqlite3.IntegrityError as exc:
                    raise ProviderError("Previously registered native turn has conflicting owners") from exc

    def state(self, run_id: str) -> ProviderState:
        """Read durable metadata only. This does not certify the current checkout."""
        row = self._db.execute("SELECT * FROM provider_run WHERE run_id=?",
                               (_identifier(run_id, "run id"),)).fetchone()
        if row is None:
            raise ProviderError("Unknown run")
        return ProviderState(run_id, row["status"], row["last_seq"], row["approval"],
                             requires_native_review=row["status"] == "awaiting_native_review")

    def state_for(self, binding: Binding) -> ProviderState:
        """Check the exact persisted binding and current checkout before returning state."""
        _assert_binding(binding)
        row = self._db.execute("SELECT binding FROM provider_run WHERE run_id=?",
                               (binding.run_id,)).fetchone()
        if row is None or row["binding"] != _binding_record(binding):
            raise ProviderError("Unregistered or changed run binding")
        return self.state(binding.run_id)

    def register(self, binding: Binding) -> ProviderState:
        _assert_binding(binding)
        record = _binding_record(binding)
        with self._transaction():
            existing = self._db.execute("SELECT binding FROM provider_run WHERE run_id=?",
                                        (binding.run_id,)).fetchone()
            native_key = (binding.provider, binding.thread_id, binding.turn_id)
            reserved = self._db.execute(
                "SELECT run_id FROM provider_native_turn WHERE provider=? AND thread_id=? AND turn_id=?",
                native_key).fetchone()
            if reserved is not None and reserved["run_id"] != binding.run_id:
                raise ProviderError("Native provider turn already belongs to a different run")
            if existing is None:
                if reserved is not None:
                    raise ProviderError("Native turn registration is inconsistent")
                self._db.execute("INSERT INTO provider_run(run_id,binding,status) VALUES(?,?,'registered')",
                                 (binding.run_id, record))
                self._db.execute(
                    "INSERT INTO provider_native_turn(provider,thread_id,turn_id,run_id) VALUES(?,?,?,?)",
                    (*native_key, binding.run_id))
            elif existing["binding"] != record or reserved is None:
                raise ProviderError("Run ID already bound to different or unsealed identity")
            return self.state(binding.run_id)

    def ingest(self, binding: Binding, frame: str | bytes) -> IngestResult:
        _assert_binding(binding)
        obj = _load(frame)
        _validate_frame(binding, obj)
        fingerprint = sha256(_canonical(obj).encode()).hexdigest()
        run_id, event_id, seq, kind = (obj[k] for k in ("run_id", "event_id", "seq", "kind"))
        with self._transaction():
            known = self._db.execute("SELECT binding FROM provider_run WHERE run_id=?",
                                     (run_id,)).fetchone()
            if known is None or known["binding"] != _binding_record(binding):
                raise ProviderError("Unregistered or changed run binding")
            current = self.state(run_id)
            duplicate = self._db.execute(
                "SELECT fingerprint FROM provider_event WHERE run_id=? AND event_id=?",
                (run_id, event_id)).fetchone()
            if duplicate is not None:
                if duplicate["fingerprint"] != fingerprint:
                    raise ProviderError("Conflicting replay for existing event id")
                return IngestResult(current, True, "no_action")
            if seq != current.last_seq + 1:
                raise ProviderError("Stale or missing event sequence")
            if current.status in _TERMINAL:
                raise ProviderError("Run stopped; native review or new explicit binding required")
            if kind == "started":
                if current.status != "registered":
                    raise ProviderError("Run already started")
                status = "running"
            else:
                if current.status != "running":
                    raise ProviderError("No start event recorded")
                status = {"progress": "running", "approval_required": "awaiting_native_review",
                          "completed": "provider_reported_complete", "failed": "provider_reported_failure",
                          "interrupted": "interrupted"}[kind]
            approval = obj.get("approval")  # only a fixed category, not request data
            self._db.execute(
                "INSERT INTO provider_event(run_id,event_id,seq,fingerprint,kind,approval) VALUES(?,?,?,?,?,?)",
                (run_id, event_id, seq, fingerprint, kind, approval))
            self._db.execute("UPDATE provider_run SET status=?,last_seq=?,approval=? WHERE run_id=?",
                             (status, seq, approval, run_id))
            action = ("park_and_show_native_approval" if approval else
                      "verify_independent_evidence" if kind == "completed" else "record_only")
            return IngestResult(self.state(run_id), False, action)
