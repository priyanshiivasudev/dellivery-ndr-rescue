"""Persistent store. Conversation state, messages, timeline, tool executions, escalations, opt-outs, leases.

SQLite is the default (local development, tests, single instance). Passing a postgres:// URL (DATABASE_URL) uses
PostgreSQL instead with the same SQL: this module translates the few dialect differences in one place.

The TMS API key is stored encrypted (Fernet, key derived from SECRET_KEY) and only decrypted when a TMS
client is built; it is never written to logs, timelines, or prompts. Customer phone numbers are stored
masked; the web-chat channel does not need them.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken

from . import trace

STATES = [
    "INITIALIZED",
    "CONTACTED",
    "AWAITING_RESPONSE",
    "COLLECTING_INFORMATION",
    "VALIDATING",
    "AWAITING_CONFIRMATION",
    "EXECUTING_ACTION",
    "VERIFYING_ACTION",
    "RESOLVED",
    "REFUSED",
    "ESCALATED",
    "OPTED_OUT",
    "CLOSED",
]
TERMINAL = {"RESOLVED", "REFUSED", "OPTED_OUT", "CLOSED"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS conversations(
  id TEXT PRIMARY KEY, awb TEXT NOT NULL, ndr_id TEXT, brand TEXT, reason_code TEXT, remark TEXT,
  state TEXT NOT NULL, workflow TEXT, language TEXT, customer_first_name TEXT, phone_masked TEXT, city TEXT,
  item TEXT, key_enc TEXT, key_hash TEXT, entities TEXT DEFAULT '{}', pending TEXT DEFAULT '{}', shipment_ctx TEXT DEFAULT '{}',
  human_owner TEXT, prior_state TEXT, outcome TEXT, misunderstood INTEGER DEFAULT 0,
  reminder_sent INTEGER DEFAULT 0, reminder_due_at TEXT, handoff_due_at TEXT, opted_out INTEGER DEFAULT 0,
  source TEXT, created_at TEXT, contacted_at TEXT, last_customer_at TEXT, last_agent_at TEXT, resolved_at TEXT, updated_at TEXT,
  review_flag TEXT, delivered_at TEXT, delivery_checked_at TEXT,
  customer_hash TEXT, opt_out_ack_sent INTEGER DEFAULT 0, ndr_key TEXT, ndr_ident TEXT);
CREATE INDEX IF NOT EXISTS ix_conv_awb ON conversations(awb);
CREATE INDEX IF NOT EXISTS ix_conv_state ON conversations(state);
CREATE TABLE IF NOT EXISTS messages(
  id INTEGER PRIMARY KEY AUTOINCREMENT, conv_id TEXT NOT NULL, role TEXT NOT NULL, text TEXT NOT NULL, lang TEXT,
  client_msg_id TEXT, meta TEXT DEFAULT '{}', at TEXT NOT NULL);
CREATE UNIQUE INDEX IF NOT EXISTS ux_msg_client ON messages(conv_id, client_msg_id) WHERE client_msg_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS ix_msg_conv ON messages(conv_id, id);
CREATE TABLE IF NOT EXISTS timeline(
  id INTEGER PRIMARY KEY AUTOINCREMENT, conv_id TEXT, awb TEXT NOT NULL, at TEXT NOT NULL, kind TEXT NOT NULL, detail TEXT DEFAULT '{}');
CREATE INDEX IF NOT EXISTS ix_tl_awb ON timeline(awb, id);
CREATE TABLE IF NOT EXISTS tool_runs(
  id INTEGER PRIMARY KEY AUTOINCREMENT, conv_id TEXT NOT NULL, awb TEXT NOT NULL, tool TEXT NOT NULL, action_key TEXT NOT NULL,
  idem_key TEXT, request TEXT, status TEXT NOT NULL, response TEXT, error TEXT, attempts INTEGER DEFAULT 0,
  created_at TEXT, updated_at TEXT, UNIQUE(conv_id, action_key));
CREATE TABLE IF NOT EXISTS escalations(
  id INTEGER PRIMARY KEY AUTOINCREMENT, conv_id TEXT NOT NULL, awb TEXT, reason TEXT, blocking INTEGER DEFAULT 1,
  status TEXT DEFAULT 'open', owner TEXT, context TEXT DEFAULT '{}', created_at TEXT, resolved_at TEXT);
CREATE TABLE IF NOT EXISTS webhook_events(event_id TEXT PRIMARY KEY, received_at TEXT);  -- legacy, unused
-- Durable NDR event lifecycle: received -> processing -> processed | failed (retry with backoff) | dead (needs ops).
CREATE TABLE IF NOT EXISTS ingest_events(
  event_id TEXT PRIMARY KEY, source TEXT NOT NULL, awb TEXT NOT NULL, key_enc TEXT, status TEXT NOT NULL,
  attempts INTEGER DEFAULT 0, last_error TEXT, conv_id TEXT, locked_at TEXT, next_attempt_at TEXT,
  received_at TEXT, updated_at TEXT, hook_event_id TEXT, ndr_key TEXT, ndr_ident TEXT);
CREATE INDEX IF NOT EXISTS ix_events_status ON ingest_events(status, next_attempt_at);
CREATE TABLE IF NOT EXISTS llm_usage(
  id INTEGER PRIMARY KEY AUTOINCREMENT, conv_id TEXT, in_tokens INTEGER, out_tokens INTEGER, cost_inr REAL, at TEXT);
-- Opt-out suppression list. Keys are per TMS tenant: one per shipment and one per (hashed) customer phone.
CREATE TABLE IF NOT EXISTS suppressions(skey TEXT PRIMARY KEY, at TEXT NOT NULL);
-- Outbound messages for a real channel: one row per message, so a retry can never send it twice.
CREATE TABLE IF NOT EXISTS outbox(
  message_id INTEGER PRIMARY KEY, conv_id TEXT NOT NULL, purpose TEXT, status TEXT NOT NULL, attempts INTEGER DEFAULT 0,
  provider_id TEXT, error TEXT, next_at TEXT, created_at TEXT, updated_at TEXT);
-- Facts about this database itself (when it was created, whether an operator armed automation).
CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT NOT NULL);
-- Cross-process leases: serialise work on one conversation / shipment without holding a database transaction.
CREATE TABLE IF NOT EXISTS locks(name TEXT PRIMARY KEY, owner TEXT NOT NULL, expires_at TEXT NOT NULL);
"""

# columns added after the first release: (table, column, definition)
ADDED_COLUMNS = [
    ("conversations", "delivered_at", "TEXT"),
    ("conversations", "delivery_checked_at", "TEXT"),
    ("conversations", "customer_hash", "TEXT"),
    ("conversations", "opt_out_ack_sent", "INTEGER DEFAULT 0"),
    ("ingest_events", "hook_event_id", "TEXT"),
    ("conversations", "ndr_key", "TEXT"),
    ("conversations", "ndr_ident", "TEXT"),
    ("ingest_events", "ndr_key", "TEXT"),
    ("ingest_events", "ndr_ident", "TEXT"),
    ("conversations", "phone_enc", "TEXT"),
    ("conversations", "voice_called_at", "TEXT"),
]
# Backstop for the lease in Agent.start: two ingestion workers can never both create a conversation for one NDR.
# Created after the columns exist. Older rows have no ndr_key, so upgrading an existing database cannot violate it.
INDEXES = [
    "CREATE UNIQUE INDEX IF NOT EXISTS ux_conv_ndr ON conversations(key_hash, ndr_key) WHERE ndr_key IS NOT NULL",
    "CREATE INDEX IF NOT EXISTS ix_events_awb ON ingest_events(awb)",
]
SERIAL_TABLES = ("messages", "timeline", "tool_runs", "escalations", "llm_usage")


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _fernet() -> Fernet:
    secret = os.getenv("SECRET_KEY") or "dev-insecure-secret-change-me"
    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(secret.encode()).digest()))


def encrypt(s: str) -> str:
    return _fernet().encrypt(s.encode()).decode()


def decrypt(s: str) -> str | None:
    try:
        return _fernet().decrypt(s.encode()).decode()
    except (InvalidToken, ValueError):
        return None


def key_hash(api_key: str) -> str:
    return hashlib.sha256(api_key.encode()).hexdigest()[:16]


def customer_hash(phone: str | None) -> str | None:
    """Keyed hash of a phone number: lets an opt-out follow the customer without storing the number."""
    digits = "".join(ch for ch in str(phone or "") if ch.isdigit())[-10:]
    if len(digits) < 10:
        return None
    secret = os.getenv("SECRET_KEY") or "dev-insecure-secret-change-me"
    return hmac.new(secret.encode(), digits.encode(), hashlib.sha256).hexdigest()[:32]


JSON_COLS = {"entities", "pending", "shipment_ctx", "meta", "detail", "request", "response", "context", "ndr_ident"}


def _row(r) -> dict | None:
    if r is None:
        return None
    d = {k: (int(v) if isinstance(v, Decimal) and v == int(v) else float(v) if isinstance(v, Decimal) else v) for k, v in dict(r).items()}
    for k in JSON_COLS & d.keys():
        if isinstance(d[k], str):
            try:
                d[k] = json.loads(d[k])
            except ValueError:
                pass
    return d


class Busy(Exception):
    """Another worker holds the lease and did not release it in time."""


class Store:
    def __init__(self, path: str):
        self.path = path
        self.postgres = path.startswith(("postgres://", "postgresql://"))
        if not self.postgres and path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._local = threading.local()
        self._init_schema()
        self.x("INSERT OR IGNORE INTO meta(k,v) VALUES('created_at',?)", (now(),))
        # opt-outs recorded before the suppression list existed must keep holding
        self.x(
            "INSERT OR IGNORE INTO suppressions(skey,at) SELECT 'awb:' || key_hash || ':' || awb, COALESCE(updated_at,'') "
            "FROM conversations WHERE opted_out=1 AND key_hash IS NOT NULL"
        )

    def _init_schema(self) -> None:
        """Create missing tables, then apply additive, non-destructive upgrades. Safe to run on every start."""
        if not self.postgres:
            with self.conn() as c:
                c.executescript(SCHEMA)
                have = {t: {r["name"] for r in c.execute(f"PRAGMA table_info({t})")} for t, _, _ in ADDED_COLUMNS}
                for table, col, ddl in ADDED_COLUMNS:
                    if col not in have[table]:
                        c.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")
                for stmt in INDEXES:
                    c.execute(stmt)
            return
        ddl = re.sub(r"--[^\n]*", "", SCHEMA).replace("INTEGER PRIMARY KEY AUTOINCREMENT", "BIGSERIAL PRIMARY KEY")
        ddl = re.sub(r"\bTEXT\b", 'TEXT COLLATE "C"', ddl).replace(" REAL", " DOUBLE PRECISION")  # ISO timestamps sort bytewise
        with self.conn() as c:
            with c.transaction():
                c.execute("SELECT pg_advisory_xact_lock(727274)")  # concurrent starts must not race on CREATE TABLE
                for stmt in filter(str.strip, ddl.split(";")):
                    c.execute(stmt)
                for table, col, kind in ADDED_COLUMNS:
                    kind = kind.replace("TEXT", 'TEXT COLLATE "C"')
                    c.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {col} {kind}")
                for stmt in INDEXES:
                    c.execute(stmt)

    def _connect(self):
        if self.postgres:
            import psycopg  # only needed when DATABASE_URL points at PostgreSQL
            from psycopg.rows import dict_row

            return psycopg.connect(self.path, autocommit=True, row_factory=dict_row, connect_timeout=10)
        c = sqlite3.connect(self.path, timeout=30, isolation_level=None, check_same_thread=False)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("PRAGMA synchronous=NORMAL")
        return c

    @contextmanager
    def conn(self):
        c = getattr(self._local, "c", None)
        if c is None or (self.postgres and (c.closed or c.broken)):
            c = self._local.c = self._connect()
        yield c

    def _sql(self, sql: str) -> str:
        if not self.postgres:
            return sql
        sql = sql.replace("%", "%%").replace("?", "%s")
        if "INSERT OR IGNORE" in sql:
            sql = sql.replace("INSERT OR IGNORE", "INSERT") + " ON CONFLICT DO NOTHING"
        return sql

    def _args(self, args: tuple) -> tuple:
        if not self.postgres:
            return args
        return tuple(a.replace("\x00", "") if isinstance(a, str) else a for a in args)  # PostgreSQL text cannot hold NUL

    def q(self, sql: str, args: tuple = ()) -> list[dict]:
        with self.conn() as c:
            return [_row(r) for r in c.execute(self._sql(sql), self._args(args)).fetchall()]

    def one(self, sql: str, args: tuple = ()) -> dict | None:
        rows = self.q(sql, args)
        return rows[0] if rows else None

    def x(self, sql: str, args: tuple = ()) -> int:
        """Execute a write; returns the number of rows changed."""
        with self.conn() as c:
            return c.execute(self._sql(sql), self._args(args)).rowcount

    def insert(self, sql: str, args: tuple = ()) -> int | None:
        """Insert one row into a table with a serial id; returns the id, or None if nothing was inserted."""
        with self.conn() as c:
            if self.postgres:
                row = c.execute(self._sql(sql) + " RETURNING id", self._args(args)).fetchone()
                return row["id"] if row else None
            cur = c.execute(sql, args)
            return cur.lastrowid if cur.rowcount == 1 else None

    def now(self) -> str:
        return now()

    def meta_get(self, k: str) -> str | None:
        row = self.one("SELECT v FROM meta WHERE k=?", (k,))
        return row["v"] if row else None

    def meta_set(self, k: str, v: str) -> None:
        self.x("DELETE FROM meta WHERE k=?", (k,))
        self.x("INSERT INTO meta(k,v) VALUES(?,?)", (k, v))

    # ----------------------------------------------------------- cross-process leases
    def lease_acquire(self, name: str, owner: str, ttl_s: float) -> bool:
        t = datetime.now(timezone.utc)
        self.x("INSERT OR IGNORE INTO locks(name,owner,expires_at) VALUES(?,'','')", (name,))
        return (
            self.x(
                "UPDATE locks SET owner=?, expires_at=? WHERE name=? AND (expires_at<? OR owner=?)",
                (owner, (t + timedelta(seconds=ttl_s)).isoformat(timespec="milliseconds"), name, t.isoformat(timespec="milliseconds"), owner),
            )
            == 1
        )

    def lease_release(self, name: str, owner: str) -> None:
        self.x("DELETE FROM locks WHERE name=? AND owner=?", (name, owner))

    @contextmanager
    def lease(self, name: str, ttl_s: float = 60.0, wait_s: float = 120.0):
        """Exclusive lease on `name` across threads and processes sharing this database. It is renewed while held, and
        expires by itself if the holder dies. No transaction is held open, so slow network calls are safe inside."""
        owner = uuid.uuid4().hex
        deadline, pause = time.monotonic() + wait_s, 0.01
        while not self.lease_acquire(name, owner, ttl_s):
            if time.monotonic() >= deadline:
                raise Busy(name)
            time.sleep(pause)
            pause = min(pause * 2, 0.25)
        done = threading.Event()

        def renew():
            while not done.wait(ttl_s / 3):
                self.lease_acquire(name, owner, ttl_s)

        threading.Thread(target=renew, daemon=True).start()
        try:
            yield
        finally:
            done.set()
            self.lease_release(name, owner)

    # ----------------------------------------------------------- opt-out suppression
    @staticmethod
    def suppression_keys(khash: str | None, awb: str, chash: str | None) -> list[str]:
        return [f"awb:{khash}:{awb}"] + ([f"phone:{khash}:{chash}"] if chash else [])

    def is_suppressed(self, khash: str | None, awb: str, chash: str | None = None) -> bool:
        return any(self.one("SELECT 1 AS x FROM suppressions WHERE skey=?", (k,)) for k in self.suppression_keys(khash, awb, chash))

    def opt_out(self, conv: dict) -> list[str]:
        """Make STOP durable before anything else happens. Takes effect for this conversation, any other open one for
        the same shipment or customer, and every future start. Returns the conversation ids newly suppressed."""
        kh, awb, ch = conv.get("key_hash"), conv["awb"], conv.get("customer_hash")
        t = now()
        for k in self.suppression_keys(kh, awb, ch):
            self.x("INSERT OR IGNORE INTO suppressions(skey,at) VALUES(?,?)", (k, t))
        rows = self.q("SELECT id FROM conversations WHERE opted_out=0 AND (id=? OR (key_hash=? AND (awb=? OR customer_hash=?)))", (conv["id"], kh, awb, ch or "-"))
        changed = []
        for r in rows:
            if (
                self.x(
                    "UPDATE conversations SET opted_out=1, state='OPTED_OUT', pending='{}', reminder_due_at=NULL, "
                    "handoff_due_at=NULL, outcome='opted_out', resolved_at=COALESCE(resolved_at,?), updated_at=? "
                    "WHERE id=? AND opted_out=0",
                    (t, t, r["id"]),
                )
                == 1
            ):
                changed.append(r["id"])
        return changed

    # ----------------------------------------------------------- conversations
    def create_conversation(self, **f) -> str:
        cid = uuid.uuid4().hex
        t = now()
        f.setdefault("state", "INITIALIZED")
        cols = {"id": cid, "created_at": t, "updated_at": t, **f}
        for k in ("entities", "pending", "shipment_ctx", "ndr_ident"):
            if k in cols and not isinstance(cols[k], str):
                cols[k] = json.dumps(cols[k], ensure_ascii=False)
        names = ",".join(cols)
        self.x(f"INSERT INTO conversations({names}) VALUES({','.join('?' * len(cols))})", tuple(cols.values()))
        return cid

    def get(self, cid: str) -> dict | None:
        return self.one("SELECT * FROM conversations WHERE id=?", (cid,))

    def update(self, cid: str, **f) -> None:
        if not f:
            return
        f["updated_at"] = now()
        for k in ("entities", "pending", "shipment_ctx", "ndr_ident"):
            if k in f and not isinstance(f[k], str):
                f[k] = json.dumps(f[k], ensure_ascii=False)
        # An opt-out is final: a slower request holding stale data must not revive the conversation.
        guarded = {"state": "'OPTED_OUT'", "pending": "'{}'", "reminder_due_at": "NULL", "handoff_due_at": "NULL", "outcome": "outcome"} if not f.get("opted_out") else {}
        sets = ",".join(f"{k}=CASE WHEN opted_out=1 THEN {guarded[k]} ELSE ? END" if k in guarded else f"{k}=?" for k in f)
        self.x(f"UPDATE conversations SET {sets} WHERE id=?", (*f.values(), cid))

    def active_for(self, awb: str, khash: str) -> dict | None:
        return self.one(
            "SELECT * FROM conversations WHERE awb=? AND key_hash=? AND state NOT IN ('RESOLVED','REFUSED','OPTED_OUT','CLOSED') ORDER BY created_at DESC LIMIT 1", (awb, khash)
        )

    def api_key_for(self, conv: dict) -> str | None:
        return decrypt(conv["key_enc"]) if conv.get("key_enc") else None

    # ----------------------------------------------------------- messages & timeline
    def add_message(self, cid: str, role: str, text: str, lang: str | None = None, client_msg_id: str | None = None, meta: dict | None = None) -> int:
        return self.insert(
            "INSERT INTO messages(conv_id,role,text,lang,client_msg_id,meta,at) VALUES(?,?,?,?,?,?,?)",
            (cid, role, text, lang, client_msg_id, json.dumps(meta or {}, ensure_ascii=False), now()),
        )

    def add_outbound(self, cid: str, role: str, text: str, lang: str | None, *, block_owned: bool) -> int | None:
        """Store an outgoing message only if the conversation is still allowed to receive it. One statement, so a STOP
        or takeover committed by another request between our earlier checks and the send still blocks it."""
        owned = " AND human_owner IS NULL" if block_owned else ""
        return self.insert(
            "INSERT INTO messages(conv_id,role,text,lang,client_msg_id,meta,at) SELECT id,?,?,?,NULL,'{}',? FROM conversations WHERE id=? AND opted_out=0" + owned,
            (role, text, lang, now(), cid),
        )

    def messages(self, cid: str, after: int = 0) -> list[dict]:
        return self.q("SELECT id,role,text,lang,at FROM messages WHERE conv_id=? AND id>? ORDER BY id", (cid, after))

    def has_client_msg(self, cid: str, client_msg_id: str) -> dict | None:
        return self.one("SELECT * FROM messages WHERE conv_id=? AND client_msg_id=?", (cid, client_msg_id))

    def event(self, cid: str | None, awb: str, kind: str, **detail) -> None:
        trace.emit(cid, kind, detail)
        self.x("INSERT INTO timeline(conv_id,awb,at,kind,detail) VALUES(?,?,?,?,?)", (cid, awb, now(), kind, json.dumps(detail, ensure_ascii=False, default=str)))

    def timeline(self, awb: str | None = None, cid: str | None = None) -> list[dict]:
        if cid:
            return self.q("SELECT * FROM timeline WHERE conv_id=? ORDER BY id", (cid,))
        return self.q("SELECT * FROM timeline WHERE awb=? ORDER BY id", (awb,))

    # ----------------------------------------------------------- tool runs
    def tool_run(self, cid: str, action_key: str) -> dict | None:
        return self.one("SELECT * FROM tool_runs WHERE conv_id=? AND action_key=?", (cid, action_key))

    def tool_runs(self, cid: str) -> list[dict]:
        return self.q("SELECT * FROM tool_runs WHERE conv_id=? ORDER BY id", (cid,))

    def create_tool_run(self, cid: str, awb: str, tool: str, action_key: str, idem_key: str | None, request: dict) -> dict:
        t = now()
        self.x(
            "INSERT OR IGNORE INTO tool_runs(conv_id,awb,tool,action_key,idem_key,request,status,attempts,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (cid, awb, tool, action_key, idem_key, json.dumps(request, ensure_ascii=False), "pending", 0, t, t),
        )
        return self.tool_run(cid, action_key)

    def finish_tool_run(self, run_id: int, status: str, response: dict | None = None, error: str | None = None) -> None:
        self.x(
            "UPDATE tool_runs SET status=?, response=?, error=?, attempts=attempts+1, updated_at=? WHERE id=?",
            (status, json.dumps(response, ensure_ascii=False) if response is not None else None, error, now(), run_id),
        )

    # ----------------------------------------------------------- escalations / webhooks / llm
    def add_escalation(self, cid: str, awb: str, reason: str, blocking: bool, context: dict) -> int:
        return self.insert(
            "INSERT INTO escalations(conv_id,awb,reason,blocking,context,created_at) VALUES(?,?,?,?,?,?)",
            (cid, awb, reason, 1 if blocking else 0, json.dumps(context, ensure_ascii=False), now()),
        )

    def orphans(self) -> dict:
        """Rows pointing at a conversation that does not exist. Relations are not enforced by foreign keys."""
        tables = ("messages", "timeline", "tool_runs", "escalations", "llm_usage", "outbox")
        sql = "SELECT COUNT(*) AS n FROM {t} WHERE conv_id IS NOT NULL AND conv_id NOT IN (SELECT id FROM conversations)"
        counts = {t: int(self.one(sql.format(t=t))["n"]) for t in tables}
        return {t: n for t, n in counts.items() if n}

    def escalations(self, cid: str | None = None, status: str | None = None) -> list[dict]:
        sql, args = "SELECT * FROM escalations WHERE 1=1", []
        if cid:
            sql += " AND conv_id=?"
            args.append(cid)
        if status:
            sql += " AND status=?"
            args.append(status)
        return self.q(sql + " ORDER BY id DESC", tuple(args))

    def close_escalations(self, cid: str, owner: str | None = None) -> None:
        self.x("UPDATE escalations SET status='resolved', resolved_at=?, owner=COALESCE(?,owner) WHERE conv_id=? AND status!='resolved'", (now(), owner, cid))

    # ----------------------------------------------------------- ingest event lifecycle
    @staticmethod
    def _iso(offset_s: float = 0.0) -> str:
        return (datetime.now(timezone.utc) + timedelta(seconds=offset_s)).isoformat(timespec="milliseconds")

    def event_receive(self, event_id: str, source: str, awb: str, key_enc: str | None = None, hook_event_id: str | None = None) -> dict:
        """Durably record an event. Idempotent: a duplicate delivery returns the existing row untouched."""
        t = now()
        self.x(
            "INSERT OR IGNORE INTO ingest_events(event_id,source,awb,key_enc,status,attempts,received_at,updated_at,hook_event_id) VALUES(?,?,?,?,'received',0,?,?,?)",
            (event_id, source, awb, key_enc, t, t, hook_event_id),
        )
        if hook_event_id:  # the NDR may have arrived by polling first: keep the webhook's id for audit
            self.x("UPDATE ingest_events SET hook_event_id=? WHERE event_id=? AND hook_event_id IS NULL", (hook_event_id, event_id))
        return self.event_get(event_id)

    def event_identity(self, event_id: str, ndr_key: str | None = None, ident: dict | None = None) -> None:
        """Record what the delivery says about the NDR, then (once resolved) the canonical key and the TMS's own, fuller
        identity, which replaces the partial one so that later partial deliveries can be matched to this row."""
        if ident and ndr_key:
            self.x("UPDATE ingest_events SET ndr_ident=? WHERE event_id=?", (json.dumps(ident, ensure_ascii=False), event_id))
        elif ident:
            self.x("UPDATE ingest_events SET ndr_ident=? WHERE event_id=? AND ndr_ident IS NULL", (json.dumps(ident, ensure_ascii=False), event_id))
        if ndr_key:
            self.x("UPDATE ingest_events SET ndr_key=? WHERE event_id=?", (ndr_key, event_id))

    def event_reopen(self, event_id: str) -> bool:
        """A processed row whose id does not identify one NDR is processed again when a new delivery arrives."""
        return self.x("UPDATE ingest_events SET status='received', attempts=0, next_attempt_at=NULL, updated_at=? WHERE event_id=? AND status='processed'", (now(), event_id)) == 1

    def event_get(self, event_id: str) -> dict | None:
        return self.one("SELECT * FROM ingest_events WHERE event_id=?", (event_id,))

    def event_claim(self, event_id: str, max_attempts: int, stale_s: int) -> bool:
        """Atomically move an event to 'processing'. Exactly one concurrent caller wins. A 'processing' event whose
        lock is older than stale_s belongs to a crashed worker and may be claimed again."""
        t = now()
        return (
            self.x(
                "UPDATE ingest_events SET status='processing', attempts=attempts+1, locked_at=?, updated_at=? "
                "WHERE event_id=? AND attempts<? AND ((status IN ('received','failed') AND (next_attempt_at IS NULL OR next_attempt_at<=?)) "
                "OR (status='processing' AND locked_at<=?))",
                (t, t, event_id, max_attempts, t, self._iso(-stale_s)),
            )
            == 1
        )

    def event_done(self, event_id: str, conv_id: str | None) -> None:
        self.x(
            "UPDATE ingest_events SET status='processed', conv_id=?, last_error=NULL, locked_at=NULL, next_attempt_at=NULL, updated_at=? WHERE event_id=?",
            (conv_id, now(), event_id),
        )

    def event_fail(self, event_id: str, error: str, max_attempts: int, base_backoff_s: float = 30.0) -> str:
        ev = self.event_get(event_id)
        attempts = ev["attempts"] if ev else max_attempts
        if attempts >= max_attempts:
            self.event_dead(event_id, error)
            return "dead"
        wait = min(base_backoff_s * 2 ** max(attempts - 1, 0), 900.0)
        self.x(
            "UPDATE ingest_events SET status='failed', last_error=?, locked_at=NULL, next_attempt_at=?, updated_at=? WHERE event_id=?",
            (error[:200], self._iso(wait), now(), event_id),
        )
        return "failed"

    def event_defer(self, event_id: str, error: str, wait_s: float = 300.0) -> None:
        """Park an event without consuming an attempt (e.g. no TMS credentials configured yet). It is never lost."""
        self.x(
            "UPDATE ingest_events SET status='failed', last_error=?, locked_at=NULL, next_attempt_at=?, updated_at=? WHERE event_id=? AND status!='processed'",
            (error[:200], self._iso(wait_s), now(), event_id),
        )

    def event_dead(self, event_id: str, error: str) -> None:
        self.x("UPDATE ingest_events SET status='dead', last_error=?, locked_at=NULL, next_attempt_at=NULL, updated_at=? WHERE event_id=?", (error[:200], now(), event_id))

    def events_due(self, limit: int, max_attempts: int, stale_s: int) -> list[str]:
        """Events a worker should (re)try now. Also retires crashed 'processing' events that ran out of attempts."""
        t = now()
        self.x(
            "UPDATE ingest_events SET status='dead', last_error='crashed_during_processing', locked_at=NULL, updated_at=? "
            "WHERE status='processing' AND locked_at<=? AND attempts>=?",
            (t, self._iso(-stale_s), max_attempts),
        )
        rows = self.q(
            "SELECT event_id FROM ingest_events WHERE attempts<? AND ((status IN ('received','failed') AND "
            "(next_attempt_at IS NULL OR next_attempt_at<=?)) OR (status='processing' AND locked_at<=?)) "
            "ORDER BY received_at LIMIT ?",
            (max_attempts, t, self._iso(-stale_s), limit),
        )
        return [r["event_id"] for r in rows]

    def event_reset(self, event_id: str) -> bool:
        return (
            self.x(
                "UPDATE ingest_events SET status='received', attempts=0, last_error=NULL, next_attempt_at=NULL, locked_at=NULL, "
                "updated_at=? WHERE event_id=? AND status IN ('dead','failed')",
                (now(), event_id),
            )
            == 1
        )

    def events(self, status: str | None = None, limit: int = 100) -> list[dict]:
        sql, args = "SELECT event_id,hook_event_id,ndr_key,source,awb,status,attempts,last_error,conv_id,next_attempt_at,received_at,updated_at FROM ingest_events", ()
        if status:
            sql, args = sql + " WHERE status=?", (status,)
        return self.q(sql + " ORDER BY received_at DESC LIMIT ?", (*args, limit))

    def event_counts(self, brands: list[str] | None = None, since: str | None = None) -> dict:
        """With `brands`, only events that led to a conversation of those brands (a failed event has no brand yet)."""
        out = {k: 0 for k in ("received", "processing", "processed", "failed", "dead")}
        sql, args = "SELECT status, COUNT(*) n FROM ingest_events WHERE 1=1", ()
        if brands is not None:
            sql += f" AND conv_id IN (SELECT id FROM conversations WHERE brand IN ({','.join('?' * len(brands)) or 'NULL'}))"
            args = tuple(brands)
        if since:
            sql, args = sql + " AND received_at>=?", (*args, since)
        for r in self.q(sql + " GROUP BY status", args):
            out[r["status"]] = r["n"]
        return out

    def add_llm_usage(self, cid: str | None, tin: int, tout: int, cost_inr: float) -> None:
        self.x("INSERT INTO llm_usage(conv_id,in_tokens,out_tokens,cost_inr,at) VALUES(?,?,?,?,?)", (cid, tin, tout, cost_inr, now()))
