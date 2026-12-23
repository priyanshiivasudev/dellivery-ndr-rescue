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
from datetime import datetime, timezone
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
  review_flag TEXT);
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
CREATE TABLE IF NOT EXISTS webhook_events(event_id TEXT PRIMARY KEY, received_at TEXT);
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

    def seen_webhook(self, event_id: str) -> bool:
        """Returns True if this event id was already processed (duplicate webhook)."""
        with self.conn() as c:
            cur = c.execute("INSERT OR IGNORE INTO webhook_events(event_id,received_at) VALUES(?,?)", (event_id, now()))
            return cur.rowcount == 0

    def add_llm_usage(self, cid: str | None, tin: int, tout: int, cost_inr: float) -> None:
        self.x("INSERT INTO llm_usage(conv_id,in_tokens,out_tokens,cost_inr,at) VALUES(?,?,?,?,?)", (cid, tin, tout, cost_inr, now()))
