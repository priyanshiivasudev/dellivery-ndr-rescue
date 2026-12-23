"""WhatsApp Cloud API sender with an outbox. NOT verified against Meta: tested only with a mock transport.

The API has no idempotency key, so a send whose outcome is unknown (timeout after the request left, 5xx) is never
repeated; it is flagged for the desk. Only sends that certainly did not happen (429, no connection) are retried.
"""

from __future__ import annotations

import datetime as dt
import logging

import httpx

from .channels import Delivery, SimulatedChannel, advance_status, outbound_kind
from .config import Settings
from .db import Store, now
from .outreach import reachable_number

log = logging.getLogger("whatsapp")
GRAPH = "https://graph.facebook.com/v21.0"
MAX_ATTEMPTS = 5


class WhatsAppChannel:
    name = "whatsapp"

    def __init__(self, store: Store, settings: Settings, transport: httpx.BaseTransport | None = None):
        self.store, self.s = store, settings
        self.http = httpx.Client(transport=transport, timeout=10)

    def deliver(self, conv: dict, message_id: int, text: str, purpose: str = "reply") -> Delivery:
        if not reachable_number(self.s, conv):
            return SimulatedChannel().deliver(conv, message_id, text, purpose)
        t = now()
        self.store.x(
            "INSERT OR IGNORE INTO outbox(message_id,conv_id,purpose,status,attempts,created_at,updated_at) VALUES(?,?,?,'queued',0,?,?)",
            (message_id, conv["id"], purpose, t, t),
        )
        return self.send(message_id)

    def send(self, message_id: int) -> Delivery:
        claimed = self.store.x(
            "UPDATE outbox SET status='sending', attempts=attempts+1, updated_at=? WHERE message_id=? AND status IN ('queued','retry')",
            (now(), message_id),
        )
        row = self.store.one("SELECT * FROM outbox WHERE message_id=?", (message_id,))
        if claimed != 1:
            return Delivery(self.name, row["status"] if row else "missing", row and row["provider_id"])
        conv = self.store.get(row["conv_id"])
        text = self.store.one("SELECT text FROM messages WHERE id=?", (message_id,))["text"]
        number = reachable_number(self.s, conv)
        if not number or (conv["opted_out"] and row["purpose"] != "opt_out_ack"):
            return self._finish(row, "cancelled")
        inbound = dt.datetime.fromisoformat(conv["last_customer_at"]) if conv.get("last_customer_at") else None
        template = {"opener": "ndr_opener", "reminder": "ndr_reminder"}.get(row["purpose"], "")
        approved = {tuple(k.split(":", 1)): "APPROVED" for k in self.s.whatsapp_templates}
        kind = outbound_kind(template, conv.get("language") or "en", inbound, dt.datetime.now(dt.timezone.utc), approved)
        if kind is None:
            return self._finish(row, "blocked_no_template", "outside the 24-hour window and no approved template")
        body = {"messaging_product": "whatsapp", "to": number}
        if kind[0] == "text":
            body.update(type="text", text={"body": text})
        else:
            values = (conv.get("customer_first_name"), conv.get("brand"), conv.get("item"))
            params = [{"type": "text", "text": str(v or "-")} for v in values]
            body.update(type="template", template={"name": template, "language": {"code": kind[1]}, "components": [{"type": "body", "parameters": params}]})
        try:
            r = self.http.post(f"{GRAPH}/{self.s.whatsapp_phone_id}/messages", json=body, headers={"Authorization": f"Bearer {self.s.whatsapp_token}"})
        except (httpx.ConnectError, httpx.ConnectTimeout):
            return self._retry(row, "could not connect")
        except httpx.HTTPError as e:
            return self._finish(row, "unknown", f"no answer after sending: {type(e).__name__}")
        if r.status_code == 429:
            return self._retry(row, "rate limited")
        if r.status_code >= 500:
            return self._finish(row, "unknown", f"HTTP {r.status_code}")
        if r.status_code >= 300:
            return self._finish(row, "failed", f"HTTP {r.status_code}")
        try:
            provider_id = r.json()["messages"][0]["id"]
        except (ValueError, KeyError, IndexError, TypeError):
            return self._finish(row, "unknown", "accepted without a message id")
        return self._finish(row, "accepted", provider_id=provider_id)

    def _retry(self, row: dict, error: str) -> Delivery:
        if row["attempts"] >= MAX_ATTEMPTS:
            return self._finish(row, "failed", error)
        due = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=30 * 2 ** row["attempts"])).isoformat(timespec="milliseconds")
        self.store.x("UPDATE outbox SET status='retry', error=?, next_at=?, updated_at=? WHERE message_id=?", (error, due, now(), row["message_id"]))
        return Delivery(self.name, "retry")

    def _finish(self, row: dict, status: str, error: str | None = None, provider_id: str | None = None) -> Delivery:
        self.store.x("UPDATE outbox SET status=?, error=?, provider_id=?, updated_at=? WHERE message_id=?", (status, error, provider_id, now(), row["message_id"]))
        if status in ("failed", "unknown", "blocked_no_template"):
            self._flag(row["conv_id"], status)
        return Delivery(self.name, status, provider_id)

    def _flag(self, conv_id: str, why: str) -> None:
        conv = self.store.get(conv_id)
        if not self.store.one("SELECT 1 AS x FROM escalations WHERE conv_id=? AND reason='message_not_delivered'", (conv_id,)):
            self.store.add_escalation(conv_id, conv["awb"], "message_not_delivered", False, {"status": why})
            self.store.event(conv_id, conv["awb"], "escalated", reason="message_not_delivered", blocking=False, status=why)

    def flush(self, limit: int = 20) -> int:
        """Scheduler: retry what certainly was not sent; a send interrupted by a crash becomes 'unknown'."""
        stale = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=5)).isoformat(timespec="milliseconds")
        for row in self.store.q("SELECT * FROM outbox WHERE status='sending' AND updated_at<=?", (stale,)):
            self._finish(row, "unknown", "interrupted while sending")
        due = self.store.q("SELECT message_id FROM outbox WHERE status='retry' AND next_at<=? ORDER BY message_id LIMIT ?", (now(), limit))
        for row in due:
            self.send(row["message_id"])
        return len(due)

    def receipts(self, statuses: list[dict]) -> None:
        for s in statuses:
            row = self.store.one("SELECT * FROM outbox WHERE provider_id=?", (s["provider_message_id"],))
            if row:
                new = advance_status(row["status"], s["status"])
                if new != row["status"]:
                    self._finish(row, new, provider_id=row["provider_id"])
