# DAWN operator isolation diagnostic — v0.5.2 selection contract

This is an independent addition to the exact v0.5.1 archive, not an
alteration to provider, readiness, admission or Telegram code. The
operator workflow consumes only explicitly selected immutable bounded
bytes. It cannot authenticate an actual host, authorize a command, run a
container or model, connect to Telegram, or change host state.

## Selection and evidence roles

`python -m dawn.operator_diagnostics inspect` requires an exact SHA-256
pin for a local regular typed JSON file (64 KiB maximum). For
`redacted_report_summary`, a separately selected local source report and
its matching exact pin are also required (256 KiB maximum). The read path
rejects symlinks and nonregular files; no discovery, external reads or
path from the JSON itself occurs. JSON duplicate keys, non-integer
numbers, overflow and unknown fields reject. No source bytes are interpreted
as instructions. No raw report text, path, namespace number, nonce or
source file hash is rendered in public JSON or HTML; the explicit selected
file pins remain in the example selection manifest.

Exact schema `dawn.operator.isolation-evidence.v1`:

- `origin`: `redacted_report_summary`, `synthetic_fixture`, or
  `unverified_probe`. The first has an exact `source_sha256`; other two
  require null and no extra source file. Provenance comes from selected
  bytes, not a self-claimed origin alone.
- `backend`: `macos-docker-desktop-arm64`, `linux-bubblewrap-x86_64`, or
  `unknown`. `observed_at_utc` ISO-like UTC string or null; only the
  recognized selected historical report's date is rendered.
- `scope`: `same_vm_private_ipv4_listener` or `unknown`.
- `paired_ipv4`: explicit positive before/after booleans or null,
  negative outcome `ENETUNREACH`, `connected`, `timeout`, `other_error`
  or `unknown`, listener order over fixed positive-before/negative/
  positive-after labels (or null), and negative-seen boolean/null.
- `negative_network`: interface count, down/addressless extra count,
  IPv4 route count, each integer or null, exact-lo, narrow allowlist,
  four-unique-namespace check and IPv6 lo-only/no-gateway boolean/null.
- `constraints`: nonroot/read-only root/no effective-permitted-bounding
  caps/no-new-privileges booleans/null, pre/post config check count pairs.
- `cleanup`: boolean/null for own temporary fixture cleanup, not live
  agent termination.

An exact known source SHA plus matching fixed transcription can display
**recognized historical redacted report** status. A valid other pin is
**unverified selected summary**. A synthetic fixture remains **fixture
only**, even if its numbers would pass that subset. A contradiction or
incomplete sequence is not evidence of denial. All source identity values
are pins, not actual authentication or freshness.

The recognized historical report is the exact previously selected
redacted summary (SHA-256
`cfb8171d429346ee2cc3f497042af430b258155f8a044d735de960eb157df8da`)
of the paired same-VM own private IPv4 canary. Its observed denial is
narrow. The report explicitly preserves 10 interfaces, 9 additional
down/addressless, no IPv4 routes, IPv6 lo-only without gateway, exact-lo
false, narrow allowlist false, 4-concurrent-namespace check false,
17/17 prior and 16/16 after-run configuration checks, observed non-root,
read-only root, no capabilities and no-new-privileges, and reported
temporary cleanup. It contains no preserved raw listener address, user
files, credentials or actual external/DNS/IPv6 peer/host-loopback
observation. This is not the original structured Docker logs or any
cryptographically authenticated observation.

`diagnose` binds explicit selected bytes and derives an independent
boundary report from the typed values. Unknown boundaries never inherit
the selected pair result. The exact-lo readiness rule and its stricter
live sources/checklist remain in the unchanged `dawn.live_readiness`
module. The new module has no path to register an authenticated
readiness observation or to run an actor. All decisions, even a recognized
historical observation or positive synthetic fixture, are HOLD.

The operator checklist lists exact missing prerequisites for Codex and
Telegram before a separately authorized real rehearsal: supported native
provider/session and approvals, protected command/credential boundaries,
isolated sandbox and external fencing, independent durable CAS/recovery
and actual authenticated transport receipt. No credentials are requested
or accepted by this workflow. A reservation, receipt fixture or known
historical report is never a substitute for actual independent observed
provider/host/Telegram behavior.

## Presentation and export

Static local HTML and JSON are always generated from selected evidence;
the CLI has no command to load an arbitrary public report as trusted
evidence. Report status, evidence origin, narrow same-VM denial,
strict HOLD and other unknowns are visibly separate. A responsive
keyboard-navigable layout and native HTML checklist disclosures do not
send anything or change provider permissions. The export manifest binds
exact public JSON/HTML bytes. Source bytes are not copied to the output
directory; the separately included actual example source is the already
redacted, authorized material, not raw user data.
