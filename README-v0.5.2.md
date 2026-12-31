# DAWN v0.5.2 — Operator preflight (offline)

The new operator diagnostic helps an operator understand what was actually
established by one selected isolation report, what remains unknown, and
what evidence is required before enabling real coding agents or Telegram.
It adds a practical local import and export workflow; it does not change
DAWN's existing readiness gate or start any process.

## Open the included report

- [Historical paired canary diagnostic](examples/operator-v052/actual/readiness.html)
- [Synthetic positive example (still HOLD)](examples/operator-v052/synthetic/readiness.html)

Both are static local HTML with accessible report navigation, independent
boundary statuses and separate Codex and Telegram prerequisite lists.
Their companion `operator-report.json` files contain the same redacted
diagnostic facts. No live action, credentials, addresses, raw output or
actual transport controls are embedded.

## Reproduce the actual selected report import

From the package directory (Python 3.12, standard library):

```bash
python -m dawn.operator_diagnostics inspect \
  --evidence examples/operator-v052/selected/paired-canary-summary.json \
  --evidence-sha256 a74e9b1f1e1d08b72a7d707e488259b1c8d4075480f17f85b89c5aa28d6e10ee \
  --source-report examples/operator-v052/selected/paired-canary-redacted-report.md \
  --source-report-sha256 cfb8171d429346ee2cc3f497042af430b258155f8a044d735de960eb157df8da \
  --output ./new-operator-preflight
```

Use a fresh output directory. The selected typed JSON, the separately
selected source Markdown and their exact SHA-256s are included in
`examples/operator-v052/selected/selection-manifest.json`. The source is
an already redacted, historical summary of an actual local paired canary
test on December 31, 2026. It is **not raw Docker logs or a signed host
attestation**, and this command **does not repeat the probe**. Only its
exact known source bytes and the fixed reviewed typed transcription can
display the historical reported observations. No arbitrary selected
summary can declare itself a trusted observation.

The historical report establishes one concrete denial: the negative IPv4
client in a container labeled network-none could not reach the own
same-VM private listener (ENETUNREACH), while the two positive controls
succeeded before and after. The listener recorded only those two
positives. The exact-lo gate remains HOLD (ten interfaces observed; nine
additional down/addressless, narrow interface allowlist/strict concurrent
namespace checks did not pass). Mac host loopback, IPv6 peer, external
egress/DNS, actual provider isolation, secrets, independent supervisor and
real Telegram remain unknown/unverified. An explicit deny for this pair
is not universal network isolation or current host readiness.

## Try a synthetic example

```bash
python -m dawn.operator_diagnostics demo --output ./new-synthetic-operator
```

The original invented record has a reporting-only positive isolation
pattern, including an exact-lo declaration, to demonstrate that even a
seemingly favorable synthetic record stays fixture-only and HOLD.

The operator command also accepts a bounded, strictly typed local
`unverified_probe` or separately pinned unrecognized
`redacted_report_summary`; all observations in those inputs are labeled
unverified. The module never treats a caller-provided string as an
authenticated collector or executes selected data.

`inspect` and `demo` export `operator-report.json`, `readiness.html` and
`manifest.json` (exact output digests). A successful CLI exit means an
offline diagnostic was generated, **not live activation**; a malformed or
failed selection yields a fixed HOLD diagnostic and exit 2. Existing
DAWN command interfaces and strict readiness checks are unchanged.

See [technical selection contract](docs/operator-diagnostics-v052.md) for
the typed limits and contextual status semantics.
