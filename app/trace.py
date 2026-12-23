"""One structured log line per recorded event, so a shipment attempt can be followed through ingestion, classification,
state changes, TMS writes, escalations and outcome. The correlation id is a hash of the conversation id (the id itself
is a bearer credential and is never logged). Only the fields below are copied: free text and addresses never are."""

from __future__ import annotations

import hashlib
import json
import logging

log = logging.getLogger("trace")
SAFE_FIELDS = (
    "reason",
    "from",
    "to",
    "tool",
    "status",
    "code",
    "action",
    "blocking",
    "source",
    "language",
    "intents",
    "result",
    "fields",
    "channel",
    "delivery",
    "workflow",
    "entity_keys",
    "why",
)


def trace_id(conv_id: str | None) -> str:
    """Letters only: a digit run could be taken for a phone number or pincode and masked away."""
    if not conv_id:
        return "-"
    return "".join("abcdefghijklmnop"[int(c, 16)] for c in hashlib.sha256(conv_id.encode()).hexdigest()[:10])


def emit(conv_id: str | None, kind: str, detail: dict) -> None:
    if log.isEnabledFor(logging.INFO):
        event = kind.replace("tms_", "tms.")  # otherwise the log masker reads "tms_<12+ chars>" as an API key
        log.info(json.dumps({"trace": trace_id(conv_id), "event": event, **{k: detail[k] for k in SAFE_FIELDS if k in detail}}, ensure_ascii=False, default=str))


def configure() -> None:
    """Uvicorn configures only its own loggers; give ours a handler once."""
    if not log.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter("%(asctime)s %(name)s %(message)s"))
        log.addHandler(handler)
    log.setLevel(logging.INFO)
