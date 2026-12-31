"""Fixture-only Telegram transport contract; intent-only control.

No daemon, token lookup, bot creation, webhook setup, provider or Git action.
The built-in HTTP adapter is fixture-only: no default connection factory.
Live activation is blocked pending owner-supervisor recovery enforcement.
An owner must explicitly inject a bot token, a distinct webhook secret, private
chat/user IDs and a protected authority directory. Only the trusted supervisor
may submit reports or receive intents. The HTTP ingress must forward raw HTTPS
webhook bodies and the actual Telegram secret header (not client claims).

Telegram's sendMessage has no idempotency parameter. At most one local send
attempt is reserved per run, DURABLY BEFORE the request. Ambiguous outcomes
cannot be automatically retried. This is not exactly-once remote delivery.
"""
from __future__ import annotations

from contextlib import contextmanager, ExitStack
from dataclasses import dataclass
from hashlib import sha256
import fcntl
import hmac
import json
import math
import os
from pathlib import Path
import re
import secrets
import sqlite3
import ssl
import stat
import threading
import time

from .evidence import _merge_fingerprint

_ID = re.compile(r"[A-Za-z0-9_.:/-]{1,200}\Z")
_OID = re.compile(r"(?:[a-f0-9]{40}|[a-f0-9]{64})\Z")
_TOKEN = re.compile(r"dt1:[A-Za-z0-9_-]{32}\Z")
_SECRET = re.compile(r"[A-Za-z0-9_-]{32,256}\Z")
_BOT_TOKEN = re.compile(r"([1-9][0-9]{0,15}):[A-Za-z0-9_-]{16,256}\Z")
_CALLBACK_ID = re.compile(r"[A-Za-z0-9_-]{1,128}\Z")
_MAX_BODY = 256 * 1024
_MAX_ROWS = 1000
_MAX_TTL = 12 * 3600
_STATUSES = ("verified", "blocked", "failed", "unverified")
_LABELS = {"merge": "Смержить…", "revise": "Доработать…", "discard": "Откатить задачу…"}
_SCHEMA = """
CREATE TABLE authority(singleton INTEGER PRIMARY KEY CHECK(singleton=1),
 stamp TEXT NOT NULL, clock_floor INTEGER NOT NULL);
CREATE TABLE deliveries(run_id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL,
 state TEXT NOT NULL CHECK(state IN ('prepared','sent','uncertain')),
 message_id INTEGER UNIQUE, target TEXT, merge_fingerprint TEXT,
 deadline INTEGER NOT NULL, selected_action TEXT,
 CHECK((state='sent')=(message_id IS NOT NULL)));
CREATE TABLE buttons(token_hash TEXT PRIMARY KEY, run_id TEXT NOT NULL
 REFERENCES deliveries(run_id), action TEXT NOT NULL);
CREATE TABLE callbacks(update_id INTEGER PRIMARY KEY, query_hash TEXT UNIQUE NOT NULL,
 run_id TEXT NOT NULL REFERENCES deliveries(run_id), action TEXT NOT NULL,
 state TEXT NOT NULL CHECK(state IN ('checking','intent','stale','uncertain')));
"""


class TelegramError(ValueError):
    """No upstream error body, token or request URL is included."""


def _int(v, *, low=1, high=2**52-1):
    return type(v) is int and low <= v <= high


def _map(v):
    return v if type(v) is dict else {}


def _id(v):
    return type(v) is str and bool(_ID.fullmatch(v))


def _oid(v):
    return type(v) is str and bool(_OID.fullmatch(v))


def _json(v):
    return json.dumps(v, ensure_ascii=True, sort_keys=True, separators=(",", ":"),
                      allow_nan=False).encode("ascii")


def _hash(v):
    return sha256(_json(v)).hexdigest()


def _pairs(pairs):
    out = {}
    for k, v in pairs:
        if k in out:
            raise TelegramError("duplicate JSON key")
        out[k] = v
    return out


def _decode(raw):
    if type(raw) is not bytes or len(raw) > _MAX_BODY:
        raise TelegramError("invalid bounded JSON body")
    try:
        return json.loads(raw.decode("utf-8"), object_pairs_hook=_pairs,
                          parse_constant=lambda _: (_ for _ in ()).throw(
                              TelegramError("invalid JSON number")))
    except (UnicodeError, ValueError, RecursionError):
        raise TelegramError("invalid JSON body") from None


@dataclass(frozen=True)
class Binding:
    bot_id: int
    owner_user_id: int
    chat_id: int
    enabled: bool = False

    def __post_init__(self):
        if not (_int(self.bot_id) and _int(self.owner_user_id) and
                _int(self.chat_id) and self.owner_user_id == self.chat_id and
                self.bot_id != self.owner_user_id and type(self.enabled) is bool):
            raise TelegramError("explicit private owner binding required")


class TelegramHTTP:
    """Fixture-only Bot API protocol adapter, with no enabled network path.

    An explicit trusted fixture connection factory is needed to exercise
    the request/response contract. Never supply a real network factory
    until owner-supervisor journal recovery enforcement is independently
    implemented and reviewed. Opaque token is injected, never discovered.
    Errors omit upstream URL/headers/body.
    """

    def __init__(self, token, *, timeout=15, fixture_connection=None):
        match = _BOT_TOKEN.fullmatch(token) if type(token) is str else None
        if (not match or not _int(int(match[1])) or not _int(timeout, high=60) or
                (fixture_connection is not None and not callable(fixture_connection))):
            raise TelegramError("valid injected bot configuration required")
        self.bot_id = int(match[1])
        self.__token = token
        self._timeout = timeout
        self._fixture_connection = fixture_connection

    def call(self, method, fields):
        if method not in {"getMe", "getChat", "sendMessage", "answerCallbackQuery"}:
            raise TelegramError("unsupported Bot API method")
        if self._fixture_connection is None:
            raise TelegramError("live Telegram disabled pending recovery enforcement")
        conn = None
        try:
            conn = self._fixture_connection("api.telegram.org", 443,
                    timeout=self._timeout, context=ssl.create_default_context())
            conn.set_debuglevel(0)
            conn.request("POST", f"/bot{self.__token}/{method}",
                         body=_json(fields),
                         headers={"Content-Type": "application/json",
                                  "Accept": "application/json"})
            response = conn.getresponse()
            if response.status != 200:
                raise TelegramError("Bot API response not confirmed")
            body = _decode(response.read(_MAX_BODY + 1))
            if type(body) is not dict or body.get("ok") is not True or "result" not in body:
                raise TelegramError("Bot API response not confirmed")
            return body["result"]
        except Exception:
            raise TelegramError("Bot API request not confirmed") from None
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass


@dataclass(frozen=True)
class Delivery:
    status: str
    message_id: int | None = None
    duplicate: bool = False


@dataclass(frozen=True)
class Callback:
    status: str
    acknowledged: bool = False
    intent: dict | None = None
    executed: bool = False


def _identity(path, *, directory=False):
    st = path.lstat()
    kind = stat.S_ISDIR if directory else stat.S_ISREG
    if (not kind(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077 or
            not directory and st.st_nlink != 1):
        raise TelegramError("private canonical authority storage required")
    return st.st_dev, st.st_ino


def _newfile(path):
    return os.open(path, os.O_RDWR | os.O_CREAT | os.O_EXCL |
                   os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)


def _same_id(a, b):
    return type(a) is int and a == b


def _target(row, run):
    if (type(row) is not dict or row.get("run_id") != run or
            not _id(row.get("task_id")) or not _id(row.get("worktree_id")) or
            not _oid(row.get("commit")) or row.get("status") not in _STATUSES or
            row.get("simulated") is not False):
        return None
    target = {k: row[k] for k in ("run_id", "task_id", "worktree_id", "commit")}
    if row.get("base_commit") is not None:
        if not _oid(row["base_commit"]):
            return None
        target["base_commit"] = row["base_commit"]
    return target


def _alias(secret, kind, *ids):
    # Even if a malformed supervisor identifier looks like a path or credential,
    # no original identifier leaves the host. HMAC avoids trivial dictionary
    # recovery of identifier values from public digest aliases. Rotation yields
    # a different alias; existing run reservations are still never resent.
    return kind + "-" + hmac.new(secret.encode("ascii"),
        _json(("dawn-digest-alias-v1", kind, *ids)), sha256).hexdigest()[:20]


def _digest_report(report, selected, revalidate, secret):
    """Trusted report projection. Never relay raw IDs, logs, paths or reasons."""
    if type(report) is not dict or not _id(report.get("run_id")):
        raise TelegramError("invalid supervisor report")
    if report.get("simulated") is not False:
        raise TelegramError("live delivery requires a non-simulated report")
    run, rows, counts = report["run_id"], report.get("tasks"), report.get("counts")
    mode = report.get("verification_mode")
    if (mode not in ("independent_records", "legacy_manifest") or
            type(rows) is not list or len(rows) > _MAX_ROWS or type(counts) is not dict or
            not _int(report.get("requested"), low=0, high=_MAX_ROWS) or
            report["requested"] != len(rows)):
        raise TelegramError("invalid report shape")
    observed = dict.fromkeys(_STATUSES, 0)
    index = {}
    independently_confirmed = set()
    for row in rows:
        if (type(row) is not dict or row.get("run_id") != run or
                not _id(row.get("task_id")) or row["task_id"] in index or
                row.get("status") not in _STATUSES or row.get("simulated") is not False):
            raise TelegramError("invalid report task")
        index[row["task_id"]] = row
        observed[row["status"]] += 1
        if (mode == "independent_records" and _target(row,run) is not None and
                _merge_fingerprint(row) is not None):
            independently_confirmed.add(row["task_id"])
    independent = len(independently_confirmed)
    if (set(counts) != set(_STATUSES) or
            any(not _int(counts[k], low=0, high=_MAX_ROWS) or
                counts[k] != observed[k] for k in _STATUSES)):
        raise TelegramError("inconsistent report counters")
    if (mode == "independent_records" and
            (not _int(report.get("independently_verified"), low=0, high=_MAX_ROWS) or
             report["independently_verified"] != independent)):
        raise TelegramError("inconsistent independent verification counter")
    changes, cost = _map(report.get("changes")), _map(report.get("cost"))
    count, known = changes.get("count"), changes.get("known_count")
    files = (str(count) if _int(count, low=0, high=10**9) else
             f"не менее {known} (неполные данные)" if _int(known, low=0, high=10**9)
             else "неизвестно")
    usd = cost.get("usd")
    measured = (cost.get("status") == "measured" and type(cost.get("source")) is str
                and bool(cost["source"].strip()) and type(usd) in (int, float)
                and 0 <= usd <= 10**15 and math.isfinite(usd))
    price = (("< $0.000001" if 0 < usd < .000001 else f"${usd:g}")
             if measured else "неизвестны")
    elapsed = report.get("elapsed_wall_seconds")
    duration = "неизвестно"
    if (type(elapsed) in (int, float) and 0 <= elapsed <= 10**12 and
            math.isfinite(elapsed)):
        duration = f"{int(elapsed)//3600}ч {int(elapsed)//60%60}м"
    verified = observed["verified"]
    proof_gap = verified-independent if mode == "independent_records" else 0
    lines = ["☕ DAWN · Итоги смены", f"Смена: {_alias(secret, 'run', run)}",
             (f"Независимо подтверждено: {independent}/{len(rows)}"
              if mode == "independent_records" else
              f"Совпавшие записи: {verified}/{len(rows)} (не независимая проверка)"),
             f"Блокеры: {observed['blocked']} · Ошибки: {observed['failed']} · "
             f"Без подтверждения: {observed['unverified']+proof_gap}",
             f"Файлы: {files} · Время: {duration} · Расходы: {price}",
             "Снимок отчёта; состояние могло измениться. Видео не приложено."]
    if proof_gap:
        lines.append(f"Без строгой аттестации среди отмеченных проверенными: {proof_gap}.")
    # All outbound identifiers are derived aliases; actual IDs stay local.
    needs = [_alias(secret,"task",run,r["task_id"]) for r in rows
             if r["status"] != "verified" or
                (mode == "independent_records" and
                 r["task_id"] not in independently_confirmed)]
    if needs:
        lines += ["Требуют внимания: " + ", ".join(needs[:5])]
        if len(needs) > 5:
            lines += [f"И ещё {len(needs)-5}."]
    target, fingerprint = None, None
    if selected is not None:
        if not _id(selected) or selected not in index:
            raise TelegramError("selected task not present")
        target = _target(index[selected], run)
        if target is not None and callable(revalidate):
            if mode == "independent_records":
                fingerprint = _merge_fingerprint(index[selected])
            lines += [f"Решение для задачи: {_alias(secret,'task',run,selected)} "
                      f"@ {_alias(secret,'rev',run,selected,target['commit'])}",
                      "Кнопки создают только запрос на локальное рассмотрение."]
        else:
            target = None
            lines += ["Для выбранной задачи пока нет проверяемого решения."]
    message = "\n".join(lines)
    # Limit UTF-16 units conservatively (Telegram's documented 4096 characters).
    if not 1 <= len(message.encode("utf-16-le")) // 2 <= 4096:
        raise TelegramError("digest text exceeds limit")
    return run, message, target, fingerprint


class TelegramTransport:
    """Single protected authority: explicit init, no automatic DB bootstrap.

    Injected client is fixture-only until independent recovery enforcement
    exists: TelegramHTTP with a trusted fixture connection, or a trusted test
    double with .call. No default live connection is provided.
    Revalidate(target) must fetch fresh trusted scheduler/Git/evidence state.
    No action applies to a project. The returned intent is only a review request.
    """

    def __init__(self, directory, binding, client, *, webhook_secret,
                 revalidate=None, initialize=False, ttl_seconds=_MAX_TTL,
                 clock=None):
        if not isinstance(binding, Binding) or not binding.enabled:
            raise TelegramError("Telegram delivery requires explicit owner opt-in")
        if (getattr(client, "bot_id", None) != binding.bot_id or
                not callable(getattr(client, "call", None)) or
                type(webhook_secret) is not str or not _SECRET.fullmatch(webhook_secret) or
                type(initialize) is not bool or not _int(ttl_seconds, high=_MAX_TTL) or
                (revalidate is not None and not callable(revalidate))):
            raise TelegramError("invalid trusted Telegram configuration")
        path = Path(directory)
        if not path.is_absolute() or path.resolve(strict=True) != path:
            raise TelegramError("absolute canonical private directory required")
        self._root, self._binding, self._client = path, binding, client
        self._secret = webhook_secret
        self._clock = clock or (lambda: time.time_ns() // 1_000_000_000)
        self._ttl = ttl_seconds
        self._revalidate = revalidate
        self._mutex = threading.RLock()
        self._closed = False
        self._lockpath, self._dbpath, self._marker = (
            path/"authority.lock", path/"delivery.db", path/"authority.seal")
        self._stack = ExitStack()
        try:
            self._dir_id = _identity(path, directory=True)
            if initialize:
                if any(path.iterdir()):
                    raise TelegramError("initialization requires an empty authority directory")
                fd = _newfile(self._lockpath)
            else:
                for p in (self._lockpath, self._dbpath, self._marker):
                    _identity(p)
                fd = os.open(self._lockpath, os.O_RDWR|os.O_NOFOLLOW|os.O_CLOEXEC)
            self._stack.callback(os.close, fd)
            fcntl.flock(fd, fcntl.LOCK_EX|fcntl.LOCK_NB)
            self._lock_id = _identity(self._lockpath)
            st = os.fstat(fd)
            if (st.st_dev, st.st_ino) != self._lock_id:
                raise TelegramError("authority lock replaced")
            if initialize:
                os.close(_newfile(self._dbpath))
            self._db_id = _identity(self._dbpath)
            # Explicit mode=rw prevents sqlite silently recreating lost history.
            self._db = sqlite3.connect(self._dbpath.as_uri()+"?mode=rw",
                    uri=True, isolation_level=None, check_same_thread=False)
            self._stack.callback(self._db.close)
            self._db.row_factory = sqlite3.Row
            self._db.execute("PRAGMA foreign_keys=ON")
            self._db.execute("PRAGMA synchronous=FULL")
            if initialize:
                self._db.executescript(_SCHEMA)
            if ([tuple(r) for r in self._db.execute("PRAGMA integrity_check")] != [("ok",)] or
                    self._db.execute("PRAGMA foreign_key_check").fetchone() is not None):
                raise TelegramError("delivery history integrity failed")
            schema = [tuple(r) for r in self._db.execute(
                "SELECT type,name,tbl_name,sql FROM sqlite_schema "
                "WHERE name NOT LIKE 'sqlite_%' ORDER BY type,name")]
            if not schema:
                raise TelegramError("missing delivery history schema")
            self._stamp = _hash(("dawn-telegram-v1", self._dir_id, self._lock_id,
                            self._db_id, schema, binding.bot_id, binding.chat_id,
                            binding.owner_user_id))
            if initialize:
                with self._write():
                    self._db.execute("INSERT INTO authority VALUES (1,?,0)", (self._stamp,))
                with os.fdopen(_newfile(self._marker), "wb") as f:
                    f.write((self._stamp+"\n").encode("ascii"))
                    f.flush()
                    os.fsync(f.fileno())
                dfd = os.open(path, os.O_RDONLY|os.O_DIRECTORY|os.O_CLOEXEC)
                try:
                    os.fsync(dfd)
                finally:
                    os.close(dfd)
            self._seal_id = _identity(self._marker)
            self._guard()
            with self._write():
                row = self._db.execute("SELECT stamp FROM authority WHERE singleton=1").fetchone()
                if row is None or row["stamp"] != self._stamp:
                    raise TelegramError("delivery history authority mismatch")
                self._db.execute("UPDATE deliveries SET state='uncertain' WHERE state='prepared'")
                self._db.execute("UPDATE callbacks SET state='uncertain' WHERE state='checking'")
        except BaseException:
            self._closed = True
            self._stack.close()
            raise

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def close(self):
        with self._mutex:
            if not self._closed:
                self._closed = True
                self._stack.close()

    def _guard(self):
        if self._closed:
            raise TelegramError("transport closed")
        if (_identity(self._root, directory=True) != self._dir_id or
                _identity(self._lockpath) != self._lock_id or
                _identity(self._dbpath) != self._db_id or
                _identity(self._marker) != self._seal_id):
            raise TelegramError("delivery authority changed")
        fd = os.open(self._marker, os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK|os.O_CLOEXEC)
        try:
            st = os.fstat(fd)
            if ((st.st_dev, st.st_ino) != self._seal_id or
                    os.read(fd, 66) != (self._stamp+"\n").encode("ascii")):
                raise TelegramError("delivery authority changed")
        finally:
            os.close(fd)

    @contextmanager
    def _write(self):
        self._db.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            self._db.execute("ROLLBACK")
            raise
        else:
            self._db.execute("COMMIT")

    def _now(self):
        now = self._clock()
        floor = self._db.execute("SELECT clock_floor FROM authority WHERE singleton=1").fetchone()[0]
        if not _int(now, low=0, high=2**52-1-_MAX_TTL) or now < floor:
            raise TelegramError("trusted clock rollback; manual review required")
        self._db.execute("UPDATE authority SET clock_floor=? WHERE singleton=1", (now,))
        return now

    def _is_chat(self, chat):
        return (type(chat) is dict and chat.get("type") == "private" and
                _same_id(chat.get("id"), self._binding.chat_id))

    def _is_bot(self, user):
        return (type(user) is dict and user.get("is_bot") is True and
                _same_id(user.get("id"), self._binding.bot_id))

    def _preflight(self):
        if not self._is_bot(self._client.call("getMe", {})):
            raise TelegramError("bot identity mismatch")
        if not self._is_chat(self._client.call("getChat", {"chat_id": self._binding.chat_id})):
            raise TelegramError("private chat identity mismatch")

    def send_digest(self, report, *, task_id=None):
        """Explicit one-attempt-per-run operation; no auto retries or media."""
        run, text, target, merge = _digest_report(report, task_id, self._revalidate, self._secret)
        fingerprint = _hash((text, target, merge))
        with self._mutex:
            self._guard()
            prior = self._db.execute("SELECT * FROM deliveries WHERE run_id=?", (run,)).fetchone()
            if prior:
                if prior["fingerprint"] != fingerprint:
                    raise TelegramError("digest already reserved with different content")
                return Delivery("uncertain" if prior["state"]=="prepared" else prior["state"],
                                prior["message_id"], True)
            with self._write():
                self._now()
            # These read-only Bot API calls validate identity before any content send.
            try:
                self._preflight()
            except Exception:
                raise TelegramError("Telegram identity preflight not confirmed") from None
            self._guard()
            buttons = []
            with self._write():
                now = self._now()
                self._db.execute("INSERT INTO deliveries VALUES (?,?, 'prepared',NULL,?,?,?,NULL)",
                                 (run,fingerprint,None if target is None else _json(target).decode(),
                                  merge,now+self._ttl))
                if target:
                    for action, label in _LABELS.items():
                        if action == "merge" and merge is None:
                            continue
                        token = "dt1:" + secrets.token_urlsafe(24)
                        self._db.execute("INSERT INTO buttons VALUES (?,?,?)",
                                         (_hash(token),run,action))
                        buttons.append([{"text":label,"callback_data":token}])
            payload = {"chat_id": self._binding.chat_id, "text": text,
                       "protect_content": True, "link_preview_options": {"is_disabled": True}}
            if buttons:
                payload["reply_markup"] = {"inline_keyboard": buttons}
            try:
                self._guard()
                result = self._client.call("sendMessage", payload)
                if (type(result) is not dict or not self._is_chat(result.get("chat")) or
                        not self._is_bot(result.get("from")) or
                        not _int(result.get("message_id"))):
                    raise TelegramError("delivery result identity not confirmed")
                mid = result["message_id"]
            except Exception:
                self._guard()
                with self._write():
                    self._db.execute("UPDATE deliveries SET state='uncertain' WHERE run_id=?", (run,))
                return Delivery("uncertain")
            self._guard()
            # If this commit fails AFTER send, prepared remains uncertain on restart.
            with self._write():
                self._db.execute("UPDATE deliveries SET state='sent',message_id=? WHERE run_id=?",
                                 (mid,run))
            return Delivery("sent", mid)

    def delivery_status(self, run_id):
        """Trusted local inspection. An uncertain attempt cannot be resent."""
        if not _id(run_id):
            raise TelegramError("invalid run ID")
        with self._mutex:
            self._guard()
            row = self._db.execute("SELECT state,message_id FROM deliveries WHERE run_id=?",
                                   (run_id,)).fetchone()
            if row is None:
                return None
            return Delivery("uncertain" if row["state"]=="prepared" else row["state"],
                            row["message_id"], True)

    def review_status(self, run_id):
        """Audit-only selected action/target and status; never an authorization.

        Reveals no callback token, query ID, secret or source text. If the
        process died after a button choice, the supervisor can see the prior
        decision but must reconcile it manually without replay.
        """
        if not _id(run_id):
            raise TelegramError("invalid run ID")
        with self._mutex:
            self._guard()
            row = self._db.execute(
                "SELECT d.target,c.action,c.state FROM callbacks c "
                "JOIN deliveries d USING(run_id) WHERE c.run_id=?", (run_id,)).fetchone()
            if row is None:
                return None
            return {"target":json.loads(row["target"]), "action":row["action"],
                    "status":row["state"], "authorization":"audit_only",
                    "confirmation_required":True, "executed":False}

    def _ack(self, query_id, accepted):
        try:
            return self._client.call("answerCallbackQuery", {
                "callback_query_id": query_id,
                "text": ("Запрос на рассмотрение. Ничего не изменено."
                         if accepted else "Кнопка недоступна. Ничего не изменено."),
                "cache_time": 0}) is True
        except Exception:
            return False

    def handle_webhook(self, raw_body, *, secret_header):
        """Validate incoming authenticated HTTPS webhook; never execute action.

        A failed/replayed/expired callback returns no intent. A Telegram ack
        closes the button spinner; it is not a merge confirmation.
        """
        if (type(secret_header) is not str or not _SECRET.fullmatch(secret_header)
                or not hmac.compare_digest(secret_header, self._secret)):
            return Callback("denied")
        try:
            update = _decode(raw_body)
        except TelegramError:
            return Callback("denied")
        # Update envelope must contain just its ID and one callback event.
        if (type(update) is not dict or set(update) != {"update_id","callback_query"} or
                not _int(update["update_id"], low=0)):
            return Callback("ignored")
        q = _map(update["callback_query"])
        sender, msg = _map(q.get("from")), _map(q.get("message"))
        query_id, token = q.get("id"), q.get("data")
        if (not _same_id(sender.get("id"), self._binding.owner_user_id) or
                sender.get("is_bot") is not False or
                not self._is_chat(msg.get("chat")) or not self._is_bot(msg.get("from")) or
                not _int(msg.get("date")) or not _int(msg.get("message_id")) or
                "inline_message_id" in q or "game_short_name" in q or
                type(query_id) is not str or not _CALLBACK_ID.fullmatch(query_id)):
            return Callback("denied")
        with self._mutex:
            self._guard()
            result = self._consume(update["update_id"], query_id, token, msg["message_id"])
            self._guard()
            return Callback(result.status, self._ack(query_id, result.intent is not None),
                            result.intent)

    def _consume(self, update_id, query_id, token, message_id):
        if type(token) is not str or not _TOKEN.fullmatch(token):
            return Callback("rejected")
        query_hash = _hash(query_id)
        with self._write():
            try:
                now = self._now()
            except TelegramError:
                return Callback("clock_error")
            row = self._db.execute(
                "SELECT d.*,b.action FROM buttons b JOIN deliveries d USING(run_id) WHERE token_hash=?",
                (_hash(token),)).fetchone()
            if (row is None or row["state"] != "sent" or row["message_id"] != message_id or
                    row["selected_action"] is not None or now >= row["deadline"] or
                    not callable(self._revalidate)):
                return Callback("rejected")
            if self._db.execute("SELECT 1 FROM callbacks WHERE update_id=? OR query_hash=?",
                                (update_id,query_hash)).fetchone():
                return Callback("replay")
            # Durable single choice for the entire button group, before revalidation.
            self._db.execute("UPDATE deliveries SET selected_action=? WHERE run_id=?",
                             (row["action"],row["run_id"]))
            self._db.execute("INSERT INTO callbacks VALUES (?,?,?,?, 'checking')",
                             (update_id,query_hash,row["run_id"],row["action"]))
        target = json.loads(row["target"])
        valid = False
        try:
            fresh = self._revalidate(dict(target))
            valid = _target(fresh,row["run_id"]) == target
            if row["action"] == "merge":
                valid = valid and row["merge_fingerprint"] == _merge_fingerprint(fresh)
        except Exception:
            valid = False
        self._guard()
        with self._write():
            try:
                valid = self._now() < row["deadline"] and valid
            except TelegramError:
                valid = False
            self._db.execute("UPDATE callbacks SET state=? WHERE update_id=?",
                             ("intent" if valid else "stale",update_id))
        if not valid:
            return Callback("stale")
        intent = {**target, "action":row["action"], "authorization":"intent_only",
                  "confirmation_required":True, "executed":False,
                  "decision_fingerprint":row["merge_fingerprint"] if row["action"]=="merge" else None}
        return Callback("intent", intent=intent)
