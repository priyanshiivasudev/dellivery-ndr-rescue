"""Outbound message channel. Only the simulated web chat is implemented: a message is "delivered" by being stored, and
the chat page reads it. NOTHING HERE SENDS A WHATSAPP MESSAGE.

The WhatsApp helpers below are the provider-independent parts of a Cloud API integration (signature check, payload
parsing, template choice, the 24-hour window). They are unit tested but not wired to any route. Still missing for a real
integration: a sender with retries behind an outbox, phone number storage and identity mapping (this app keeps only
masked and hashed numbers), approved templates, and storage of delivery/read receipts.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import hmac
from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class Delivery:
    channel: str
    status: str  # "stored" (simulated) | provider states: accepted | sent | delivered | read | failed
    provider_message_id: str | None = None


class Channel(Protocol):
    name: str

    def deliver(self, conversation_id: str, message_id: int, text: str) -> Delivery:
        """Must be idempotent per message_id: a retry may not send twice."""


class SimulatedChannel:
    name = "simulated"

    def deliver(self, conversation_id: str, message_id: int, text: str) -> Delivery:
        return Delivery(self.name, "stored", f"sim-{message_id}")


# ---------------------------------------------------------------- WhatsApp Cloud API building blocks (not wired)
def valid_signature(app_secret: str, raw_body: bytes, header: str | None) -> bool:
    """X-Hub-Signature-256: 'sha256=' + HMAC-SHA256 of the raw request body with the app secret."""
    if not app_secret or not header or not header.startswith("sha256="):
        return False
    expected = hmac.new(app_secret.encode(), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected.encode(), header[7:].encode())


def parse_webhook(payload: dict) -> tuple[list[dict], list[dict]]:
    """(inbound text messages, status receipts). Unknown or malformed parts are skipped, never guessed."""
    inbound, statuses = [], []

    def dicts(value):
        return [v for v in value if isinstance(v, dict)] if isinstance(value, list) else []

    for entry in dicts((payload or {}).get("entry")):
        for change in dicts(entry.get("changes")):
            value = change.get("value") if isinstance(change.get("value"), dict) else {}
            for m in dicts(value.get("messages")):
                text = (m.get("text") or {}).get("body") if isinstance(m.get("text"), dict) else None
                if m.get("type") == "text" and m.get("id") and m.get("from") and isinstance(text, str):
                    inbound.append({"message_id": m["id"], "from": m["from"], "text": text})
            for s in dicts(value.get("statuses")):
                if s.get("id") and s.get("status") in ("sent", "delivered", "read", "failed"):
                    statuses.append({"provider_message_id": s["id"], "status": s["status"]})
    return inbound, statuses


_ORDER = {"accepted": 0, "sent": 1, "delivered": 2, "read": 3}


def advance_status(current: str, new: str) -> str:
    """Receipts arrive out of order and repeated: never move backwards, and 'failed' only before delivery."""
    if new == "failed":
        return "failed" if _ORDER.get(current, 0) < _ORDER["delivered"] else current
    return new if _ORDER.get(new, -1) > _ORDER.get(current, -1) else current


# (template name, language) -> approval status as recorded from the provider. Empty: nothing has been submitted.
APPROVED_TEMPLATES: dict[tuple[str, str], str] = {}
TEMPLATE_LANGUAGE = {"en": "en", "hi": "hi", "hinglish": "en", "ta": "ta"}  # Hinglish has no WhatsApp locale


def outbound_kind(template: str, language: str, last_inbound: dt.datetime | None, now: dt.datetime,
                  approved: dict | None = None) -> tuple[str, str] | None:
    """WhatsApp allows free text only within 24 h of the customer's last message; otherwise an approved template.
    Returns (kind, language), or None when nothing may be sent."""
    if last_inbound and now - last_inbound < dt.timedelta(hours=24):
        return "text", language
    lang = TEMPLATE_LANGUAGE.get(language, "en")
    table = APPROVED_TEMPLATES if approved is None else approved
    return ("template", lang) if table.get((template, lang)) == "APPROVED" else None
