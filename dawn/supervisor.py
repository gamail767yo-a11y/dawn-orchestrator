"""Deterministic offline recovery of a provider-to-queue commit boundary.

The trusted local supervisor can call reconcile_offline_native_approval on
each known binding after reconnect. It reads the *persisted* provider state,
not the latest transport action: the original approval may have committed
before a scheduler crash and a replay returns no_action. A scoped run/sequence
digest makes the follow-up park idempotent. No provider call, worker process,
permission reply, automatic dispatch, grant, or inference is performed.
Active provider checks never establish external worker termination.
"""
from dataclasses import dataclass
from hashlib import sha256
import json

from .decisions import DecisionStore
from .provider import Binding, ProviderError, ProviderStore


@dataclass(frozen=True)
class Reconciliation:
    outcome: str
    changed: bool
    question_id: str | None = None


def _key(binding: Binding, seq: int, category: str) -> str:
    identity = [binding.provider, binding.run_id, binding.worktree.task_id,
                binding.thread_id, binding.turn_id, seq, category]
    return sha256(json.dumps(identity, separators=(",", ":")).encode()).hexdigest()


def reconcile_offline_native_approval(
    queue: DecisionStore, providers: ProviderStore, binding: Binding
) -> Reconciliation:
    """Inspect exact durable binding, and park the matching task if needed.

    A binding must be supervisor-issued. On unavailable/stale identity, record
    an ambiguity blocker only on its matching task and active/parked run; do
    not infer approval from a foreign or stale provider event. No provider
    terminal state completes the task; success still needs independent proof.
    """
    if not isinstance(binding, Binding) or binding.provider not in {"fixture", "codex-app-server-preview"}:
        raise ValueError("offline binding required")
    task_id, run_id = binding.worktree.task_id, binding.run_id
    matches = [t for t in queue.list_tasks() if t.id == task_id]
    if len(matches) != 1 or matches[0].worktree != str(binding.worktree.path):
        raise ValueError("scheduler task/checkout does not match provider binding")
    try:
        state = providers.state_for(binding)
    except ProviderError:
        # A lost/changed exact binding is not a successful native decision;
        # require an operator to inspect. park's run check prevents a stale
        # binding mutating a newer run.
        key = _key(binding, 0, "binding-review")
        question = "identity-" + key
        changed = queue.park(task_id, run_id, question, "ambiguous_scope",
                             "identity-" + key, "park-" + key)
        return Reconciliation("identity_review", changed, question)
    if not state.dry_run:
        raise ValueError("offline reconciliation cannot handle live state")
    if not state.requires_native_review:
        return Reconciliation("no_native_block", False)
    if state.status != "awaiting_native_review" or not state.approval:
        raise ValueError("inconsistent native review metadata")
    key = _key(binding, state.last_seq, state.approval)
    question = "provider-" + key
    changed = queue.park(task_id, run_id, question, "provider_approval",
                         "native-" + key, "park-" + key)
    return Reconciliation("native_review", changed, question)


@dataclass(frozen=True)
class LocalAdmissionPreview:
    eligible_for_local_review: bool
    reason: str
    # Even a positive preview is not permission or a dispatch capability.
    authorized: bool = False
    executed: bool = False
    offline: bool = True


def preview_local_admission(
    queue: DecisionStore, providers: ProviderStore, binding: Binding
) -> LocalAdmissionPreview:
    """Check whether an offline provider-backed local review is even eligible.

    Require this conservative preview before asking for/consuming a Dawn-local
    grant in a provider-backed simulation. A provider approval committed just
    before the queue park is enough to deny here, even while the queue still
    calls the attempt running. State is observed, never updated.

    Queue's active-run lock serializes this read against scheduler mutations,
    but ProviderStore is another DB and can receive an event later. This is
    deliberately a snapshot, NOT an atomic cross-DB admission or permission.
    Live execution must remain unavailable until a trusted supervisor can
    serialize provider ingress, native gating, grant consumption and actual
    dispatch with evidence that stale workers cannot act. The preview has no
    live authorization or execution path.
    """
    if not isinstance(binding, Binding) or binding.provider not in {"fixture", "codex-app-server-preview"}:
        return LocalAdmissionPreview(False, "offline_binding_required")
    try:
        with queue.active_run(binding.worktree.task_id, binding.run_id, str(binding.worktree.path)):
            try:
                state = providers.state_for(binding)
            except ProviderError:
                return LocalAdmissionPreview(False, "provider_identity_unavailable")
            if not state.dry_run:
                return LocalAdmissionPreview(False, "offline_state_required")
            if state.requires_native_review or state.status != "running":
                return LocalAdmissionPreview(False, "provider_not_running")
            return LocalAdmissionPreview(True, "offline_review_candidate_only")
    except ValueError:
        return LocalAdmissionPreview(False, "scheduler_not_running_or_identity_changed")
