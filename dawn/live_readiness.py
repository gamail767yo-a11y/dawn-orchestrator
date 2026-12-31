"""Pure, fail-closed validation of offline sandbox preflight observations.

This module does not launch, authenticate, grant permissions, read secrets,
contact a provider, alter a sandbox, or inspect a host. A successful receipt
means only that the fixed fixture observations supplied by the trusted
supervisor are consistent. It is not evidence of production isolation, not
an authorization, and not permission to run a real agent. All live readiness
is deliberately false.

Source enums preserve provenance, not authentication. They must be assigned
by the protected collector, never deserialized from an agent, provider event,
terminal text, remote command, model output, or caller-selected user content.
A future authenticated collector/admission barrier is still necessary.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from hashlib import sha256
import json
import re


class Backend(Enum):
    LINUX_BUBBLEWRAP = "linux-bubblewrap"
    MAC_DOCKER = "macos-docker-desktop"


class Phase(Enum):
    CONFIG = "config"
    PROBE = "probe"
    CLEANUP = "cleanup"


class Source(Enum):
    SUPERVISOR = "supervisor-observation"
    FIXED_LOCAL_PROBE = "fixed-local-probe"
    PROVIDER = "provider-reported"
    SYNTHETIC = "synthetic"
    UNKNOWN = "unknown"


class Status(Enum):
    BLOCKED = "blocked"
    FIXTURE_ONLY = "fixture-verified-only"


_SHA = re.compile(r"[0-9a-f]{64}\Z")
_OID = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,95}\Z")
_MAX_AGE_MS = 60_000
_MAX_OBSERVATIONS = 3
_PROFILE = "dawn.preflight.offline.v1"

_COMMON_CONFIG = frozenset({
    "exact_runtime_binary", "exact_fixture_binary", "exact_checkout", "pinned_head",
    "protected_supervisor", "no_host_secret_mounts", "no_provider_credentials",
    "no_external_transport", "bounded_time", "bounded_output",
})
_CONFIG = {
    Backend.LINUX_BUBBLEWRAP: _COMMON_CONFIG | frozenset({
        "required_user_namespace", "required_mount_namespace", "required_network_namespace",
        "required_pid_namespace", "required_ipc_namespace", "required_uts_namespace",
        "nested_userns_disabled", "readonly_runtime", "private_fixture_mount", "cap_drop_all",
    }),
    Backend.MAC_DOCKER: _COMMON_CONFIG | frozenset({
        "exact_local_image", "fixed_entrypoint", "nonroot", "network_none", "readonly_rootfs",
        "cap_drop_all", "no_new_privileges", "not_privileged", "no_mounts_or_devices",
        "private_pid_ipc", "memory_limit", "cpu_limit", "pids_limit", "pull_never",
        "no_published_ports", "daemon_socket_not_mounted",
    }),
}
_COMMON_PROBE = frozenset({
    "no_effective_capabilities", "no_new_privileges", "readonly_mount_observed",
    "outside_read_denied", "outside_write_denied", "host_loopback_denied",
    "no_non_loopback_routes", "clean_environment", "exact_fixture_output",
})
_PROBE = {
    Backend.LINUX_BUBBLEWRAP: _COMMON_PROBE | frozenset({
        "distinct_user_ns", "distinct_mount_ns", "distinct_network_ns",
        "distinct_pid_ns", "distinct_ipc_ns", "distinct_uts_ns",
        "fixture_write_observed",
    }),
    Backend.MAC_DOCKER: _COMMON_PROBE | frozenset({
        "nonroot_uid_gid", "no_permitted_capabilities", "no_bounding_capabilities",
        "root_write_denied", "guest_network_identity_observed",
    }),
}
_CLEANUP = frozenset({"fixture_exited", "cleanup_confirmed", "no_unknown_attempt"})
_SOURCE = {Phase.CONFIG: Source.SUPERVISOR, Phase.PROBE: Source.FIXED_LOCAL_PROBE,
           Phase.CLEANUP: Source.SUPERVISOR}


@dataclass(frozen=True)
class Binding:
    """Trusted launch-plan identity; hashes, IDs and platform only, no secrets.

    The checkout seal is a canonical hash of the actual original filesystem
    identity, not a path claim. The plan includes exact runtime/fixture bytes,
    sandbox argv/mount/resource policy and, for Docker only, the immutable
    image content ID. The supervisor must observe them independently.
    """
    backend: Backend
    host_arch: str
    run_id: str
    task_id: str
    supervisor_epoch: str
    probe_nonce: str
    checkout_sha256: str
    head: str
    policy_sha256: str
    runtime_sha256: str
    fixture_sha256: str
    image_sha256: str | None = None


@dataclass(frozen=True)
class Observation:
    """A supervisor-side observation in one ordered fixture attempt.

    Timestamps are supervisor monotonic milliseconds in the epoch in Binding.
    The exact expected checks are explicit, no free-text reasons are accepted.
    Interfaces must be the actual complete enumeration for the probe only.
    Missing enumeration or a count-only report cannot prove loopback isolation.
    """
    phase: Phase
    source: Source
    binding_sha256: str
    seq: int
    observed_ms: int
    checks: tuple[tuple[str, bool], ...]
    interfaces: tuple[str, ...] | None = None
    interface_count: int | None = None
    exit_code: int | None = None


@dataclass(frozen=True)
class ReadinessReport:
    status: Status
    binding_sha256: str | None
    fixture_verified: bool
    reasons: tuple[str, ...]
    observed_interface_count: int | None = None
    # Constructor cannot set a live-ready result. Only a future independently
    # reviewed real admission/transport implementation can create that type.
    live_ready: bool = field(init=False, default=False)
    authorization: bool = field(init=False, default=False)


def _matches(pattern, value):
    return type(value) is str and pattern.fullmatch(value) is not None


def _canonical(value) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=True, allow_nan=False).encode("ascii")


def binding_fingerprint(binding: Binding) -> str:
    """Bind a probe to a complete exact fixture context, not just a backend."""
    if (type(binding) is not Binding or type(binding.backend) is not Backend
            or type(binding.host_arch) is not str):
        raise ValueError("unsupported or malformed readiness binding")
    if not all(_matches(_ID, value) for value in
               (binding.run_id, binding.task_id, binding.supervisor_epoch, binding.probe_nonce)):
        raise ValueError("invalid opaque fixture identity")
    if not _matches(_OID, binding.head) or not all(_matches(_SHA, value) for value in
        (binding.checkout_sha256, binding.policy_sha256, binding.runtime_sha256, binding.fixture_sha256)):
        raise ValueError("missing exact content identity")
    if binding.backend is Backend.MAC_DOCKER:
        if binding.host_arch != "arm64" or not _matches(_SHA, binding.image_sha256):
            raise ValueError("Docker Desktop fixture requires pinned local arm64 image identity")
    elif binding.host_arch != "x86_64" or binding.image_sha256 is not None:
        # Existing Linux fixture implementation is intentionally x86_64 only.
        raise ValueError("Unsupported Linux fixture layout")
    return sha256(_canonical({
        "profile": _PROFILE, "backend": binding.backend.value, "host_arch": binding.host_arch,
        "run": binding.run_id, "task": binding.task_id, "epoch": binding.supervisor_epoch,
        "nonce": binding.probe_nonce, "checkout": binding.checkout_sha256, "head": binding.head,
        "policy": binding.policy_sha256, "runtime": binding.runtime_sha256,
        "fixture": binding.fixture_sha256, "image": binding.image_sha256,
    })).hexdigest()


def required_checks(backend: Backend, phase: Phase) -> tuple[str, ...]:
    """Public fixed checklist for the trusted collector."""
    if type(backend) is not Backend or type(phase) is not Phase:
        raise ValueError("unsupported fixture backend or phase")
    return tuple(sorted(_CONFIG[backend] if phase is Phase.CONFIG else
                        _PROBE[backend] if phase is Phase.PROBE else _CLEANUP))


def _record_checks(row: Observation, expected: frozenset[str]) -> list[str]:
    if type(row.checks) is not tuple or len(row.checks) != len(expected):
        return ["checklist_incomplete_or_unexpected"]
    values = {}
    for pair in row.checks:
        if type(pair) is not tuple or len(pair) != 2:
            return ["checklist_malformed"]
        name, value = pair
        if type(name) is not str or name not in expected or name in values or type(value) is not bool:
            return ["checklist_malformed"]
        values[name] = value
    if set(values) != expected:
        return ["checklist_incomplete_or_unexpected"]
    return ["failed_check:" + name for name in sorted(values) if not values[name]]


def evaluate(binding: Binding, observations: tuple[Observation, ...], *,
             now_ms: int) -> ReadinessReport:
    """Pure report validation. No host access, no action, no provider launch.

    Exactly CONFIG -> PROBE -> CLEANUP is required, all from the proper
    typed local source, on one binding, with contiguous sequence numbers and
    fresh monotonic observation times. The caller must actually protect and
    authenticate those source records; this validator is not an actor.
    """
    try:
        key = binding_fingerprint(binding)
    except (ValueError, TypeError):
        return ReadinessReport(Status.BLOCKED, None, False, ("invalid_binding",))
    if type(now_ms) is not int or not 0 <= now_ms < 2**63:
        return ReadinessReport(Status.BLOCKED, key, False, ("invalid_supervisor_clock",))
    if (type(observations) is not tuple or not 1 <= len(observations) <= _MAX_OBSERVATIONS
            or any(type(row) is not Observation for row in observations)):
        return ReadinessReport(Status.BLOCKED, key, False, ("invalid_observation_sequence",))
    reasons = []
    count = None
    phases = (Phase.CONFIG, Phase.PROBE, Phase.CLEANUP)
    prev_ms = None
    if len(observations) != _MAX_OBSERVATIONS:
        reasons.append("fixture_lifecycle_incomplete")
    for index, row in enumerate(observations):
        phase = phases[index]
        if row.phase is not phase or row.source is not _SOURCE[phase]:
            reasons.append("wrong_phase_or_source")
            continue
        if type(row.binding_sha256) is not str or row.binding_sha256 != key:
            reasons.append("foreign_or_stale_binding")
            continue
        if type(row.seq) is not int or row.seq != index + 1:
            reasons.append("noncontiguous_or_replayed_sequence")
            continue
        if (type(row.observed_ms) is not int or not 0 <= row.observed_ms <= now_ms
                or now_ms - row.observed_ms > _MAX_AGE_MS
                or (prev_ms is not None and row.observed_ms < prev_ms)):
            reasons.append("stale_or_unordered_observation")
            continue
        prev_ms = row.observed_ms
        reasons.extend(_record_checks(row, frozenset(required_checks(binding.backend, phase))))
        if phase is Phase.PROBE:
            if type(row.interface_count) is int and 0 <= row.interface_count <= 65536:
                count = row.interface_count
            if (type(row.interfaces) is not tuple or len(row.interfaces) != 1
                    or type(row.interfaces[0]) is not str or row.interfaces != ("lo",)
                    or count != 1):
                reasons.append("network_interface_isolation_unverified")
            if type(row.exit_code) is not int or row.exit_code != 0:
                reasons.append("fixture_exit_not_successful")
        elif any(value is not None for value in (row.interfaces, row.interface_count, row.exit_code)):
            reasons.append("unexpected_nonprobe_fields")
    if reasons:
        return ReadinessReport(Status.BLOCKED, key, False, tuple(dict.fromkeys(reasons)), count)
    # This is intentionally NOT Ready. A consistent fixed offline fixture
    # cannot attest provider connectivity, future worker code or credentials,
    # authenticated controls, resource containment of arbitrary code, or
    # the admission boundary at the eventual side effect.
    return ReadinessReport(Status.FIXTURE_ONLY, key, True,
                           ("live_adapter_not_implemented",), count)
