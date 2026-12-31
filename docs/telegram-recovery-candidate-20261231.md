# DAWN v0.5.1 candidate — independent Telegram recovery boundary

**Fixture-only. Production activation remains HOLD.** No actual Telegram
requests, credentials, bot setup, provider calls, message delivery, approvals,
or Git effects were performed. Frozen v0.5 transport and its 24 tests are
byte-identical. New module is dawn/telegram_recovery.py, with 20 added fixture
tests. This candidate is independent from the frozen v0.5 package.

## Why an external boundary

Independent v0.5 review reproduced same-inode restoration of earlier delivery.db
bytes: the original authority seal still matched, and a mocked send could be
repeated. A second file in the same host/backup failure domain does **not**
solve whole-disk rollback. This candidate defines an injected,
owner-supervisor-controlled IndependentAnchor contract. It does not install,
implement, or verify a real independently durable backend.

Required backend semantics:

- Stable scope derives from exact allowlisted owner user, bot, and chat IDs,
  not a per-run or per-directory reset key.
- Authenticated owner-supervisor authority only. A scope registry must distinguish
  never provisioned from unavailable/lost; it must never return a missing-history
  scope as new after restoration. Unavailable, malformed or ambiguous responses
  fail closed. A local SQLite/file/same-disk high-water is not sufficient.
- Linearizable read and compare_exchange(old,new), independently durably
  committed before returning True. Every record version strictly increases;
  epoch and observed clock floor never decrease; prior hashed run reservations
  never disappear or change. Retain immutable transition history. Competing
  owners must not be granted the same scope simultaneously.
- Separate administrative/physical failure domain and recovery controls:
  restoring the DAWN runtime journal, host volume or its snapshots cannot
  revert the anchor. Whole-domain or anchor rollback is excluded by the
  required service contract, not established by fixture tests. The backend
  must enforce these invariants independently of the Python caller.
- A persisted holder identifies the sole supervisor session; no automatic
  lease expiry or takeover. Crash leaves holder/phase stranded until explicit
  owner reconciliation. Before such reconciliation the deployment must verify
  termination or enforce external fencing of the old holder and outgoing
  network path. SQLite file locks or a callback returning True are not such
  fencing; no restoration or out-of-band journal writer may run while an
  owner session is active.

## Protocol

1. Explicit initialization reserves the anchor scope before creating the
   original TelegramTransport journal in a pristine canonical private
   directory. If either initialization step is ambiguous, hold authority.
2. On reopen, claim the independent stable record only if unheld; old
   initialize/prepared/locked/stranded state cannot auto-reopen. Retain
   original transport's exclusive local authority lock. Read every fixed
   journal table's complete bounded rows, schema and authority stamp in a
   consistent transaction. Compare digest against independent checkpoint;
   mismatch locks scope with no dispatch. During a session, repeat comparison
   before each operation and again after its prepared CAS; observed wall-clock
   high-water also persisted. This narrows the CAS window, not an atomic
   barrier against concurrent storage mutation.
3. For send, snapshot the supplied bounded JSON report and hash its exact
   content with the frozen projection. CAS to prepared, including permanent
   hashed run/payload reservation, before invoking original fixture transport.
   Same exact reservation is a duplicate; changed content refused. Even a
   failed preflight after a confirmed anchor reservation is conservatively
   burned. No automatic retry, even through a new epoch.
4. For authenticated callback ingress, reserve prepared in the external anchor
   before frozen transport performs its own owner/chat/message/token/expiry
   checks. No alternate provider or merge authorization. Only return an
   intent/receipt after a new logical journal digest has been confirmed by
   independent CAS. On ambiguous result or crash, leave locked/unresolved;
   other processes must not assume the action did or did not occur.
5. Normal uncertain mock-send result can return uncertain, with durable run
   reservation retained. If crash before external finalization, restore lock
   or stranded holder remains. A CAS exception after actual durable commit
   cannot be interpreted as absence; no second dispatch on same run.
6. Explicit recover requires a new pristine authority directory, trusted
   owner-supervisor approval callback for the exact old record/path/reference,
   old holder externally stopped/fenced, and review of uncertain effects.
   Recovery advances epoch and preserves all independent historical run
   reservations (bounded 4096; refuse capacity overflow, never evict).
   New journal contains no old button tokens. A historical reserved run now
   returns uncertain/duplicate if its original receipt is not in the new
   journal; cannot resend. New runs may proceed after new stable checkpoint.
   Old callbacks/old session are rejected without execution. No old journal
   deletion, state reconstruction, assumed delivery, or automatic replay.

The anchor stores only metadata, digests and permanent reservations, not
plaintext reports/IDs/tokens/provider data. The scope is deterministic and
binding-specific. The exact original local target remains in the protected
journal. The fixture network client and recovery authorizer are injected by
trusted tests; they are not a production deployment.

## Real-world prerequisites and limitations

- A production owner-authorized, independently durable, access-controlled anchor
  service with tested anti-rollback scope registry, linearizable CAS, monotone
  fencing and backup/recovery procedures. No implementation of this service
  is included; the tests use an in-memory mock shared between controller
  instances and simulate before/after-commit faults. Do not confuse mock
  persistence with real durability.
- Actual exclusive supervisor authority, verified old-holder termination or
  external fence, owner authentication and isolated worker environment.
  Race-free protection requires no autonomous out-of-band journal writer or
  live restore; the wrapper cannot atomically guard arbitrary concurrent
  same-UID disk writes or a network request with independent CAS. Original
  transport must not be exposed outside this boundary. Mutable report input is
  copied before reservations, but untrusted worker code is not permitted to
  call this supervisor or mutate its local store. Privileged/same-UID hostile
  code, compromised anchor, anchor reset, whole-domain rollback, and unobserved
  wall-clock freeze cannot be attested by the fixture.
- Journal snapshot covers all rows of the explicitly supported v0.5 schema
  and authority metadata. Unknown table/column schema, inaccessible/missing
  history, over-capacity history and mismatched checkpoint fail closed. Do not
  restore/copy files underneath an open SQLite connection; tests prove
  same-inode historical byte restoration on closed/reopened journal and logical
  mutation while open, not safe online byte restoration.
- A durable anchor reservation **before** an effect closes the duplicate attempt
  window when the runtime journal alone is restored; it is not an atomic
  transaction with Telegram and not exactly-once remote delivery. Uncertain
  receipt may have been delivered or not. Anchor loss must stop all activity
  rather than allowing a new scope for the same binding.
- The original built-in HTTP path remains disabled; no live credentials,
  owner pairing, webhook service, real anchor, recovery enforcement, or
  activation. Do not inject a real network client into this fixture layer.

## Verification (2026-12-31)

Run in the separate candidate:
    PYTHONDONTWRITEBYTECODE=1 python -m unittest discover -s tests -p 'test_telegram*.py' -v

44/44 PASS: 24 unchanged reviewed Telegram transport tests, 20 new recovery
tests. Added tests exercise same-inode byte restore of closed journal and
logical mutation while open, permanent hashed reservations across rotation,
competing supervisor and same-run threads, competing
anchor initialization, owner authorization/empty-directory requirement,
stale holder, old callback after rotation, injected CAS-window mutation, authenticated callback commit
ambiguity, before/after-prepared and final anchor commit faults, uncertain
mock send, interrupted mock transport, observed clock rollback across recovery,
missing/invalid external anchor, snapshot copy and no default HTTPS invocation.
No real external request or independent production persistence is claimed.

Frozen v0.5 Telegram bytes:
    dawn/telegram.py 0447576719b219481fee819409c903ff64645b9981dd1901c2012afab6a5da3a
    tests/test_telegram.py 33dcbb46f6973881ccf9a0dc34f02feb08d10add275c6c5d3cdfc6de3150ba40
    docs/telegram-transport-candidate-20261231.md 894b8884b73491c4de9e7dc0b7b2a89467029e20c9fb4af3b334fc23f21ca1b5

Independent review pending.
