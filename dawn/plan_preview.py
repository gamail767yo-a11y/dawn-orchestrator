"""Read-only what-if planner for explicitly selected, declarative task metadata.

No subprocesses, providers, tokens, approvals, or real task completion. A plan
is useful even before DAWN can safely connect to a real coding agent.
"""
from __future__ import annotations

import argparse
from hashlib import sha256
from html import escape
import json
from pathlib import Path
import os
import re
import stat
import sys

_LIMIT = 256 * 1024
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}\Z")
_SCENARIOS = ("review-pending", "hypothetical-review-cleared")


def _pairs(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError("duplicate JSON field")
        obj[key] = value
    return obj


def _integer(value):
    if type(value) is not int or not 1 <= value <= 1_000_000_000:
        raise ValueError("estimated units must be a positive bounded integer")
    return value


def _identifier(value):
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise ValueError("invalid task identifier")
    return value


def read_plan(path: str | Path):
    """Read only the exact selected regular file; do not traverse arbitrary trees."""
    if os.name != "posix" or not hasattr(os, "O_NOFOLLOW"):
        raise ValueError("selected-file inspection requires POSIX file identity support")
    def fingerprint(st):
        return (st.st_dev, st.st_ino, st.st_mode, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
    before = os.lstat(path)
    if not stat.S_ISREG(before.st_mode) or before.st_size > _LIMIT:
        raise ValueError("use a regular JSON file up to 256 KiB")
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as f:
        st = os.fstat(f.fileno())
        if fingerprint(before) != fingerprint(st):
            raise ValueError("selected file changed before reading")
        data = f.read(_LIMIT + 1)
        after = os.fstat(f.fileno())
        if fingerprint(st) != fingerprint(after) or fingerprint(st) != fingerprint(os.lstat(path)):
            raise ValueError("selected file changed during reading")
    if len(data) > _LIMIT or len(data) != st.st_size:
        raise ValueError("plan exceeds limit or read is incomplete")
    return json.loads(data, object_pairs_hook=_pairs), sha256(data).hexdigest()


def validate_plan(raw):
    if not isinstance(raw, dict) or set(raw) != {"budget_units", "tasks"}:
        raise ValueError("plan requires exactly budget_units and tasks")
    limit = _integer(raw["budget_units"])
    if not isinstance(raw["tasks"], list) or not 1 <= len(raw["tasks"]) <= 100:
        raise ValueError("plan requires 1–100 tasks")
    clean, ids = [], set()
    for t in raw["tasks"]:
        if not isinstance(t, dict) or set(t) != {"id", "title", "depends_on", "estimated_units", "review_required"}:
            raise ValueError("each task requires id, title, depends_on, estimated_units, review_required only")
        tid = _identifier(t["id"])
        title = t["title"]
        if tid in ids or not isinstance(title, str) or not title.strip() or len(title) > 160 or not title.isprintable():
            raise ValueError("duplicate task ID or invalid title")
        deps = t["depends_on"]
        if not isinstance(deps, list) or len(deps) > 99:
            raise ValueError("depends_on must be a bounded list of task IDs")
        deps = [_identifier(d) for d in deps]
        if len(set(deps)) != len(deps) or tid in deps:
            raise ValueError("duplicate dependency or self-dependency")
        if type(t["review_required"]) is not bool:
            raise ValueError("review_required must be a boolean")
        ids.add(tid)
        clean.append({"id": tid, "title": title, "depends_on": deps,
                      "estimated_units": _integer(t["estimated_units"]),
                      "review_required": t["review_required"]})
    if any(d not in ids for t in clean for d in t["depends_on"]):
        raise ValueError("dependency references a missing task")
    # Stable Kahn ordering. No recursion on hostile input; cycles fail closed.
    ordered, completed = [], set()
    while len(ordered) < len(clean):
        eligible = next((t for t in clean if t["id"] not in completed and
                         all(d in completed for d in t["depends_on"])), None)
        if eligible is None:
            raise ValueError("dependency cycle; no plan produced")
        ordered.append(eligible)
        completed.add(eligible["id"])
    return limit, ordered


def forecast(raw, scenario="review-pending", *, input_sha256=None):
    """Stable first-fit sequential forecast, never a dispatch or permission decision."""
    if scenario not in _SCENARIOS:
        raise ValueError("unknown scenario")
    limit, ordered = validate_plan(raw)
    used, rows, states = 0, [], {}
    for t in ordered:
        blocked = [d for d in t["depends_on"] if states[d] != "projected"]
        if blocked:
            state = "waiting_dependency"
        elif t["review_required"] and scenario == "review-pending":
            state = "review_pending"
        elif t["estimated_units"] > limit - used:
            state = "budget_hold"
        else:
            state = "projected"
            used += t["estimated_units"]
        states[t["id"]] = state
        rows.append({**t, "forecast": state, "waiting_on": blocked,
                     "projected_sequence": sum(r["forecast"] == "projected" for r in rows) + 1 if state == "projected" else None,
                     "real_execution": "not_run"})
    counts = {k: sum(r["forecast"] == k for r in rows) for k in ("projected", "review_pending", "waiting_dependency", "budget_hold")}
    return {"schema": "dawn.plan-preview.v1", "scenario": scenario,
            "input_sha256": input_sha256, "budget_units": limit,
            "projected_units": used, "unallocated_units": limit - used,
            "counts": counts, "tasks": rows, "provider_calls": 0,
            "actual_approvals": 0, "actual_tasks_executed": 0,
            "scope": "hypothetical metadata forecast only; estimates are not observed costs or permission"}


def render_html(result):
    def e(v): return escape(str(v), quote=True)
    counts = result["counts"]
    lines = []
    for t in result["tasks"]:
        deps = ", ".join(t["depends_on"]) or "—"
        blockers = ", ".join(t["waiting_on"]) or "—"
        lines.append(f'<tr><th scope="row">{e(t["id"])}</th><td>{e(t["title"])}</td><td>{e(deps)}</td><td>{e(t["estimated_units"])}</td><td class="{e(t["forecast"])}">{e(t["forecast"].replace("_", " "))}</td><td>{e(blockers)}</td></tr>')
    return f'''<!doctype html><html lang="en"><head><meta charset="utf-8"><meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'"><meta name="viewport" content="width=device-width,initial-scale=1"><title>DAWN · Night shift planner</title><style>
*{{box-sizing:border-box}}body{{background:#0d1421;color:#e3edf6;font:16px/1.5 system-ui,sans-serif;margin:0}}main{{max-width:1180px;padding:24px;margin:auto}}h1{{font-size:clamp(1.8rem,5vw,3rem);margin:.35em 0}}.eyebrow{{letter-spacing:.14em;color:#9be0ca;font-size:.8rem}}.notice{{background:#172a38;border-left:4px solid #9be0ca;padding:16px;border-radius:8px;margin:18px 0}}.cards{{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:12px}}.card{{background:#192637;border:1px solid #35465d;border-radius:10px;padding:14px}}.card strong{{display:block;font-size:1.75rem;color:#b9f1dd}}.scroll{{overflow-x:auto;border:1px solid #35465d;border-radius:10px}}table{{border-collapse:collapse;min-width:760px;width:100%;background:#172332}}th,td{{padding:13px;border-bottom:1px solid #35465d;text-align:left;overflow-wrap:anywhere}}th{{color:#c6d6e5}}.projected{{color:#a7e8ce}}.review_pending,.waiting_dependency,.budget_hold{{color:#f3c58f}}code{{overflow-wrap:anywhere;color:#b7c8db}}small{{color:#c3d0de}}a:focus-visible, .scroll:focus-visible{{outline:3px solid #9be0ca;outline-offset:3px}}</style></head><body><main><div class="eyebrow">DAWN / PLAN PREVIEW</div><h1>Will one review stall the night?</h1><p class="notice"><strong>Hypothetical forecast only.</strong> Scenario: {e(result["scenario"])}. No tasks executed, no approvals granted, no provider calls. Units are your estimates, not measured costs.</p><div class="cards"><section class="card"><strong>{counts["projected"]}</strong>Projected sequence</section><section class="card"><strong>{counts["review_pending"]}</strong>Review pending</section><section class="card"><strong>{counts["waiting_dependency"]}</strong>Waiting on dependency</section><section class="card"><strong>{counts["budget_hold"]}</strong>Budget hold</section><section class="card"><strong>{result["projected_units"]} / {result["budget_units"]}</strong>Estimated units</section></div><h2>Plan, not runtime</h2><div class="scroll" tabindex="0" aria-label="Forecast tasks; scroll horizontally"><table><caption>First-fit hypothetical task sequence in stable dependency order.</caption><thead><tr><th>ID</th><th>Selected title</th><th>Depends on</th><th>Units</th><th>Forecast</th><th>Blocking dependencies</th></tr></thead><tbody>{''.join(lines)}</tbody></table></div><p><small>Input SHA-256: <code>{e(result['input_sha256'] or 'not supplied')}</code>. This binds input bytes, not author identity. A projected task is not completed, accepted, safe to execute, or authorized.</small></p></main></body></html>'''


def example():
    return {"budget_units": 7, "tasks": [
        {"id": "approval", "title": "Review proposed integration", "depends_on": [], "estimated_units": 2, "review_required": True},
        {"id": "docs", "title": "Prepare project docs", "depends_on": [], "estimated_units": 3, "review_required": False},
        {"id": "integration", "title": "Integration follow-up", "depends_on": ["approval"], "estimated_units": 2, "review_required": False},
        {"id": "tests", "title": "Plan separate test coverage", "depends_on": ["docs"], "estimated_units": 3, "review_required": False},
        {"id": "polish", "title": "Optional polish", "depends_on": [], "estimated_units": 3, "review_required": False}]}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("example", help="print a five-task example JSON plan")
    ins = sub.add_parser("inspect", help="forecast an explicitly selected local plan")
    ins.add_argument("plan")
    ins.add_argument("--scenario", choices=_SCENARIOS, default=_SCENARIOS[0])
    ins.add_argument("--format", choices=("json", "html"), default="json")
    args = parser.parse_args(argv)
    try:
        if args.command == "example":
            print(json.dumps(example(), indent=2)); return 0
        raw, digest = read_plan(args.plan)
        result = forecast(raw, args.scenario, input_sha256=digest)
        print(render_html(result) if args.format == "html" else json.dumps(result, indent=2))
        return 0
    except (OSError, ValueError, UnicodeError, RecursionError, TypeError) as exc:
        # Do not echo filenames or untrusted JSON: errors may contain private data.
        print("Invalid or unreadable plan; inspect the schema and selected file.", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
