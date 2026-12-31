# Telegram morning digest — transport candidate (2026-12-31)

**Fixture-only. Live network activation blocked.** No external messages, credentials, bot creation, webhook
registration, live agent, or Git action during development/tests. This is an
isolated follow-up candidate to frozen DAWN v0.4, not an update to that release.

## Implemented

- Owner explicitly provisions a canonical private 0700 directory, outside all
  worker-accessible paths. The trusted supervisor injects the bot token and
  distinct strong random webhook secret from its own secret storage. No
  automatic token lookup, environment access, setup, creation or pairing.
- Positive allowlisted numeric IDs bind one private human account/chat and
  bot. Owner opt-in is false by default; configured private chat ID must match
  owner user ID. The fixture-injected request contract uses the fixed Telegram
  TLS endpoint and first checks bot identity with getMe and private chat
  identity with getChat; no report is sent if either
  fails. This verifies an already owner-authorized association,
  not a method for finding/pairing the owner.
- One explicit morning digest send per trusted unique run ID (one selected task
  at most). Caller receives a stable delivery receipt for exact repeats;
  different content under an existing ID is refused. Digest presents
  corroborated vs legacy verification, blocked/failed/unverified, count,
  elapsed and measured/unknown spend. Strict independent count is recomputed
  only from exact target and valid acceptance plan/check/inventory fingerprint;
  contradictory claimed counts fail closed. A row merely marked independent
  does not count. No raw logs, changed paths, free-form task titles, cost source
  strings, raw identifiers, links, credentials, or media. Every outbound
  run/task/revision is a domain-separated, truncated HMAC-SHA256 alias,
  using injected secret; true identity stays within local callback state.
  Alias rotation changes text but does not permit duplicate run delivery. Report
  simulation refused; future live delivery needs owner-authorized content and
  appropriate privacy review.
- Private SQLite journal durably reserves the run before sendMessage, so
  timeout, interrupted preparation or remote receipt/commit ambiguity cannot
  cause automatic resend. Incomplete initialization and changed/missing
  authority files fail closed, using exclusive lock, marker, file identities,
  exact schema and integrity checks. delivery_status exposes confirmed or
  uncertain metadata. Telegram does not expose an idempotency key here:
  at-most-one local attempt is NOT exactly-once remote delivery. An
  uncertain send may have reached Telegram; operator must inspect manually.
  Independent review reproduced a same-inode rollback of the journal that
  permits a duplicate *mock* send. This is a real unresolved activation
  blocker, not a tested recovery guarantee. The built-in HTTP adapter has
  no default connection factory and refuses every Bot API method before
  network access. It supports only explicitly injected fixture exchanges,
  not a production network client. Do not supply a real HTTP connection
  factory or service client until independent owner-supervisor restore/recovery
  enforcement is implemented and reviewed.
- Plain text; disable link previews; protect content flag (not an end-to-end
  confidentiality guarantee). Opaque 36-character inline callback tokens,
  only token digests stored; maximum 12h trusted-wall-clock expiry. Persisted
  observed high-water prevents revival after clock rollback. Tokens also bind
  the exact run, task, worktree and complete commit (and base commit if known),
  Telegram message and allowlisted private sender/chat/bot. First accepted
  choice consumes sibling buttons and update/query replay IDs durably
  before trusted revalidation. Unknown, foreign, malformed, inaccessible,
  inline-only, stale or replayed callbacks never create an intent.
- Merge appears only with independent evidence fingerprint and configured fresh
  revalidator; revalidation must reproduce the exact fingerprint. Revise and
  discard also need a fresh exact target. Revalidation failure/expiry consumes
  the choice without creating an intent. All results are intent-only,
  confirmation_required, executed=False (including merge). A trusted
  operator/supervisor must separately review rights, Git state, and applicable
  confirmations before any real effect. No command runner, merge, rollback,
  agent restart, policy override or provider approval exists in this adapter.
- Valid owner callback acknowledgement uses static generic text, never raw
  agent output. Acknowledgement failure does not undo a local result. Interrupted
  callback revalidation becomes uncertain on reopen; review_status is
  audit-only, not replay or permission.

## Integration boundary and limitations

This is a fixture transport contract, not a deployed service. Before activation, a trusted host must
enforce recovery/rollback detection independently of the SQLite journal;
provision the authorized bot/private chat and secure secret injection; configure
a dedicated HTTPS webhook with secret_token and callback_query allowed updates;
forward actual transport header and bounded raw body to handle_webhook;
serialize ingress (ideally single dedicated bot/authority); bind the existing
supervisor's independent fresh validation and human confirmation entry points;
schedule the digest outside quiet hours using the existing notification policy.
No webhook server, getUpdates loop, scheduler, bot setup, live account test or
approval execution added. Do not accept arbitrary local callers or
agent-provided webhook headers. A webhook secret authenticates origin only if
the host protects it and ingress. Compromised bot credentials/host or
same-UID storage tampering are outside this trust boundary; not an OS
sandbox. Absence of a real execution isolation boundary remains a blocker.
Reject inline message mode/groups/business channels; no voice or command
processing. Transport calls are synchronous and serial; trusted
revalidation callback must itself be bounded. Replay history is retained;
dedicated private store management/backup needs owner procedures, and restoring
an older journal is not safe. Expiry protects observed wall-clock rollback,
not unobserved clock freeze or root/DB rollback. Media intentionally omitted:
a separate opt-in, fresh attested artifact + privacy/size/content verification
path is necessary for sendVideo. No upload of arbitrary local path nor remote
URL. Outbound delivery is an external action and requires genuine prior owner
authorization; a report generated by an agent is not that authority.

## Primary protocol sources checked Dec 31, 2026

Official Telegram Bot API, current page with version 10.5 dated November 22:
- https://core.telegram.org/bots/api#sendmessage — sendMessage, text size,
  explicit chat, returned Message, optional protect_content and link previews.
- https://core.telegram.org/bots/api#getchat and
  https://core.telegram.org/bots/api#getme — authenticated read-only identity.
- https://core.telegram.org/bots/api#inlinekeyboardbutton — callback_data
  bounded to 1–64 bytes.
- https://core.telegram.org/bots/api#callbackquery and
  https://core.telegram.org/bots/api#answercallbackquery — sender, origin
  message, opaque data, ack requirement, possible inaccessible/inline
  message forms. Do not treat callback_data itself as trusted action.
- https://core.telegram.org/bots/api#setwebhook and
  https://core.telegram.org/bots/api#getupdates — secret header and repeated
  delivery; webhook/polling are mutually exclusive. Candidate supports only
  authenticated ingress handler, not setup or active polling.

## Verification

Run PYTHONDONTWRITEBYTECODE=1 python -m unittest discover -s tests -p 'test_telegram.py' -v
against the candidate. 24/24 passed using synthetic fixtures, MockBot and a
mocked explicitly injected connection factory. Test coverage includes strict/legacy/invalid report
claims, token redaction, exact digest dedup and restart, uncertain network
result/crash blocking, wrong bot/chat/message/owner/secret, malformed body,
replayed siblings and cross-run update IDs, observed expiry + rollback, stale
head/evidence, no revalidator/no merge, ack failure, durable callback audit,
partial store/lock/schema checks, fixed TLS endpoint and redirect refusal;
raw credential/path-shaped ID suppression, strict acceptance fingerprint
count, default client and transport entry-point network refusal.
The tests do NOT authenticate a real account, prove delivery, or exercise
real Git/provider operations. Frozen baseline file hashes remain unchanged.
Independent review pending.
