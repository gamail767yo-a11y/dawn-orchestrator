"""Offline phone-control and quiet-hours previews. No transport or effects.

python -m dawn.control report.json /status --owner-id 123 --sender-id 123
python -m dawn.control report.json '/stop run-id' --owner-id 123 --sender-id 123

An ID match is a local simulation, not Telegram authentication. A future
adapter must authenticate origin/owner and re-check live scheduler state,
authorization and exact Git identity before enacting any intent. This module
cannot send messages, start/stop agents, merge or discard work.
"""
from __future__ import annotations

import argparse
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, time
import json
import math
from pathlib import Path
import re
import sys

_ID = re.compile(r"[A-Za-z0-9_.:/-]{1,200}\Z")
_OID = re.compile(r"(?:[a-f0-9]{40}|[a-f0-9]{64})\Z")
_ACTIONS = {"/merge": "merge", "/improve": "revise", "/rollback": "discard"}
_STATES = ("verified", "blocked", "failed", "unverified", "pending", "running")
_ORDINARY = frozenset({"completed", "blocked", "failed", "progress", "digest", "budget_limit", "loop_detected"})
_CRITICAL = frozenset({"security_stop", "safety_stop"})


def _is_id(value):
    return isinstance(value, str) and bool(_ID.fullmatch(value))


def _is_oid(value):
    return isinstance(value, str) and bool(_OID.fullmatch(value))


def _owner_match(owner_id, sender_id):
    # Both IDs are claims supplied by a local caller. This is NOT authentication.
    return (type(owner_id) is int and type(sender_id) is int and
            0 < sender_id == owner_id <= 2**52 - 1)


def _map(value):
    return value if isinstance(value, dict) else {}


def _number(value):
    return (value if type(value) in (int, float) and 0 <= value <= 10**15 and
            (type(value) is int or math.isfinite(value)) else None)


def _count(value):
    return value if type(value) is int and 0 <= value <= 10**9 else None


def _simulated(report, row=None):
    return (report.get("simulated") is True or report.get("fixture") is True or
            report.get("mode") in ("demo", "fixture", "sample", "simulated") or
            _map(row).get("simulated") is True or _map(row).get("fixture") is True)


def _base(status, text, *, simulated=False, **fields):
    return {"mode": "offline_preview", "sent": False, "executed": False,
            "authenticated": False, "status": status, "simulated": simulated,
            "payload": {"text": text}, **fields}


def _task_status(row):
    state = row.get("status")
    return state if isinstance(state, str) and state in _STATES else "unknown"


def _tasks(report):
    rows = report.get("tasks")
    return [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []


def _status(report):
    run_id = report.get("run_id")
    rows = _tasks(report)
    simulated = _simulated(report) or any(_simulated(report, r) for r in rows)
    if not _is_id(run_id):
        return _base("unavailable", "No valid run ID in the local report.", simulated=simulated)
    counts = Counter(_task_status(r) for r in rows)
    if isinstance(report.get("tasks"), list):
        total = _count(report.get("requested"))
        if total is None:
            total = len(rows)
        if total != len(rows) or total != len(report["tasks"]):
            counts = {}
    else:
        total = _count(report.get("requested"))
        counts = {k: _count(_map(report.get("counts")).get(k)) for k in _STATES}
        if (total is None or any(counts[k] is None for k in _STATES[:4]) or
                sum(v for v in counts.values() if v is not None) != total):
            counts = {}
    def show(v):
        return "Unknown" if v is None else str(v)
    def get(k):
        return counts.get(k, 0 if isinstance(counts, Counter) else None)
    changes, cost = _map(report.get("changes")), _map(report.get("cost"))
    changed, minimum = _count(changes.get("count")), _count(changes.get("known_count"))
    files = show(changed) if changed is not None else (
        f"at least {minimum} (partial)" if minimum is not None else "Unknown")
    spent = _number(cost.get("usd")) if (cost.get("status") == "measured" and
            isinstance(cost.get("source"), str) and cost["source"].strip()) else None
    elapsed = _number(report.get("elapsed_wall_seconds"))
    duration = "Unknown" if elapsed is None else f"{int(elapsed)//3600}h {int(elapsed)//60%60}m"
    price = ("Unknown" if spent is None else
             ("< $0.000001" if 0 < spent < .000001 else f"${spent:.6f}".rstrip("0").rstrip(".")))
    lines = [
        "SIMULATED — no live agent run" if simulated else "DAWN · Report snapshot",
        f"Run: {run_id}", f"{'Manifest matches' if report.get('verification_mode') == 'legacy_manifest' else 'Verified'}: {show(get('verified'))} / {show(total)}",
        f"Blocked: {show(get('blocked'))} · Failed: {show(get('failed'))}",
        f"Unverified: {show(get('unverified'))}", f"Files changed: {files}",
        f"Elapsed: {duration} · Spend: {price}",
        "Report is read-only. No command has been executed or sent."
    ]
    if report.get("verification_mode") in ("legacy_manifest", "independent_records"):
        live = (0 if simulated or report["verification_mode"] == "legacy_manifest" else
                _count(report.get("independently_verified")))
        lines.append(f"Independent live acceptance: {show(live)}. Snapshot only.")
    choices = [{"label": "Stop shift…", "preview_command": f"/stop {run_id}"}]
    # IDs only (trusted supervisor-issued identifiers, not task titles, log
    # output or free text). Suggestions are plaintext, not callback tokens.
    focus = []
    for row in rows:
        if not _is_id(row.get("task_id")):
            continue
        state = _task_status(row)
        if state != "verified":
            focus.append(f"• {row['task_id']} — {state}")
        if len(focus) == 5:
            break
    if focus:
        lines += ["Needs review (first 5):", *focus]
    if isinstance(counts, Counter) and counts["unknown"]:
        lines.append(f"Unknown status: {counts['unknown']}")
    # Show a small number of discoverable decision entry points; no callbacks.
    for row in rows[:5]:
        tid = row.get("task_id")
        if _is_id(tid):
            choices.append({"label": f"Review {tid}", "preview_command": f"/task {run_id} {tid}"})
    return _base("ok", "\n".join(lines), simulated=simulated, suggestions=choices)


def preview_command(report, command, *, owner_id, sender_id):
    """Produce deterministic response to a fixed grammar, never execute.

    /status [run_id]
    /stop <run_id>
    /task <run_id> <task_id>
    /merge|/improve|/rollback <run_id> <task_id> <worktree_id> <full_commit>

    Accepted intents are unexecuted, unauthenticated, confirmation-required.
    Report metadata is not evidence of live HEAD. Unauthorized or malformed
    responses disclose no run contents.
    """
    if not _owner_match(owner_id, sender_id):
        return _base("denied", "Offline owner identity does not match.")
    if (not isinstance(command, str) or len(command) > 900 or command != command.strip() or
            not command.isascii() or any(not c.isprintable() for c in command)):
        return _base("invalid", "Unsupported command syntax.")
    words = command.split(" ")
    verb, args = words[0], words[1:]
    if not verb or any(not _is_id(a) for a in args):
        return _base("invalid", "Unsupported command syntax.")
    r = _map(report)
    run = r.get("run_id")
    synthetic = _simulated(r)
    if verb == "/status" and len(args) <= 1:
        if args and args[0] != run:
            return _base("stale", "Requested run does not match this report.")
        return _status(r)
    if verb == "/task" and len(args) == 2:
        if not _is_id(run) or args[0] != run:
            return _base("stale", "Requested run does not match this report.")
        rows = [t for t in _tasks(r) if t.get("task_id") == args[1]]
        if len(rows) != 1 or rows[0].get("run_id", run) != run:
            return _base("stale", "Requested task does not match this report.")
        row = rows[0]
        branch, commit = row.get("worktree_id"), row.get("commit")
        synthetic = _simulated(r, row)
        state = _task_status(row)
        choices = []
        if _is_id(branch) and _is_oid(commit):
            for cmd, name in (("/merge", "Merge"), ("/improve", "Improve"), ("/rollback", "Rollback")):
                if cmd != "/merge" or state == "verified":
                    choices.append({"label": name + "…", "preview_command": " ".join(
                        (cmd, run, args[1], branch, commit))})
        text = (f"{'SIMULATED · ' if synthetic else ''}Task {args[1]} — {state}. "
                f"Revision: {commit if _is_oid(commit) else 'Unknown'}. "
                "These are local decision previews, not actionable buttons.")
        return _base("ok", text, simulated=synthetic, suggestions=choices)
    if verb == "/stop" and len(args) == 1:
        if not _is_id(run) or args[0] != run:
            return _base("stale", "Requested run does not match this report.")
        return _base("preview", ("SIMULATED · " if synthetic else "") + "STOP preview only. No workers have been interrupted.",
                     simulated=synthetic, confirmation_required=True,
                     intent={"action": "stop", "run_id": run}, identity_match=True)
    if verb not in _ACTIONS or len(args) != 4 or not _is_oid(args[3]):
        return _base("invalid", "Unsupported command syntax.")
    if not _is_id(run) or args[0] != run:
        return _base("stale", "Requested run does not match this report.")
    rows = [t for t in _tasks(r) if t.get("task_id") == args[1]]
    if len(rows) != 1 or rows[0].get("worktree_id") != args[2] or rows[0].get("commit") != args[3]:
        return _base("stale", "Task, checkout or revision does not match this report.")
    row = rows[0]
    synthetic = _simulated(r, row)
    if row.get("run_id", run) != run:
        return _base("stale", "Task belongs to another run.")
    if verb == "/merge" and _task_status(row) != "verified":
        return _base("blocked", "Merge preview needs a verified task.", simulated=synthetic)
    action = _ACTIONS[verb]
    return _base("preview", ("SIMULATED · " if synthetic else "") + f"{action.title()} preview only. Nothing changed. Verify current Git HEAD and confirm separately.",
                 simulated=synthetic, confirmation_required=True, identity_match=True,
                 intent=dict(action=action, run_id=run, task_id=args[1], worktree_id=args[2], commit=args[3]))


@dataclass(frozen=True)
class QuietHours:
    """Owner-local wall-clock window, start inclusive and finish exclusive.

    The datetime passed to active() must be timezone-aware and already
    localized to the owner's timezone. We never guess the timezone.
    Crossing midnight (22:00–07:00) supported. No scheduling or sends.
    """
    start: time = time(22)
    end: time = time(7)
    allow_critical_interrupt: bool = False

    def __post_init__(self):
        if (type(self.start) is not time or type(self.end) is not time or
                self.start.tzinfo is not None or self.end.tzinfo is not None or
                self.start == self.end or type(self.allow_critical_interrupt) is not bool):
            raise ValueError("quiet hours require two distinct local clock times")

    def active(self, at):
        if not isinstance(at, datetime) or at.utcoffset() is None:
            raise ValueError("owner-local timezone-aware datetime required")
        now = at.time()
        if self.start < self.end:
            return self.start <= now < self.end
        return now >= self.start or now < self.end


def notification_preview(kind, *, at, quiet=QuietHours()):
    """Classify a supervisor-observed event into an unsent delivery preview.

    Event kind is a trusted typed signal, never parsed from agent text.
    Unknown categories stay local. Critical opt-in is explicit, default off.
    A deliver_preview result does not perform a send.
    """
    if not isinstance(quiet, QuietHours):
        raise ValueError("QuietHours policy required")
    is_quiet = quiet.active(at)
    if not isinstance(kind, str) or kind not in _ORDINARY | _CRITICAL:
        disposition, reason = "local_only", "unknown event category"
    elif is_quiet and not (kind in _CRITICAL and quiet.allow_critical_interrupt):
        disposition, reason = "queue_digest", "quiet hours"
    elif is_quiet:
        disposition, reason = "deliver_preview", "explicit critical interrupt opt-in"
    else:
        disposition, reason = "deliver_preview", "outside quiet hours"
    return {"disposition": disposition, "reason": reason, "quiet_hours": is_quiet,
            "sent": False, "mode": "offline_preview"}


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("report", type=Path)
    p.add_argument("command")
    p.add_argument("--owner-id", type=int, required=True)
    p.add_argument("--sender-id", type=int, required=True)
    args = p.parse_args(argv)
    if not _owner_match(args.owner_id, args.sender_id):
        out = preview_command({}, args.command, owner_id=args.owner_id, sender_id=args.sender_id)
    else:
        try:
            report = json.loads(args.report.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, ValueError):
            p.exit(2, "Invalid or unreadable local report.\n")
        out = preview_command(report, args.command, owner_id=args.owner_id, sender_id=args.sender_id)
    print(json.dumps(out, ensure_ascii=False, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
