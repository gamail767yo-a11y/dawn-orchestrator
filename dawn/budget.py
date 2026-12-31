"""Durable global budget ledger (stdlib; no provider calls).

Reserve strictly before dispatch with the true worst-case token and monetary
bound for one provider request, using a durable request identity from the
supervisor/adaptor. Only result.admitted == True authorizes *one* dispatch.
Then settle with trusted final usage, not model text. IDs are never reusable:
replays are not another dispatch authorization, including after crash/restart.

An unknown actual value keeps the corresponding reservation outstanding;
with a cap on that dimension no further requests are admitted until reconciled.
An actual exceeding its reservation is durably recorded even if it breaches
the budget. Such a bound violation closes admission, rather than hiding spend.
No cancellation-by-guessing: settle(..., tokens=0, cost_usd="0") is safe only
with verified evidence that a request did not incur usage.

This ledger cannot limit provider fan-out, stale quotas, or calls bypassing the
adapter. A hard bound is only as reliable as every caller's reservation
estimates and actual provider-enforced maximums. Cost and token caps are
independent, no fabricated conversion between subscription usage and USD.
Each process/thread uses its own BudgetLedger connection to the same DB.
"""

from contextlib import contextmanager
from dataclasses import dataclass
from decimal import Decimal
from hashlib import sha256
import sqlite3

from .watchdog import _amount, _integer

# Use exact integer picodollars internally, not floating-point addition.
_SCALE = 10**12
_MAX_AMOUNT = Decimal("1000000000000")
_MAX_TOKENS = 10**30


def _cost_units(value):
    if value is None:
        return None
    amount = _amount(value)
    if amount > _MAX_AMOUNT:
        raise ValueError("monetary amount too large")
    sign, digits, exp = amount.as_tuple()
    number = int("".join(map(str, digits)))
    if not number:
        return 0
    # Avoid allocating an unbounded power of ten for malformed tiny amounts.
    while exp < -12 and number % 10 == 0:
        number //= 10
        exp += 1
    if exp < -12:
        raise ValueError("monetary precision exceeds 12 fractional digits")
    return number * (10 ** (exp + 12))


def _dollars(n):
    if n is None:
        return None
    whole, frac = divmod(n, _SCALE)
    return Decimal(f"{whole}.{frac:012d}")


def _tokens(n):
    if n is not None and (not _integer(n) or n > _MAX_TOKENS):
        raise ValueError("invalid token count")
    return n


def _sid(request_id):
    if not isinstance(request_id, str) or not 1 <= len(request_id) <= 256:
        raise ValueError("invalid request identity")
    return sha256(request_id.encode()).hexdigest()


def _readint(n):
    return None if n is None else int(n)


def _text(n):
    return None if n is None else str(n)


@dataclass(frozen=True)
class Reservation:
    admitted: bool
    reason: str


@dataclass(frozen=True)
class BudgetSnapshot:
    """Confirmed spend subtotal; complete spend is unknown until all actuals arrive."""
    known_tokens_spent: int
    known_cost_spent_usd: Decimal
    tokens_spent: int | None
    cost_spent_usd: Decimal | None
    reserved_tokens: int | None
    reserved_cost_usd: Decimal | None
    pending: int
    unreconciled: int
    bound_violation: bool


class BudgetLedger:
    def __init__(self, path, *, max_tokens=None, max_cost_usd=None):
        self._token_cap = _tokens(max_tokens)
        self._cost_cap = _cost_units(max_cost_usd)
        self._db = sqlite3.connect(path, isolation_level=None, timeout=10)
        try:
            self._db.execute("PRAGMA synchronous=FULL")
            self._db.execute("PRAGMA journal_mode=WAL")
            self._db.executescript("""
                CREATE TABLE IF NOT EXISTS dawn_budget_config (
                    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
                    token_cap TEXT, cost_cap TEXT);
                CREATE TABLE IF NOT EXISTS dawn_budget_requests (
                    request TEXT PRIMARY KEY, token_bound TEXT, cost_bound TEXT,
                    actual_tokens TEXT, actual_cost TEXT,
                    reported INTEGER NOT NULL DEFAULT 0 CHECK(reported IN (0,1)));
            """)
            config = (_text(self._token_cap), _text(self._cost_cap))
            with self._write():
                self._db.execute("INSERT OR IGNORE INTO dawn_budget_config VALUES(1,?,?)", config)
                if self._db.execute("SELECT token_cap,cost_cap FROM dawn_budget_config").fetchone() != config:
                    raise ValueError("existing budget limits differ")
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

    def _row(self, sid):
        row = self._db.execute(
            "SELECT token_bound,cost_bound,actual_tokens,actual_cost,reported "
            "FROM dawn_budget_requests WHERE request=?", (sid,)).fetchone()
        return None if row is None else tuple(_readint(n) for n in row)

    def _totals(self):
        spent_t, spent_c, reserved_t, reserved_c = 0, 0, 0, 0
        unknown_t = unknown_c = unknown_rt = unknown_rc = False
        pending = unresolved = 0
        violation = False
        for row in self._db.execute("SELECT token_bound,cost_bound,actual_tokens,actual_cost,reported "
                                    "FROM dawn_budget_requests"):
            tb, cb, at, ac, reported = map(_readint, row)
            if not reported:
                pending += 1
            elif at is None or ac is None:
                unresolved += 1
                unknown_t |= at is None
                unknown_c |= ac is None
            # A known actual replaces its own reservation; another dimension's
            # unknown usage retains its bound without pretending to be zero.
            if at is not None:
                spent_t += at
                violation |= tb is not None and at > tb
            elif tb is not None:
                reserved_t += tb
            else:
                unknown_rt = True
            if ac is not None:
                spent_c += ac
                violation |= cb is not None and ac > cb
            elif cb is not None:
                reserved_c += cb
            else:
                unknown_rc = True
        violation |= ((self._token_cap is not None and spent_t > self._token_cap) or
                      (self._cost_cap is not None and spent_c > self._cost_cap))
        return (spent_t, spent_c, reserved_t, reserved_c, unknown_t, unknown_c,
                unknown_rt, unknown_rc, pending, unresolved, violation)

    def reserve(self, request_id, *, tokens=None, cost_usd=None) -> Reservation:
        """Atomically admit a unique request only if all limits leave headroom."""
        sid, tb, cb = _sid(request_id), _tokens(tokens), _cost_units(cost_usd)
        with self._write():
            previous = self._row(sid)
            if previous is not None:
                if previous[:2] != (tb, cb):
                    raise ValueError("request ID reused with different reservation")
                return Reservation(False, "already_reported" if previous[-1] else "already_reserved")
            st, sc, rt, rc, ut, uc, urt, urc, _, _, violation = self._totals()
            if violation:
                return Reservation(False, "bound_violation")
            if self._token_cap is not None:
                if tb is None:
                    return Reservation(False, "token_bound_unknown")
                if ut or urt:
                    return Reservation(False, "token_usage_unknown")
                if st + rt + tb > self._token_cap:
                    return Reservation(False, "token_limit")
            if self._cost_cap is not None:
                if cb is None:
                    return Reservation(False, "cost_bound_unknown")
                if uc or urc:
                    return Reservation(False, "cost_unknown")
                if sc + rc + cb > self._cost_cap:
                    return Reservation(False, "cost_limit")
            self._db.execute("INSERT INTO dawn_budget_requests(request,token_bound,cost_bound) VALUES(?,?,?)",
                             (sid, _text(tb), _text(cb)))
            return Reservation(True, "reserved")

    def settle(self, request_id, *, tokens=None, cost_usd=None) -> BudgetSnapshot:
        """Record actual usage exactly once; unknowns can be reconciled later.

        A known amount cannot be changed; stale unknown-only reports are harmless.
        An unreserved request is an error, not implicitly admitted.
        """
        sid, at, ac = _sid(request_id), _tokens(tokens), _cost_units(cost_usd)
        with self._write():
            row = self._row(sid)
            if row is None:
                raise KeyError("request not reserved")
            _, _, old_t, old_c, _ = row
            if ((old_t is not None and at is not None and at != old_t) or
                    (old_c is not None and ac is not None and ac != old_c)):
                raise ValueError("conflicting actual usage for request")
            at, ac = (old_t if old_t is not None else at), (old_c if old_c is not None else ac)
            self._db.execute("UPDATE dawn_budget_requests SET reported=1,actual_tokens=?,actual_cost=? "
                             "WHERE request=?", (_text(at), _text(ac), sid))
            return self.snapshot()

    def snapshot(self) -> BudgetSnapshot:
        st, sc, rt, rc, ut, uc, urt, urc, pend, unresolved, breach = self._totals()
        return BudgetSnapshot(st, _dollars(sc), None if ut or pend else st,
                              None if uc or pend else _dollars(sc), None if urt else rt,
                              None if urc else _dollars(rc), pend, unresolved, breach)
