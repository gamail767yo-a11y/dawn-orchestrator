"""Fixture-only Telegram recovery fence around unchanged v0.5 transport.

The injected anchor must be independently durable, monotonic and linearizable,
with a protected one-time scope registry. Its failure domain must NOT include
the runtime journal or its backup/restore. This module supplies a contract,
not a production anchor implementation. No default network path is enabled.

At most one local attempt is reserved in the anchor *before* transport I/O.
A crash/ambiguous CAS does not imply success or failure; the anchor holds the
scope. Restoring a prior journal never clears anchor reservations. Manual
owner-supervisor recovery requires the old holder to be stopped/fenced and
rotates to a new empty journal. Old callbacks are never replayed.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from hashlib import sha256
import hmac
import json
from pathlib import Path
import re
import secrets
import threading
import time
from typing import Protocol

from .telegram import (Binding, Callback, Delivery, TelegramError, TelegramTransport,
                       _digest_report, _hash, _id, _identity, _int, _json, _MAX_BODY,
                       _MAX_TTL, _SECRET)

_SHA = re.compile(r"[0-9a-f]{64}\Z")
_HOLDER = re.compile(r"[0-9a-f]{32}\Z")
_PHASES = ("initializing", "stable", "prepared", "restore_locked")
_MAX_RESERVED = 4096
_MAX_ANCHOR_VERSION = 2**63 - 1
_TABLES = (
    ("authority", "singleton,stamp,clock_floor", "singleton", 1),
    ("deliveries", "run_id,fingerprint,state,message_id,target,merge_fingerprint,deadline,selected_action",
     "run_id", _MAX_RESERVED),
    ("buttons", "token_hash,run_id,action", "token_hash", 3*_MAX_RESERVED),
    ("callbacks", "update_id,query_hash,run_id,action,state", "update_id", _MAX_RESERVED),
)


class RecoveryRequired(TelegramError):
    """Authority unavailable; no retry or external success asserted."""


@dataclass(frozen=True)
class Reservation:
    run_hash: str
    payload_hash: str


@dataclass(frozen=True)
class AnchorRecord:
    scope: str
    version: int
    epoch: int
    phase: str
    holder: str | None
    journal_digest: str | None
    clock_floor: int
    reservations: tuple[Reservation,...]
    operation: str | None = None
    recovery_ref: str | None = None


class IndependentAnchor(Protocol):
    """Trusted external contract, NOT an implementation.

    read(scope) must distinguish truly never-provisioned from lost/unavailable.
    compare_exchange must atomically commit at the independent durability
    boundary before returning True, only when expected exactly matches.
    The backend independently enforces monotonic version/epoch/floor,
    non-forgettable reservations and owner-scoped access; it retains change
    history and never resets/recreates a prior scope. Errors may be ambiguous.
    """

    def read(self, scope: str) -> AnchorRecord | None: ...
    def compare_exchange(self, scope: str, expected: AnchorRecord | None,
                         replacement: AnchorRecord) -> bool: ...


def recovery_scope(binding):
    """Stable one-to-one owner/bot/chat scope; not caller-selectable per run."""
    if not isinstance(binding,Binding) or not binding.enabled:
        raise RecoveryRequired("explicit owner binding required")
    return _hash(("dawn-telegram-recovery-v1",binding.bot_id,binding.owner_user_id,binding.chat_id))


def _sha(value):
    return type(value) is str and bool(_SHA.fullmatch(value))


def _valid(record, scope):
    if (type(record) is not AnchorRecord or record.scope != scope or not _sha(scope) or
            not _int(record.version,high=_MAX_ANCHOR_VERSION) or
            not _int(record.epoch,high=_MAX_ANCHOR_VERSION) or record.epoch > record.version or
            record.phase not in _PHASES or
            (record.holder is not None and
             (type(record.holder) is not str or not _HOLDER.fullmatch(record.holder))) or
            (record.journal_digest is not None and not _sha(record.journal_digest)) or
            not _int(record.clock_floor,low=0,high=2**52-1-_MAX_TTL) or
            (record.operation is not None and not _sha(record.operation)) or
            (record.recovery_ref is not None and not _sha(record.recovery_ref)) or
            type(record.reservations) is not tuple or len(record.reservations)>_MAX_RESERVED):
        raise RecoveryRequired("invalid external anchor record")
    if record.phase == "stable" and (record.journal_digest is None or record.operation is not None):
        raise RecoveryRequired("invalid stable anchor")
    if record.phase == "prepared" and (record.holder is None or record.journal_digest is None
                                       or record.operation is None):
        raise RecoveryRequired("invalid prepared anchor")
    if record.phase == "initializing" and (record.holder is None or record.operation is None):
        raise RecoveryRequired("invalid initialization anchor")
    if record.phase == "restore_locked" and record.holder is not None:
        raise RecoveryRequired("invalid locked anchor")
    pairs = []
    for reservation in record.reservations:
        if (type(reservation) is not Reservation or not _sha(reservation.run_hash)
                or not _sha(reservation.payload_hash)):
            raise RecoveryRequired("invalid durable reservation")
        pairs.append(reservation.run_hash)
    if pairs != sorted(set(pairs)):
        raise RecoveryRequired("ambiguous durable reservation history")
    return record


def _transition(old, new):
    _valid(new,new.scope)
    if old is None:
        if (new.version != 1 or new.epoch != 1 or new.phase != "initializing" or
                new.reservations or new.journal_digest is not None):
            raise RecoveryRequired("invalid initial anchor transition")
        return
    _valid(old,new.scope)
    if (new.version != old.version+1 or new.clock_floor < old.clock_floor or
            new.epoch not in (old.epoch,old.epoch+1) or
            not set(old.reservations) <= set(new.reservations)):
        raise RecoveryRequired("anchor high-water regression")
    if new.epoch != old.epoch and new.phase != "initializing":
        raise RecoveryRequired("rotation requires initialization phase")


def _directory(directory, *, pristine=False):
    p = Path(directory)
    if not p.is_absolute() or p.resolve(strict=True) != p:
        raise RecoveryRequired("canonical owner-supervisor directory required")
    _identity(p,directory=True)
    if pristine and any(p.iterdir()):
        raise RecoveryRequired("recovery requires a new pristine directory")
    return p


def _snapshot(transport):
    """Logical hash of every v0.5 delivery-journal table, schema and identity.

    Consistent read transaction under the original transport's authority lock.
    Frozen journal schema is pinned by the underlying authority seal. No SQL
    writes in this function, no synthesized receipt or token material output.
    """
    with transport._mutex:
        transport._guard()
        db=transport._db
        db.execute("BEGIN")
        try:
            schema=[tuple(row) for row in db.execute(
                "SELECT type,name,tbl_name,sql FROM sqlite_schema "
                "WHERE name NOT LIKE 'sqlite_%' ORDER BY type,name")]
            tables={r[1] for r in schema if r[0]=="table"}
            if tables!={r[0] for r in _TABLES}:
                raise RecoveryRequired("unsupported Telegram journal schema")
            contents=[]
            for name, fields, order, limit in _TABLES:
                columns=[r[1] for r in db.execute(f"PRAGMA table_info({name})")]
                if columns!=fields.split(","):
                    raise RecoveryRequired("unsupported Telegram journal columns")
                rows=[tuple(row) for row in db.execute(
                    f"SELECT {fields} FROM {name} ORDER BY {order} LIMIT {limit+1}")]
                if len(rows)>limit:
                    raise RecoveryRequired("journal inventory limit exceeded")
                for row in rows:
                    if any(type(v) not in (str,int,type(None)) or
                           type(v) is str and len(v)>16384 for v in row):
                        raise RecoveryRequired("malformed journal record")
                contents.append((name,rows))
            authority=contents[0][1]
            if len(authority)!=1 or authority[0][0]!=1 or authority[0][1]!=transport._stamp:
                raise RecoveryRequired("journal authority mismatch")
            floor=authority[0][2]
            if not _int(floor,low=0,high=2**52-1-_MAX_TTL):
                raise RecoveryRequired("invalid journal clock floor")
            pending=any(r[2]=="prepared" for r in contents[1][1]) or any(
                        r[4]=="checking" for r in contents[3][1])
            digest=_hash(("dawn-telegram-journal-v1",transport._stamp,schema,contents))
            db.execute("COMMIT")
        except BaseException:
            if db.in_transaction:
                db.execute("ROLLBACK")
            raise
        transport._guard()
        return digest,floor,pending


class TelegramRecoveryBoundary:
    """Single trusted supervisor session; fixture ingress/transport only.

    Never share its underlying transport or mutate its journal directly.
    A held external session is not an expiring lease. A crashed owner session
    must be reconciled explicitly. Recover only after old process termination
    or externally enforced fencing, not from a user/agent's claimed boolean.
    """

    def __init__(self, directory, binding, client, anchor: IndependentAnchor, *,
                 webhook_secret, clock=None, revalidate=None, ttl_seconds=_MAX_TTL,
                 initialize=False):
        self._setup(directory,binding,client,anchor,webhook_secret,clock,revalidate,ttl_seconds)
        if type(initialize) is not bool:
            raise RecoveryRequired("explicit initialization required")
        old=self._read()
        if initialize:
            _directory(self._path,pristine=True)
            if old is not None:
                raise RecoveryRequired("existing anchor cannot be reset")
            rec=AnchorRecord(self.scope,1,1,"initializing",self._holder,None,
                             self._clock_value(0),(),_hash(("initialize",self.scope)))
        else:
            if old is None:
                raise RecoveryRequired("independent anchor missing; no auto bootstrap")
            if old.phase!="stable" or old.holder is not None:
                raise RecoveryRequired("authority held or recovery required")
            rec=replace(old,version=old.version+1,holder=self._holder,
                        clock_floor=self._clock_value(old.clock_floor))
        self._cas(old,rec)
        self._open_transport(initialize)

    def _setup(self,directory,binding,client,anchor,webhook_secret,clock,revalidate,ttl):
        self.scope=recovery_scope(binding)
        self._path=_directory(directory)
        if (not callable(getattr(anchor,"read",None)) or
                not callable(getattr(anchor,"compare_exchange",None)) or
                type(webhook_secret) is not str or not _SECRET.fullmatch(webhook_secret) or
                not _int(ttl,high=_MAX_TTL) or (clock is not None and not callable(clock))):
            raise RecoveryRequired("trusted independent anchor and configuration required")
        self._anchor=anchor
        self._binding=binding
        self._client=client
        self._secret=webhook_secret
        self._clock=clock or (lambda: time.time_ns()//1_000_000_000)
        self._revalidate=revalidate
        self._ttl=ttl
        self._holder=secrets.token_hex(16)
        self._mutex=threading.RLock()
        self._record=None
        self._transport=None
        self._closed=False

    def _read(self):
        try:
            rec=self._anchor.read(self.scope)
            return None if rec is None else _valid(rec,self.scope)
        except Exception:
            raise RecoveryRequired("independent anchor unavailable or invalid") from None

    def _cas(self,old,new):
        _transition(old,new)
        try:
            # Never assume a failed/ambiguous CAS did not commit.
            if self._anchor.compare_exchange(self.scope,old,new) is not True:
                raise RecoveryRequired("independent anchor compare-exchange not confirmed")
            if self._read()!=new:
                raise RecoveryRequired("independent anchor readback not confirmed")
        except Exception:
            raise RecoveryRequired("independent anchor update not confirmed; no retry") from None
        self._record=new

    def _clock_value(self,floor):
        try:
            now=self._clock()
        except Exception:
            raise RecoveryRequired("trusted clock unavailable") from None
        if not _int(now,low=0,high=2**52-1-_MAX_TTL) or now<floor:
            raise RecoveryRequired("trusted clock high-water regression")
        return now

    def _transport_clock(self):
        # The frozen transport observes at least the already committed external floor.
        if self._record is None:
            raise RecoveryRequired("missing supervisor clock authority")
        return self._clock_value(self._record.clock_floor)

    def _open_transport(self,initialize):
        try:
            self._transport=TelegramTransport(
                self._path,self._binding,self._client,webhook_secret=self._secret,
                initialize=initialize,clock=self._transport_clock,revalidate=self._revalidate,
                ttl_seconds=self._ttl)
            digest,floor,pending=_snapshot(self._transport)
            prior=self._record
            if pending or (not initialize and (digest!=prior.journal_digest or floor>prior.clock_floor)):
                raise RecoveryRequired("journal does not match external committed checkpoint")
            now=self._clock_value(max(floor,prior.clock_floor))
            self._cas(prior,replace(prior,version=prior.version+1,phase="stable",
                                    journal_digest=digest,clock_floor=now,operation=None))
        except BaseException:
            self._mark_locked()
            self._shutdown()
            raise

    def _mark_locked(self):
        """Best-effort lock; lost CAS leaves persisted holder/phase fail closed."""
        old=self._record
        if old is None or old.holder!=self._holder:
            return
        try:
            if self._read()==old:
                self._cas(old,replace(old,version=old.version+1,phase="restore_locked",
                                      holder=None))
        except Exception:
            pass

    def _shutdown(self):
        try:
            if self._transport is not None:
                self._transport.close()
        finally:
            self._closed=True

    def _ready(self):
        old=self._record
        if (self._closed or old is None or old.phase!="stable" or old.holder!=self._holder
                or self._read()!=old):
            raise RecoveryRequired("supervisor is not current stable authority")
        try:
            digest,floor,pending=_snapshot(self._transport)
            if pending or digest!=old.journal_digest or floor>old.clock_floor:
                raise RecoveryRequired("runtime journal rolled back or changed")
            now=self._clock_value(old.clock_floor)
            if now>old.clock_floor:
                self._cas(old,replace(old,version=old.version+1,clock_floor=now))
            return now
        except BaseException:
            self._mark_locked()
            self._shutdown()
            raise

    def _prepare(self,operation,now,reservation=None):
        old=self._record
        reservations=old.reservations
        if reservation is not None:
            if len(reservations)>=_MAX_RESERVED:
                raise RecoveryRequired("durable reservation capacity reached; no forgetting")
            reservations=tuple(sorted((*reservations,reservation),key=lambda r:r.run_hash))
        rec=replace(old,version=old.version+1,phase="prepared",clock_floor=now,
                    reservations=reservations,operation=operation)
        try:
            self._cas(old,rec)
            if self._read()!=rec:
                raise RecoveryRequired("operation fence lost before dispatch")
            # Check again AFTER external reservation. This narrows the CAS
            # window but is not atomic with either transport or arbitrary disk
            # writes. Production must exclude every out-of-band writer/restore.
            digest,floor,pending=_snapshot(self._transport)
            if (digest!=rec.journal_digest or floor>rec.clock_floor or pending):
                raise RecoveryRequired("runtime journal changed during admission")
            return rec
        except BaseException:
            self._mark_locked()
            self._shutdown()
            raise

    def _finish(self,prepared):
        if self._read()!=prepared:
            raise RecoveryRequired("operation fence lost after dispatch")
        digest,floor,pending=_snapshot(self._transport)
        if pending:
            raise RecoveryRequired("runtime journal has unresolved operation")
        now=self._clock_value(max(floor,prepared.clock_floor))
        self._cas(prepared,replace(prepared,version=prepared.version+1,phase="stable",
                                  journal_digest=digest,clock_floor=now,operation=None))

    def send_digest(self,report,*,task_id=None):
        # Validate report and compute exactly the same content fingerprint as
        # the pinned v0.5 transport before reserving.
        try:
            data=_json(report)
            if len(data)>4*1024*1024:
                raise ValueError("report too large")
            report=json.loads(data)
        except (TypeError,ValueError,UnicodeError,RecursionError):
            raise RecoveryRequired("bounded JSON supervisor report required") from None
        run,text,target,merge=_digest_report(report,task_id,self._revalidate,self._secret)
        key=_hash(("dawn-recovery-run",self.scope,run))
        payload=_hash((text,target,merge))
        with self._mutex:
            now=self._ready()
            for reservation in self._record.reservations:
                if reservation.run_hash==key:
                    if reservation.payload_hash!=payload:
                        raise RecoveryRequired("run already reserved with different content")
                    # If recovery rotated away the old journal, the outcome is
                    # uncertain. Critically, do not call send even once again.
                    result=self._transport.delivery_status(run)
                    return result if result is not None else Delivery("uncertain",None,True)
            prepared=self._prepare(_hash(("send",key,payload)),now,Reservation(key,payload))
            try:
                result=self._transport.send_digest(report,task_id=task_id)
                self._finish(prepared)
                return result
            except BaseException:
                self._mark_locked()
                self._shutdown()
                raise

    def handle_webhook(self,raw_body,*,secret_header):
        # Early rejection only. Full sender/message/callback checks remain in
        # the unchanged transport; no external callback proof is synthesized.
        if (type(secret_header) is not str or not _SECRET.fullmatch(secret_header)
                or not hmac.compare_digest(secret_header,self._secret)
                or type(raw_body) is not bytes or len(raw_body)>_MAX_BODY):
            return Callback("denied")
        with self._mutex:
            now=self._ready()
            op=_hash(("callback",self.scope,sha256(raw_body).hexdigest()))
            prepared=self._prepare(op,now)
            try:
                result=self._transport.handle_webhook(raw_body,secret_header=secret_header)
                self._finish(prepared)
                return result
            except BaseException:
                self._mark_locked()
                self._shutdown()
                raise

    def delivery_status(self,run_id):
        if not _id(run_id):
            raise RecoveryRequired("invalid trusted run ID")
        with self._mutex:
            self._ready()
            result=self._transport.delivery_status(run_id)
            if result is not None:
                return result
            key=_hash(("dawn-recovery-run",self.scope,run_id))
            if any(r.run_hash==key for r in self._record.reservations):
                return Delivery("uncertain",None,True)
            return None

    def review_status(self,run_id):
        with self._mutex:
            self._ready()
            return self._transport.review_status(run_id)

    def close(self):
        with self._mutex:
            if self._closed:
                return
            try:
                self._ready()
                old=self._record
                self._cas(old,replace(old,version=old.version+1,holder=None))
            finally:
                self._shutdown()

    def __enter__(self):
        return self

    def __exit__(self,*_):
        self.close()

    @classmethod
    def recover(cls,directory,binding,client,anchor: IndependentAnchor,*,
                webhook_secret,approval_ref,authorize_recovery,clock=None,
                revalidate=None,ttl_seconds=_MAX_TTL):
        """New epoch only, after trusted owner approval and old-holder fencing.

        authorize_recovery(old, new_directory, approval_ref) is a *trusted
        owner-supervisor* integration. It must independently verify the owner
        decision, inspect uncertain effects and confirm that the old holder
        is terminated or fenced against any output. No free-text agent claim
        or Boolean from a callback establishes this authority. This fixture
        module does not supply such deployed authorization/fencing.
        """
        if not _id(approval_ref) or not callable(authorize_recovery):
            raise RecoveryRequired("trusted owner recovery authorization required")
        self=cls.__new__(cls)
        self._setup(directory,binding,client,anchor,webhook_secret,clock,revalidate,ttl_seconds)
        _directory(self._path,pristine=True)
        old=self._read()
        if old is None or (old.phase=="stable" and old.holder is None):
            raise RecoveryRequired("no locked or stranded authority to reconcile")
        now=self._clock_value(old.clock_floor)
        try:
            authorized=authorize_recovery(old,self._path,approval_ref) is True
        except Exception:
            authorized=False
        if not authorized:
            raise RecoveryRequired("owner recovery not authorized/fenced")
        ref=_hash(("recovery-approval",self.scope,old.version,str(self._path),
                   _identity(self._path,directory=True),approval_ref))
        rec=replace(old,version=old.version+1,epoch=old.epoch+1,phase="initializing",
                    holder=self._holder,clock_floor=now,
                    operation=_hash(("rotate",ref)),recovery_ref=ref)
        self._cas(old,rec)
        self._open_transport(True)
        return self
