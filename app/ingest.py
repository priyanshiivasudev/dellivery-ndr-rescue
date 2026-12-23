"""Reliable NDR event ingestion shared by the webhook and the poller.

Lifecycle of an event (table ingest_events):

    received --claim--> processing --agent.start ok--> processed
                            |  \\--error--> failed (retry after exponential backoff) --> ... --> dead (attempts exhausted)
                            \\--crash--> stays 'processing'; once its lock is older than EVENT_STALE_SECONDS it is claimed again

An event is 'processed' only after the agent operation has succeeded, so a failure can never swallow it. Claiming is a
single atomic UPDATE, so concurrent duplicate deliveries run the agent at most once at a time, and Agent.start() itself
is idempotent per (awb, TMS key), so a retry after a half-finished attempt never creates a second conversation or a second
opening message. Events are stored with the awb only (never customer data); a custom TMS key is stored encrypted.
"""
from __future__ import annotations

import hashlib
import json
import logging

from .config import Settings
from .db import Store, decrypt, encrypt, key_hash
from .engine import Agent, NotFound
from .tms import TMSError, TMSUnavailable
from .tools import ToolBox, ToolError

log = logging.getLogger("ingest")


def event_id_for(ndr_id: str | None, awb: str, explicit: str | None = None, ndr: dict | None = None) -> str:
    """Canonical identity of an NDR, the same whichever channel delivers it.

    1. `ndr_id` (the TMS identifier of one failed attempt), when present.
    2. otherwise the webhook's own event id (kept separately in `hook_event_id` for audit in every case).
    3. otherwise the AWB plus whatever distinguishes attempts (attempt number / time / reason).
    A shipment may have several NDRs, so the AWB alone is used only when nothing else exists. Events of types 2 and 3 are
    also de-duplicated against polled NDRs by the ndr_id the TMS reports when the conversation is started."""
    if ndr_id:
        return f"ndr:{ndr_id}"
    if explicit:
        return f"hook:{explicit}"
    parts = [(ndr or {}).get(k) for k in ("attempt_no", "attempted_at", "reason_code")]
    if any(p is not None for p in parts):
        return f"awb:{awb}:{hashlib.sha256(json.dumps(parts, default=str).encode()).hexdigest()[:12]}"
    return f"awb:{awb}"


class EventProcessor:
    def __init__(self, store: Store, agent: Agent, tools: ToolBox, settings: Settings):
        self.store, self.agent, self.tools, self.s = store, agent, tools, settings

    # ------------------------------------------------------------------ intake
    def submit(self, event_id: str, source: str, awb: str, api_key: str | None = None, hook_event_id: str | None = None) -> dict:
        return self.store.event_receive(event_id, source, awb, encrypt(api_key) if api_key else None, hook_event_id)

    # ------------------------------------------------------------------ processing
    def process(self, event_id: str) -> str:
        """Returns: processed | duplicate | busy | waiting_credentials | failed | dead."""
        ev = self.store.event_get(event_id)
        if ev is None:
            return "dead"
        if ev["status"] == "processed":
            return "duplicate"
        key = decrypt(ev["key_enc"]) if ev.get("key_enc") else self.s.tms_default_key
        if not key:
            # not an attempt: keep the event, retry when credentials exist
            self.store.event_defer(event_id, "no_tms_credentials")
            log.warning("event %s parked: no TMS credentials configured", event_id)
            return "waiting_credentials"
        if not self.store.event_claim(event_id, self.s.event_max_attempts, self.s.event_stale_s):
            return "busy"  # another worker holds it, it is backing off, or attempts are exhausted
        try:
            cid, _ = self.agent.start(ev["awb"], key, source=ev["source"], dedupe=True,
                                      ndr_id=event_id[4:] if event_id.startswith("ndr:") else None)
        except NotFound:
            self.store.event_dead(event_id, "awb_not_found_in_tms")  # retrying cannot help
            log.warning("event %s dead: shipment not found", event_id)
            return "dead"
        except (TMSError, TMSUnavailable, ToolError) as e:
            return self._failed(event_id, type(e).__name__)
        except Exception as e:  # never lose the event because of a bug
            log.exception("event %s: unexpected error", event_id)
            return self._failed(event_id, f"unexpected:{type(e).__name__}")
        self.store.event_done(event_id, cid)
        return "processed"

    def _failed(self, event_id: str, error: str) -> str:
        outcome = self.store.event_fail(event_id, error, self.s.event_max_attempts)
        log.warning("event %s %s (%s)", event_id, outcome, error)
        return outcome

    def recover(self, limit: int = 10) -> int:
        """Called from the scheduler: retries failed events whose backoff elapsed and events stuck in 'processing'."""
        n = 0
        for eid in self.store.events_due(limit, self.s.event_max_attempts, self.s.event_stale_s):
            if self.process(eid) == "processed":
                n += 1
        return n

    # ------------------------------------------------------------------ polling (same lifecycle as the webhook)
    def poll(self, api_key: str, limit: int, source: str = "poll") -> dict:
        tms = self.tools.client_for_key(api_key)
        kh = key_hash(api_key)
        started = skipped = failed = 0
        custom = api_key if api_key != self.s.tms_default_key else None
        try:
            for ndr in tms.list_ndr("open"):
                if started + failed >= limit:
                    break
                eid = event_id_for(ndr.get("ndr_id"), ndr["awb"], ndr=ndr)
                prev = self.store.event_get(eid)
                column, value = ("ndr_id", ndr["ndr_id"]) if ndr.get("ndr_id") else ("awb", ndr["awb"])
                if (prev and prev["status"] == "processed") or self.store.one(
                        f"SELECT id FROM conversations WHERE {column}=? AND key_hash=?", (value, kh)):
                    skipped += 1
                    continue
                self.submit(eid, source, ndr["awb"], custom)
                result = self.process(eid)
                if result == "processed":
                    started += 1
                elif result in ("duplicate", "busy"):
                    skipped += 1
                else:
                    failed += 1
        except TMSUnavailable as e:
            return {"started": started, "skipped": skipped, "failed": failed, "error": str(e)[:120]}
        return {"started": started, "skipped": skipped, "failed": failed}
