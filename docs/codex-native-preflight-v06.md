# DAWN — installed Codex protocol contract, runtime HOLD

Independent candidate from exact DAWN v0.5.2 package manifest
`defaec5ec4990647d48b0ad4f4c505f43422ea73e546c64d1c42cad63ee32810`.
All previous package entries were checked and copied byte-for-byte.
No previous source, policy, runtime gate or released artifact is modified.

## Actual observations, 31 December 2026

**Installed CLI:** Codex 0.172.0-alpha.2, Linux x86_64, 320,253,624-byte
static PIE executable, SHA-256
`b8c20a7af7f4608bd02dea61981fa42de10e49101ae19bfa9bff1ed6bc400ec0`.
The installed CLI reported an app-server stdio transport and its standalone
`generate-json-schema` metadata command. This is an observed installation
and byte identity, not independent publisher signature or account entitlement.

The exact installed metadata command completed, exit 0, with fresh isolated
HOME/CODEX_HOME, no inherited credential environment, no stdout/stderr.
It generated 331 schema files, 4,073,238 bytes. The exact generated inventory
is in `qa/native-schema-diagnostic/GENERATED-SCHEMA.SHA256SUMS`
(SHA-256 63155fdf610721b49ad38c8874de4712c5aa999dd317cd5de4736467247bf9d3).
No app-server connection, daemon, model, user login, account lookup or network
request was asked for. Only the schema generator was invoked.

**Current cloud isolation fixture:** the unchanged strict
`dawn.runtime.readiness` ran in a fresh, disposable Git repository/worktree
with an own benign local probe. Bubblewrap 0.12.0 is installed, but actual
namespace setup was blocked before a probe child started:

`Host policy blocks sandbox network-namespace setup (NETLINK_ROUTE: Operation not permitted)`

Observed exit=1, child absent, checks empty, fixture_verified=false,
live_ready=false; original fixture and selected worktree unchanged.
The temporary test repo was cleaned. The redacted actual observation
is recorded in `qa/native-schema-diagnostic/current-cloud-isolation.json`.
It is not proof of a working sandbox. No fallback to ordinary host execution,
relaxed namespaces, more privileges, altered proxy or system settings.

The previous Mac paired test is equally insufficient for live use:
selected IPv4 guest-peer denial was observed, but no host-loopback,
external-egress, concurrent namespace, or exact-lo gate pass. It was not
repeated here. The frozen DAWN live readiness rule is unchanged.

## Why the official schema matters

The selected exact 16 protocol schemas total 757,107 bytes. Inspection
finds 110 client request methods, 87 server notification methods, and 10
server request methods. The existing offline preview handles only a narrow
subset (two turn lifecycle notifications and four native approval/input
request kinds). It previously rejected a documented top-level
`emittedAtMs` notification field and deliberately did not require the complete
native metadata shape.

The added `dawn.codex_protocol_contract` reads only the exact pinned
schema bytes and reports this compatibility inventory. The narrow
`project_selected_frame` adapts invented selected native-shaped frames
to the existing **offline** preview binding:

- Check existing exact Git worktree/HEAD/run/thread/turn binding before
  projecting; validate the generated schema bytes, required metadata keys,
  closed supported methods, and bounded strict JSON.
- Treat `emittedAtMs`/approval `startedAtMs` as optional/required
  provider-reported metadata according to the selected schema, not a trusted
  supervisor clock. Turn payloads require an items array and recognized
  item variant metadata; no model text, commands, tool output or question
  content appears in the projected event.
- Known ordinary approval/input frames only become native handoff in
  the existing dry-run ledger, never decisions. Distinct subcommand,
  stdin, managed-human (`humanCommand` or distinct approvalId), external
  environment, grant-root expansion and secret-input callbacks explicitly
  HOLD instead of being collapsed into an ordinary command request.
- Unknown request/notification, wrong scope, malformed/oversized/nonfinite
  data, unsupported native types, incorrect schema bytes or stale HEAD
  HOLD. This is selected metadata compatibility, **not full JSON Schema
  validation, actual transport parsing, protocol replay proof, or a
  functioning Codex session**.

Reproduce only the local schema compatibility report, with the exact
generated files included in this working candidate:

```sh
python -m dawn.codex_protocol_contract --schema-dir qa/native-schema-diagnostic/generated-schema
PYTHONDONTWRITEBYTECODE=1 python -m unittest discover -s tests -p test_codex_protocol_contract.py -v
```

The CLI emits a fixed offline report or HOLD; it does not launch Codex.
Unit tests use actual selected generator bytes and original invented frames
in disposable Git worktrees. No external requests.

## Production prerequisites before a real turn

1. **Prove actual current execution isolation** on the exact supported
   OS, runtime and checkout. An installed sandbox binary, configured
   network none or fixture observation alone is not enough. On this
   environment the strict cloud probe fails, and the previous Mac gate
   remains HOLD. Use a legitimately supported isolated host/VM and repeat
   the reviewed fixed evidence, never weaken a control to get PASS.
2. **Separate protected supervisor and worker.** Bind exact binary,
   workspace/HEAD, run, native turn, policy, actual OS process identity and
   independent receipt source; durable exclusive admission and old-worker
   termination/reconciliation are prerequisites. A Git worktree is not a
   security boundary.
3. **Protected native transport.** Official app-server supports local stdio
   JSON-RPC, a version-specific schema, initialize/initialized followed by
   thread/start and turn/start. Stay local and no permissive listener.
   Implement full lifecycle demultiplexing and required routine notifications
   (85 are not currently mapped), correlated responses, connection loss,
   ordering, native callbacks and restart. Unknown stays parked; don't
   silently discard or replay production side effects. Supported thread/resume
   and turn/interrupt are later exact-bound operations, not available here.
4. **Real authorization/account remains separate.** Use an official
   supported user-authorized sign-in/inference method only. A schema or
   model catalog is not entitlement. Do not read existing credentials,
   expose tokens to an untrusted worker or use blanket approval/bypass
   flags. Preserve native humanCommand checkpoints, all exact approval IDs,
   explicit user/host authorization and resource/cost constraints. A
   genuine model inference requires separate owner-approved execution and
   is not part of this work.
5. **Telegram/remote control later.** The existing independent anchor,
   authenticated control channel, replay fencing, opt-in and verified
   messages are separate real-service prerequisites. No remote action or
   account enrollment is performed in this candidate.

Primary documentation:
- [Codex App Server protocol and schema generator](https://developers.openai.com/codex/app-server/)
- [Official implementation and native approval/reconnect semantics](https://github.com/openai/codex/blob/main/codex-rs/app-server/README.md)
- [Codex as a platform](https://developers.openai.com/blog/codex-as-a-platform)
- [Official sign-in integration](https://developers.openai.com/siwc/token-sharing-open-source/codex-app-server)

**Status: actual protocol version/schema obtained and checked; live runtime
remains HOLD.** There is no real provider dispatch or user-secret access.
