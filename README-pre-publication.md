# Dawn Orchestrator (working title)

Local-first control plane for overnight coding-agent shifts. The goal is verified useful work, not an unattended agent with unlimited authority.

## Product promise

- Give a shift a queue of tasks, dependencies, acceptance checks and explicit scope.
- Let ready independent work proceed while one task awaits a human decision.
- Keep durable task and checkpoint metadata, detect repeated no-progress actions, and account for usage without inventing price data.
- Separate worktrees for each task. Worktrees prevent accidental branch collisions; a future real execution adapter must also enforce OS/container isolation.
- Bind acceptance evidence to the actual checkout and commit. A short video is a demonstration, not a replacement for tests.
- Morning digest: completed/blocked/failed tasks, files, elapsed time, actual or unknown usage, and review controls. Telegram/mobile and voice are future authenticated adapters, not connected in the prototype.

## Prototype scope

This is an original local prototype, not a fork of Orca or any other repository. It uses deterministic synthetic workers. It cannot control Codex or Claude, bypass provider approvals, execute arbitrary agent-supplied terminal commands, merge, push, delete, or send Telegram messages. Policy decisions are structured and fail closed. Terminal output is untrusted data, never an authority. Unknown or risky operations are not executed. The demo works only against newly created disposable fixtures.

## Verification

    python -m unittest discover -s tests -v

Use Python 3.12. No external credentials or dependencies are required by the initial module tests.

## Roadmap

A. Durable offline baseline and adversarial unit/integration tests.
B. Supported agent adapters with structured actions, sandboxed execution and authenticated human approvals; stop and resume with evidence.
C. Real local Playwright browser checks, screenshots and 15-second video tied to a commit. Do not mark work complete on a model's claim alone.
D. Authenticated mobile dashboard, opt-in Telegram digest, voice commands that cannot replace required human confirmation.
E. Measured overnight benchmark: accepted tasks / 8h, unproductive wait time, cost per verified task, blocked actions, false-positive loop detections, deterministic recovery. Compare against original tools before claims of superiority.

See docs/market-evidence.md for public demand evidence and competitors.

## Run the integrated offline demo

    python -m dawn.demo --output ./new-demo-run

Use a directory that does not exist. The fixture creates five synthetic tasks,
actual isolated local Git checkouts and fixed acceptance checks. It generates a
JSON report, a mobile-friendly standalone `morning.html` page, a text digest and
an explicitly **unsent** Telegram preview. It does not use a real coding agent,
real project, external APIs or paid usage. Cost is unknown rather than invented.

## Current development slice: evidence-first night shift

The next original implementation layer is based on public issue reports,
technical documentation and qualitative community feedback. See
[research matrix](docs/research-matrix.md) for the evidence, counterexamples
and measurable acceptance objectives.

- `dawn.decisions`: durable run IDs, parked questions, explicit stopped-worker
  reconciliation and checkpoint references.
- `dawn.grants`: one-use, owner-signed local review receipts, expiry and
  revocation. Provider-native permissions are separate; no automatic approval.
- `dawn.provider`, `dawn.workspace`: pinned Git checkout identity and
  replay-protected structured event intake. Native app-server events are
  parsed in offline preview only; no live provider connection.
- `dawn.watchdog`, `dawn.budget`: durable progress and usage, exact shared
  reservations, repeated/stale work, and compaction diagnostics.
- `dawn.acceptance`, `dawn.evidence`: acceptance declared before work, exact
  Git content, receipts with hashes; synthetic and unverified records cannot
  authorize merging. No fabricated video.
- `dawn.control`, `dawn.dashboard`: deterministic morning summary and
  mobile-control previews. These do not authenticate Telegram, send messages,
  approve providers, merge, stop processes, or roll back real work.

After running the offline demo, view a local deterministic status preview:

    python -m dawn.control ./new-demo-run/report.json /status --owner-id 123 --sender-id 123

The IDs are fixture metadata, not authentication. Real host isolation,
credentials and opt-in Telegram association, actual browser acceptance
recording, and a controlled live overnight benchmark remain required before
using this with unattended real code.

## Run an original DAWN shift (offline fixture, v0.2 development slice)

    python -m dawn.shift init ./my-first-shift
    python -m dawn.shift step ./my-first-shift --event-id first
    python -m dawn.shift step ./my-first-shift --event-id second
    python -m dawn.shift status ./my-first-shift > shift-status.json
    python -m dawn.app_preview --status shift-status.json --output DAWN-dashboard.html

Open the HTML file in a browser. It is a snapshot with interactive local
filters and decision previews, not a network-connected server. Repeating an
event ID does not dispatch another fixture. Use `python -m dawn.shift recover
./my-first-shift` after an interrupted step; unknown side effects stay blocked,
and budget reservations remain explicit. Use a new destination for each init.

    python -m dawn.benchmark

This runs deterministic, synthetic eight-hour scenarios against an artificial
serial FIFO/polling baseline and the real offline DAWN state modules. See
[benchmark method and caveats](docs/benchmark.md); results do not establish
real-world throughput or cost savings.

    python -m dawn.browser_proof --output ./new-browser-proof

This executes only the original local UI fixture when an official supported
browser is available. The full trace and video are separate from the actual
acceptance criteria. Missing browser yields unavailable, never invented
recordings. See [browser proof](docs/browser-proof.md).

### Before live agent use

- The admission barrier can serialize **offline** requests and mark an ambiguous
  attempt uncertain; a real process dispatcher must share a trustworthy
  admission/reconciliation boundary. A local receipt never answers a native
  provider approval.
- Host sandbox readiness must be positively verified. On this cloud host the
  installed Bubblewrap probe failed with an OS permission error on network
  namespace initialization. No fallback to an unsandboxed external agent.
- Provider credentials, authenticated mobile/Telegram, actual process
  cancellation/termination, live browser proof on the user's repository, and
  long-running end-to-end tests are deliberately unavailable until verified.
