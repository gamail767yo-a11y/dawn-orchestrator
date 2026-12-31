# DAWN v0.6 — independent offline Codex schema review

This package is the exact independently reviewed separate candidate. It
does not replace or modify earlier DAWN releases.

- Base v0.5.2 package manifest SHA-256:
  defaec5ec4990647d48b0ad4f4c505f43422ea73e546c64d1c42cad63ee32810 (98 files).
- New source manifest SHA-256:
  7ed581f7ce1980f10a7d54ba6763710cf325e43c2d2b8977a25cc2fdef56d828.
- New QA manifest SHA-256:
  04d6f06e84f3e0d7bd22d76be28ea79a7d34a86d9a6a93919ecc8e9cbe949aad.
- Official installed CLI-generated schema inventory:
  63155fdf610721b49ad38c8874de4712c5aa999dd317cd5de4736467247bf9d3
  (331 files, 4,073,238 bytes; generated from recorded Codex CLI
  0.172.0-alpha.2, not authored by DAWN; official protocol documentation
  https://developers.openai.com/codex/app-server/).

## Independent review summary (recorded 31 December 2026)

This is a redacted summary of the independent review report, not fabricated
raw test output. The independent reviewer verified all 98 previous package
files, all 331 exact generated schema files, and the new source/QA hashes.
The reviewer independently passed 9/9 targeted tests and 32 additional
negative/hold cases, including the six unmapped native server requests,
wrong scope, stale HEAD, secret input and distinct native callbacks.
All four supported approval/input categories parked in the dry-run ledger;
replay after reopening caused no action, and subsequent completion/admission
was withheld after an approval was parked. Native turn registration remained
permanent for the original run.

The review exercised the actual metadata projection with sanitized local
Git calls, with socket connections forbidden. No model, real provider
response, credentials or live agent were used. Proposed exec/network rule
alternatives are not a fully correlated native approval UX: they are
discarded into generic native handoff. There is no approval enforcement,
live transport, reconnect or complete protocol validation claim.

The author's included full test log recorded 340/340 PASS. The physical
cloud isolation probe remains HOLD (NETLINK_ROUTE denied before worker
start); previous Mac test is limited to a particular IPv4 peer denial.
No sandbox or system setting was weakened. No real Codex app-server,
Telegram service, or provider inference was activated.

**Independent result: PASS for the exact offline schema-preview scope;
live runtime and authorization stay HOLD/false.**
