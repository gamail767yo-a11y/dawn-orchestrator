# Streaming guard candidate (isolated; offline only)

Provenance: [Orca #76063, 21–22 Dec 2026](https://github.com/stablyai/orca/issues/76063).
A reporter described a runaway Antigravity turn with 63,534 output tokens and
10,584 repeated closing markers. Orca maintainers closed the feature as
not planned, explaining that broad repeated-output cutoffs could interrupt
legitimate repeated text. This candidate is a conservative original response
to that public qualitative evidence, not a reproduction of the model bug.

- Generic assistant-line repetitions produce one soft notification per run
  of identical output. They never stop a worker. Trusted expected-repetition
  mode suppresses generic alerts and cannot be combined with the special
  protocol hold.
- The optional exact silent marker rule is disabled by default. Only trusted
  adapters that independently know a silent-turn protocol may configure
  its markers. In a synthetic delivery of one delimiter per event the
  fixture signals review at eight. A whole delivered chunk is accounted in
  full, even if the detector stops scanning it early; no reduction in actual
  provider tokens or spend is implied.
- Terminal/tool output never feeds the assistant repetition counter. A real
  external tool or other progress event breaks continuity, while an explicitly
  labeled passive usage metadata event contains zero text and preserves it.
  Real adapters still need verified provenance and turn binding.
- Byte-oriented complete lines tolerate arbitrary UTF-8 and CRLF chunk
  boundaries. A pending CR uses one extra bounded byte. A line over the cap
  cannot masquerade as a repeated truncated prefix.
- Each chunk has a bounded line-inspection budget (default 4,096; maximum
  16,384). A pathological chunk beyond it requests attention for partial
  coverage, resets continuity, and skips any unresolved trailing partial
  line to its next newline. It does not claim to have inspected skipped
  bytes. A repeated overflow notification is coalesced.
- Sequence replays within the bounded digest cache verify equality. Older
  sequences are ignored without proving payload equality; the result
  explicitly labels their digest unverifiable. Gaps require reconciliation.
- This object is in-memory and has no model/OS/provider stop capability.
  A real reconnect needs trusted replay or a new reconciled turn, and a
  hold needs an authorized runtime action plus independently observed stop.

Run `PYTHONDONTWRITEBYTECODE=1 python -m unittest discover -s tests -v`.
The tests create no real agent/provider output and make no network requests.
