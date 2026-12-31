"""Evidence-based watchdog for one task/attempt; no shell, signals, or network I/O.

A trusted observer supplies normalized process events, *not* agent stdout:
    guard = Watchdog(Limits(max_cost_usd="2.00"))
    snapshot = state_fingerprint(b"unchanged-code", b"tests: 2 failed")
    result = guard.observe(Observation("step-1", ("pytest",), snapshot,
                           exit_code=1, cost_total_usd="0.03"))
    if result.action == "pause":
        ...  # Persist reason/checkpoint; do not dispatch the next action.

Feed every unique completion (even repeats) a new ID. Use the same ID on replay.
Fingerprint working tree content (including new files) and stable test outcomes,
not timestamps/progress bars. Missing evidence is not evidence of a loop.
Reports are cumulative for this task. Set unknown monetary amounts to None.
Configured caps stop admission *after observed spend*; this is not a provider
billing limiter. Reserve a worst-case amount upstream to bound in-flight spend.
Call tick() periodically even when the process is quiet. Resume sticky pauses only
after owner review. Use PersistentWatchdog to preserve caps, event identity, pauses and waiting
across a supervisor restart. Use BudgetLedger for global pre-dispatch reservations.
"""

from collections import deque
from dataclasses import asdict, dataclass
from decimal import Decimal, InvalidOperation
from hashlib import sha256
import json
import math
import sqlite3
import time
import uuid
from typing import Callable, Optional, Tuple, Union

Money = Union[Decimal, str, int, float]


def state_fingerprint(diff: bytes, test_status: bytes) -> str:
    """Unambiguous content fingerprint; callers canonicalize volatile test data."""
    h = sha256()
    for chunk in (diff, test_status):
        if not isinstance(chunk, bytes):
            raise TypeError("fingerprint components must be bytes")
        h.update(len(chunk).to_bytes(8, "big"))
        h.update(chunk)
    return h.hexdigest()


def _amount(value: Money) -> Decimal:
    try:
        n = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError("invalid cost") from exc
    if not n.is_finite() or n < 0:
        raise ValueError("cost must be finite and nonnegative")
    return n


def _integer(n, minimum=0):
    return type(n) is int and n >= minimum


@dataclass(frozen=True)
class Limits:
    repeat_limit: int = 4             # identical successful completions per window
    failure_limit: int = 3            # identical failures (includes initial attempt)
    window: int = 12                  # recent completed actions with unchanged state
    min_stagnant_s: float = 30.0      # suppress brief benign repeated activity
    silent_after_s: float = 300.0     # no observer/liveness evidence; notify only
    max_elapsed_s: Optional[float] = 8 * 3600
    max_tokens: Optional[int] = None
    max_cost_usd: Optional[Money] = None

    def __post_init__(self):
        if not (_integer(self.repeat_limit, 2) and _integer(self.failure_limit, 1)
                and _integer(self.window, max(self.repeat_limit, self.failure_limit))
                and self.window <= 4096):
            raise ValueError("invalid recurrence limits/window")
        for n in (self.min_stagnant_s, self.silent_after_s, self.max_elapsed_s):
            if n is not None and (type(n) not in (float, int) or not math.isfinite(n) or n < 0):
                raise ValueError("invalid duration")
        if self.min_stagnant_s is None or not self.silent_after_s:
            raise ValueError("missing interval/nonpositive silence threshold")
        if self.max_tokens is not None and not _integer(self.max_tokens):
            raise ValueError("invalid token cap")
        if self.max_cost_usd is not None:
            object.__setattr__(self, "max_cost_usd", _amount(self.max_cost_usd))


@dataclass(frozen=True)
class Observation:
    event_id: str
    argv: Tuple[str, ...] = ()
    state_hash: Optional[str] = None
    phase: str = "completed"              # running = trusted liveness sample
    exit_code: Optional[int] = None
    tokens_total: Optional[int] = None    # None means *currently* unknown
    cost_total_usd: Optional[Money] = None
    expected_poll: bool = False          # trusted adapter only; successes exempt
    wait_for_s: Optional[float] = None    # trusted deterministic scheduler wait
    compaction_before_tokens: Optional[int] = None
    compaction_after_tokens: Optional[int] = None
    compaction_window_tokens: Optional[int] = None

    def __post_init__(self):
        if not isinstance(self.event_id, str) or not self.event_id or len(self.event_id) > 256:
            raise ValueError("event_id is required (max 256 characters)")
        if self.phase not in {"running", "idle", "completed", "waiting"}:
            raise ValueError("invalid phase")
        if not isinstance(self.argv, (list, tuple)) or not all(isinstance(a, str) for a in self.argv):
            raise ValueError("argv must be a structured argument sequence")
        object.__setattr__(self, "argv", tuple(self.argv))
        if self.phase == "completed":
            if not self.argv or not self.argv[0] or type(self.exit_code) is not int:
                raise ValueError("completion requires argv and observed exit_code")
        elif self.exit_code is not None:
            raise ValueError("only completed processes have exit codes")
        if self.state_hash is not None and (not isinstance(self.state_hash, str)
                                             or not 1 <= len(self.state_hash) <= 256):
            raise ValueError("invalid state fingerprint")
        if type(self.expected_poll) is not bool:
            raise ValueError("expected_poll must be a boolean")
        if self.phase == "waiting":
            if (type(self.wait_for_s) not in (float, int) or
                    not math.isfinite(self.wait_for_s) or self.wait_for_s < 0):
                raise ValueError("waiting requires a finite, nonnegative duration")
        elif self.wait_for_s is not None:
            raise ValueError("wait duration requires waiting phase")
        # Compaction evidence must come from actual provider accounting, not
        # local post-compaction estimates or the agent's narrative.
        compaction = (self.compaction_before_tokens, self.compaction_after_tokens,
                      self.compaction_window_tokens)
        if any(n is not None for n in compaction):
            if (self.phase != "completed" or self.exit_code != 0 or
                    not _integer(compaction[0], 1) or not _integer(compaction[1]) or
                    not _integer(compaction[2], 1)):
                raise ValueError("compaction requires observed before/after/window counts")
        if self.tokens_total is not None and not _integer(self.tokens_total):
            raise ValueError("invalid token total")
        if self.cost_total_usd is not None:
            object.__setattr__(self, "cost_total_usd", _amount(self.cost_total_usd))


@dataclass(frozen=True)
class Decision:
    action: str     # continue / notify / pause
    reason: str
    elapsed_s: float
    tokens_total: Optional[int]
    cost_total_usd: Optional[Decimal]
    retry_after_s: Optional[float] = None


def _fingerprint_record(obj):
    return sha256(json.dumps(obj, default=str, ensure_ascii=True, sort_keys=True).encode("ascii")).hexdigest()


def _observation_digest(obs):
    # Canonicalize equivalent money and wait representations across replay.
    fields = asdict(obs)
    amount = obs.cost_total_usd
    if amount is not None:
        if amount.is_zero():
            fields["cost_total_usd"] = (0, (0,), 0)
        else:
            sign, digits, exp = amount.as_tuple()
            while digits[-1] == 0:
                digits = digits[:-1]
                exp += 1
            fields["cost_total_usd"] = sign, digits, exp
    if obs.wait_for_s is not None:
        fields["wait_for_s"] = float(obs.wait_for_s)
    return _fingerprint_record(fields)


class Watchdog:
    """Single-threaded; poll from the task's scheduler. Never kills a process."""

    def __init__(self, limits: Optional[Limits] = None, *, clock: Callable = time.monotonic):
        self.limits = limits if limits is not None else Limits()
        self._clock = clock
        self._start = self._last_seen = self._last_now = clock()
        if not math.isfinite(self._start):
            raise ValueError("clock must be finite")
        self._phase = "idle"
        self._wait_until = None
        self._state = self._stop = None
        self._history = deque(maxlen=self.limits.window)
        self._first_in_run = {}
        self._compaction_no_progress = 0
        self._seen = {}      # bounded replay window; adapter owns durable dedup
        self._tokens = self._cost = self._token_high = self._cost_high = None

    def _now(self):
        now = self._clock()
        if not math.isfinite(now) or now < self._last_now:
            raise ValueError("clock must be finite and monotonic")
        self._last_now = now
        return now

    def observe(self, obs: Observation) -> Decision:
        now = self._now()
        event_key = _fingerprint_record(obs.event_id)
        fingerprint = _observation_digest(obs)
        if event_key in self._seen:
            if self._seen[event_key] != fingerprint:
                raise ValueError("event ID reused with different observation")
            return self._decision(now)
        if ((obs.tokens_total is not None and self._token_high is not None and obs.tokens_total < self._token_high)
            or (obs.cost_total_usd is not None and self._cost_high is not None and obs.cost_total_usd < self._cost_high)):
            raise ValueError("cumulative usage decreased; check task identity/ordering")
        self._tokens, self._cost = obs.tokens_total, obs.cost_total_usd
        if self._tokens is not None:
            self._token_high = self._tokens
        if self._cost is not None:
            self._cost_high = self._cost
        self._seen[event_key] = fingerprint
        if len(self._seen) > 4096:
            del self._seen[next(iter(self._seen))]
        self._last_seen, self._phase = now, obs.phase
        self._wait_until = now + obs.wait_for_s if obs.phase == "waiting" else None
        state = _fingerprint_record(obs.state_hash) if obs.state_hash is not None else None
        # Unknown completion breaks the continuity of observed unchanged state.
        if (state is not None or obs.phase == "completed") and state != self._state:
            self._state = state
            self._history.clear()
            self._first_in_run.clear()
            # Compaction can have trustworthy token results before a state hash
            # is available. Missing state isn't evidence of changed progress.
            if state is not None:
                self._compaction_no_progress = 0
        if obs.compaction_before_tokens is not None:
            before, after, window = (obs.compaction_before_tokens, obs.compaction_after_tokens,
                                      obs.compaction_window_tokens)
            # No useful reduction (<5%) OR still too close to the 90% threshold.
            # Two bad attempts, not one expensive attempt, triggers intervention.
            if after * 100 >= before * 95 or after * 10 >= window * 9:
                self._compaction_no_progress += 1
                if self._compaction_no_progress >= 2:
                    self._stop = self._stop or "compaction_loop"
            else:
                self._compaction_no_progress = 0
        elif obs.phase == "completed" and obs.state_hash is not None:
            # argv boundaries are significant. Never store/display raw command args.
            sig = sha256(json.dumps(obs.argv, ensure_ascii=True).encode("ascii")).digest()
            failed = obs.exit_code != 0
            if failed or not obs.expected_poll:
                key = (sig, failed)
                self._history.append(key)
                self._first_in_run.setdefault(key, now)
                if len(self._first_in_run) > len(set(self._history)):
                    self._first_in_run = {k: self._first_in_run[k] for k in self._history}
                count = self._history.count(key)
                if failed and count >= self.limits.failure_limit:
                    self._stop = self._stop or "retry_limit"
                elif (not failed and count >= self.limits.repeat_limit
                      and now - self._first_in_run[key] >= self.limits.min_stagnant_s):
                    self._stop = self._stop or "groundhog"
        return self._decision(now)

    def tick(self) -> Decision:
        """No new evidence: never increments retries or counts silence as a loop."""
        return self._decision(self._now())

    def _decision(self, now) -> Decision:
        elapsed = now - self._start
        retry_after = None
        lim = self.limits
        if lim.max_elapsed_s is not None and elapsed >= lim.max_elapsed_s:
            self._stop = self._stop or "elapsed_limit"
        if lim.max_tokens is not None and self._tokens is not None and self._tokens >= lim.max_tokens:
            self._stop = self._stop or "token_limit"
        if lim.max_cost_usd is not None and self._cost is not None and self._cost >= lim.max_cost_usd:
            self._stop = self._stop or "cost_limit"
        if self._stop:
            action, reason = "pause", self._stop
        elif lim.max_tokens is not None and self._tokens is None:
            action, reason = "pause", "token_usage_unknown"
        elif lim.max_cost_usd is not None and self._cost is None:
            action, reason = "pause", "cost_unknown"
        elif self._phase == "waiting":
            retry_after = max(0., self._wait_until - now)
            if retry_after > 0:
                action, reason = "pause", "scheduled_wait"
            else:
                action, reason = "notify", "wait_elapsed"
        elif now - self._last_seen >= lim.silent_after_s:
            action, reason = "notify", "liveness_unconfirmed"
        else:
            action, reason = "continue", self._phase
        return Decision(action, reason, elapsed, self._tokens, self._cost, retry_after)


class PersistentWatchdog:
    """Local SQLite-backed task watchdog, with durable replay protection.

    Use one connection per supervisor thread, one stable task identity per
    lifetime budget. Each observe/tick is atomic, including event identity,
    recurrence state, elapsed time and cumulative metering. A repeated event
    never repeats progress or resets a waiting timer. Use stable event IDs from
    a trusted adapter; this class cannot authenticate an untrusted reporter.
    No raw command arguments, stdout, task identifiers or state labels are stored.
    IDs and observations are stored as hashes. Store is local, not tamperproof.
    Changing a task's limits requires a deliberate new task identity.

    Same-instance intervals use monotonic time. Between instances/reboots use
    the elapsed wall-clock delta conservatively; a backwards clock pauses the
    task. The caller must provide trustworthy clocks and use an owner-controlled
    file. Never re-create/delete it to resolve a blocked budget.
    """

    def __init__(self, path, task_id, limits=None, *, clock=time.monotonic,
                 wall_clock=time.time):
        if not isinstance(task_id, str) or not 1 <= len(task_id) <= 256:
            raise ValueError("invalid task identity")
        self.limits = limits if limits is not None else Limits()
        self._task = _fingerprint_record(task_id)
        self._clock, self._wall = clock, wall_clock
        self._instance = uuid.uuid4().hex
        self._db = sqlite3.connect(path, isolation_level=None, timeout=10)
        try:
            self._db.execute("PRAGMA synchronous=FULL")
            self._db.execute("PRAGMA journal_mode=WAL")
            self._db.executescript("""
                CREATE TABLE IF NOT EXISTS dawn_watchdog (
                    task TEXT PRIMARY KEY, config TEXT NOT NULL,
                    snapshot TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS dawn_watchdog_events (
                    task TEXT NOT NULL, event TEXT NOT NULL, fingerprint TEXT NOT NULL,
                    PRIMARY KEY (task,event));
            """)
            self.tick()
        except BaseException:
            self._db.close()
            raise

    def close(self):
        self._db.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def _load(self, mono, wall, row):
        guard = Watchdog(self.limits, clock=lambda: mono)
        if row is None:
            return guard
        config, encoded = row
        if Limits(**json.loads(config)) != self.limits:
            raise ValueError("persistent task limits changed")
        saved = json.loads(encoded)
        if saved["instance"] == self._instance:
            gap = mono - saved["mono"]
        else:
            gap = wall - saved["wall"]
        uncertain = gap < 0
        gap = max(0., gap)
        guard._start = mono - saved["elapsed"] - gap
        guard._last_seen = mono - saved["silence"] - gap
        guard._phase = saved["phase"]
        guard._state = saved["state"]
        guard._compaction_no_progress = saved.get("compaction_no_progress", 0)
        guard._stop = saved["stop"] or ("clock_uncertain" if uncertain else None)
        guard._history.extend((bytes.fromhex(s), failed) for s, failed in saved["history"])
        guard._first_in_run = {(bytes.fromhex(s), failed): mono - age - gap
                               for s, failed, age in saved["first"]}
        if saved["wait_remaining"] is not None:
            guard._wait_until = mono + saved["wait_remaining"] - gap
        guard._tokens, guard._token_high = saved["tokens"], saved["token_high"]
        for field, key in (("_cost", "cost"), ("_cost_high", "cost_high")):
            setattr(guard, field, None if saved[key] is None else _amount(saved[key]))
        return guard

    def _save(self, guard, mono, wall):
        snapshot = {
            "instance": self._instance, "mono": mono, "wall": wall,
            "elapsed": mono - guard._start, "silence": mono - guard._last_seen,
            "phase": guard._phase, "state": guard._state, "stop": guard._stop,
            "compaction_no_progress": guard._compaction_no_progress,
            "history": [(s.hex(), failed) for s, failed in guard._history],
            "first": [(s.hex(), failed, mono - t) for (s, failed), t in guard._first_in_run.items()],
            "wait_remaining": (guard._wait_until - mono if guard._wait_until is not None else None),
            "tokens": guard._tokens, "token_high": guard._token_high,
            "cost": guard._cost, "cost_high": guard._cost_high,
        }
        self._db.execute(
            """INSERT INTO dawn_watchdog (task, config, snapshot) VALUES (?,?,?)
               ON CONFLICT(task) DO UPDATE SET snapshot=excluded.snapshot""",
            (self._task, json.dumps(asdict(self.limits), default=str),
             json.dumps(snapshot, default=str)))

    def _process(self, obs=None):
        self._db.execute("BEGIN IMMEDIATE")
        try:
            mono, wall = self._clock(), self._wall()
            if not math.isfinite(mono) or not math.isfinite(wall):
                raise ValueError("clock must be finite")
            row = self._db.execute("SELECT config,snapshot FROM dawn_watchdog WHERE task=?",
                                   (self._task,)).fetchone()
            guard = self._load(mono, wall, row)
            if obs is None:
                decision = guard.tick()
            else:
                event = _fingerprint_record(obs.event_id)
                digest = _observation_digest(obs)
                previous = self._db.execute(
                    "SELECT fingerprint FROM dawn_watchdog_events WHERE task=? AND event=?",
                    (self._task, event)).fetchone()
                if previous is None:
                    decision = guard.observe(obs)
                    self._db.execute("INSERT INTO dawn_watchdog_events VALUES (?,?,?)",
                                     (self._task, event, digest))
                else:
                    if previous[0] != digest:
                        raise ValueError("event ID reused with different observation")
                    decision = guard.tick()
            self._save(guard, mono, wall)
            self._db.execute("COMMIT")
            return decision
        except BaseException:
            self._db.rollback()
            raise

    def observe(self, obs: Observation) -> Decision:
        return self._process(obs)

    def tick(self) -> Decision:
        return self._process()
