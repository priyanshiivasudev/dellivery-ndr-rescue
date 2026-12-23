"""Who may be reached on a real phone channel (WhatsApp or voice).

The sandbox TMS holds made-up phone numbers that can belong to real people, so a number is only ever used (or even
stored) when it is on OUTREACH_ALLOWLIST, or OUTREACH_ALLOW_ALL=true is set deliberately. Conversations started by the
evaluation hooks never leave the web chat.
"""

from __future__ import annotations

from .config import Settings
from .db import decrypt


def last10(phone: str | None) -> str | None:
    digits = "".join(ch for ch in str(phone or "") if ch.isdigit())[-10:]
    return digits if len(digits) == 10 else None


def phone_channels_enabled(s: Settings) -> bool:
    return bool(s.whatsapp_token or s.twilio_sid)


def may_use(s: Settings, source: str | None, phone: str | None) -> bool:
    number = last10(phone)
    return bool(number) and source != "eval" and phone_channels_enabled(s) and (s.outreach_allow_all or number in s.outreach_allowlist)


def reachable_number(s: Settings, conv: dict) -> str | None:
    """E.164 Indian number for this conversation, or None. Re-checked on every use: the allowlist may have shrunk."""
    phone = decrypt(conv["phone_enc"]) if conv.get("phone_enc") else None
    return f"91{last10(phone)}" if may_use(s, conv.get("source"), phone) else None
