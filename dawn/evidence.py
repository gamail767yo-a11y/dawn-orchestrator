"""Local evidence and morning-digest protocol (stdlib, no Telegram connection).

build_report(run_id, tasks, manifests, *, started_at, ended_at, evidence_root,
             cost_usd=None, cost_source=None) returns a JSON-serializable dict.
Task records come from the scheduler/owner (NOT agent text), including its
required checks and observed worktree HEAD. See mock_report() for the schema.
Each manifest identifies a run, task, worktree and full commit, and references
one immutable JSON result per test by path and SHA-256. Required test names
are matched exactly. Only corroborated exit-code results can count as passed.
One can also attach a local Playwright trace or 15-second video. These do not
replace any check; the recorder supplies duration and provenance. This reads
files, not pixels or trace contents. No replay, network, server or media upload.

Trust boundary: executor/recorder must write to a private, sealed evidence
directory not writable by the task; hashes detect accidental changes but do
not authenticate an untrusted recorder. Changed paths and costs are reported
by callers, not inferred from model output. A missing measurement is unknown.
ActionRegistry is an in-memory, expiring intent lookup; no button executes a
command. The future bot additionally needs owner authentication and independent
policy/HEAD/branch checks at the instant of applying any operation.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
import secrets
import time
import threading
import unicodedata
from datetime import datetime
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory

from . import acceptance


_ID = re.compile(r"[A-Za-z0-9_.:/-]{1,200}\Z")
_OID = re.compile(r"(?:[a-f0-9]{40}|[a-f0-9]{64})\Z")
_HEX = re.compile(r"[a-f0-9]{64}\Z")
_IDENT = ("run_id", "task_id", "worktree_id", "commit")
_ACTIONS = {"merge": "Смержить", "revise": "Доработать", "discard": "Откатить задачу"}


def _key(value):
    return isinstance(value, str) and _ID.fullmatch(value) is not None


def _clean_line(value, limit=140):
    return " ".join("".join(" " if unicodedata.category(c).startswith("C") else c
                            for c in str(value)).split())[:limit]


def _utc(value):
    if not isinstance(value, str):
        raise ValueError("timestamps must be timezone-aware ISO-8601 strings")
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.utcoffset() is None:
        raise ValueError("timestamp is missing a timezone")
    return dt


def _relpath(value):
    if not isinstance(value, str) or len(value) > 4096 or "\\" in value:
        return False
    if not value or any(unicodedata.category(c).startswith("C") for c in value):
        return False
    parts = value.split("/")
    return (not PurePosixPath(value).is_absolute() and
            not any(p in {"", ".", ".."} for p in parts) and
            not re.match(r"^[A-Za-z]:", value))


def _artifact(root, ref, *, want_json=False):
    if not isinstance(ref, dict) or not _relpath(ref.get("path")):
        raise ValueError("unsafe or missing artifact path")
    hexdigest = ref.get("sha256", "")
    if not isinstance(hexdigest, str) or not _HEX.fullmatch(hexdigest):
        raise ValueError("missing artifact digest")
    path = root
    for part in ref["path"].split("/"):
        path = path / part
        if path.is_symlink():
            raise ValueError("symlink in artifact path")
    if not path.is_file():
        raise ValueError("missing file")
    hasher, content = hashlib.sha256(), bytearray()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            hasher.update(chunk)
            if want_json:
                if len(content) + len(chunk) > 256 * 1024:
                    raise ValueError("test result too large")
                content.extend(chunk)
    if path.stat().st_size == 0 or hasher.hexdigest() != hexdigest:
        raise ValueError("empty artifact or digest mismatch")
    if not want_json:
        return None
    result = json.loads(content)
    if not isinstance(result, dict):
        raise ValueError("test result must be an object")
    return result


def _verify(root, row, manifest, required):
    problems, checks, media = row["problems"], row["checks"], row["media"]
    if any(manifest.get(k) != row[k] for k in _IDENT):
        problems.append("manifest identity mismatch")
        return
    files = manifest.get("changed_files")
    if isinstance(files, list) and all(_relpath(p) for p in files):
        row["changed_files"] = sorted(set(files))
    elif files is not None:
        problems.append("invalid change inventory")

    entries = manifest.get("checks", [])
    if not isinstance(entries, list):
        problems.append("checks must be a list")
        entries = []
    seen = set()
    for ref in entries:
        name = ref.get("name") if isinstance(ref, dict) else None
        if not _key(name) or name in seen:
            problems.append("invalid or duplicate check name")
            continue
        seen.add(name)
        try:
            result = _artifact(root, ref, want_json=True)
            if any(result.get(k) != row[k] for k in _IDENT) or result.get("name") != name:
                raise ValueError("test result identity mismatch")
            status, code = result.get("outcome"), result.get("exit_code")
            consistent = ((status == "passed" and type(code) is int and code == 0)
                          or (status == "failed" and type(code) is int and code != 0)
                          or (status == "skipped" and code is None))
            if (not consistent or status != ref.get("outcome") or
                    "exit_code" not in ref or "exit_code" not in result or
                    type(ref["exit_code"]) is not type(code) or ref["exit_code"] != code):
                raise ValueError("reported outcome/exit code does not match test artifact")
            checks[name] = {"outcome": status, "exit_code": code, "path": ref["path"]}
        except (ValueError, RecursionError, OSError) as exc:
            problems.append(f"{name}: {_clean_line(exc)}")
    if not required:
        problems.append("no acceptance checks specified")
    elif any(k not in checks for k in required):
        problems.append("missing required evidence")
    elif any(checks[k]["outcome"] == "skipped" for k in required):
        problems.append("required check skipped")

    attachments = manifest.get("media", [])
    if not isinstance(attachments, list):
        row["media_warnings"].append("invalid media list")
        attachments = []
    for ref in attachments:
        try:
            if not isinstance(ref, dict) or any(ref.get(k) != row[k] for k in _IDENT):
                raise ValueError("media identity mismatch")
            kind = ref.get("kind")
            if kind not in ("playwright_trace", "demo_video") or ref.get("source") != "local_playwright":
                raise ValueError("unsupported recording source/type")
            if kind == "demo_video":
                duration = ref.get("duration_s")
                if type(duration) not in (int, float) or not 14.5 <= duration <= 15.5:
                    raise ValueError("not a 15-second demo")
            _artifact(root, ref)
            item = {"kind": kind, "path": ref["path"], "sha256": ref["sha256"],
                    "source": ref["source"]}
            if kind == "demo_video":
                item["duration_s"] = duration
            media.append(item)
        except (ValueError, OSError) as exc:
            row["media_warnings"].append(_clean_line(exc))


def build_report(run_id, tasks, manifests, *, started_at, ended_at, evidence_root,
                 cost_usd=None, cost_source=None, acceptance_plans=None, worktrees=None,
                 simulated=False):
    """Counters are mutually exclusive; 'verified' is the completed count.
    Changed files: deduplicated repository-relative paths across one repository;
    if any task's inventory is unknown, total is None and known_count a minimum.
    Run-level cost must be measured, not modeled; do not pass estimates.

    Pass acceptance_plans (task ID -> durable plan path/SHA reference) and
    worktrees (task ID -> trusted Worktree handle) to enforce independent,
    predeclared evidence validation against the current live Git identity.
    Old callers may omit these to inspect legacy manifests; those reports
    are explicitly NOT independent verification, despite retaining the
    historical status/counter schema. Never use a legacy summary to merge.
    """
    if not _key(run_id):
        raise ValueError("invalid run_id")
    elapsed = (_utc(ended_at) - _utc(started_at)).total_seconds()
    if elapsed < 0:
        raise ValueError("run ends before it starts")
    if cost_usd is not None and (type(cost_usd) not in (int, float) or
                                 not math.isfinite(cost_usd) or cost_usd < 0 or
                                 not isinstance(cost_source, str) or not cost_source.strip()):
        raise ValueError("measured USD requires a nonnegative value and source")
    strict = acceptance_plans is not None
    if strict and (not isinstance(acceptance_plans, dict) or not isinstance(worktrees, dict)):
        raise ValueError("strict mode requires plan refs and worktree handles")
    if type(simulated) is not bool:
        raise ValueError("simulated must be a boolean")
    if strict:
        acceptance._root(evidence_root)
    root = Path(evidence_root).resolve(strict=True)
    initial_inventory = None
    ledger_error = None
    if strict:
        try:
            initial_inventory=acceptance.receipt_inventory_id(root)
        except (OSError,ValueError,KeyError,TypeError,RecursionError) as exc:
            ledger_error=_clean_line(exc)
    if not root.is_dir():
        raise ValueError("evidence_root must be a directory")
    index = {}
    for m in manifests:
        if not isinstance(m, dict) or not _key(m.get("task_id")):
            raise ValueError("invalid manifest task id")
        index.setdefault(m["task_id"], []).append(m)
    seen, rows, paths = set(), [], set()
    counts = dict.fromkeys(("verified", "blocked", "failed", "unverified"), 0)
    for task in tasks:
        if not isinstance(task, dict) or not _key(task.get("task_id")) or not _key(task.get("worktree_id")):
            raise ValueError("invalid task/worktree id")
        tid = task["task_id"]
        if tid in seen:
            raise ValueError("duplicate task id")
        seen.add(tid)
        commit = task.get("commit")
        if commit is not None and (not isinstance(commit, str) or not _OID.fullmatch(commit)):
            raise ValueError("expected full lowercase Git commit id")
        required = task.get("required_checks", [])
        if not isinstance(required, list) or not all(_key(x) for x in required) or len(required) != len(set(required)):
            raise ValueError("invalid required check names")
        row = {"run_id": run_id, "task_id": tid, "worktree_id": task["worktree_id"], "commit": commit,
               "checks": {}, "media": [], "changed_files": None, "problems": [], "media_warnings": [],
               "verification_level": "unverified" if strict else "legacy_manifest",
               "simulated": simulated,"receipt_inventory_id":initial_inventory}
        if ledger_error:
            row["problems"].append("receipt ledger unavailable: "+ledger_error)
        plan = plan_ref = observed = handle = None
        if strict:
            try:
                handle = worktrees[tid]
                plan_ref = acceptance_plans[tid]
                plan = acceptance.load_plan(root, plan_ref, handle)
                observed = acceptance.observe(handle)
                if (plan["run_id"] != run_id or handle.task_id != tid or
                        handle.branch != row["worktree_id"] or observed.head != commit):
                    raise ValueError("current task/worktree/HEAD differs from report")
                row["base_commit"] = observed.base
                row["acceptance_plan_sha256"] = plan_ref["sha256"]
                row["acceptance_criteria"] = plan["criteria"]
                declared = [c["name"] for c in plan["criteria"]]
                if "required_checks" in task and set(required) != set(declared):
                    row["problems"].append("scheduler requirements differ from immutable plan")
                required = declared
            except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError) as exc:
                row["problems"].append(f"acceptance/current worktree: {_clean_line(exc)}")
                plan = observed = None
        candidates = index.get(tid, [])
        if not commit:
            row["problems"].append("no observed worktree HEAD")
        elif len(candidates) != 1:
            row["problems"].append("missing or ambiguous manifest")
        else:
            _verify(root, row, {**candidates[0], "media": []} if strict else candidates[0], required)
            if strict and plan is not None and observed is not None:
                manifest = candidates[0]
                row["changed_files"] = list(observed.tracked_paths)
                row["scope"] = acceptance.assess_scope(plan,observed.tracked_paths)
                scope=row["scope"]
                if scope["status"]=="violated":
                    affected=sorted(set(scope["unexpected_paths"]+scope["protected_changed_paths"]))
                    row["problems"].append("predeclared file scope violated: "+_clean_line(", ".join(affected)))
                if any(manifest.get(k) != row[k] for k in _IDENT):
                    row["checks"].clear()
                else:
                    entries = manifest.get("checks", [])
                    if isinstance(entries, list):
                        unexpected = set(row["checks"]) - set(required)
                        if unexpected:
                            row["problems"].append("manifest contains checks outside immutable plan")
                            for name in unexpected:
                                row["checks"].pop(name)
                        for name in required:
                            if name not in row["checks"]:
                                continue
                            ref = next((r for r in entries if isinstance(r, dict) and r.get("name") == name), None)
                            try:
                                receipt = acceptance.validate_record(root, plan_ref, plan, handle, ref,
                                    head=observed.head, started_at=started_at, ended_at=ended_at)
                                origin = receipt["runtime_attestation"]
                                level = "independent_record" if origin == "builtin_file_sha256" else "trusted_caller_record"
                                row["checks"][name].update(
                                    verification_level=level, runtime_attestation=origin, observed_cwd=receipt["observed_cwd"],
                                    verifier_id=receipt["verifier_id"],
                                    started_at=receipt["started_at"], ended_at=receipt["ended_at"],
                                    stdout_sha256=receipt["stdout"]["sha256"], stderr_sha256=receipt["stderr"]["sha256"],
                                    sha256=ref["sha256"], receipt_sequence=receipt["receipt_sequence"],
                                    attempt_history=receipt["attempt_history"])
                                if receipt["attempt_history"]["stability"]=="needs_recheck":
                                    row["problems"].append(f"{name}: pass after failure requires additional attested recheck")
                                if level != "independent_record":
                                    row["problems"].append(f"{name}: trusted caller reported outcome; actual runtime cwd not attested")
                            except (OSError, ValueError, KeyError, TypeError, RecursionError) as exc:
                                row["checks"].pop(name, None)
                                row["problems"].append(f"{name}: {_clean_line(exc)}")
                        if all(row["checks"].get(n, {}).get("verification_level") == "independent_record" for n in required):
                            try:
                                if acceptance.observe(handle) != observed:
                                    raise ValueError("worktree changed during report validation")
                                if not row["problems"]:
                                    row["verification_level"] = "independent_record"
                            except (OSError, ValueError, RecursionError) as exc:
                                row["problems"].append(_clean_line(exc))
                    recordings = manifest.get("media", [])
                    if not isinstance(recordings, list):
                        row["media_warnings"].append("invalid media list")
                        recordings = []
                    for ref in recordings:
                        try:
                            row["media"].append(acceptance.validate_media(
                                root, plan_ref, plan, handle, ref, head=observed.head,
                                receipts=row["checks"]))
                        except (OSError, ValueError, KeyError, TypeError, RecursionError) as exc:
                            row["media_warnings"].append(_clean_line(exc))
                    if not row["changed_files"] and observed.head != observed.base:
                        # Empty commits are not an expected product change.
                        row["change_warning"] = "no changed tracked files relative to base"
            if strict and plan is None:
                row["checks"].clear()
                row["media"].clear()
                row["changed_files"] = None
        state = task.get("state", "unknown")
        if state == "blocked":
            state = "blocked"
        elif state == "failed" or any(row["checks"].get(c, {}).get("outcome") == "failed" for c in required):
            state = "failed"
        elif state == "completed" and not row["problems"] and (
                not strict or row["verification_level"] == "independent_record"):
            state = "verified"
        else:
            state = "unverified"
        row["status"] = state
        if row["changed_files"] is not None:
            paths.update(row["changed_files"])
        counts[state] += 1
        rows.append(row)
    final_inventory=None
    if strict:
        try:
            final_inventory=acceptance.receipt_inventory_id(root)
        except (OSError,ValueError,KeyError,TypeError,RecursionError):
            pass
    if strict and (initial_inventory is None or final_inventory!=initial_inventory):
        # No current proof or approval when the durable ledger snapshot changed.
        for row in rows:
            row["receipt_inventory_id"]=None
            if row["status"]=="verified":
                counts["verified"]-=1
                counts["unverified"]+=1
                row["status"]="unverified"
                row["verification_level"]="unverified"
                row["problems"].append("receipt inventory changed during report; regenerate")
    missing = [r["task_id"] for r in rows if r["changed_files"] is None]
    return {"schema_version": 2 if strict else 1, "run_id": run_id,
            "verification_mode": "independent_records" if strict else "legacy_manifest",
            "simulated": simulated,
            "independently_verified": sum(r["status"] == "verified" and
                                          r["verification_level"] == "independent_record" and not simulated
                                          for r in rows), "started_at": started_at, "ended_at": ended_at,
            "elapsed_wall_seconds": elapsed, "requested": len(rows), "completed": counts["verified"],
            "counts": counts, "tasks": rows, "unrequested_manifest_ids": sorted(index.keys() - seen),
            "changes": {"count": None if missing else len(paths), "known_count": len(paths),
                        "paths": sorted(paths), "unknown_tasks": missing},
            "cost": {"usd": cost_usd, "status": "unknown" if cost_usd is None else "measured",
                     "source": None if cost_usd is None else _clean_line(cost_source)}}


def format_digest(report):
    """Plain text suitable for Telegram; abbreviates long task lists."""
    n = report["counts"]
    c = report["changes"]
    changed = str(c["count"]) if c["count"] is not None else f"не менее {c['known_count']} (неполные данные)"
    cost = report["cost"]
    price = "неизвестны" if cost["status"] == "unknown" else f"${cost['usd']:g} ({cost['source']})"
    sec = round(report["elapsed_wall_seconds"])
    independent = report.get("verification_mode") == "independent_records"
    verified_label = "Подтверждено" if independent else "Записи совпадают"
    lines = ["☕ " + ("СИМУЛЯЦИЯ · " if report.get("simulated") else "") + f"Итоги смены {report['run_id']}",
             f"{verified_label}: {n['verified']}/{report['requested']}. Заблокировано: {n['blocked']}.",
             f"Ошибки: {n['failed']}. Без подтверждения: {n['unverified']}.",
             f"Изменено файлов: {changed}. Время: {sec // 3600}:{sec // 60 % 60:02}:{sec % 60:02}. Расходы: {price}."]
    if not independent:
        lines.append("Нет независимой проверки этих записей.")
    labels = {"verified": ("проверено" if independent else "запись совпала"), "blocked": "блокер",
              "failed": "ошибка", "unverified": "не подтверждено"}
    if independent:
        histories=[c["attempt_history"] for r in report["tasks"] for c in r.get("checks",{}).values()
                   if isinstance(c.get("attempt_history"),dict)]
        known_failures=sum(h["failed_attempts"] for h in histories)
        if known_failures:
            lines.append(f"История проверок: {known_failures} неудачных попыток на текущих ревизиях (сохранены).")
        criteria=sum(len(r.get("acceptance_criteria",[])) for r in report["tasks"])
        attested=sum(c.get("verification_level")=="independent_record" and c.get("outcome")=="passed"
                     for r in report["tasks"] for c in r.get("checks",{}).values())
        lines.append(f"Успешных записей проверок с аттестацией: {attested}/{criteria}; это не покрытие всех сценариев.")
    priority={"blocked":0,"failed":1,"unverified":2,"verified":3}
    ordered=sorted(report["tasks"],key=lambda r:priority[r["status"]])
    reason_budget=4
    for r in ordered[:10]:
        head = (r["commit"] or "")[:10] or "?"
        lines.append(f"• {_clean_line(r['task_id'],80)} @ {head}: {labels[r['status']]}")
        if r["status"]!="verified" and reason_budget and r.get("problems"):
            lines.append("  "+_clean_line(r["problems"][0],120))
            reason_budget-=1
    if len(ordered)>10:
        hidden=ordered[10:]
        pending=sum(r["status"]!="verified" for r in hidden)
        lines.append(f"Ещё задач: {len(hidden)} (требуют внимания: {pending}).")
    return "\n".join(lines)


def _merge_fingerprint(row):
    """Exact immutable decision target plus verified current check inventory."""
    try:
        if (row["status"]!="verified" or row.get("verification_level")!="independent_record"
            or row.get("simulated") is not False or row.get("problems")):
            return None
        plan,inventory,base=row["acceptance_plan_sha256"],row["receipt_inventory_id"],row["base_commit"]
        if not all(isinstance(x,str) and _HEX.fullmatch(x) for x in (plan,inventory)) or not _OID.fullmatch(base):
            return None
        names=[c["name"] for c in row["acceptance_criteria"]]
        if not names or len(names)!=len(set(names)):
            return None
        refs=[]
        for n in sorted(names):
            c=row["checks"][n]
            if (c["verification_level"]!="independent_record" or c["outcome"]!="passed"
                or not _HEX.fullmatch(c["sha256"]) or type(c["receipt_sequence"]) is not int
                or c["receipt_sequence"]<1 or c.get("attempt_history",{}).get("stability")=="needs_recheck"):
                return None
            refs.append((n,c["sha256"],c["receipt_sequence"]))
        doc={"target":{k:row[k] for k in _IDENT},"base":base,"plan_sha256":plan,
             "inventory":inventory,"checks":refs}
        return hashlib.sha256(json.dumps(doc,sort_keys=True,separators=(",",":")).encode()).hexdigest()
    except (KeyError,TypeError,AttributeError,ValueError):
        return None


class ActionRegistry:
    """Opaque, one-use, owner-scoped local *intents*. Restart invalidates all.
    Caller must authenticate owner + fetch real current Git HEAD at redemption.
    A merge requires a trusted scheduler callback that re-runs actual report
    validation. The acted-on branch must still be checked atomically by the
    downstream Git integration; intent issuance is not authorization.
    Tokens cannot merge, reset or edit files. Callback payload <=64 UTF-8 bytes.
    """
    def __init__(self, ttl_seconds=12 * 3600, *, clock=time.monotonic, revalidate=None):
        if type(ttl_seconds) not in (int, float) or not math.isfinite(ttl_seconds) or ttl_seconds <= 0:
            raise ValueError("invalid TTL")
        if revalidate is not None and not callable(revalidate):
            raise ValueError("trusted revalidation callback required")
        self._clock, self._ttl, self._pending = clock, ttl_seconds, {}
        self._revalidate=revalidate
        self._decision_lock=threading.Lock()

    def buttons(self, row, owner_id):
        if not isinstance(owner_id, str) or not owner_id.strip():
            raise ValueError("owner required")
        if not row["commit"]:
            return []
        result = []
        with self._decision_lock:
            self._pending = {k: v for k, v in self._pending.items() if v[0] > self._clock()}
            for action, label in _ACTIONS.items():
                fingerprint=_merge_fingerprint(row) if action=="merge" else None
                if action=="merge" and (not fingerprint or self._revalidate is None):
                    continue
                token = "d1:" + secrets.token_urlsafe(16)
                target = {k: row[k] for k in _IDENT}
                if row.get("base_commit"):
                    target["base_commit"] = row["base_commit"]
                context = {"verification_level": row.get("verification_level", "legacy_manifest"),
                           "simulated": row.get("simulated", False) is True,
                           "acceptance_plan_sha256": row.get("acceptance_plan_sha256"),
                           "receipt_inventory_id":row.get("receipt_inventory_id"),
                           "decision_fingerprint":fingerprint}
                self._pending[token] = (self._clock() + self._ttl, owner_id, target, action, context)
                result.append({"text": label, "callback_data": token})
        return result

    def redeem(self, token, *, owner_id, run_id, task_id, worktree_id, commit, base_commit=None):
        """Return an intent only after identity/TTL/target checks. No I/O."""
        with self._decision_lock:
            record = self._pending.get(token)
            if not record:
                raise ValueError("unknown or already used action")
            expires, owner, target, action, context = record
            if self._clock() >= expires:
                del self._pending[token]
                raise ValueError("expired action")
            current = dict(run_id=run_id, task_id=task_id, worktree_id=worktree_id, commit=commit)
            if base_commit is not None:
                current["base_commit"] = base_commit
            if owner_id != owner or target != current:
                raise ValueError("caller or current target mismatch")
            # Consume the whole decision batch before invoking trusted revalidation.
            self._pending = {k: v for k, v in self._pending.items() if v[1:3] != (owner, target)}
        if action=="merge":
            try:
                row=self._revalidate(dict(target)) if self._revalidate else None
                fresh=_merge_fingerprint(row) if isinstance(row,dict) else None
                if not fresh or fresh!=context["decision_fingerprint"] or self._clock()>=expires:
                    raise ValueError("stale evidence decision")
            except Exception as exc:
                raise ValueError("merge intent invalidated; fresh independent verification required") from exc
        return {**target, **context, "action": action, "authorization": "intent_only", "executed": False}


def telegram_preview(report, registry, task_id, *, owner_id):
    """Unsent Bot API message fields. Never sets chat_id, parse_mode or a token."""
    row = next((r for r in report["tasks"] if r["task_id"] == task_id), None)
    if row is None:
        raise ValueError("task not found")
    buttons = registry.buttons(row, owner_id)
    return {"text": format_digest(report) + f"\nДействия для: {task_id}.",
            "reply_markup": {"inline_keyboard": [[b] for b in buttons]}}


def mock_report(directory):
    """Make a synthetic LOCAL fixture, not proof of any real agent work.
    Caller supplies a temporary empty directory. Never overwrites a result.
    """
    root = Path(directory)
    ident = dict(run_id="example-night", task_id="copy", worktree_id="wt/copy", commit="a" * 40)
    check = {**ident, "name": "copy.unit", "outcome": "passed", "exit_code": 0}
    body = json.dumps(check).encode()
    with (root / "example-test.json").open("xb") as stream:
        stream.write(body)
    task = {**ident, "state": "completed", "required_checks": ["copy.unit"]}
    blocker = {"task_id": "billing", "worktree_id": "wt/billing", "commit": None, "state": "blocked"}
    man = {**ident, "changed_files": ["examples/copy.txt"],
           "checks": [{"name": "copy.unit", "outcome": "passed", "exit_code": 0,
                       "path": "example-test.json", "sha256": hashlib.sha256(body).hexdigest()}]}
    return build_report(ident["run_id"], [task, blocker], [man], evidence_root=root,
                        started_at="2026-01-01T00:00:00Z", ended_at="2026-01-01T00:04:30Z", simulated=True)


if __name__ == "__main__":
    with TemporaryDirectory() as scratch:
        print(json.dumps({"fixture": True, "sent": False,
                          "payload": telegram_preview(mock_report(scratch), ActionRegistry(), "copy",
                                                      owner_id="offline-owner")}, ensure_ascii=False, indent=2))
