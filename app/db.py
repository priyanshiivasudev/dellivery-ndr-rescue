"""Persistent store (SQLite). Conversation state, messages, timeline, tool executions, escalations.

The TMS API key is stored encrypted (Fernet, key derived from SECRET_KEY) and only decrypted when a TMS
client is built; it is never written to logs, timelines, or prompts. Customer phone numbers are stored
masked; the web-chat channel does not need them.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken

STATES = ["INITIALIZED", "CONTACTED", "AWAITING_RESPONSE", "COLLECTING_INFORMATION", "VALIDATING", "AWAITING_CONFIRMATION",
          "EXECUTING_ACTION", "VERIFYING_ACTION", "RESOLVED", "REFUSED", "ESCALATED", "OPTED_OUT", "CLOSED"]
TERMINAL = {"RESOLVED", "REFUSED", "OPTED_OUT", "CLOSED"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS conversations(
  id TEXT PRIMARY KEY, awb TEXT NOT NULL, ndr_id TEXT, brand TEXT, reason_code TEXT, remark TEXT,
  state TEXT NOT NULL, workflow TEXT, language TEXT, customer_first_name TEXT, phone_masked TEXT, city TEXT,
  item TEXT, key_enc TEXT, key_hash TEXT, entities TEXT DEFAULT '{}', pending TEXT DEFAULT '{}', shipment_ctx TEXT DEFAULT '{}',
  human_owner TEXT, prior_state TEXT, outcome TEXT, misunderstood INTEGER DEFAULT 0,
  reminder_sent INTEGER DEFAULT 0, reminder_due_at TEXT, handoff_due_at TEXT, opted_out INTEGER DEFAULT 0,
  source TEXT, created_at TEXT, contacted_at TEXT, last_customer_at TEXT, last_agent_at TEXT, resolved_at TEXT, updated_at TEXT,
  review_flag TEXT, delivered_at TEXT, delivery_checked_at TEXT);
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
  received_at TEXT, updated_at TEXT);
CREATE INDEX IF NOT EXISTS ix_events_status ON ingest_events(status, next_attempt_at);
CREATE TABLE IF NOT EXISTS llm_usage(
  id INTEGER PRIMARY KEY AUTOINCREMENT, conv_id TEXT, in_tokens INTEGER, out_tokens INTEGER, cost_inr REAL, at TEXT);
"""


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


JSON_COLS = {"entities", "pending", "shipment_ctx", "meta", "detail", "request", "response", "context"}


def _row(r: sqlite3.Row | None) -> dict | None:
    if r is None:
        return None
    d = dict(r)
    for k in JSON_COLS & d.keys():
        if isinstance(d[k], str):
            try:
                d[k] = json.loads(d[k])
            except ValueError:
                pass
    return d


class Store:
    def __init__(self, path: str):
        self.path = path
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._local = threading.local()
        self._init_lock = threading.Lock()
        with self.conn() as c:
            c.executescript(SCHEMA)
            self._migrate(c)

    @staticmethod
    def _migrate(c) -> None:
        """Additive, non-destructive upgrades for databases created by an older version."""
        have = {r["name"] for r in c.execute("PRAGMA table_info(conversations)")}
        for col in ("delivered_at", "delivery_checked_at"):
            if col not in have:
                c.execute(f"ALTER TABLE conversations ADD COLUMN {col} TEXT")

    @contextmanager
    def conn(self):
        c = getattr(self._local, "c", None)
        if c is None:
            c = sqlite3.connect(self.path, timeout=30, isolation_level=None, check_same_thread=False)
            c.row_factory = sqlite3.Row
            c.execute("PRAGMA journal_mode=WAL")
            c.execute("PRAGMA synchronous=NORMAL")
            self._local.c = c
        yield c

    def q(self, sql: str, args: tuple = ()) -> list[dict]:
        with self.conn() as c:
            return [_row(r) for r in c.execute(sql, args).fetchall()]

    def one(self, sql: str, args: tuple = ()) -> dict | None:
        rows = self.q(sql, args)
        return rows[0] if rows else None

    def x(self, sql: str, args: tuple = ()) -> int:
        with self.conn() as c:
            return c.execute(sql, args).lastrowid

    # ----------------------------------------------------------- conversations
    def create_conversation(self, **f) -> str:
        cid = uuid.uuid4().hex
        t = now()
        f.setdefault("state", "INITIALIZED")
        cols = {"id": cid, "created_at": t, "updated_at": t, **f}
        for k in ("entities", "pending", "shipment_ctx"):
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
        for k in ("entities", "pending", "shipment_ctx"):
            if k in f and not isinstance(f[k], str):
                f[k] = json.dumps(f[k], ensure_ascii=False)
        sets = ",".join(f"{k}=?" for k in f)
        self.x(f"UPDATE conversations SET {sets} WHERE id=?", (*f.values(), cid))

    def active_for(self, awb: str, khash: str) -> dict | None:
        return self.one("SELECT * FROM conversations WHERE awb=? AND key_hash=? AND state NOT IN "
                        "('RESOLVED','REFUSED','OPTED_OUT','CLOSED') ORDER BY created_at DESC LIMIT 1", (awb, khash))

    def api_key_for(self, conv: dict) -> str | None:
        return decrypt(conv["key_enc"]) if conv.get("key_enc") else None

    # ----------------------------------------------------------- messages & timeline
    def add_message(self, cid: str, role: str, text: str, lang: str | None = None, client_msg_id: str | None = None,
                    meta: dict | None = None) -> int:
        mid = self.x("INSERT INTO messages(conv_id,role,text,lang,client_msg_id,meta,at) VALUES(?,?,?,?,?,?,?)",
                     (cid, role, text, lang, client_msg_id, json.dumps(meta or {}, ensure_ascii=False), now()))
        return mid

    def messages(self, cid: str, after: int = 0) -> list[dict]:
        return self.q("SELECT id,role,text,lang,at FROM messages WHERE conv_id=? AND id>? ORDER BY id", (cid, after))

    def has_client_msg(self, cid: str, client_msg_id: str) -> dict | None:
        return self.one("SELECT * FROM messages WHERE conv_id=? AND client_msg_id=?", (cid, client_msg_id))

    def event(self, cid: str | None, awb: str, kind: str, **detail) -> None:
        self.x("INSERT INTO timeline(conv_id,awb,at,kind,detail) VALUES(?,?,?,?,?)",
               (cid, awb, now(), kind, json.dumps(detail, ensure_ascii=False, default=str)))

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
        self.x("INSERT OR IGNORE INTO tool_runs(conv_id,awb,tool,action_key,idem_key,request,status,attempts,created_at,updated_at) "
               "VALUES(?,?,?,?,?,?,?,?,?,?)",
               (cid, awb, tool, action_key, idem_key, json.dumps(request, ensure_ascii=False), "pending", 0, t, t))
        return self.tool_run(cid, action_key)

    def finish_tool_run(self, run_id: int, status: str, response: dict | None = None, error: str | None = None) -> None:
        self.x("UPDATE tool_runs SET status=?, response=?, error=?, attempts=attempts+1, updated_at=? WHERE id=?",
               (status, json.dumps(response, ensure_ascii=False) if response is not None else None, error, now(), run_id))

    # ----------------------------------------------------------- escalations / webhooks / llm
    def add_escalation(self, cid: str, awb: str, reason: str, blocking: bool, context: dict) -> int:
        return self.x("INSERT INTO escalations(conv_id,awb,reason,blocking,context,created_at) VALUES(?,?,?,?,?,?)",
                      (cid, awb, reason, 1 if blocking else 0, json.dumps(context, ensure_ascii=False), now()))

    def escalations(self, cid: str | None = None, status: str | None = None) -> list[dict]:
        sql, args = "SELECT * FROM escalations WHERE 1=1", []
        if cid:
            sql += " AND conv_id=?"; args.append(cid)
        if status:
            sql += " AND status=?"; args.append(status)
        return self.q(sql + " ORDER BY id DESC", tuple(args))

    def close_escalations(self, cid: str, owner: str | None = None) -> None:
        self.x("UPDATE escalations SET status='resolved', resolved_at=?, owner=COALESCE(?,owner) WHERE conv_id=? AND status!='resolved'",
               (now(), owner, cid))

    # ----------------------------------------------------------- ingest event lifecycle
    @staticmethod
    def _iso(offset_s: float = 0.0) -> str:
        return (datetime.now(timezone.utc) + timedelta(seconds=offset_s)).isoformat(timespec="milliseconds")

    def event_receive(self, event_id: str, source: str, awb: str, key_enc: str | None = None) -> dict:
        """Durably record an event. Idempotent: a duplicate delivery returns the existing row untouched."""
        t = now()
        self.x("INSERT OR IGNORE INTO ingest_events(event_id,source,awb,key_enc,status,attempts,received_at,updated_at) "
               "VALUES(?,?,?,?,'received',0,?,?)", (event_id, source, awb, key_enc, t, t))
        return self.event_get(event_id)

    def event_get(self, event_id: str) -> dict | None:
        return self.one("SELECT * FROM ingest_events WHERE event_id=?", (event_id,))

    def event_claim(self, event_id: str, max_attempts: int, stale_s: int) -> bool:
        """Atomically move an event to 'processing'. Exactly one concurrent caller wins. A 'processing' event whose
        lock is older than stale_s belongs to a crashed worker and may be claimed again."""
        t = now()
        with self.conn() as c:
            cur = c.execute(
                "UPDATE ingest_events SET status='processing', attempts=attempts+1, locked_at=?, updated_at=? "
                "WHERE event_id=? AND attempts<? AND ((status IN ('received','failed') AND (next_attempt_at IS NULL OR next_attempt_at<=?)) "
                "OR (status='processing' AND locked_at<=?))", (t, t, event_id, max_attempts, t, self._iso(-stale_s)))
            return cur.rowcount == 1

    def event_done(self, event_id: str, conv_id: str | None) -> None:
        self.x("UPDATE ingest_events SET status='processed', conv_id=?, last_error=NULL, locked_at=NULL, next_attempt_at=NULL, updated_at=? "
               "WHERE event_id=?", (conv_id, now(), event_id))

    def event_fail(self, event_id: str, error: str, max_attempts: int, base_backoff_s: float = 30.0) -> str:
        ev = self.event_get(event_id)
        attempts = ev["attempts"] if ev else max_attempts
        if attempts >= max_attempts:
            self.event_dead(event_id, error)
            return "dead"
        wait = min(base_backoff_s * 2 ** max(attempts - 1, 0), 900.0)
        self.x("UPDATE ingest_events SET status='failed', last_error=?, locked_at=NULL, next_attempt_at=?, updated_at=? WHERE event_id=?",
               (error[:200], self._iso(wait), now(), event_id))
        return "failed"

    def event_defer(self, event_id: str, error: str, wait_s: float = 300.0) -> None:
        """Park an event without consuming an attempt (e.g. no TMS credentials configured yet). It is never lost."""
        self.x("UPDATE ingest_events SET status='failed', last_error=?, locked_at=NULL, next_attempt_at=?, updated_at=? "
               "WHERE event_id=? AND status!='processed'", (error[:200], self._iso(wait_s), now(), event_id))

    def event_dead(self, event_id: str, error: str) -> None:
        self.x("UPDATE ingest_events SET status='dead', last_error=?, locked_at=NULL, next_attempt_at=NULL, updated_at=? WHERE event_id=?",
               (error[:200], now(), event_id))

    def events_due(self, limit: int, max_attempts: int, stale_s: int) -> list[str]:
        """Events a worker should (re)try now. Also retires crashed 'processing' events that ran out of attempts."""
        t = now()
        self.x("UPDATE ingest_events SET status='dead', last_error='crashed_during_processing', locked_at=NULL, updated_at=? "
               "WHERE status='processing' AND locked_at<=? AND attempts>=?", (t, self._iso(-stale_s), max_attempts))
        rows = self.q("SELECT event_id FROM ingest_events WHERE attempts<? AND ((status IN ('received','failed') AND "
                      "(next_attempt_at IS NULL OR next_attempt_at<=?)) OR (status='processing' AND locked_at<=?)) "
                      "ORDER BY received_at LIMIT ?", (max_attempts, t, self._iso(-stale_s), limit))
        return [r["event_id"] for r in rows]

    def event_reset(self, event_id: str) -> bool:
        with self.conn() as c:
            cur = c.execute("UPDATE ingest_events SET status='received', attempts=0, last_error=NULL, next_attempt_at=NULL, locked_at=NULL, "
                            "updated_at=? WHERE event_id=? AND status IN ('dead','failed')", (now(), event_id))
            return cur.rowcount == 1

    def events(self, status: str | None = None, limit: int = 100) -> list[dict]:
        sql, args = "SELECT event_id,source,awb,status,attempts,last_error,conv_id,next_attempt_at,received_at,updated_at FROM ingest_events", ()
        if status:
            sql, args = sql + " WHERE status=?", (status,)
        return self.q(sql + " ORDER BY received_at DESC LIMIT ?", (*args, limit))

    def event_counts(self) -> dict:
        out = {k: 0 for k in ("received", "processing", "processed", "failed", "dead")}
        for r in self.q("SELECT status, COUNT(*) n FROM ingest_events GROUP BY status"):
            out[r["status"]] = r["n"]
        return out

    def add_llm_usage(self, cid: str | None, tin: int, tout: int, cost_inr: float) -> None:
        self.x("INSERT INTO llm_usage(conv_id,in_tokens,out_tokens,cost_inr,at) VALUES(?,?,?,?,?)", (cid, tin, tout, cost_inr, now()))
