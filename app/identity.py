"""Canonical identity of an NDR: one failed delivery attempt, however it reaches us.

The TMS NDR record offers `ndr_id`, `attempt_no` and `attempted_at` (there is no other attempt identifier). The webhook
body may carry any subset of them, or none. So identity is a small set of fields compared field by field, not one hash:

1. `ndr_id` on both sides: equal means the same NDR, different means a different one.
2. otherwise `attempt_no` and `attempted_at`: any field both sides have must agree, and at least one must be shared.
3. otherwise unknown. The caller then falls back to the courier's reason and remark and never contacts a customer twice
   on a guess (see Agent.start).

A webhook `event_id` identifies a *delivery*, not an NDR: it is kept for audit and used as the row id only when the
payload carries none of the fields above."""

from __future__ import annotations

import datetime as dt
import hashlib
import json

FIELDS = ("ndr_id", "attempt_no", "attempted_at")


def _time(value) -> str:
    """One spelling for one instant, so '...Z' and '...+05:30' forms of the same time compare equal."""
    text = str(value).strip()
    try:
        t = dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return text
    if t.tzinfo is None:
        return t.isoformat(timespec="seconds")
    return t.astimezone(dt.timezone.utc).isoformat(timespec="seconds")


def identity(record: dict | None) -> dict:
    """The identifying fields present in an NDR record or webhook body, normalised. Missing or blank ones are left out."""
    out: dict = {}
    for k in FIELDS:
        v = (record or {}).get(k)
        if v is None or isinstance(v, (dict, list, bool)) or str(v).strip() == "":
            continue
        out[k] = _time(v) if k == "attempted_at" else str(v).strip()[:100]
    return out


def same_ndr(a: dict, b: dict) -> bool | None:
    """True: the same NDR. False: certainly different. None: the fields cannot tell."""
    if a.get("ndr_id") and b.get("ndr_id"):
        return a["ndr_id"] == b["ndr_id"]
    shared = [k for k in ("attempt_no", "attempted_at") if a.get(k) and b.get(k)]
    if any(a[k] != b[k] for k in shared):
        return False
    return True if shared else None


def _digest(*parts) -> str:
    return hashlib.sha256(json.dumps(parts, default=str, ensure_ascii=False).encode()).hexdigest()[:12]


def canonical_key(awb: str, record: dict) -> str:
    """The stored identity of an NDR as described by the TMS record (the authoritative source)."""
    ident = identity(record)
    if ident.get("ndr_id"):
        return f"ndr:{ident['ndr_id']}"
    if ident.get("attempt_no") or ident.get("attempted_at"):
        return f"att:{awb}:{ident.get('attempt_no', '-')}:{ident.get('attempted_at', '-')}"
    return f"awb:{awb}:{_digest(record.get('reason_code'), record.get('courier_remark'))}"
