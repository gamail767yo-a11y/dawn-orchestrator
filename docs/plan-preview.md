# Night shift plan preview

Use this local CLI to explore the impact of an approval bottleneck before doing real work. Unlike the closed runtime fixtures, the planner reads **your explicitly selected declarative task metadata** and checks its dependency graph. It does not inspect repositories or execute task instructions.

1. `python -m dawn.plan_preview example > my-plan.json` (choose a new filename).
2. Edit the budget, IDs, non-sensitive titles, dependencies, estimated units, and review flags in that file.
3. `python -m dawn.plan_preview inspect my-plan.json --format html > my-plan-preview.html` (choose a new output file), then open the HTML locally.
4. Optionally compare `--scenario hypothetical-review-cleared`; this is an assumption for planning, not a real decision or permission.

Schema: only `budget_units` (integer 1–1,000,000,000) and `tasks` (1–100). Each task has `id` (ASCII alphanumeric, dash or underscore, 1–64 chars, starts alphanumeric), `title` (printable text 1–160 chars, nonblank), `depends_on` (unique task IDs, no self/missing/cyclic dependency), `estimated_units` (positive bounded integer), and `review_required` (boolean). Input is a chosen regular JSON file up to 256 KiB on POSIX (Linux/macOS); duplicate keys, non-regular or leaf-symlink files, detected concurrent changes, unknown fields and cycles are rejected. File metadata checks are an observation, not an adversarial filesystem sandbox. Never include credentials, commands, confidential names or personal information in the plan.

The forecast uses a stable topological ordering (earliest eligible task in the input order), then allocates estimated units first-fit sequentially. `projected` is hypothetical inclusion, not readiness or successful execution; `review_pending` is a modeled unresolved review, `waiting_dependency` identifies direct prerequisites not projected, and `budget_hold` means the estimates would exceed the remaining cap. A later smaller independent task may fit even if a prior larger one does not. This does not optimize the set for throughput, simulate concurrent duration, guarantee real availability, or grant a budget reservation. The alternate scenario only assumes reviews cleared; it cannot change any real approval record.

HTML escapes titles and uses no scripts or external resources; JSON contains the same selected metadata. Reports are private local files unless you choose to share them. SHA-256 identifies exact plan bytes, not source authenticity. Exit 0 means the forecast was produced; exit 2 means invalid/unreadable input. DAWN's actual agent execution and Telegram integrations remain unavailable; the separate synthetic shift runner is unchanged.

## When clearing a review can displace other work

The same planning file can reveal a tradeoff: an unresolved review need not
prevent independent work, and assuming the review cleared does not create
more budget. From the checkout on Linux or macOS with Python 3.12+, compare the committed synthetic example in both scenarios:

```sh
python3 -B -m dawn.plan_preview inspect examples/planning/plan.json
python3 -B -m dawn.plan_preview inspect examples/planning/plan.json --scenario hypothetical-review-cleared
```

| Hypothetical scenario (7 estimated units) | Projected task IDs | Review pending | Waiting on dependency | Budget hold | Estimated units |
| --- | --- | ---: | ---: | ---: | ---: |
| Review pending | docs, tests | 1 | 1 | 1 | 6/7 |
| Review cleared | approval, docs, integration | 0 | 0 | 2 | 7/7 |

The separate test plan fits while integration waits. In the cleared scenario,
integration comes first in the stable ordering and the separate test plan is
held by the same cap. The forecast doesn't optimize priorities or promise
time, quota or throughput; that is why inspecting both scenarios is useful
before deciding what to defer.

Both reports have **0 provider calls, 0 actual approvals and 0 executed tasks**.
No worker has started, no background resumption has been scheduled, and
the alternative scenario is not a permission grant.

For context, the recent public
[Claude Code long-running project request #120965](https://github.com/anthropics/claude-code/issues/120965)
asks for tasks that wait on events and explicit explanations of their status.
The request is broader than this tool: the local plan preview exposes a
hypothetical review/dependency/budget decision only, without managing
real agent sessions or external events. It is a proposed planning aid, not
an implementation of that host feature.

The previous marketed v0.6 README is preserved as `README-v0.6.md`; `V06-PUBLIC.SHA256SUMS` is the historical v0.6 manifest, whose `README.md` entry refers to that archived document. The v0.7 candidate has its own current `PUBLIC.SHA256SUMS`.
