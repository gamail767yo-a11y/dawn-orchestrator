# Demand evidence — 31 December 2026

The product owner chose an original night orchestrator first, with other project candidates deferred. These are reports, not independent reproductions or validated market-size estimates.

| Pain | Evidence | Planned response |
| --- | --- | --- |
| Overnight run blocked on previous authorization | [Codex #57399](https://github.com/openai/codex/issues/57399), [Claude #117555](https://github.com/anthropics/claude-code/issues/117555) (open) | Scoped preauthorization for the product's own operations; durable blocked queue; independent work proceeds; never bypass vendor approval |
| Agent ends long tasks prematurely | [Codex #71524](https://github.com/openai/codex/issues/71524) (open) | Checkpointed task lifecycle with explicit completion conditions |
| No-progress/tool-call loops consume quota | [Codex #69474](https://github.com/openai/codex/issues/69474), [#68971](https://github.com/openai/codex/issues/68971), [#36056](https://github.com/openai/codex/issues/36056) (open) | Watchdog on verified state, repeated request signatures and budget; pause instead of blind retries |
| Coding agent declares broken UI finished | [Reddit, 30 Dec](https://www.reddit.com/r/OpenAI/comments/1ywjje8/giving_codex_a_browser_to_test_and_fix_its_own/), [UI QA discussion](https://www.reddit.com/r/founder/comments/1ygsjgk/i_got_tired_of_agents_telling_me_the_ui_looked/) | Playwright assertions, logs, screenshots, video and commit identity |
| Mobile approvals can become stale | [Happy #1208](https://github.com/slopus/happy/issues/1208) (open) | Durable, explicit, authenticated decisions with exact request versions and reconnect reconciliation |
| Agent writes overlap and attribution is unclear | [Orca #54999](https://github.com/stablyai/orca/issues/54999) (open) | Task-scoped checkout, ownership, independent review and decision receipts |

Competitors: [Orca](https://github.com/stablyai/orca) has mobile, approvals and automation; [Happy](https://github.com/slopus/happy) has remote mobile access; [Nightshift](https://github.com/Recusive/Nightshift) has overnight shifts; [Agent Orchestrator](https://github.com/OrchestratorInc/agent-orchestrator) has worktree and PR lifecycle. The distinguishing hypothesis is not first-to-market, but a unified night-to-morning workflow that measures safely completed work and presents verifiable evidence.
