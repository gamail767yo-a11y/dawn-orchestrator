"""Read-only dependency and morning-review diagnostics for a durable queue.

This deterministic preview consumes trusted scheduler Task/Question snapshots.
It never claims, requeues, approves, stops, deletes, changes priorities, or
starts workers. A history with malformed references/cycles is rejected rather
than inventing readiness. Open questions are grouped by task and ranked by how
many unique pending tasks also wait on that blocked root. Such a count is NOT
a promise that one answer unblocks all those tasks: they may have other roots
and a stopped-worker witness may still be needed.

The optional review capacity is an advisory threshold, not an authorization
rule. Independent ready tasks remain visible even when other tasks are blocked.
The caller must supply a consistent snapshot; this module does not atomically
read mutable stores or verify current Git/provider identity. Limits constrain
materialization, edge traversal and cumulative frontier work; oversized input
fails closed, and no latency guarantee is claimed.
 
Pending tasks report unresolved frontier ancestors. An already-blocked legacy
task may itself depend on unresolved tasks; preserve both the blocked task
and its unresolved ancestors in downstream explanations. Failed tasks are
terminal boundaries. A count is pending tasks also waiting, not guaranteed
newly runnable tasks after one decision.
"""
from __future__ import annotations

from collections import deque
from collections.abc import Iterable
from dataclasses import dataclass
from itertools import islice

from .core import STATES, Task, _ID
from .decisions import Question, QUESTION_KINDS

_MAX_TASKS = 1000
_MAX_QUESTIONS = 10_000
_MAX_EDGES = 10_000
_MAX_FRONTIER_ENTRIES = 10_000
_MAX_FRONTIER_WORK = 50_000


class QueueInspectionLimit(ValueError):
    """Valid input can exceed the optional diagnostic computation budget."""


def _id(value):
    return isinstance(value, str) and _ID.fullmatch(value) is not None


def _bounded(iterable, limit):
    try:
        rows = tuple(islice(iterable, limit + 1))
    except TypeError as exc:
        raise ValueError("invalid diagnostic snapshot iterable") from exc
    if len(rows) > limit:
        raise QueueInspectionLimit("diagnostic snapshot exceeds supported size")
    return rows


@dataclass(frozen=True)
class Blocker:
    task_id: str
    state: str


@dataclass(frozen=True)
class TaskInsight:
    task_id: str
    state: str
    explanation: str
    dependencies_waiting: tuple[str, ...]
    frontier: tuple[Blocker, ...]


@dataclass(frozen=True)
class ReviewItem:
    task_id: str
    question_id: str
    kind: str
    pending_tasks_also_waiting: int


@dataclass(frozen=True)
class QueueInsight:
    tasks: tuple[TaskInsight, ...]
    ready_task_ids: tuple[str, ...]
    review_preview: tuple[ReviewItem, ...]
    open_questions: int
    hidden_questions: int
    pending_dependency_count: int
    pending_waiting_on_blocked_count: int
    blocked_without_open_question_count: int
    review_capacity_reached: bool
    queue_state: str


def inspect_queue(tasks: Iterable[Task], questions: Iterable[Question], *,
                  review_preview_limit: int = 10,
                  review_capacity: int | None = None) -> QueueInsight:
    """Return a bounded review preview and reasons for each task's queue state.

    Limit controls display only. Capacity, if explicitly supplied, advises a
    supervisor to pace additional review-producing work. No state is written
    and no claim/approval capability can be derived from this return value.
    The task ordering is the supervisor's insertion order.
    """
    if type(review_preview_limit) is not int or not 1 <= review_preview_limit <= 100:
        raise ValueError("review preview limit must be 1–100")
    if review_capacity is not None and (type(review_capacity) is not int or review_capacity < 1):
        raise ValueError("review capacity must be a positive integer")
    rows = _bounded(tasks, _MAX_TASKS)
    returned_questions = _bounded(questions, _MAX_QUESTIONS)
    index = {}
    for row in rows:
        if (not isinstance(row, Task) or not _id(row.id)
                or not isinstance(row.status,str) or row.status not in STATES or row.id in index):
            raise ValueError("duplicate or invalid task snapshot")
        index[row.id] = row
    order = {t.id: n for n, t in enumerate(rows)}
    children = {tid: [] for tid in index}
    indegree = {}
    edges = 0
    for row in rows:
        if not isinstance(row.dependencies, tuple):
            raise ValueError("invalid dependency collection")
        edges += len(row.dependencies)
        if edges > _MAX_EDGES:
            raise QueueInspectionLimit("diagnostic dependency edge budget exceeded")
        if (any(not _id(d) or d not in index for d in row.dependencies)
                or len(set(row.dependencies)) != len(row.dependencies)):
            raise ValueError("duplicate or unknown dependency in snapshot")
        indegree[row.id] = len(row.dependencies)
        for dep in row.dependencies:
            children[dep].append(row.id)
        if row.status in {"running", "succeeded"} and any(
            index[d].status != "succeeded" for d in row.dependencies
        ):
            raise ValueError("active or completed task has unsatisfied dependency")

    open_by_task = {tid: [] for tid in index}
    question_ids = set()
    for question in returned_questions:
        if (not isinstance(question, Question) or not _id(question.question_id)
                or question.question_id in question_ids or not _id(question.task_id)
                or not _id(question.run_id) or not _id(question.question_ref)
                or (question.answer_ref is not None and not _id(question.answer_ref))
                or question.task_id not in index or not isinstance(question.kind,str)
                or question.kind not in QUESTION_KINDS | {"recovery"}
                or not isinstance(question.state,str) or question.state not in {"open", "resolved"}):
            raise ValueError("duplicate or invalid question snapshot")
        question_ids.add(question.question_id)
        if question.state == "open":
            if question.choice is not None or question.answer_ref is not None:
                raise ValueError("open question cannot carry a resolved decision")
            if index[question.task_id].status != "blocked":
                raise ValueError("open question does not belong to a blocked task")
            open_by_task[question.task_id].append(question)
        else:
            valid = ({"skip"} if question.kind == "provider_approval" else
                     {"reconciled"} if question.kind == "recovery" else
                     {"answered", "skip"})
            if (not isinstance(question.choice,str) or question.choice not in valid
                    or not _id(question.answer_ref)):
                raise ValueError("resolved question lacks a valid matching decision")

    # Topological pass: preserve unresolved roots, including upstream causes
    # behind a separately blocked legacy task. Deduplicate shared ancestors in
    # diamond graphs. Bound both total recorded entries and merge work: a
    # highly overlapping graph could otherwise perform many large set unions.
    queue = deque(t.id for t in rows if indegree[t.id] == 0)
    frontier = {}
    insights = {}
    ready = set()
    affected = {tid: set() for tid in index}
    pending_dependency_count = 0
    pending_waiting_on_blocked = 0
    blocked_without_question = 0
    frontier_entries = 0
    frontier_work = 0

    def merge_roots(roots, dep):
        nonlocal frontier_work
        source = frontier[dep]
        frontier_work += len(source)
        if frontier_work > _MAX_FRONTIER_WORK:
            raise QueueInspectionLimit("diagnostic frontier work budget exceeded")
        roots.update(source)

    while queue:
        tid = queue.popleft()
        row = index[tid]
        unmet = tuple(d for d in row.dependencies if index[d].status != "succeeded")
        roots = {}
        if row.status == "pending":
            if not unmet:
                ready.add(tid)
                roots[tid] = "ready"
                explanation = "ready"
            else:
                pending_dependency_count += 1
                for dep in unmet:
                    merge_roots(roots, dep)
                root_states = set(roots.values())
                if "failed" in root_states:
                    explanation = "dependency_failed"
                elif "blocked" in root_states:
                    explanation = "dependency_blocked"
                else:
                    explanation = "dependency_wait"
                blocked_roots = [r for r, st in roots.items() if st == "blocked"]
                if blocked_roots:
                    pending_waiting_on_blocked += 1
                    for root in blocked_roots:
                        affected[root].add(tid)
        elif row.status == "blocked":
            roots[tid] = "blocked"
            for dep in unmet:
                merge_roots(roots, dep)
            if open_by_task[tid]:
                explanation = "awaiting_review"
            else:
                # Questions may be resolved while independent stopped-worker
                # reconciliation, explicit resume, or another review is absent.
                explanation = "blocked_requires_reconciliation"
                blocked_without_question += 1
        elif row.status in {"running", "failed"}:
            roots[tid] = row.status
            explanation = row.status
        else:
            explanation = "historical_success"
        frontier_entries += len(roots)
        if frontier_entries > _MAX_FRONTIER_ENTRIES:
            raise QueueInspectionLimit("diagnostic frontier entry budget exceeded")
        frontier[tid] = roots
        insights[tid] = TaskInsight(
            tid, row.status, explanation, unmet,
            tuple(Blocker(root,roots[root]) for root in sorted(roots,key=order.__getitem__))
            if row.status in {"pending", "blocked"} and unmet else ()
        )
        for child in children[tid]:
            indegree[child] -= 1
            if indegree[child] == 0:
                queue.append(child)
    if len(insights) != len(rows):
        raise ValueError("cyclic dependencies cannot be explained safely")

    reviews = []
    prioritized = sorted(
        (tid for tid in open_by_task if open_by_task[tid]),
        key=lambda tid: (-len(affected[tid]), order[tid]))
    for tid in prioritized:
        for question in open_by_task[tid]:
            reviews.append(ReviewItem(tid,question.question_id,question.kind,len(affected[tid])))
    if ready:
        queue_state = "ready"
    elif any(t.status == "running" for t in rows):
        queue_state = "in_progress"
    elif any(t.status in {"pending","blocked"} for t in rows):
        queue_state = "attention"
    elif rows:
        queue_state = "settled"
    else:
        queue_state = "empty"
    return QueueInsight(
        tuple(insights[t.id] for t in rows),
        tuple(t.id for t in rows if t.id in ready),
        tuple(reviews[:review_preview_limit]),
        len(reviews), max(0,len(reviews)-review_preview_limit),
        pending_dependency_count,pending_waiting_on_blocked,blocked_without_question,
        review_capacity is not None and len(reviews)>=review_capacity,
        queue_state,
    )
