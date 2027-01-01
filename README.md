# DAWN Orchestrator

**One approval shouldn't stall the entire night shift.**

DAWN is a local-first, fail-closed control plane for coordinating coding-agent work. Park an approval without stalling independent tasks, preserve scoped checkpoints and evidence, and distinguish verified work from an unsupported "done".

> **v0.6 schema preview — offline only.** DAWN does not currently run a live Codex or Claude session, authorize provider actions, send Telegram messages, or merge real projects. Production isolation is HOLD. The preview is intentionally useful without credentials or third-party APIs.

**Actual offline fixture: 1 blocked · 1 verified fixture · 1 pending · 0 provider calls.** The independent successful task verifies a pinned fixture file; the blocked permission and dependent task remain unresolved.

[![DAWN walkthrough: actual local fixture result showing independent progress and a parked approval](media/preview.png)](media/dawn-walkthrough.mp4)

[Watch the walkthrough (MP4)](media/dawn-walkthrough.mp4) · [English captions](media/dawn-walkthrough.en.srt) · [Quickstart](#60-second-quickstart) · [Protocol scope](docs/codex-native-preflight-v06.md) · [Independent review](V06-INDEPENDENT-REVIEW.md)

## New: preview your own overnight task plan (v0.7 candidate)

**Plan before you pay or run.** Bring your own dependency list and estimated work units. See which tasks could fit an independent branch when a review is pending, which depend on it, and which no longer fit your estimated budget. No model, account, repository inspection, or provider call is needed.

[Watch the 57-second DAWN Short](https://youtube.com/shorts/pY3DSfun0IY) for an illustration of the offline planning idea, not a recording of live agent execution. Try the actual forecast below with Python 3.12+ and Git.

```sh
git clone https://github.com/gamail767yo-a11y/dawn-orchestrator.git
cd dawn-orchestrator
python -m dawn.plan_preview example > my-plan.json
python -m dawn.plan_preview inspect my-plan.json --format html > plan-preview.html
```

On Linux/macOS, open `plan-preview.html` locally. Edit the new JSON plan with your own non-sensitive task titles, dependencies and estimates. Compare a separate hypothetical scenario (not an approval):

```sh
python -m dawn.plan_preview inspect my-plan.json --scenario hypothetical-review-cleared
```

[Example input](examples/planning/plan.json) · [Pending-review forecast](examples/planning/review-pending.json) · [Hypothetical cleared-review forecast](examples/planning/review-cleared.json) · [HTML report (download, then open)](examples/planning/plan-preview.html) · [Plan schema and boundaries](docs/plan-preview.md)

Actual five-task example: 2 tasks in the projected sequence, 1 review pending, 1 dependency wait, 1 budget hold and 6/7 estimated units reserved **in the forecast only**. All real tasks remain unrun; provider calls and actual approvals are zero. This is a planning tool, not a live agent runner. It does not authenticate approval or predict actual token cost.

## 60-second quickstart

Prerequisites: Python 3.12+ and Git. Use a new, disposable directory. No account, token or paid calls are required.

```sh
git clone https://github.com/gamail767yo-a11y/dawn-orchestrator.git
cd dawn-orchestrator
python -m dawn.shift init ./demo-shift
python -m dawn.shift step ./demo-shift --event-id first
python -m dawn.shift step ./demo-shift --event-id second
python -m dawn.shift status ./demo-shift > shift-status.json
python -m dawn.app_preview --status shift-status.json --output DAWN-dashboard.html
```

Open `DAWN-dashboard.html` in a browser. The first fixture awaits a native permission, the independent second task verifies a pinned fixture file, and the dependent task waits. The actual local run reports 1 succeeded, 1 blocked and 1 pending, with 0 provider calls. These are deliberately synthetic tasks, not a live production project.

Reproduce the separate five-task digest:

```sh
python -m dawn.demo --output ./new-demo-run
```

The output includes a local HTML report and an **unsent** Telegram preview. Never put a real token in these files.

## The problem

An overnight agent asks for a permission, stops an entire queue, repeats work after an interruption, or reports completion without verified evidence. DAWN separates those questions:

| Capability | What this preview verifies |
| --- | --- |
| Queue | Dependencies, queued work, independent progress and parked approvals |
| Recovery | Durable run IDs, stale-event protection, no automatic retry of unknown side effects |
| Budget | Explicit reservations, observed units and unknown costs |
| Evidence | Commit-bound checks and receipts; unverified results aren't acceptance |
| Codex schema | Selected metadata of the installed version, exact-pinned schema and fail-closed requests |
| Morning report | Local, responsive dashboard and an explicitly unsent Telegram preview |

## Inspect the installed Codex schema contract

```sh
python -m dawn.codex_protocol_contract --schema-dir qa/native-schema-diagnostic/generated-schema
python -m unittest discover -s tests -p test_codex_protocol_contract.py -v
```

The frozen official-generator inventory contains 331 schemas; the adapter selects and checks a narrow subset. Unknown or privileged native requests remain parked. This is not full schema validation or a production transport. See [protocol preflight](docs/codex-native-preflight-v06.md).

## Verification and reproducibility

```sh
python -m unittest discover -s tests -v
```

The independently reviewed source archive recorded 340 passing tests. This release adds public documentation and demonstration media; production remains **HOLD**. See [independent review](V06-INDEPENDENT-REVIEW.md) and [verification notes](docs/verification.md).

The prior source and evidence are preserved; `README-pre-publication.md` holds the exact previous README (legacy manifests refer to that original content). The public release manifest separately covers this checkout.

## Security boundaries

- Worktrees are not OS-level security sandboxes.
- Provider approval is never replaced with local consent. Requests that cannot be safely mapped stay blocked.
- No real credentials, remote control, model calls, external Telegram send or agent execution is enabled by this preview.
- Real deployment requires positively verified execution isolation and a protected supervisor, provider transport, authorized account and independent durable anchor.

See [security policy](SECURITY.md), [contributing](CONTRIBUTING.md) and [third-party notices](THIRD_PARTY_NOTICES.md).

## Related independent tools

These original Said Dev Labs projects explore adjacent reliability problems. They are separate offline/local previews, not integrated DAWN components.

- [Workspace Governor](https://github.com/gamail767yo-a11y/workspace-governor): synthetic scheduling and actual owned-process resource observations.
- [Review Capsule](https://github.com/gamail767yo-a11y/review-capsule): selected artifact integrity and same-computer interrupted-transfer recovery.
- [Hook Signal Contract](https://github.com/gamail767yo-a11y/hook-signal-contract): local hook capture, modeled routing and matched synthetic receipt evidence.

## License

DAWN-authored code and docs: MIT. The unmodified Codex-generated protocol metadata is separately attributed under Apache-2.0; see [third-party notices](THIRD_PARTY_NOTICES.md). DAWN is an independent project and is not affiliated with or endorsed by OpenAI.
