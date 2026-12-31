"""Offline Morning Brief. Read verified report data, render text; never execute it.

    python -m dawn.dashboard --demo > morning.html
    python -m dawn.dashboard report.json > morning.html

The report is the trust boundary: this renderer does not verify files, contact a
provider, follow links, transmit logs or perform any decision. All assets are local.
"""

import argparse
from collections import Counter
from html import escape
import json
import math
from pathlib import Path
import sys


_STYLE = Path(__file__).with_name("static") / "dashboard.css"
_STATUS = {
    "completed": ("Completed", "ok"), "succeeded": ("Completed", "ok"),
    "verified": ("Verified", "ok"), "blocked": ("Blocked", "block"),
    "failed": ("Failed", "fail"), "pending": ("Pending", ""),
    "running": ("Running", ""), "unverified": ("Unverified", ""),
    "simulated": ("Simulated", ""), "unknown": ("Unknown", ""),
}
_SKY = """<svg class="sky" viewBox="0 0 250 200" preserveAspectRatio="xMaxYMax slice" aria-hidden="true">
<g fill="none" stroke="#719985" stroke-width=".9"><circle cx="178" cy="146" r="95"/>
<circle cx="178" cy="146" r="79"/><circle cx="178" cy="146" r="64"/></g>
<path d="M127 146a51 51 0 0 1 102 0" fill="#eda75c"/>
<g fill="none" stroke="#8db098"><path d="M0 150h250m-211 10h192m-160 10h144m-106 10h84"/></g></svg>"""


def _map(value):
    return value if isinstance(value, dict) else {}


def _list(value):
    return value if isinstance(value, (list, tuple)) else []


def _txt(value, default=""):
    # Control codes have no business in a human-facing report.
    if not isinstance(value, (str, int, float)) or isinstance(value, bool):
        return default
    return "".join(c for c in str(value) if c.isprintable())[:1000].strip() or default


def _e(value, default=""):
    return escape(_txt(value, default), quote=True)


def _num(value):
    return (value if type(value) in (int, float) and 0 <= value <= 10**15 and
            (type(value) is int or math.isfinite(value)) else None)


def _duration(seconds):
    seconds = _num(seconds)
    if seconds is None:
        return "Unknown"
    if seconds < 1 and seconds != 0:
        return "< 1 s"
    m, s = divmod(int(seconds), 60)
    h, m = divmod(m, 60)
    return f"{h} h {m} m" if h else (f"{m} m {s} s" if m else f"{s} s")


def _badge(status, simulated=False, legacy=False):
    label, cls = _STATUS.get(_txt(status).lower(), ("Unknown", ""))
    if label == "Verified" and legacy:
        label, cls = "Manifest matched", ""
    return f'<span class="state {cls if not simulated else 'sim'}">{label}</span>'


def _events(items):
    rows = []
    for event in _list(items):
        if not isinstance(event, dict):
            continue
        when = _e(event.get("at", event.get("timestamp")))
        label = _e(event.get("kind", event.get("type")), "Event")
        detail = _e(event.get("detail", event.get("message")))
        rows.append('<li>' + (f'<span class="time">{when}</span>' if when else "")
                    + label + (": " + detail if detail else "") + "</li>")
    return '<ol class="events">' + "".join(rows) + "</ol>" if rows else "<p>No timeline recorded.</p>"


def _proofs(items, simulated):
    if isinstance(items, dict):
        items = [items]
    rows = []
    for item in _list(items):
        if not isinstance(item, dict):
            continue
        title = _e(item.get("name", item.get("label", item.get("kind", item.get("type")))), "Receipt")
        label = _txt(item.get("verification", item.get("status"))).lower()
        if simulated or item.get("simulated") is True or label == "simulated":
            verdict = "Simulated"
        elif label == "failed":
            verdict = "Failed"
        elif item.get("verified") is True or label == "verified":
            verdict = "Verified by report"
        else:
            verdict = "Unverified"
        rows.append(f'<li><span class="proof">{verdict}</span> · {title}</li>')
    return '<ul class="proofs">' + "".join(rows) + "</ul>" if rows else "<p>No verification receipts attached.</p>"


def _records(task, simulated):
    rows = []
    for name, item in _map(task.get("checks")).items():
        item = _map(item)
        status = _txt(item.get("outcome")).lower()
        code = item.get("exit_code")
        if simulated:
            result = "Simulated"
        elif status == "passed" and type(code) is int and code == 0:
            result = "Passed check"
        elif status == "failed" and type(code) is int and code != 0:
            result = "Failed check"
        else:
            result = "Not confirmed"
        path = _e(item.get("path"))
        rows.append(f'<li><b>{result}</b> · {_e(name)}' +
                    (f' <span class="time">{path}</span>' if path else "") + "</li>")
    for media in _list(task.get("media")):
        m = _map(media)
        kinds = {"playwright_trace": "Playwright trace", "demo_video": "Demo recording"}
        title = kinds.get(_txt(m.get("kind")), "Attachment")
        rows.append(f'<li><b>{"Simulated" if simulated else "Recorded artifact"}</b> · {title}: {_e(m.get("path"), "No path")}</li>')
    extra = task.get("evidence", task.get("receipts"))
    body = '<ul class="proofs">' + "".join(rows) + "</ul>" if rows else ""
    if extra or not rows:
        body += _proofs(extra, simulated)
    warnings = _list(task.get("problems")) + _list(task.get("media_warnings"))
    if warnings:
        body += '<h3>Verification notes</h3><ul>' + "".join(f"<li>{_e(w)}</li>" for w in warnings) + "</ul>"
    return body


_REASONS = {
    "awaiting_approval": ("Awaiting approval", "Review the exact request and risk before authorizing."),
    "approval_required": ("Awaiting approval", "Review the exact request and risk before authorizing."),
    "blocked_by_policy": ("Policy boundary", "Review the allowed scope; do not bypass the boundary."),
    "denied": ("Policy denied action", "Review the policy boundary; do not auto-approve."),
    "loop_detected": ("Repeated no-progress actions", "Inspect the checkpoint before retrying."),
    "no_progress": ("No progress", "Inspect the checkpoint before retrying."),
    "budget_exhausted": ("Budget exhausted", "Check usage and choose whether to retry."),
    "time_limit": ("Time limit reached", "Review the checkpoint before scheduling another run."),
    "token_limit": ("Token limit reached", "Review usage and checkpoint before retrying."),
    "interrupted": ("Interrupted run", "Inspect the checkout before resuming."),
    "test_failed": ("Acceptance check failed", "Inspect failing tests before repeating or merging."),
}

def _trace_for(task, events):
    tid = _txt(task.get("id", task.get("task_id")))
    items = task.get("timeline", task.get("events"))
    if items is None:
        items = [e for e in events if tid and _txt(_map(e).get("task_id")) == tid]
    return _list(items)

def _review_note(task, events):
    state = _txt(task.get("status", task.get("state"))).lower()
    for event in reversed(_trace_for(task, events)):
        row = _map(event)
        label = _txt(row.get("detail"))
        kind = _txt(row.get("kind"))
        if kind == "claimed" or (kind == "state" and label in ("running", "pending")):
            break
        if label in _REASONS and state in ("blocked", "failed", "unverified"):
            return _REASONS[label]
    explicit = _txt(task.get("reason", task.get("blocked_reason")))
    if explicit:
        return explicit, "Review the task timeline and evidence before deciding."
    if state == "blocked":
        return "Blocker not recorded", "Inspect the last checkpoint before retrying."
    if state == "failed":
        return "Failure reason not recorded", "Check failed verification receipts."
    if state == "unverified":
        return "Acceptance not confirmed", "Review the missing evidence; do not merge."
    if state == "pending":
        return "Still pending", "Check dependencies and task readiness."
    if state == "running":
        return "Still running at snapshot", "Check live status outside this report."
    if state in ("succeeded", "completed"):
        return "Completed claim; acceptance not established", "Inspect independent checks."
    return "Status not established", "Inspect report data; do not infer completion."

def _task_card(task, index, outer_events, simulated, legacy=False):
    simulated = simulated or task.get("simulated") is True or task.get("fixture") is True
    task_id = _txt(task.get("id", task.get("task_id")))
    task_events = _trace_for(task, outer_events)
    state = _txt(task.get("status", task.get("state"))).lower()
    reason, hint = _review_note(task, outer_events) if state != "verified" else ("", "")
    title = _e(task.get("title", task.get("name")), "") or _e(task_id, "Untitled task")
    branch = _e(task.get("worktree_id", task.get("worktree")))
    rev = _e(_txt(task.get("commit"))[:12])
    subtitle = " · ".join(filter(None, (branch or _e(task_id), rev))) or "No identifier"
    if simulated:
        subtitle += " · simulation"
    return (f'<details class="task{ " attention" if state in ("blocked", "failed") else "" }"><summary><span class="number">{index:02}</span><span class="taskname">'
            f'<b>{title}</b>' 
            f'<span class="sub">{subtitle}</span></span>' 
            + _badge(task.get("status", task.get("state")), simulated, legacy) + '</summary><div class="trace">'
            + (f"<p><b>Review:</b> {_e(reason)}. {_e(hint)}</p>" if reason else "")
            + '<h3>Evidence</h3>' + _records(task, simulated)
            + '<h3>Timeline</h3>' + _events(task_events) + '</div></details>')


def render_dashboard(report: dict) -> str:
    """Render an untrusted report as self-contained, read-only HTML."""
    r = _map(report)
    raw_tasks = r.get("tasks")
    tasks = [t for t in _list(raw_tasks) if isinstance(t, dict)]
    states = Counter(_txt(t.get("status", t.get("state"))).lower() for t in tasks)
    counts = _map(r.get("counts", r.get("summary")))
    def count(*keys):
        if isinstance(raw_tasks, (list, tuple)):
            if len(raw_tasks) != len(tasks):
                return None
            requested = _num(r.get("requested"))
            if requested is not None and requested != len(tasks):
                return None
            return sum(states[k] for k in keys)
        vals = [_num(counts.get(k)) for k in keys]
        return next((int(v) for v in vals if v is not None), None)
    done = count("completed", "succeeded", "verified")
    if done is None and not isinstance(raw_tasks, (list, tuple)):
        done = _num(r.get("completed"))
    blocked = count("blocked")
    failed = count("failed")
    total = len(tasks) if isinstance(raw_tasks, (list, tuple)) else _num(r.get("requested", counts.get("total")))
    if isinstance(raw_tasks, (list, tuple)) and len(raw_tasks) != len(tasks):
        total = None
    requested = _num(r.get("requested"))
    if requested is not None:
        total = requested
    verified = count("verified")
    unfinished = count("unverified", "pending", "running")
    acceptance_unconfirmed = count("completed", "succeeded")
    if unfinished is not None and acceptance_unconfirmed is not None:
        unfinished += acceptance_unconfirmed
    simulated = r.get("simulated") is True or r.get("fixture") is True or _txt(r.get("mode")).lower() in {"sample", "demo", "simulated", "fixture"}
    if any(t.get("simulated") is True or t.get("fixture") is True for t in tasks):
        simulated = True
    mode = "Simulated fixture" if simulated else "Local report"
    run_id = _e(r.get("run_id"), "Not supplied")
    when = _e(r.get("generated_at", r.get("ended_at")))
    cost_obj = _map(r.get("cost"))
    cost = _num(cost_obj.get("usd")) if cost_obj.get("status") == "measured" and _txt(cost_obj.get("source")) else None
    if not cost_obj:
        cost = _num(r.get("cost_usd", _map(r.get("usage")).get("cost_usd")))
    elapsed = _duration(r.get("elapsed_wall_seconds", r.get("duration_seconds", _map(r.get("usage")).get("duration_seconds"))))
    cost_display = ("Unknown" if cost is None else
                    ("< $0.0001" if 0 < cost < 0.0001 else f"${cost:,.4f}".rstrip("0").rstrip(".")))
    def tile(label, value, hint):
        return f'<div><dt>{label}</dt><dd>{escape(str(value))}</dd><small>{hint}</small></div>'
    reported_verified = verified
    legacy = r.get("verification_mode") == "legacy_manifest"
    strict = r.get("verification_mode") == "independent_records"
    if legacy or strict:
        if legacy or simulated:
            verified = 0
        else:
            verified = _num(r.get("independently_verified"))
    metrics = (tile("Completed (verified)", f"{verified} / {total}" if verified is not None and total is not None else "Unknown", "Independent acceptance" if (legacy or strict) else "Acceptance status")
               + tile("Blocked / failed", f"{blocked} / {failed}" if blocked is not None and failed is not None else "Unknown", "Distinct outcomes")
               + tile("Elapsed", elapsed, "Reported wall time") + tile("Usage cost", cost_display, "USD · as reported"))
    hero_text = ("These are example tasks, not the results of a live agent run." if simulated else
                 "Read the results, inspect each receipt, then decide what to do next.")
    changes = _map(r.get("changes"))
    known, changed = _num(changes.get("known_count")), _num(changes.get("count"))
    change_label = (str(changed) if changed is not None else
                    (f"At least {known}" if known is not None else "Unknown"))
    source = _e(_map(r.get("cost")).get("source"), "Not recorded")
    if cost is None:
        source = "Not recorded"
    events = _list(r.get("events"))
    # First show the largest unresolved blockers, preserving original task
    # numbers. Others remain available in the same source-order ledger.
    order = {"blocked":0, "failed":1, "unverified":2, "pending":3, "running":4,
             "completed":5, "succeeded":5, "verified":6}
    sorted_tasks = sorted(enumerate(tasks), key=lambda it: order.get(_txt(it[1].get("status", it[1].get("state"))).lower(), 2))
    cards = "".join(_task_card(t, i + 1, events, simulated, legacy) for i,t in sorted_tasks)
    review_items = []
    for _, task in sorted_tasks:
        state = _txt(task.get("status", task.get("state"))).lower()
        if state == "verified":
            continue
        note, hint = _review_note(task, events)
        title = _e(task.get("title", task.get("name"))) or _e(task.get("task_id", task.get("id")), "Untitled task")
        review_items.append(f'<li><b>{title}</b><span>{_e(note)}. {_e(hint)}</span></li>')
    focus = ('<ul class="reviewlist">' + "".join(review_items[:3]) + '</ul>' if review_items else
             '<p>No unresolved tasks listed in this snapshot.</p>')
    if done is not None and verified is not None and done > verified:
        focus += f'<p>{done - verified} completed claim(s) lack verified acceptance.</p>' 
    if len(review_items) > 3:
        focus += f'<p>{len(review_items)-3} more in the ledger.</p>'
    if (legacy or strict) and reported_verified is not None:
        if legacy:
            focus += f'<p>{reported_verified} manifest match(es); no independent verification.</p>'
        elif simulated:
            focus += f'<p>{reported_verified} fixture check(s); no live independent acceptance.</p>'
    proof_label = "Unknown" if verified is None else f"{verified} verified"
    hold_label = "Unknown" if unfinished is None else f"{unfinished} without acceptance"
    media_count = sum(1 for t in tasks for m in _list(t.get("media")) if _map(m).get("kind") == "demo_video")
    if media_count:
        demo_note = f"{media_count} reported recording(s); inspect attached receipts. This page does not validate video contents."
        if simulated:
            demo_note = f"{media_count} fixture recording reference(s), not recordings of agent work."
    else:
        demo_note = "No demo recording attached. Browser verification is not inferred."
    if not cards:
        cards = '<p class="empty">No task details in this report.</p>'
    run_proofs = r.get("evidence", r.get("receipts"))
    proof_panel = ('<section class="side"><div class="over">Evidence ledger</div><h2>Run receipts</h2>'
                   + _proofs(run_proofs, simulated) + '</section>') if run_proofs else ""
    disabled = ''.join(f'<button type="button" disabled>{a}<span>Locked</span></button>' for a in ("Merge", "Improve", "Rollback"))
    return f'''<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>Morning brief · Dawn</title>
<style>{_STYLE.read_text(encoding="utf-8")}</style></head><body>
<header class="top"><div class="brand"><b aria-hidden="true">◒</b>Dawn</div><span class="tag">Read-only snapshot</span></header>
<main><section class="hero"><div class="over">{mode} &nbsp; / &nbsp; night shift</div><h1>Morning brief.</h1><p>{hero_text}</p>{_SKY}</section>
<div class="meta">Run: {run_id}{' · ' + when if when else ''}</div><dl class="metrics">{metrics}</dl>
<section class="focus"><div class="heading"><div><div class="over">First coffee</div><h2>What needs your attention</h2></div>
<div class="trust-count">{proof_label} · {hold_label}{' · fixture only' if simulated else ''}</div></div>{focus}</section>
<div class="grid"><section><div class="heading"><h2>Task ledger</h2><span class="number">Blockers first · expand for evidence ↓</span></div>{cards}</section>
<aside>{proof_panel}<section class="side"><div class="over">Run inventory</div><h2>Change summary</h2>
<dl><dt>Files changed</dt><dd>{change_label}</dd><dt>Cost source</dt><dd>{source}</dd></dl>
<h3>Browser proof</h3><p>{demo_note}</p></section><section class="side"><div class="over">Human review</div><h2>Decision desk</h2>
<p>This snapshot cannot change the repository. Any decision needs explicit approval for the exact task and revision. A stop request also targets a specific shift.</p><div class="decisions">{disabled}</div></section>
<section class="side"><div class="over">Delivery</div><h2>Connections</h2><dl><dt>Telegram</dt><dd>Not connected</dd>
<dt>Voice control</dt><dd>Not connected</dd></dl>
<h3>Quiet hours policy</h3><p>Offline policy preview: routine alerts queue for the morning. Critical interrupts require opt-in. Local timezone not configured here. Nothing is sent.</p>
<h3>Phone command preview</h3><p>The local CLI can preview status, stop and task decisions. It cannot authenticate or control a device.</p></section></aside></div></main>
<footer>Dawn · local snapshot · no network requests</footer></body></html>'''


def demo_report():
    """An illustrative fixture. No evidence of any live agent execution."""
    return {"mode":"simulated","run_id":"shift-example","tasks":[
        {"id":"task-01","title":"Add empty-state copy","status":"verified","evidence":[{"kind":"UI smoke check","simulated":True}],
         "timeline":[{"kind":"Claimed","at":"01:02"},{"kind":"State","detail":"succeeded","at":"01:04"}]},
        {"id":"task-02","title":"Review the dependency update","status":"blocked","reason":"Package installation requires approval",
         "timeline":[{"kind":"Policy","detail":"deferred","at":"01:06"}]},
        {"id":"task-03","title":"Check the export flow","status":"failed","reason":"Expected heading was not found",
         "timeline":[{"kind":"Check","detail":"failed","at":"01:09"}]}]}


def main(argv=None):
    parser = argparse.ArgumentParser(description="Read a local report and print offline HTML.")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--demo", action="store_true", help="use an explicitly simulated fixture")
    group.add_argument("report", nargs="?", type=Path, help="local report.json")
    args = parser.parse_args(argv)
    try:
        report = demo_report() if args.demo else json.loads(args.report.read_text(encoding="utf-8"))
        if not isinstance(report, dict):
            raise ValueError("report must be an object")
        print(render_dashboard(report))
    except (OSError, UnicodeError, ValueError) as err:
        parser.exit(2, f"dawn.dashboard: {err}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
