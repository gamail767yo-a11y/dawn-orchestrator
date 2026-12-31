"""Deterministic OFFLINE virtual-night benchmark. No models, provider or shell.

Run python -m dawn.benchmark for machine-readable JSON. The baseline is an
explicitly artificial serial FIFO with minute polling, not a vendor product.
Both strategies receive the same scripted tasks and durations per scenario.
The event-driven path exercises actual durable DecisionStore, watchdog and
budget APIs. Task outcomes, heartbeats, quota readiness and review decisions
are synthetic observations, not real code tests, token consumption or spend.
The simulator advances virtual time directly rather than sleeping.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from .budget import BudgetLedger
from .decisions import DecisionStore
from .watchdog import Limits, Observation, PersistentWatchdog, state_fingerprint

HORIZON_S = 8 * 3600
POLL_INTERVAL_S = 60
REVIEW_CAP = 3
REVIEW_TIMES = (2 * 3600, 5 * 3600)
STATE = state_fingerprint(b"unchanged synthetic diff", b"unchanged synthetic checks")


@dataclass(frozen=True)
class Job:
    id: str
    kind: str = "feature"
    duration_s: int = 300
    deps: tuple[str, ...] = ()


# The cases isolate effects that would otherwise be hidden behind one early
# FIFO blocker. Inputs are constant and published in the report.
SCENARIOS = {
    "mixed_night": (
        Job("build", "long_build", 1200),
        Job("approval", "approval", 120),
        Job("feature-a"), Job("feature-b"),
        Job("loop", "groundhog"), Job("compact", "compaction"),
        Job("quota", "quota_wait", 1200),
        Job("price", "unknown_cost", 0),
        Job("test-failed", "failed_test"),
        Job("feature-c", deps=("build",)), Job("feature-d"), Job("feature-e"),
        Job("dependent", deps=("approval",)),
    ),
    "groundhog": (Job("loop", "groundhog"), Job("next")),
    "compaction": (Job("compact", "compaction"), Job("next")),
    "quota_wait": (Job("quota", "quota_wait", 1200), Job("independent")),
    "review_pressure": tuple(Job("feature-" + str(i)) for i in range(1, 7)),
    "unknown_cost": (Job("price", "unknown_cost", 0), Job("independent")),
}


class _Night:
    def __init__(self, directory, jobs, mode):
        self.jobs = {j.id: j for j in jobs}
        self.mode = mode
        self.event_driven = mode == "event_driven"
        self.path = Path(directory) / "night.db"
        self.now = 0
        self.run_number = 0
        self.store = DecisionStore(self.path)
        # Artificial admission fixture only. All known requests have an
        # explicit zero monetary fixture bound; no provider is charged.
        self.budget = BudgetLedger(self.path, max_tokens=100_000, max_cost_usd="1")
        for j in jobs:
            self.store.add_task(j.id, deps=j.deps, task_id=j.id)
        self.reviews = list(REVIEW_TIMES)
        self.unreviewed = []
        self.waits = []     # (virtual deadline, claim); no status queries/model polls
        self.reasons = {}
        self.finish_times = {}
        self.m = dict(status_poll_requests=0, scripted_work_operations=0,
                      loop_operations=0, compaction_operations=0,
                      trusted_fixture_heartbeats=0, timer_wakes=0,
                      review_capacity_wait_s=0, max_unreviewed=0,
                      reviewed_fixture_tasks=0, unknown_cost_denials=0,
                      duplicate_claims_suppressed=0)

    def close(self):
        self.budget.close()
        self.store.close()

    def _guard(self, run):
        return PersistentWatchdog(
            self.path, run, Limits(), clock=lambda: self.now,
            wall_clock=lambda: 2_000_000_000 + self.now)

    def advance(self, delta, *, polling=False):
        """Return whether the requested duration fit within the virtual shift."""
        if delta < 0:
            raise ValueError("virtual time cannot regress")
        target = min(HORIZON_S, self.now + delta)
        if polling:
            # A naive status enquiry exactly each full minute of this wait.
            self.m["status_poll_requests"] += (target - self.now) // POLL_INTERVAL_S
        while self.reviews and self.reviews[0] <= target:
            self.reviews.pop(0)
            self.m["reviewed_fixture_tasks"] += len(self.unreviewed)
            self.unreviewed.clear()
        requested_end = self.now + delta
        self.now = target
        return requested_end <= HORIZON_S

    def _admit_fixture(self, request, known=True):
        # Exercise real reserve/settle with deterministic synthetic token units.
        # These integers are not estimated model tokens or cost savings.
        receipt = self.budget.reserve(request, tokens=1, cost_usd="0" if known else None)
        if receipt.admitted:
            self.budget.settle(request, tokens=1, cost_usd="0")
        return receipt

    def _claim(self):
        self.run_number += 1
        run, event = f"run-{self.run_number}", f"claim-{self.run_number}"
        claim = self.store.claim(run, event)
        if self.event_driven and claim is not None:
            # Emulate an exact delivery replay; it cannot start another task.
            if self.store.claim(run, event) is not None:
                raise RuntimeError("replayed claim dispatched twice")
            self.m["duplicate_claims_suppressed"] += 1
        return claim

    def _finish(self, claim, success):
        self.store.finish(claim.task.id, claim.run_id,
                          "succeeded" if success else "failed", "finish-" + claim.run_id)
        if success:
            self.finish_times[claim.task.id] = self.now
            self.unreviewed.append(claim.task.id)
            self.m["max_unreviewed"] = max(self.m["max_unreviewed"], len(self.unreviewed))
        else:
            self.reasons[claim.task.id] = "fixture_check_failed"

    def _park(self, claim, reason, kind="ambiguous_scope"):
        self.store.park(claim.task.id, claim.run_id, "question-" + claim.run_id,
                        kind, "ref-" + claim.run_id, "park-" + claim.run_id)
        self.reasons[claim.task.id] = reason

    def _operation(self, claim, tag):
        self.m["scripted_work_operations"] += 1
        admission = self._admit_fixture(f"{claim.run_id}-{tag}")
        if not admission.admitted:
            raise RuntimeError(f"unexpected fixture budget denial: {admission.reason}")

    def _build(self, claim, duration):
        self._operation(claim, "build")
        if not self.event_driven:
            if self.advance(duration, polling=True):
                self._finish(claim, True)
            return
        # A real test would use subprocess/PID telemetry. Here the scripted
        # fixture reports the equivalent liveness signal, with no log spam.
        with self._guard(claim.run_id) as guard:
            i, remaining = 0, duration
            while remaining:
                decision = guard.observe(Observation(f"heartbeat-{i}", ("build",), STATE,
                                                      phase="running"))
                if decision.action != "continue":
                    self._park(claim, decision.reason)
                    return
                self.m["trusted_fixture_heartbeats"] += 1
                step = min(240, remaining)
                if not self.advance(step):
                    return
                remaining -= step
                i += 1
            decision = guard.observe(Observation("build-finished", ("build",), "fixture-output",
                                                exit_code=0))
            if decision.action == "continue":
                self._finish(claim, True)
            else:
                self._park(claim, decision.reason)

    def _loop(self, claim, *, compact=False):
        # Observed public reports describe 207 repeated calls / ~12 minutes,
        # and 6 repeated ~65-second compactions. The durations here are fixed
        # rounded fixture inputs, not a replay of private telemetry.
        limit, seconds = (6, 65) if compact else (207, 4)
        argv = ("provider", "compact") if compact else ("tool", "read", "same-file")
        counter = "compaction_operations" if compact else "loop_operations"
        with self._guard(claim.run_id) as guard:
            for i in range(limit):
                if not self.advance(seconds):
                    return
                self._operation(claim, "repeat-" + str(i))
                self.m[counter] += 1
                if self.event_driven:
                    extra = ({"compaction_before_tokens": 247360,
                              "compaction_after_tokens": 247302,
                              "compaction_window_tokens": 258400} if compact else {})
                    result = guard.observe(Observation(f"repeat-{i}", argv, STATE,
                                                       exit_code=0, **extra))
                    if result.action == "pause":
                        self._park(claim, result.reason)
                        return
        # Baseline fixture reaches the finite scripted repeated-call endpoint
        # without meaningful work. No claim that a real quota was spent.
        self._finish(claim, False)
        self.reasons[claim.task.id] = "fixture_loop_endpoint"

    def _quota(self, claim, duration):
        self._operation(claim, "quota-wait")
        with self._guard(claim.run_id) as guard:
            result = guard.observe(Observation("quota-wait", phase="waiting", wait_for_s=duration))
            if result.reason != "scheduled_wait":
                raise RuntimeError("quota-wait fixture did not hold the watchdog")
        if self.event_driven:
            # A blocked provider wait doesn't occupy the single worker. A
            # fixture timer gives verified readiness at the deadline.
            self.waits.append((self.now + duration, claim))
        elif self.advance(duration, polling=True):
            self._wake(claim)

    def _wake(self, claim):
        with self._guard(claim.run_id) as guard:
            result = guard.tick()
            if result.reason != "wait_elapsed":
                self._park(claim, result.reason)
                return
            self.m["timer_wakes"] += 1
        self._operation(claim, "quota-ready-fixture")
        if self.advance(60):
            self._finish(claim, True)

    def _job(self, claim):
        job = self.jobs[claim.task.id]
        if job.kind == "long_build":
            self._build(claim, job.duration_s)
        elif job.kind in {"groundhog", "compaction"}:
            self._loop(claim, compact=job.kind == "compaction")
        elif job.kind == "quota_wait":
            self._quota(claim, job.duration_s)
        elif job.kind == "approval":
            if self.advance(job.duration_s):
                self._park(claim, "operator_approval_missing", "provider_approval")
                if not self.event_driven:
                    self.advance(HORIZON_S - self.now, polling=True)
        elif job.kind == "unknown_cost":
            receipt = self._admit_fixture(claim.run_id + "-unknown", known=False)
            if receipt.admitted or receipt.reason != "cost_bound_unknown":
                raise RuntimeError("unknown-cost fixture admitted unexpectedly")
            self.m["unknown_cost_denials"] += 1
            self._park(claim, receipt.reason)
            if not self.event_driven:
                self.advance(HORIZON_S - self.now, polling=True)
        else:
            self._operation(claim, "feature")
            if self.advance(job.duration_s):
                self._finish(claim, job.kind != "failed_test")

    def run(self):
        while self.now < HORIZON_S:
            if self.event_driven and len(self.unreviewed) >= REVIEW_CAP:
                # Do not produce an unbounded queue of unreviewed changes.
                # Review events are exogenous; no artificial agent polling.
                target = self.reviews[0] if self.reviews else HORIZON_S
                self.m["review_capacity_wait_s"] += target - self.now
                self.advance(target - self.now)
                continue
            # One compute worker, potentially multiple parked timer waits. Due
            # timers get priority over fresh dispatch when compute is idle.
            due = min(self.waits, key=lambda w: (w[0], w[1].run_id), default=None)
            if due is not None and due[0] <= self.now:
                self.waits.remove(due)
                self._wake(due[1])
                continue
            claim = self._claim()
            if claim is not None:
                self._job(claim)
                continue
            if due is not None:
                self.advance(due[0] - self.now)
                continue
            # Queue drained or every remaining task has an unfinished dependency.
            self.advance(HORIZON_S - self.now)
        tasks = self.store.list_tasks()
        counts = {s: sum(t.status == s for t in tasks)
                  for s in ("pending", "running", "blocked", "succeeded", "failed")}
        return {**self.m, "task_counts": counts,
                "completed_fixture_tasks": counts["succeeded"],
                "pending_fixture_reviews": len(self.unreviewed),
                "finish_times_s": self.finish_times,
                "blocked_or_failed_reasons": self.reasons}


def _safety_probes(directory):
    """Reproducible real local API operations, no simulated provider request."""
    path = Path(directory) / "safety.db"
    with DecisionStore(path) as queue:
        queue.add_task("restart", task_id="restart")
        first = queue.claim("old-run", "claim-old")
        if first is None or first.task.id != "restart":
            raise RuntimeError("failed to claim restart fixture")
        queue.checkpoint("restart", "old-run", "observed-checkpoint", "checkpoint-old")
        queue.park("restart", "old-run", "question", "requirements",
                   "review-reference", "park-old")
        queue.resolve("question", "answered", "answer-old", answer_ref="review-answer")
        queue.reconcile_stopped("restart", "old-run", "fixture-stopped", "stopped-old",
                                workers_stopped=True)
        queue.resume("restart", "old-run", "observed-checkpoint", "resume-old")
    # Reopening SQLite tests recovery, not actual external worker termination.
    with DecisionStore(path) as queue:
        resumed = queue.claim("new-run", "claim-new")
        replay = queue.claim("new-run", "claim-new") is None
        stale = False
        try:
            queue.finish("restart", "old-run", "succeeded", "stale-finish")
        except ValueError:
            stale = True
        finished = queue.finish("restart", "new-run", "succeeded", "valid-finish")
        finish_replay = not queue.finish("restart", "new-run", "succeeded", "valid-finish")
    with BudgetLedger(path, max_tokens=10, max_cost_usd="0.30") as ledger:
        unknown_bound = ledger.reserve("unpriced", tokens=1).reason
        if not ledger.reserve("metered", tokens=8, cost_usd="0.29").admitted:
            raise RuntimeError("metered fixture was not admitted")
        ledger.settle("metered", tokens=7)
        unknown_actual = ledger.reserve("another", tokens=1, cost_usd="0.01").reason
    with BudgetLedger(path, max_tokens=10, max_cost_usd="0.30") as ledger:
        reservation_replay = not ledger.reserve("metered", tokens=8, cost_usd="0.29").admitted
        reconciled = ledger.settle("metered", cost_usd="0.29")
        exact_bound = ledger.reserve("another", tokens=3, cost_usd="0.01").admitted
        over_bound = ledger.reserve("over", tokens=1, cost_usd="0.01").reason
    return {"checkpoint_preserved": resumed.resume_checkpoint_ref == "observed-checkpoint",
            "claim_replay_suppressed": replay, "stale_attempt_finish_rejected": stale,
            "valid_finish_recorded": finished, "finish_replay_suppressed": finish_replay,
            "unknown_cost_bound_denied": unknown_bound == "cost_bound_unknown",
            "unknown_actual_cost_denied": unknown_actual == "cost_unknown",
            "reservation_replay_suppressed": reservation_replay,
            "unknown_actual_reconciled": reconciled.unreconciled == 0,
            "exact_global_bound_admitted": exact_bound,
            "over_cap_denied": over_bound in {"token_limit", "cost_limit"}}


def run_benchmark():
    """Fresh disposable DBs each run; identical JSON values on repeat."""
    with TemporaryDirectory(prefix="dawn-benchmark-") as tmp:
        root = Path(tmp)
        results = {}
        for name, jobs in SCENARIOS.items():
            scenario = {"jobs": [asdict(j) for j in jobs]}
            for mode in ("baseline_fifo_polling", "event_driven"):
                directory = root / (name + "-" + mode)
                directory.mkdir()
                night = _Night(directory, jobs, mode)
                try:
                    scenario[mode] = night.run()
                finally:
                    night.close()
            a, b = scenario["baseline_fifo_polling"], scenario["event_driven"]
            scenario["difference_fixture_only"] = {
                "status_poll_requests_removed": a["status_poll_requests"] - b["status_poll_requests"],
                "additional_completed_fixture_tasks":
                    b["completed_fixture_tasks"] - a["completed_fixture_tasks"],
            }
            results[name] = scenario
        probes = _safety_probes(root)
    return {"schema_version": 1, "synthetic": True, "horizon_s": HORIZON_S,
            "actual_provider_calls": 0, "actual_model_tokens": 0,
            "real_provider_cost_usd": None, "real_ai_changes_verified": 0,
            "poll_interval_s": POLL_INTERVAL_S, "review_cap": REVIEW_CAP,
            "fixture_review_times_s": list(REVIEW_TIMES),
            "method": "virtual clock; artificial serial FIFO+polling versus local event-ledger scheduler",
            "scenarios": results, "offline_safety_probes": probes}


if __name__ == "__main__":
    print(json.dumps(run_benchmark(), ensure_ascii=False, indent=2, sort_keys=True))
