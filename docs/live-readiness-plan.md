# Next DAWN runtime gate — independent candidate, not a live adapter

Baseline: frozen v0.4 source-manifest verified unchanged before this slice.
This candidate contains a pure readiness-report validator and inert unit tests;
it does not modify the existing project/runtime. No new host or container
probe was run for this candidate. The Mac was not accessed.

## Evidence on 31 December 2026

- Cloud Linux: Bubblewrap 0.12.0 installed; fixed probe could not create
  the required network namespace because NETLINK_ROUTE was denied. No
  sandbox fixture succeeded there.
- macOS 26.4.1 arm64: independent Seatbelt profile application failed before
  the no-op could execute (exit 71, operation not permitted). No workaround
  or settings changes.
- Docker Desktop daemon 29.9.2 became reachable through narrowly approved
  local Unix metadata calls. Registry downloads returned unexpected
  HTML media type; neither downloaded tag was accepted as a valid image.
- A local Go 1.27.2 stdlib-only Linux/arm64 executable was cross-compiled
  offline, placed in a scratch image, and run in a fixture with no
  host mounts. All 13 observed pre-start config checks passed.
  The probe confirmed UID/GID 65534, read-only root mount, EROFS on
  the controlled write, zero effective/permitted/bounding capabilities,
  and NoNewPrivs=1. **Network observation contradicted configuration:**
  the probe enumerated ten interfaces despite NetworkMode=none, returned
  nonzero, and did not establish loopback-only isolation. This is an
  observed failed check, not proof of an actual external egress leak.
  Fixture containers, own image tags and private QA directory were removed.
- Official Docker documentation says the none driver creates only loopback;
  the observed count of ten is sufficient to keep readiness blocked.
  No registry/proxy/system setting change or further host experiment is part
  of this candidate.

## Source of requirements

- [Docker none network driver](https://docs.docker.com/engine/network/drivers/none/)
  — expected interface set is precisely loopback, not an arbitrary
  list or a claimed network mode.
- [Docker run reference](https://docs.docker.com/reference/cli/docker/container/run/)
  — controls for user, read-only filesystem, capabilities, privileged
  mode, network and resources. Those configured values alone are not
  runtime evidence.
- [Docker resource constraints](https://docs.docker.com/engine/containers/resource_constraints/)
  — memory and CPU controls must be explicit and verified; defaults do
  not impose useful application-specific limits.
- [Docker Desktop networking](https://docs.docker.com/desktop/features/networking/)
  — Mac containers execute in a Linux VM; do not conflate native Darwin
  interfaces/loopback with the container's Linux network namespace.
- [Protect Docker daemon socket](https://docs.docker.com/engine/security/protect-access/)
  — daemon control is a high-authority boundary. Never pass the socket,
  a daemon credential, remote Docker endpoint, or equivalent capability
  into worker execution.
- [Bubblewrap security model](https://github.com/containers/bubblewrap/blob/main/SECURITY.md)
  and [Bubblewrap option reference](https://github.com/containers/bubblewrap/blob/main/bwrap.xml)
  — Bubblewrap is a mechanism for a policy constructed by its caller,
  not a complete security policy. No relaxed failure handling or fallback.
- [Codex app-server protocol](https://github.com/openai/codex/blob/main/codex-rs/app-server/README.md)
  — use supported structured lifecycle and native authorization inputs;
  never infer permission from terminal output or substitute global
  consent for the provider's actual approval request.

## Implementation slice

`dawn.live_readiness` evaluates only typed, metadata-only observations.
It never runs a subprocess, accesses a host, requests approval, sends network
traffic, or changes state in DecisionStore/ProviderStore. Required lifecycle:

1. CONFIG, source SUPERVISOR, sequence 1.
2. PROBE, source FIXED_LOCAL_PROBE, sequence 2.
3. CLEANUP, source SUPERVISOR, sequence 3.

All observations are bound to one exact fingerprint of task/run, supervisor
epoch, unique probe nonce, checkout seal, full Git HEAD, sandbox policy,
runtime executable, fixed probe and immutable local image where applicable.
The supervisor's monotonic clock provides a short freshness window. Unknown
sources, synthetic events, provider events, missing facts, duplicates, schema
changes, stale identities and inconsistent checks fail closed. The probe must
record the complete interface enumeration as exactly ("lo",) with count 1,
not merely NetworkMode=none or a success message. Route/mount/capability/
process facts must come from the fixed probe and protected collector.

A successful evaluation yields FIXTURE_ONLY and explicitly
`live_ready=False, authorization=False`. There is no READY value, permit or
live process API. The positive unit-test examples are inert constructed
records that exercise the validator, not new physical sandbox evidence.
Typed source enum values do not authenticate a caller or attest a kernel.
The production collector and durable authority store are still separate
unimplemented components.

## Concrete production path — in order

**P0: trusted collector and exact admission.** Extend the supervisor so it
derives all records from sources it owns, not from user-supplied JSON or agent
claims. Pin trusted absolute executable bytes, runtime version and policy
argv/config, actual Git worktree identity and exact HEAD before launching.
Use a fresh nonce in a protected durable attempt ledger; independently
observe the process/VM/container identity, recheck after collection, reject
stale evidence and replay, and hold one admission boundary through dispatch.
A fixture success remains nontransferable between backends, containers,
HEADs, profiles, epochs, runtime versions or agent executables.

**P0: OS-specific fixed collector, no provider.**

- Linux: extend the existing strict x86-64 Bubblewrap fixture by recording
  the complete interface list, route absence, distinct observed
  user/mount/network/PID/IPC/UTS identity, exact read-only mounts, generated
  outside-canary read/write denial, and controlled host-loopback denial.
  Preserve the no-new-privileges, zero-capability, bounded output/time
  and no fallback policy. Unsupported architecture stays blocked.
- macOS: the alternative Docker Desktop path is allowed only if an already
  authorized supervisor has access to the trusted local daemon. Validate
  exact immutable local image ID and architecture, create with network none,
  no published ports, no host bind/device/socket, no privileged mode,
  fixed entrypoint, non-root, read-only root, capabilities dropped,
  no-new-privileges and explicit hard resource limits. Inspect all actual
  HostConfig/Config/Mounts before start. The fixture independently observes
  its Linux UID/GID/root mount, controlled write denial, capability sets,
  process identity, complete interfaces, routes, and controlled outside
  canaries where the supported backend makes these attestable.
  Do not claim Mac-host loopback isolation from a guest loopback observation;
  the trusted comparable Linux-network observation must come from the same
  VM boundary. If the approved backend cannot furnish that observation,
  remain blocked. Never add privileges, host networking, socket mounts,
  or alter proxy/daemon/system settings merely to obtain a passing probe.
  Today's anomalous interface count is a blocking case, not permission to
  tweak the profile or perform external probes. Further Mac/VM diagnostic
  work requires a separate approved task and only controlled local fixtures.

**P0: lifetime and failure reconciliation.** Persist exact fixture/process
identity and supervisor epoch, not just PID or mutable container name.
Receive lifecycle events from supervisor OS handles, sandbox fixtures,
provider transport and synthetic test harnesses through distinct typed
sources. Provider-reported completion is not an OS termination observation,
test evidence, or authority to consume a grant. On gaps, uncertainty,
permission failure, disconnect, stale HEAD or mismatched source, park,
reconcile preserved durable state and never replay unknown side effects.
A later attempt requires independently observed termination, fresh context,
new run/turn IDs, and a fresh admission check. Use only supported process
handles/immutable container IDs for future controlled cancellation, never
kill a stale numeric PID. Independent tasks can continue only through the
existing admission barrier and their own verified scopes.

**P0: separate real model transport, later.** Offline isolation cannot prove
safe access to a remote inference provider. Do not open sandbox network or
expose an account token because the fixed fixture passed. A future authorized
provider-specific transport should use official documented interfaces and
a separately reviewed authenticated, least-privileged broker outside
untrusted worker execution when supported. Credentials remain exclusively
in protected authorized credential handling; native approvals stay with
the exact provider request. Do not invent a broker protocol, use another
provider, override permissions or scrape credentials to bypass missing
support. If an official workflow cannot preserve this separation, remain
unavailable.

**P1: production release gates.** Require independent code review and
actual controlled host tests on every supported OS/profile; negative tests
for extra interfaces, route leakage, stale identity, unresolved worker,
malformed transport, content mismatch and unexpected permissions. Add
resource-exhaustion tests with bounded disposable workloads, properly
enforced cleanup, genuine provider fixtures under explicit user authority,
predeclared acceptance criteria and independent verification. Only after
all are independently demonstrated should a separate live-admission module
be considered. The fixed fixture report is not that gate.

No live execution, external provider negotiation, billing, credential
handling or security-policy changes are implemented in this candidate.
