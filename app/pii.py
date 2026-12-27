"""PII masking for LLM prompts and logs (M6).

Rules: phone numbers, e-mails, pincodes, AWBs and long digit runs are always masked. Names and address
fragments that we know from the shipment context are masked too, so nothing identifying leaves the process.
"""

from __future__ import annotations

import logging
import re

PHONE = re.compile(r"(?<!\d)(?:\+?91[\s-]?)?[6-9](?:[\s-]?\d){9}(?!\d)")  # also "98765 43210", "987-654-3210"
EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
PIN = re.compile(r"(?<!\d)\d{5,6}(?!\d)")
LONGNUM = re.compile(r"(?<!\d)\d{7,}(?!\d)")
AWB = re.compile(r"\bDLV[A-Z0-9]{6,}\b")
KEYLIKE = re.compile(r"\b(?:tms|sk|key|gsk)[-_][A-Za-z0-9_-]{12,}\b")
CONVID = re.compile(r"\b[0-9a-f]{32}\b")  # conversation ids are bearer credentials for the chat endpoints
BEARER = re.compile(r"(?i)bearer\s+[A-Za-z0-9._-]{8,}")


def mask_text(text: str, known: list[str] | None = None) -> str:
    """Return text with identifying data replaced by placeholders. `known` = names/address fragments."""
    if not text:
        return text
    out = text
    for frag in sorted({k for k in (known or []) if k and len(k.strip()) >= 3}, key=len, reverse=True):
        out = re.sub(re.escape(frag.strip()), "[REDACTED]", out, flags=re.IGNORECASE)
    out = BEARER.sub("Bearer [KEY]", out)
    out = KEYLIKE.sub("[KEY]", out)
    out = CONVID.sub("[CONV]", out)
    out = EMAIL.sub("[EMAIL]", out)
    out = PHONE.sub("[PHONE]", out)
    out = AWB.sub("[AWB]", out)
    out = PIN.sub("[PINCODE]", out)
    out = LONGNUM.sub("[NUM]", out)
    return out


def mask_phone(phone: str | None) -> str | None:
    if not phone:
        return phone
    digits = re.sub(r"\D", "", phone)
    return "xxxxxx" + digits[-4:] if len(digits) >= 4 else "xxxx"


def known_fragments(ndr: dict | None) -> list[str]:
    """Name and address strings from the NDR event that must never reach a third party. These are stored with the
    conversation, so the phone number is left out: mask_text() removes any phone number by pattern."""
    if not ndr:
        return []
    cust = ndr.get("customer") or {}
    addr = ndr.get("address") or {}
    frags = [cust.get("name"), addr.get("line1"), addr.get("landmark")]
    name = (cust.get("name") or "").split()
    frags += name
    return [f for f in frags if f]


_installed = False


def install_log_masking() -> None:
    """Mask PII/secrets in every log record at creation time (covers app, uvicorn and library loggers)."""
    global _installed
    if _installed:
        return
    _installed = True
    old = logging.getLogRecordFactory()

    def factory(*a, **k):
        rec = old(*a, **k)
        if isinstance(rec.msg, str):
            rec.msg = mask_text(rec.msg)
        if isinstance(rec.args, tuple):
            keep0 = rec.name == "uvicorn.access"  # client ip:port, not personal data in this context
            rec.args = tuple(mask_text(x) if isinstance(x, str) and not (keep0 and i == 0) else x for i, x in enumerate(rec.args))
        if rec.exc_info:  # tracebacks can quote customer data: format once, masked; handlers reuse exc_text
            rec.exc_text = mask_text(logging.Formatter().formatException(rec.exc_info))
        return rec

    logging.setLogRecordFactory(factory)
