# Night orchestration research — working matrix, 31 Dec 2026

Method: public issue reports, posts, comments, and documented competitor features. Individual claims are not independently reproduced. Search coverage is a sample, not an exhaustive census. Do not interpret repository stars, votes or a comment count as a number of customers. Separate actual open requests from already-fixed bugs, feature claims from independent feedback, and promotional posts from user reports.

| Priority | User pain | Evidence | Acceptance objective |
| --- | --- | --- | --- |
| P0 | A valid question blocks a whole overnight queue | [Reddit 30 Dec: 4h lost, owner wants decisions batched](https://www.reddit.com/r/ClaudeCode/comments/1yxego3/last_night_i_lost_4_hours_because_claude_code_was/), [Codex 57399](https://github.com/openai/codex/issues/57399), [Claude 117555](https://github.com/anthropics/claude-code/issues/117555) | A blocked task creates a durable question; ready unrelated tasks continue; dependent tasks remain pending; no automatic approval of external provider gates. |
| P0 | Model keeps spending tokens without changing anything | [Codex 69474](https://github.com/openai/codex/issues/69474), [68971](https://github.com/openai/codex/issues/68971), [Reddit busy-wait](https://www.reddit.com/r/codex/comments/1xbn301/bug_codex_exhausts_entire_usage_quota_busywaiting/) | Scheduler uses process events rather than LLM polling. Detect repeated state+action cycles; pause, save checkpoint and notify. Identify usage scope and freshness. Unknown is not zero. |
| P0 | Cannot trust "done" | [Codex 71832](https://github.com/openai/codex/issues/71832), [browser verification discussion](https://www.reddit.com/r/OpenAI/comments/1ywjje8/giving_codex_a_browser_to_test_and_fix_its_own/) | Run required acceptance checks on pinned commit and worktree; fail on missing/skip/mismatch. For bug fix, optionally compare a suitable positive test before/after, in separate fixtures. Browser tests verify states and console/network errors. |
| P0 | Agents may overwrite changes or take dangerous actions | [Orca 54999](https://github.com/stablyai/orca/issues/54999), [HN 47327559](https://news.ycombinator.com/item?id=47327559) | Task-specific checkout plus actual OS sandbox before live code execution; no unverified merge or destructive action. A worktree is not the sandbox. |
| P1 | Phone disconnects lose commands/approval state | [Happy 1208](https://github.com/slopus/happy/issues/1208), [Happy 1035](https://github.com/slopus/happy/issues/1035) | Idempotent events, durable request identifiers, expiry, current revision checks, authenticated owner decision and reconnect catch-up. Never replay a destructive action on ambiguous acknowledgement. |
| P1 | Reviewing AI output itself consumes the morning | [HN 47327559](https://news.ycombinator.com/item?id=47327559), [HN 49910362](https://news.ycombinator.com/item?id=49910362) | One digest with task decisions, failed checks, changes, actual run time, and cost. Prioritize actionable blockers and bound work/review volume. Video links to full trace and exact revision; no work counted twice. |
| P1 | Host goes to sleep or background work loses connection | [Reddit 36 hours](https://www.reddit.com/r/ClaudeCode/comments/1yuteet/how_do_yall_let_code_work_for_36_hours/) | Explicit local or always-on remote runtime with offline reconnect, no claim that a sleeping computer executes. Checkpoint rather than pretending the work continued. |
| P2 | Hard to inspect or steer multiple tasks from small screens | [HN 46492300](https://news.ycombinator.com/item?id=46492300) | Mobile-first read-only preview then authenticated three-action controls; voice can request/steer tasks, but cannot replace sensitive-action approval. |

## Product position

The differentiator is a trustworthy night's work with an inspectable morning decision queue, not an unbounded autonomous agent. Optimize for verified accepted tasks/hour, useful tasks completed while another blocks, cost per accepted task, low false-positive loop rate, recovery correctness and review minutes. Competitive controls already exist: Orca and Happy offer mobile tools; Nightshift and snodo provide unattended workflows. Test differentiation in realistic scenarios, not just marketing.

Public Telegram evidence: [AI и разработка #110](https://t.me/ai_in_dev/110) discusses quotas but summarizes Reddit rather than giving independently verified usage data. Treat it as another distribution channel for the same qualitative concern, not as an extra independent observation.

The initial offline prototype uses synthetic tasks and fixed Git fixtures only. It is not a live AI runner or deployed bot. Detailed specialist findings to follow.

### Additional direct competitor signals

- [Nightmux](https://github.com/mmr710/nightmux) directly overlaps night shifts, Telegram, quotas, worktrees, and morning GIFs. Its stated capabilities are not independently tested. Do not claim novelty from combining the same feature list. Differentiate with after-restart exactly-once decisions, test evidence at the actual revision, safe runner, and comparative benchmarks.
- [Mission Kit Night Shift](https://github.com/mission-kit/night-shift) documents a night budget and morning report; [snodo](https://github.com/snodo-dev/snodo/blob/main/docs/running-unattended.md) already parks dependent/blocked work; [Aflow](https://github.com/aflowai/aflow) documents per-step permissions and isolation.
- [Orca #89255](https://github.com/stablyai/orca/issues/89255) reports slow Telegram status commands routed through a model; make status/stop/read-only summaries deterministic state queries, with no extra inference. Stop must confirm runtime state; not all provider APIs support immediate confirmed cancellation.
- [Habr AIWorks article](https://habr.com/ru/articles/1094148/) and [comments](https://habr.com/ru/articles/1094148/comments/) describe real notification surprises and heartbeat/dry-run needs. Ship a preview/dry-run for notifications and do not wake owners for routine events. Telegram [channel example](https://t.me/paragonzone/863) discusses approval stalls but is promotional and not independent demand evidence.

## Cross-source findings and next implementation slice

Research snapshot: 31 Dec 2026. The six research streams examined public
GitHub issues/docs, Reddit discussions, Hacker News, Habr and public Telegram
posts; overlaps were not counted as independent. Reported experiences are
qualitative, not a representative survey or reproduced benchmarks.

| Signal | Specific source | Engineering acceptance test |
| --- | --- | --- |
| 207 identical calls in 12 min; reporter said 5h quota exhausted in 15 min | [Codex #71536, 29 Dec](https://github.com/openai/codex/issues/71536) | Duplicate event id does not charge twice; repeated unchanged-state actions pause; no model polling in wait state. |
| 42 pending tasks after extended run | [Reddit overnight reliability](https://www.reddit.com/r/ClaudeCode/comments/1ydgm1q/getting_overnight_runs_to_reliably_complete/) | Recover 42 queued tasks and preserve statuses; explicit interrupted task, never blindly replay. |
| 10 blocking questions, reportedly 4h lost | [Reddit 30 Dec](https://www.reddit.com/r/ClaudeCode/comments/1yxego3/) | Durable question ledger survives restart; independent ready tasks proceed; dependencies remain blocked. |
| 3h36m wait for login, reported quota drop (causality not proven) | [Codex #71858](https://github.com/openai/codex/issues/71858) | Waiting is event-driven; external provider login/approval stays human; no automatic credential handling. |
| 107 tests pass, scheduled task actually exits 6 | [Codex #71832](https://github.com/openai/codex/issues/71832) | Required checks declared before work, exact execution result, stale HEAD invalidates proof; missing proof is not passed. |
| Prior revision proof applied to next revision | [Continue #12382](https://github.com/continuedev/continue/issues/12382), [OpenHands #418](https://github.com/OpenHands/automation/issues/418) | Reject mismatched task, run, worktree or HEAD; don't infer independent reviewer from a label alone. |
| Agent modifies test-side behavior rather than real UI | [Reddit Playwright](https://www.reddit.com/r/ClaudeCode/comments/1rug14a/claude_wrote_playwright_tests_that_secretly/) | Preserve exact predeclared acceptance tests and record actual browser trace; disclose test modifications. |
| Task worktree starts without setup | [T3 Code #47536](https://github.com/pingdotgg/t3code/issues/47536) | Explicit readiness before launch, no silent missing prerequisite; fail closed. |
| Remote session restoration stale or unknown | [Happy #987](https://github.com/slopus/happy/issues/987), [Agent Orchestrator #7907](https://github.com/OrchestratorInc/agent-orchestrator/issues/7907) | Durable structured events, exact run identity, dedupe on reconnect, reject stale decision/sessions. |
| Too much unreviewed output | [HN 47327559](https://news.ycombinator.com/item?id=47327559) | Bound unreviewed queue; present prioritized review and proof rather than unlimited diffs. |
| Need precise safe undo | [Codex #11626](https://github.com/openai/codex/issues/11626) | Preview exact agent changes; preserve user edits; refuse on conflicts. |
| Night notification disturbed sleep | [Habr comments](https://habr.com/ru/articles/1094148/comments/) | Quiet hours, explicit urgent policy, unsent dry-run and next morning digest. |
| 511k context reported for tiny change, portability issues | [Habr 12 Dec](https://habr.com/ru/articles/1119188/) | Measure actual reported usage, no extra inference for status/stop; bound retry/context budget. |

### Market checkpoints

- [Sleepytoken](https://github.com/erkamyaman/sleepytoken): ~3k stars,
  276 forks, MIT; overnight consumption of unused allocation and idea-to-project
  workflow. Recent interest is a signal, not validated adoption or a reason to
  spend quota unnecessarily.
- [Nightshift by Orwa Mahmoud](https://github.com/orwa-mahmoud/nightshift):
  367 stars, 49 forks on repository snapshot; planning, shift receipts, tokens,
  computer use. A third-party earlier count is inconsistent, so no growth
  percentage claimed.
- [Orca](https://github.com/stablyai/orca): 227.2k stars, 14.8k forks; broad
  agent control, schedule triggers, mobile, worktrees, approval modes and browser
  tools. Directly relevant, but broader than night-first.
- [Paperclip](https://github.com/paperclipai/paperclip): 125.8k stars, 20.9k
  forks; agent teams, budgeting, tasks and governance. [Runtime docs](https://github.com/paperclipai/paperclip/blob/master/docs/agents-runtime.md)
  describe event/wake-based operation.
- [T3 Code](https://github.com/pingdotgg/t3code): 118.8k stars, 19.3k forks;
  control surface for agent sessions. 
- No verified high-star project was found matching the entire night-first
  combination; this does not imply exclusivity or guaranteed demand.

### Product gates

Original code. No copying competitor agent code; only public product patterns
and reported pain. Phase 1 extends the existing offline demo with durable
policy and scheduler state, budget reservations, event reconciliation,
commit-bound acceptance, and a quiet morning control preview. Phase 2 is
live adapter validation in a real OS sandbox with provider-required approvals
intact, real Playwright trace/video and authenticated opt-in mobile/Telegram.
Phase 3 uses a repeatable 8h benchmark with comparable tasks, cost and
accepted output; report actual results, never fabricated improvements.
