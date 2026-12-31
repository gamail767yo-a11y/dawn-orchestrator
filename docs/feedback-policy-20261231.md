# Feedback-driven policy inventory — proposed change, 31 Dec 2026

## Evidence and priorities

Reviewed the project's prior `research-matrix.md` and `market-evidence.md`,
then rechecked public issue bodies and comments. These are direct qualitative
reports and feature requests, **not** verified incidents or population
statistics; this pass is not a claim to have independently reproduced the
reported competitor failures or reread all ~70 sources individually.

| Signal | Primary source / status at check | Proposed DAWN response |
|---|---|---|
| Users want approvals scoped by count, end time and a visible active list | [Claude Code #121621](https://github.com/anthropics/claude-code/issues/121621), 30 Dec, backlog | P0: read-only inventory; hard cap stays one, with expiry and exact scope |
| An auto-mode rejection is shown as a user's denial even though origin is unproven | [Claude Code #121498](https://github.com/anthropics/claude-code/issues/121498), 30 Dec, backlog | P0: show observed decision source, never infer owner denial from provider output |
| A delegated chat's effective permissions and pending request are hard to inspect | [Codex #71791](https://github.com/openai/codex/issues/71791), 30 Dec, backlog | P0: no assumed inheritance; separate local review and native gate |
| Persistent grants are reportedly hard to find or revoke after device reconnect | [Codex #71665](https://github.com/openai/codex/issues/71665), 30 Dec, backlog | P0: inventory exact local receipt state; reuse existing owner-signed revocation, never hide it |
| Repeated approval timeouts reportedly accompanied a Mac kernel panic; cause unconfirmed | [Codex #71669](https://github.com/openai/codex/issues/71669), 30 Dec, backlog | P0: no approval polling/reissue on timeout; protect uncertain state and fail closed |
| Multi-computer use needs distinct device roles and scopes | [Codex #71806](https://github.com/openai/codex/issues/71806), 30 Dec, backlog | P1: keep local-only now; design authenticated per-device grants and revocation before any remote deployment |
| Generated suggested replies may imply permission the user did not give | [Codex #71834](https://github.com/openai/codex/issues/71834), 30 Dec, backlog, related #70547 | P0: continue requiring authenticated explicit owner decisions |
| Sharing a bot can give a collaborator unintended access; read-only network can leak information | [Orca #92031](https://github.com/stablyai/orca/issues/92031), 29 Dec, backlog; comments 29–30 Dec | P1: no sharing or non-owner approval before genuine isolation and output review |
| Computer-use grants expiring at night; commenter suggests predeclared scripted UI checks instead of relying on interactive prompts | [Reddit, 20 Dec](https://www.reddit.com/r/ClaudeCode/comments/1ypqn2z/access_grants/) | P1: use independently declared checks, preserve native permission ceilings, park unresolved human decisions |
| User comment reports one approval queue across multiple agents and questions the token cost of transcript scanning | [Reddit workflow thread](https://www.reddit.com/r/ClaudeCode/comments/1yg7gtm/whats_your_claude_code_workflow/) | P0: deterministic metadata inventory rather than model-generated status |
| Comments describe permission fatigue and morning draft review, but not universal trust in night mode | [HN Dots: Always-on agents](https://news.ycombinator.com/item?id=49896604), older discussion | P1: least-privilege defaults, limit review noise; no claim of novelty from approvals/mobile alone |
| Comments recommend narrow tasks, no production credentials, independent checks and hard stop rules | [Reddit overnight trust thread](https://www.reddit.com/r/ClaudeCode/comments/1xc84d3/are_u_guys_really_trusting_these_models_on/), older discussion | P0: preserve actual OS isolation requirement and checkpointed task lifecycle |

No source establishes a market-size estimate or verifies DAWN's performance.
Do not treat user suggestions to disable native safeguards as requirements.

## Candidate implementation

Only `dawn/grants.py`, `dawn/admission.py` and their tests changed in this
separate copy. No permission rule, provider gate, schema, signing key,
execution path, or existing grant behavior was relaxed. New methods:

- `GrantLedger.review_preview(request_id, run_id=..., task_id=...)` observes
  current local receipt status, remaining one-use count, expiry and actual
  context under existing guards. The supplied run/task scope is mandatory;
  foreign, incomplete or malformed scope returns no receipt. It does not
  consume or grant anything.
- `OfflineAdmissionBarrier.review_inventory(binding)` lists linked local
  receipts for an exact trusted binding, checks current persisted native
  state and uncertain-attempt quarantine, and distinguishes a stored
  approval from an available local review candidate. Simultaneous provider
  and journal blockers are represented separately. Scope/action are hashes;
  an owner control surface must still reconstruct and show the precise
  requested action before requesting any signature.
- All returned inventory rows have `authorized=False`, `executed=False`,
  `offline=True`. The positive state is a **local review candidate**, not
  a dispatch capability. Native prompts remain native. Existing owner-signed
  revoke remains separate.

After independent review, a valid scoped preview also durably advances the
trusted wall-clock high-water mark (without grant-state or grant-audit
mutation). A deadline reached by a prior observation remains expired even
if the clock rolls backward or the service reopens; consumption refuses
rollback and cannot survive expiry when the clock catches up. This is an
anti-rollback floor, not a trusted elapsed-time oracle: an unobserved clock
freeze/backward jump, host clock tampering or database rollback remains
outside the guarantee. Clock observations are not execution authorization.

No network or model calls. Inventory performs trusted local Git identity
checks (one per nonterminal local receipt plus the binding check), no polling
or transcript reads. This is an observational display, not an atomic
cross-store authorization; concurrent native execution, authentication and
OS isolation remain separate future work. Do not display digests as though
they show a human-readable argv. Batched bounded-count authorizations are not
implemented; a single-use review remains the conservative default.

## Verification and review provenance

Implementation self-test in the separate copy, Python unittest with temporary
Git fixtures, no real worker/provider launches:

- `python3 -B -m unittest discover -s tests -p test_grants.py -v`: 20/20.
- `python3 -B -m unittest discover -s tests -p test_admission.py -v`: 17/17.
- New tests verify list/count/expiry, fixed reason source, stale context,
  missing context, cross-run mismatch, native gate before scheduler park,
  uncertain consume crash, revoked/consumed distinction and audit invariance.
- Follow-up independent review identified expiry revival after a display-only
  observation and foreign-scope metadata disclosure. New regressions test
  observed expiration then rollback across reopening (direct and inventory
  entry points), plus absent/mismatched scope redaction and no clock poisoning.
  Fix self-tested; independent re-review of modified code remains pending.

Independent code review is **pending**. No file is promoted to the primary
checkout from this pass. Source/candidate hashes below identify the four
implementation/test files for review; they are not signatures or claims of
independent approval.

| File | Primary snapshot SHA-256 | Candidate SHA-256 |
|---|---|---|
| dawn/grants.py | 9fda84074121d855fd8df867f9da9a34764bf6c870c6079ab43029ecc1d02571 | 807b2ea90a9264e397ebd8445b37d4d353945cd3929f1ea48c11ed1c4a1ebc3c |
| dawn/admission.py | ebb8cc609ef5e10739b1d0b2e969211ee9e3e20c03e1965596e156cd5949f9e5 | 17b6745c460aa48ccb3ddb9051e55e55915943fa4daa26999a21267700d9074e |
| tests/test_grants.py | ba73668bde5f71db4ad4dd6311e18b448b26aa884669f58fe768289df6409948 | 1bafe9b261f0e9d07b63fd86ecf4cedb849401af6c0fdcb55010fd5c62acffb9 |
| tests/test_admission.py | 45873b5a6412b2614c08d1e2767ee81e4cdef6787302b14686cf22e8816120b5 | 87b162df6145b54ef807e9dbf80ffc37b07667c2921f985ffcb0c93f0d35e84b |
