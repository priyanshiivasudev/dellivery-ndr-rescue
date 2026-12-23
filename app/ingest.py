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

import logging

from . import trace
from .config import Settings
from .db import Store, decrypt, encrypt, key_hash
from .engine import Agent, NotFound
from .identity import canonical_key, identity, same_ndr
from .safety import HELD, automation_allowed
from .tms import TMSError, TMSUnavailable
from .tools import ToolBox, ToolError

log = logging.getLogger("ingest")


def event_id_for(awb: str, record: dict | None = None, explicit: str | None = None) -> str:
    """Id of the ingestion row for one delivery, chosen from the strongest identity the payload carries:
    `ndr_id`, then attempt number / time, then the webhook's own event id, then the courier's reason."""
    ident = identity(record)
    if ident:
        return canonical_key(awb, record)
    if explicit:
        return f"hook:{explicit}"
    return canonical_key(awb, record or {})


class EventProcessor:
    def __init__(self, store: Store, agent: Agent, tools: ToolBox, settings: Settings):
        self.store, self.agent, self.tools, self.s = store, agent, tools, settings

    # ------------------------------------------------------------------ intake
    def resolve(self, awb: str, record: dict | None = None, explicit: str | None = None, api_key: str | None = None) -> str:
        """The row this delivery belongs to: an existing one that describes the same NDR, else a new id.
        `api_key` is only given for a non-default TMS tenant, whose ids are kept apart."""
        suffix = f"@{key_hash(api_key)}" if api_key else ""
        eid, ident = event_id_for(awb, record, explicit) + suffix, identity(record)
        if self.store.event_get(eid) or not ident:
            return eid
        for row in self.store.q("SELECT event_id,ndr_ident FROM ingest_events WHERE awb=?", (awb,)):
            tenant = "@" + row["event_id"].rsplit("@", 1)[1] if "@" in row["event_id"] else ""
            if tenant == suffix and same_ndr(ident, row["ndr_ident"] or {}):
                return row["event_id"]
        return eid

    def submit(self, event_id: str, source: str, awb: str, api_key: str | None = None, hook_event_id: str | None = None,
               record: dict | None = None) -> dict:
        ev = self.store.event_receive(event_id, source, awb, encrypt(api_key) if api_key else None, hook_event_id)
        self.store.event_identity(event_id, ident=identity(record))
        if ev["status"] == "processed" and not identity(record) and not event_id.startswith("hook:"):
            # an "awb:" id cannot tell a redelivery from a new attempt: look at the TMS again (Agent.start de-duplicates)
            self.store.event_reopen(event_id)
        return self.store.event_get(event_id)

    # ------------------------------------------------------------------ processing
    def process(self, event_id: str) -> str:
        """Returns: processed | duplicate | held | busy | waiting_credentials | failed | dead."""
        ev = self.store.event_get(event_id)
        if ev is None:
            return "dead"
        if ev["status"] == "processed":
            return "duplicate"
        if not automation_allowed(self.store, self.s):
            self.store.event_defer(event_id, HELD)  # kept, no attempt used; released when an operator arms automation
            trace.emit(None, "event_held", {"source": ev["source"], "why": HELD})
            return "held"
        key = decrypt(ev["key_enc"]) if ev.get("key_enc") else self.s.tms_default_key
        if not key:
            # not an attempt: keep the event, retry when credentials exist
            self.store.event_defer(event_id, "no_tms_credentials")
            log.warning("event %s parked: no TMS credentials configured", event_id)
            return "waiting_credentials"
        if not self.store.event_claim(event_id, self.s.event_max_attempts, self.s.event_stale_s):
            return "busy"  # another worker holds it, it is backing off, or attempts are exhausted
        try:
            cid, _ = self.agent.start(ev["awb"], key, source=ev["source"], dedupe=True)
        except NotFound:
            self.store.event_dead(event_id, "awb_not_found_in_tms")  # retrying cannot help
            log.warning("event %s dead: shipment not found", event_id)
            return "dead"
        except (TMSError, TMSUnavailable, ToolError) as e:
            return self._failed(event_id, type(e).__name__)
        except Exception as e:  # never lose the event because of a bug
            log.exception("event %s: unexpected error", event_id)
            return self._failed(event_id, f"unexpected:{type(e).__name__}")
        conv = self.store.get(cid)
        self.store.event_identity(event_id, ndr_key=conv.get("ndr_key") or (f"ndr:{conv['ndr_id']}" if conv.get("ndr_id") else None),
                                  ident=conv.get("ndr_ident"))
        self.store.event_done(event_id, cid)
        trace.emit(cid, "event_processed", {"source": ev["source"], "status": "processed"})
        return "processed"

    def _failed(self, event_id: str, error: str) -> str:
        outcome = self.store.event_fail(event_id, error, self.s.event_max_attempts)
        log.warning("event %s %s (%s)", event_id, outcome, error)
        trace.emit(None, "event_failed", {"status": outcome, "code": error})
        return outcome

    def recover(self, limit: int = 10) -> int:
        """Called from the scheduler: retries failed events whose backoff elapsed and events stuck in 'processing'."""
        n = 0
        for eid in self.store.events_due(limit, self.s.event_max_attempts, self.s.event_stale_s):
            if self.process(eid) == "processed":
                n += 1
        return n

    def _reached_customer(self, conv: dict) -> bool:
        return conv["state"] not in ("INITIALIZED", "CONTACTED")

    # ------------------------------------------------------------------ polling (same lifecycle as the webhook)
    def poll(self, api_key: str, limit: int, source: str = "poll") -> dict:
        tms = self.tools.client_for_key(api_key)
        kh = key_hash(api_key)
        started = skipped = failed = invalid = 0
        custom = api_key if api_key != self.s.tms_default_key else None

        def counts(**extra) -> dict:
            return {"started": started, "skipped": skipped, "failed": failed, **({"invalid": invalid} if invalid else {}), **extra}

        if not automation_allowed(self.store, self.s):
            return counts(held="recovery_mode")
        try:
            for ndr in tms.list_ndr("open"):
                if started + failed >= limit:
                    break
                if not (isinstance(ndr, dict) and isinstance(ndr.get("awb"), str) and ndr["awb"]):
                    invalid += 1  # one bad record must not hide the ones after it
                    log.warning("poll: skipped an NDR record without a usable awb")
                    continue
                eid = self.resolve(ndr["awb"], ndr, api_key=custom)
                prev = self.store.event_get(eid)
                known, certain = self.agent._conversation_for_ndr(ndr["awb"], kh, ndr)
                if known and not certain and self._reached_customer(known):
                    self.agent._flag_uncertain_repeat(known)
                if (prev and prev["status"] == "processed" and identity(ndr)) or (known and self._reached_customer(known)):
                    skipped += 1
                    continue
                self.submit(eid, source, ndr["awb"], custom, record=ndr)
                result = self.process(eid)
                if result == "processed":
                    started += 1
                elif result in ("duplicate", "busy"):
                    skipped += 1
                else:
                    failed += 1
        except (TMSUnavailable, TMSError) as e:
            return counts(error=str(e)[:120])
        return counts()
