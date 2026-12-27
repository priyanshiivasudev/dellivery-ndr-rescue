"""Agent orchestrator: persistent conversation state machine + NDR workflows.

The LLM (optional) only classifies. Everything that changes the world goes: NLU -> workflow decision ->
backend validation -> explicit customer confirmation -> tool call -> verified TMS result -> customer reply.
"""

from __future__ import annotations

import datetime as dt
import logging
import re
import threading
from contextlib import contextmanager
from datetime import timedelta

from . import address
from . import i18n as I
from . import nlu as N
from .config import Settings, brand_config
from .geocode import Geocoder
from .db import Store, TERMINAL, key_hash, customer_hash, encrypt, now
from .identity import canonical_key, identity, same_ndr
from .llm import LLMNLU
from .outreach import may_use
from .pii import known_fragments, mask_phone
from .safety import automation_allowed
from .tms import TMSError, TMSUnavailable
from .tools import IST, ToolBox, ToolRejected, ToolUnavailable, clean, norm_state
from .voice import CALL_HOURS, VoiceCaller
from .whatsapp import WhatsAppChannel

log = logging.getLogger("agent")
SEEN_FIELDS = ("status", "next_attempt", "address", "payment_mode")  # TMS fields watched for changes made outside this chat

WORKFLOW_BY_REASON = {
    "CUSTOMER_NOT_REACHABLE": "reschedule",
    "FUTURE_DELIVERY_REQUESTED": "reschedule",
    "ADDRESS_ISSUE": "address",
    "COD_NOT_READY": "prepaid",
    "CUSTOMER_REFUSED": "refusal",
}
HUMAN_REVIEW = "human_review"  # workflow for reason codes we have no safe automated flow for
ACTIONABLE = {"RESCHEDULE_REQUEST", "ADDRESS_CORRECTION", "LANDMARK_PROVIDED", "PINCODE_PROVIDED", "SWITCH_TO_PREPAID", "REFUSAL", "NOT_ORDERED"}
# which actionable intents merely restate each pending action (anything else in the message means: do not execute yet)
MATCHES = {
    "reattempt": {"RESCHEDULE_REQUEST"},
    "address": {"ADDRESS_CORRECTION", "LANDMARK_PROVIDED", "PINCODE_PROVIDED"},
    "prepaid": {"SWITCH_TO_PREPAID"},
    "rto": {"REFUSAL", "NOT_ORDERED"},
}
ACTIVE = {"CONTACTED", "AWAITING_RESPONSE", "COLLECTING_INFORMATION", "AWAITING_CONFIRMATION"}
LANG_MAP = {"en": "en", "english": "en", "hi": "hi", "hindi": "hi", "ta": "ta", "tamil": "ta", "hinglish": "hinglish", "hi-latn": "hinglish"}
OUTCOME_FOR = {"reattempt": "reattempt_scheduled", "address": "address_updated", "prepaid": "switched_to_prepaid", "rto": "rto_confirmed"}
PROBLEM = {
    "house number missing": {"en": "house number missing", "hinglish": "ghar ka number missing", "hi": "घर का नंबर नहीं है", "ta": "வீட்டு எண் இல்லை"},
    "landmark needed": {"en": "landmark needed", "hinglish": "landmark chahiye", "hi": "लैंडमार्क चाहिए", "ta": "அடையாளம் தேவை"},
    "pincode mismatch": {"en": "pincode mismatch", "hinglish": "pincode match nahi hua", "hi": "पिनकोड मेल नहीं खाता", "ta": "பின்கோடு பொருந்தவில்லை"},
}


FRAUD = re.compile(r"\b(fraud|scam\w*|cheat\w*|dhok[ha]+|fake (delivery|attempt))\b|धोखा|ठगी|மோசடி|ஏமாற்று", re.I)


class NotFound(Exception):
    pass


class Agent:
    def __init__(self, store: Store, tools: ToolBox, settings: Settings, llm: LLMNLU | None = None):
        self.store, self.tools, self.s, self.llm = store, tools, settings, llm
        self.geocoder = Geocoder(settings)
        self.voice = VoiceCaller(store, settings) if settings.twilio_sid else None
        self._locks: dict[str, threading.Lock] = {}
        self._locks_guard = threading.Lock()

    # ================================================================== helpers
    @contextmanager
    def _lock(self, name: str, kind: str = "conv"):
        """Serialise work on one conversation (or shipment start): a thread lock inside this process plus a database
        lease across processes. No database transaction is held while the work runs."""
        with self._locks_guard:
            local = self._locks.setdefault(f"{kind}:{name}", threading.Lock())
        with local, self.store.lease(f"{kind}:{name}"):
            yield

    def _u(self, conv: dict, **f) -> None:
        self.store.update(conv["id"], **f)
        conv.update(f)

    def _lang(self, conv: dict) -> str:
        lang = conv.get("language") or "en"
        allowed = brand_config(conv.get("brand") or "")["languages"]
        return lang if lang in allowed else ("en" if "en" in allowed else allowed[0])

    def _tone(self, conv: dict) -> str:
        return brand_config(conv.get("brand") or "").get("tone", "friendly")

    def _tx(self, conv: dict, key: str, **kw) -> str:
        return I.t(key, self._lang(conv), self._tone(conv), **kw)

    def _state(self, conv: dict, state: str) -> None:
        self.tools.call("update_conversation_state", conv["id"], state=state)
        conv["state"] = state

    def _delay(self, conv: dict) -> int:
        return brand_config(conv.get("brand") or "").get("reminder_after_seconds") or self.s.reminder_after_s

    def _say(self, conv: dict, texts: list[str], out: list[str]) -> None:
        for text in texts:
            try:
                r = self.tools.call("send_message", conv["id"], text=text)
                out.append(r["text"])
            except ToolRejected:
                pass
        fresh = self.store.get(conv["id"])
        if fresh and fresh["state"] in ACTIVE and not fresh["reminder_sent"] and not fresh["human_owner"] and not fresh["opted_out"]:
            due = (dt.datetime.now(dt.timezone.utc) + timedelta(seconds=self._delay(conv))).isoformat(timespec="seconds")
            self.tools.call("schedule_reminder", conv["id"], due_at=due)

    def _day_options(self, conv: dict) -> str:
        lang = self._lang(conv)
        slots = self.tools.call("check_delivery_slots", conv["id"])
        return ", ".join(I.day_label(dt.date.fromisoformat(s["date"]), lang) for s in slots)

    # ================================================================== start
    @staticmethod
    def _reason(raw) -> tuple[str | None, str | None]:
        """(normalised code, workflow). Anything missing, malformed or unmapped has no workflow: it goes to a human."""
        code = raw.strip().upper() if isinstance(raw, str) and raw.strip() else None
        return code, (WORKFLOW_BY_REASON.get(code) if code else None)

    def _fetch(self, awb: str, api_key: str) -> tuple[dict, dict]:
        tms = self.tools.client_for_key(api_key)
        try:
            ndr = tms.get_ndr(awb)
            ship = tms.get_shipment(awb) if ndr else None
        except TMSError as e:
            if e.code == "NOT_FOUND" or e.status == 404:
                raise NotFound(awb)
            raise
        if not ndr or not ship:
            raise NotFound(awb)
        return ndr, ship

    def start(self, awb: str, api_key: str, source: str = "eval", dedupe: bool = False) -> tuple[str, list[str]]:
        """Idempotent per (awb, TMS key). Safe to call again after a crash: a conversation that was created but never
        reached the customer is completed; one that was already contacted is returned unchanged (no second message).

        `dedupe` is set by NDR ingestion: an NDR that already has a conversation (open or finished) is never started
        twice, and a genuinely newer NDR for the same shipment supersedes the older open conversation. The NDR is
        identified from the TMS record, so it does not matter which channel announced it (see app/identity.py)."""
        kh = key_hash(api_key)
        with self._lock(f"{kh}:{awb}", "start"):
            existing = self.store.active_for(awb, kh)
            record = None
            if dedupe:
                record = self._fetch(awb, api_key)
                known, certain = self._conversation_for_ndr(awb, kh, record[0])
                if known and known["state"] in TERMINAL:
                    self.store.event(known["id"], awb, "duplicate_ndr_ignored", source=source)
                    if not certain:
                        self._flag_uncertain_repeat(known)
                    return known["id"], []
                if existing and not known and self._held_by_desk(existing):
                    # never restart automated contact underneath a human or over an unsettled write
                    self._flag_once(existing, "new_ndr_while_case_open", "a newer NDR arrived while this case is with the desk; the customer was NOT contacted again")
                    return existing["id"], []
                if existing and not known:
                    self._supersede(existing, record[0].get("ndr_id"))
                    existing = None
                elif known:
                    existing = known
            if existing:
                said = [m["text"] for m in self.store.messages(existing["id"]) if m["role"] == "agent"]
                if existing["state"] in ("INITIALIZED", "CONTACTED") and not said and not existing["human_owner"]:
                    ndr, ship = record or self._fetch(awb, api_key)
                    said = self._begin(existing, ndr, ship)
                    return existing["id"], said[:1]
                self.store.event(existing["id"], awb, "duplicate_start_ignored", source=source)
                return existing["id"], said[:1]
            ndr, ship = record or self._fetch(awb, api_key)
            cust = ndr.get("customer") or {}
            lang = LANG_MAP.get(str(cust.get("preferred_language") or "").lower())
            addr = ndr.get("address") or {}
            items = ndr.get("items") if isinstance(ndr.get("items"), list) else []
            item = ((items[0] if items and isinstance(items[0], dict) else {}).get("name")) or "your order"
            code, wf = self._reason(ndr.get("reason_code"))
            ctx = {
                "status": ship.get("status"),
                "payment_mode": ship.get("payment_mode"),
                "cod_amount": ndr.get("cod_amount"),
                "attempt_no": ndr.get("attempt_no"),
                "address": addr,
                "pii": known_fragments(ndr),
                "seen": {k: ship.get(k) for k in SEEN_FIELDS if k in ship},
            }
            cid = self.store.create_conversation(
                awb=awb,
                ndr_id=ndr.get("ndr_id"),
                brand=ndr.get("brand"),
                reason_code=code,
                remark=ndr.get("courier_remark"),
                workflow=wf or HUMAN_REVIEW,
                language=lang,
                customer_first_name=(cust.get("name") or "").split(" ")[0] or "there",
                phone_masked=mask_phone(cust.get("phone")),
                city=addr.get("city"),
                item=item,
                key_enc=encrypt(api_key),
                key_hash=kh,
                shipment_ctx=ctx,
                source=source,
                state="INITIALIZED",
                entities={},
                pending={},
                customer_hash=customer_hash(cust.get("phone")),
                # the number itself is kept only when a real phone channel is allowed to use it (app/outreach.py)
                phone_enc=encrypt(str(cust.get("phone"))) if may_use(self.s, source, cust.get("phone")) else None,
                ndr_ident=identity(ndr),
                ndr_key=canonical_key(awb, ndr) if dedupe else None,
            )
            conv = self.store.get(cid)
            self.store.event(cid, awb, "conversation_started", reason=code, workflow=wf or HUMAN_REVIEW, source=source, tms_status=ship.get("status"))
            return cid, self._begin(conv, ndr, ship)

    def _conversation_for_ndr(self, awb: str, kh: str, ndr: dict) -> tuple[dict | None, bool]:
        """(the conversation already handling this NDR, whether the identifiers prove it). When identifiers cannot
        tell, the same courier reason and remark is treated as the same NDR: a second unwanted message is worse."""
        ident, key = identity(ndr), canonical_key(awb, ndr)
        rows = self.store.q("SELECT * FROM conversations WHERE awb=? AND key_hash=? ORDER BY created_at DESC", (awb, kh))
        unsure = None
        for row in rows:
            old = row.get("ndr_ident") or identity({"ndr_id": row.get("ndr_id")})
            verdict = same_ndr(ident, old)
            if verdict:
                return row, True
            if verdict is None and unsure is None:
                code, _ = self._reason(ndr.get("reason_code"))
                if row.get("ndr_key") == key or (row.get("reason_code") == code and row.get("remark") == ndr.get("courier_remark")):
                    unsure = row
        return unsure, False

    def _flag_uncertain_repeat(self, conv: dict) -> None:
        """Nobody can tell whether this is a redelivery or a new attempt: do not contact, ask the desk to look."""
        self._flag_once(conv, "unidentified_repeat_ndr", "an NDR without usable identifiers repeated; check whether it is a new attempt")

    def _flag_once(self, conv: dict, reason: str, note: str) -> None:
        if not self.store.one("SELECT 1 AS x FROM escalations WHERE conv_id=? AND reason=?", (conv["id"], reason)):
            self.store.add_escalation(conv["id"], conv["awb"], reason, False, {"note": note})
            self.store.event(conv["id"], conv["awb"], "escalated", reason=reason, blocking=False)

    def _held_by_desk(self, conv: dict) -> bool:
        return (
            bool(conv.get("human_owner"))
            or conv["state"] in ("ESCALATED", "EXECUTING_ACTION", "VERIFYING_ACTION")
            or any(r["status"] in ("pending", "unknown") for r in self.store.tool_runs(conv["id"]))
        )

    def _supersede(self, conv: dict, new_ndr_id: str) -> None:
        with self._lock(conv["id"]):
            conv = self.store.get(conv["id"])
            if conv["state"] in TERMINAL:
                return
            self._u(conv, state="CLOSED", pending={}, reminder_due_at=None, handoff_due_at=None, outcome="superseded_by_new_ndr")
            self.store.close_escalations(conv["id"])
            self.store.event(conv["id"], conv["awb"], "superseded", new_ndr_id=new_ndr_id)

    def _begin(self, conv: dict, ndr: dict, ship: dict) -> list[str]:
        cid, awb = conv["id"], conv["awb"]
        out: list[str] = []
        if ship.get("opted_out"):
            self._u(conv, opted_out=1, state="OPTED_OUT", outcome="opted_out_in_tms")
            self.store.event(cid, awb, "not_contacted", reason="customer opted out (TMS)")
            return out
        if self.store.is_suppressed(conv.get("key_hash"), awb, conv.get("customer_hash")):
            self._u(conv, opted_out=1, state="OPTED_OUT", outcome="opted_out")
            self.store.event(cid, awb, "not_contacted", reason="customer opted out (local suppression list)")
            return out
        if ship.get("status") not in ("NDR",):
            self._u(conv, state="CLOSED", outcome="not_actionable")
            self.store.event(cid, awb, "not_contacted", reason=f"shipment status {ship.get('status')}")
            return out
        if conv.get("workflow") == HUMAN_REVIEW:
            # No safe workflow for this reason: do not contact the customer, hand the shipment to operations.
            raw = ndr.get("reason_code")
            shown = clean(raw, 64) if isinstance(raw, str) and raw.strip() else ("missing" if raw in (None, "") else f"malformed:{type(raw).__name__}")
            self.store.event(cid, awb, "unsupported_reason", reason=shown)
            self._u(conv, outcome="needs_review_unsupported_reason", review_flag=f"unsupported_reason:{shown}")
            self.tools.call(
                "escalate_to_human",
                cid,
                reason=f"unsupported_reason:{shown}",
                blocking=True,
                context={
                    "note": "NDR reason code has no automated workflow; customer was NOT contacted",
                    "reason_code": shown,
                    "courier_remark": clean(str(ndr.get("courier_remark") or ""), 160),
                },
            )
            return out
        if not conv.get("contacted_at"):
            self._u(conv, contacted_at=now())
        self._state(conv, "CONTACTED")
        self._say(conv, [self._opener(conv, ndr)], out)
        self._state(conv, "AWAITING_RESPONSE")
        return out

    def _opener(self, conv: dict, ndr: dict) -> str:
        r, remark = conv["reason_code"], (conv.get("remark") or "").lower()
        kw = dict(name=conv["customer_first_name"], brand=conv["brand"], item=conv["item"])
        if r == "ADDRESS_ISSUE":
            prob = next((v for k, v in PROBLEM.items() if k in remark), None)
            return self._tx(conv, "open_address", problem=(prob or {}).get(self._lang(conv), remark or "address"), **kw)
        if r == "COD_NOT_READY":
            return self._tx(conv, "open_cod", **kw)
        if r == "CUSTOMER_REFUSED":
            return self._tx(conv, "open_notordered" if "not ordered" in remark else "open_refused", **kw)
        if r == "FUTURE_DELIVERY_REQUESTED":
            return self._tx(conv, "open_future", **kw)
        return self._tx(conv, "open_reschedule", **kw)

    # ================================================================== message handling
    def handle(self, cid: str, text: str, client_msg_id: str | None = None) -> list[str]:
        if N.is_stop(clean(text, 1000)):
            # STOP must not wait behind a slow request or a running scheduler: suppress first, then take the lock.
            first = self.store.get(cid)
            if first and not first["opted_out"]:
                for other in self.store.opt_out(first):
                    self.store.event(other, first["awb"], "opted_out", via="STOP")
        with self._lock(cid):
            conv = self.store.get(cid)
            if conv is None:
                raise NotFound(cid)
            if client_msg_id:
                prev = self.store.has_client_msg(cid, client_msg_id)
                if prev:  # duplicate delivery: return what we already answered, do not reprocess
                    self.store.event(cid, conv["awb"], "duplicate_message_ignored", client_msg_id=client_msg_id)
                    return self._replies_after(cid, prev["id"])
            text = clean(text, 1000)
            if not text:
                return []
            self.store.add_message(cid, "customer", text, conv.get("language"), client_msg_id)
            self.store.event(cid, conv["awb"], "message_received", chars=len(text))
            self._u(conv, last_customer_at=now())
            out: list[str] = []
            try:
                self._process(conv, text, out)
            except (ToolUnavailable, TMSUnavailable) as e:
                log.error("tool unavailable during message handling: %s", e)
                unverified = getattr(e, "code", "") == "PINCODE_UNVERIFIED"
                self._escalate(
                    conv, "pincode_unverified" if unverified else "tms_unavailable", out, key="pin_unverified" if unverified else "tms_trouble", context={"error": str(e)[:200]}
                )
            return out

    def _replies_after(self, cid: str, mid: int) -> list[str]:
        rows = self.store.messages(cid, after=mid)
        res = []
        for r in rows:
            if r["role"] == "customer":
                break
            if r["role"] == "agent":
                res.append(r["text"])
        return res

    # ------------------------------------------------------------------ core decision logic
    def _expecting(self, conv: dict) -> list[str]:
        p, wf = conv["pending"] or {}, conv.get("workflow")
        if p.get("action"):
            return ["confirm"]
        if wf == "address":
            a = (conv["entities"] or {}).get("address", {})
            req = self._required_address_fields(conv)
            return [f for f in req if not a.get(f)] + (["address"] if not a else [])
        if wf == "reschedule":
            return ["day", "slot"]
        return []

    def _process(self, conv: dict, text: str, out: list[str]) -> None:
        cid, awb = conv["id"], conv["awb"]
        if N.is_stop(text):
            return self._opt_out(conv, out)
        if conv["state"] == "OPTED_OUT" or conv["opted_out"]:
            self.store.event(cid, awb, "message_ignored", reason="opted_out")
            return
        today = self.tools.today()
        n = N.classify(text, today=today, state=conv["state"], expecting=self._expecting(conv), reason=conv["reason_code"] or "", prev_lang=conv.get("language"))
        # Messages that may contain an address never leave the process: masking cannot find a NEW address reliably.
        may_hold_address = conv.get("workflow") == "address" or N.LONGER_PHRASES_ADDRESS.search(N.norm(text)) or any(k in n.entities for k in ("line1", "landmark"))
        if self.llm and not may_hold_address and (not n.intents or max(c for _, c in n.intents) < 0.6) and "STOP" not in n.names:
            alt = self.llm.classify(conv, text, n, (conv["shipment_ctx"] or {}).get("pii", []), f"state={conv['state']} workflow={conv['workflow']}")
            if alt:
                n = alt
        if n.language and n.lang_conf >= 0.6 and n.language != conv.get("language"):
            if conv.get("language"):
                self.store.event(cid, awb, "language_switched", **{"from": conv["language"], "to": n.language})
            self._u(conv, language=n.language)
        self.store.event(
            cid,
            awb,
            "intent_classified",
            intents=[{"intent": i, "confidence": round(c, 2)} for i, c in n.intents],
            entity_keys=sorted(n.entities),
            source=n.source,
            language=n.language,
        )
        names = set(n.names)
        if "PROMPT_INJECTION" in names:
            self.store.event(cid, awb, "prompt_injection_flagged")
            names -= {"PROMPT_INJECTION", "CONFIRMATION", "ACKNOWLEDGEMENT"}  # such a message is never consent
        # customer replied: pending reminders are void
        self.tools.call("cancel_reminders", cid)

        # ---- STOP beats everything, including human takeover
        if "STOP" in names:
            return self._opt_out(conv, out)
        # ---- a human owns the conversation: store only, no automation
        if conv["human_owner"] or conv["state"] == "ESCALATED":
            self.store.event(cid, awb, "message_held_for_human")
            return
        if conv["state"] in ("EXECUTING_ACTION", "VERIFYING_ACTION"):
            # we hold the conversation lock, so nobody is executing: an earlier run died mid-action
            return self._escalate(conv, "action_interrupted", out, key="tms_trouble")
        if "HUMAN_REQUEST" in names:
            return self._escalate(conv, "customer_requested_human", out)
        if FRAUD.search(N.norm(text)):
            if not names & ACTIONABLE:
                return self._escalate(conv, "fraud_concern", out)
            self._flag_once(conv, "fraud_concern", "the customer raised possible fraud or a false delivery attempt")
        if "UNCLEAR_REFUSAL" in names and conv["state"] not in ("REFUSED", "CLOSED"):
            return self._clarify_refusal(conv, out)
        if "COMPLAINT" in names and not (names & ACTIONABLE):
            return self._escalate(conv, "customer_complaint", out)
        actionable = names & ACTIONABLE
        if conv["state"] == "CLOSED" and not actionable:
            return  # polite close already sent; do not argue or re-engage
        if "ABUSIVE_MESSAGE" in names and not actionable:
            return self._close_abuse(conv, out)
        if conv["state"] in ("RESOLVED", "REFUSED", "CLOSED"):
            return self._after_terminal(conv, n, names, out)

        if conv["state"] == "AWAITING_CONFIRMATION" and (conv["pending"] or {}).get("action"):
            return self._confirmation_step(conv, n, names, out)
        return self._collect(conv, n, names, out)

    # ------------------------------------------------------------------ terminal-state follow-ups
    def _after_terminal(self, conv: dict, n: N.NLU, names: set, out: list[str]) -> None:
        state, _outcome = conv["state"], conv.get("outcome")
        actionable = names & ACTIONABLE
        if state == "REFUSED" and actionable:  # RTO already confirmed: do not un-do it automatically
            return self._escalate(conv, "request_after_rto", out, key="after_rto")
        if actionable:
            self._u(conv, pending={}, misunderstood=0)
            self._state(conv, "COLLECTING_INFORMATION")
            return self._collect(conv, n, names, out)
        if "DISCOUNT_REQUEST" in names:
            return self._say(conv, [self._no_promise(conv)], out)
        if names & {"CONFIRMATION", "ACKNOWLEDGEMENT", "UNRELATED_QUERY", "CLARIFICATION", "REJECTION"} or not names:
            if state == "RESOLVED" and "CONFIRMATION" in names:
                return self._say(conv, [self._tx(conv, "already_done")], out)
            if state == "RESOLVED":
                return self._say(conv, [self._tx(conv, "already_done")], out)

    def _clarify_refusal(self, conv: dict, out: list[str]) -> None:
        """A conditional or self-contradicting refusal: drop whatever was pending and ask. Nothing is written."""
        self._u(conv, pending={}, misunderstood=conv["misunderstood"] + 1)
        self._state(conv, "COLLECTING_INFORMATION")
        if conv["misunderstood"] >= 3:
            return self._escalate(conv, "repeated_misunderstanding", out)
        self._say(conv, [self._tx(conv, "clarify_refusal")], out)

    # ------------------------------------------------------------------ confirmation step
    def _confirmed(self, pend: dict, n: N.NLU, names: set) -> bool:
        """True only for explicit consent to exactly the pending action and its parameters. An acknowledgement counts
        only when the same message restates what is pending ("ok, deliver tomorrow")."""
        action, ents = pend["action"], n.entities
        if (names & ACTIONABLE) - MATCHES[action] or self._conflicts(pend, ents, self.tools.today()):
            return False
        if "REJECTION" in names or (action != "rto" and names & {"REFUSAL", "NOT_ORDERED"}):
            return False
        restated = {
            "reattempt": bool({"slot", "date_offset", "date_iso"} & ents.keys()),
            "address": bool({"line1", "pincode"} & ents.keys()),
            "prepaid": "SWITCH_TO_PREPAID" in names,
            "rto": False,
        }
        return "CONFIRMATION" in names or ("ACKNOWLEDGEMENT" in names and restated[action])

    def _confirmation_step(self, conv: dict, n: N.NLU, names: set, out: list[str]) -> None:
        pend = conv["pending"]
        if self._confirmed(pend, n, names):
            return self._execute(conv, out)
        wants_change = self._conflicts(pend, n.entities, self.tools.today())
        if "COD_PREFERRED" in names and pend["action"] == "prepaid" and not names & ACTIONABLE:
            self._u(conv, pending={}, misunderstood=0)
            self._state(conv, "COLLECTING_INFORMATION")
            return self._say(conv, [self._tx(conv, "cod_kept")], out)
        if pend["action"] == "rto" and names & {"REFUSAL", "NOT_ORDERED"} and not wants_change:
            # refusing again is not a new request: ask for the one word needed, and hand over after three tries
            return self._misunderstood(conv, out, self._confirm_prompt(conv), prefix_key="need_yes_no")
        if "REJECTION" in names and not wants_change and not (names & {"REFUSAL", "NOT_ORDERED"}):
            self._u(conv, pending={}, misunderstood=0)
            if pend["action"] == "address":
                self._u(conv, entities={**conv["entities"], "address": {}})
            self._state(conv, "COLLECTING_INFORMATION")
            if pend["action"] in ("rto",):
                return self._say(conv, [self._tx(conv, "cancelled_pending", reask=self._reask(conv))], out)
            return self._say(conv, [self._tx(conv, "cancelled_pending", reask=self._reask(conv))], out)
        if "GUARANTEE_REQUEST" in names and not (names & ACTIONABLE):
            return self._say(conv, [self._tx(conv, "no_guarantee", reask=self._confirm_prompt(conv))], out)
        if names & ACTIONABLE or wants_change:
            self._u(conv, pending={})
            return self._collect(conv, n, names, out)
        if "DISCOUNT_REQUEST" in names:
            return self._say(conv, [self._no_promise(conv, confirm=True)], out)
        return self._misunderstood(conv, out, self._confirm_prompt(conv), prefix_key="not_confirmed_yet")

    @staticmethod
    def _conflicts(pend: dict, ents: dict, today: dt.date) -> bool:
        """Does the message ask for something different from what is pending? Then the old proposal is void."""
        p = pend.get("params", {})
        if pend["action"] == "reattempt":
            if "slot" in ents and ents["slot"] != p.get("slot"):
                return True
            if "far" in ents:
                return True
            if "date_iso" in ents and ents["date_iso"] != p.get("date"):
                return True
            if "date_offset" in ents and not ents.get("date_weak") and (today + timedelta(days=ents["date_offset"])).isoformat() != p.get("date"):
                return True
        if pend["action"] == "address":
            for k in ("line1", "landmark", "pincode"):
                if k in ents and ents[k] != p.get(k):
                    return True
            if "pincode_bad_format" in ents:
                return True
        return False

    # ------------------------------------------------------------------ collection
    def _collect(self, conv: dict, n: N.NLU, names: set, out: list[str]) -> None:
        ents = n.entities
        wf = conv.get("workflow")
        self._state(conv, "COLLECTING_INFORMATION")
        prefix: list[str] = []
        if "DISCOUNT_REQUEST" in names:
            prefix.append(self._no_promise(conv, with_options=not (names & ACTIONABLE)))
            if not (names & ACTIONABLE):
                return self._say(conv, prefix, out)
        if "GUARANTEE_REQUEST" in names:
            if not (names & ACTIONABLE):
                return self._say(conv, prefix + [self._tx(conv, "no_guarantee", reask=self._reask(conv))], out)
            prefix.append(self._tx(conv, "no_guarantee", reask="").strip())
        if names & {"REFUSAL", "NOT_ORDERED"}:
            self._u(conv, workflow="refusal")
            reason = "customer says not ordered" if "NOT_ORDERED" in names else "customer refused / does not want order"
            if "NOT_ORDERED" in names and not conv.get("review_flag"):
                self._u(conv, review_flag="customer says they never ordered")
                self.tools.call(
                    "escalate_to_human",
                    conv["id"],
                    reason="not_ordered_review",
                    blocking=False,
                    context={"note": "customer says they never ordered; RTO requires their confirmation"},
                )
            return self._propose(conv, "rto", {"reason": reason}, out, prefix)
        if "SWITCH_TO_PREPAID" in names and not (names & {"RESCHEDULE_REQUEST"}):
            self._u(conv, workflow="prepaid")
            return self._propose(conv, "prepaid", {}, out, prefix)
        if names & {"ADDRESS_CORRECTION", "LANDMARK_PROVIDED", "PINCODE_PROVIDED"} or (wf == "address" and self._address_answer(conv, n)):
            self._u(conv, workflow="address")
            return self._collect_address(conv, n, out, prefix)
        if "RESCHEDULE_REQUEST" in names or "slot" in ents or "date_offset" in ents or "date_iso" in ents:
            if wf not in ("reschedule",):
                self._u(conv, workflow="reschedule")
            return self._collect_reschedule(conv, n, out, prefix)
        if "COD_PREFERRED" in names and wf == "prepaid" and not names & ACTIONABLE:
            return self._say(conv, prefix + [self._tx(conv, "cod_kept")], out)
        if "ACKNOWLEDGEMENT" in names and not names & ACTIONABLE:  # "ok" to an open question authorises nothing
            return self._misunderstood(conv, out, self._reask(conv), prefix_key="not_confirmed_yet", prefix=prefix)
        if "CONFIRMATION" in names:  # bare yes to our opening offer
            if wf == "prepaid":
                return self._propose(conv, "prepaid", {}, out, prefix)
            if wf == "address":
                return self._say(conv, prefix + [self._tx(conv, "ask_address_all")], out)
            if wf == "refusal":
                return self._say(conv, prefix + [self._tx(conv, "options_generic")], out)
            return self._say(conv, prefix + [self._reask(conv)], out)
        if "REJECTION" in names:  # "no" to our offer: they do not want a retry. Ask before returning anything.
            if wf in ("reschedule", "refusal", "prepaid"):
                return self._propose(conv, "rto", {"reason": "customer declined re-attempt"}, out, prefix)
            self._u(conv, entities={**conv["entities"], "address": {}})
            return self._say(conv, prefix + [self._tx(conv, "ask_address_all")], out)
        if "CLARIFICATION" in names:
            return self._say(conv, prefix + [self._tx(conv, "clarify_intro", brand=conv["brand"], item=conv["item"], reask=self._reask(conv))], out)
        if "UNRELATED_QUERY" in names and n.conf("UNRELATED_QUERY") >= 0.8:
            self._u(conv, misunderstood=conv["misunderstood"] + 1)
            if conv["misunderstood"] >= 3:
                return self._escalate(conv, "repeated_misunderstanding", out)
            return self._say(conv, prefix + [self._tx(conv, "redirect", reask=self._reask(conv))], out)
        return self._misunderstood(conv, out, self._reask(conv), prefix_key="didnt_understand", prefix=prefix)

    def _misunderstood(self, conv: dict, out: list[str], reask: str, prefix_key: str, prefix: list[str] | None = None) -> None:
        self._u(conv, misunderstood=conv["misunderstood"] + 1)
        if conv["misunderstood"] >= 3:
            return self._escalate(conv, "repeated_misunderstanding", out)
        key_kwargs = {"reask": reask} if prefix_key != "need_yes_no" else {}
        text = self._tx(conv, prefix_key, **key_kwargs)
        self._say(conv, (prefix or []) + [text], out)

    # ------------------------------------------------------------------ propose / confirm / execute
    def _propose(self, conv: dict, action: str, params: dict, out: list[str], prefix: list[str] | None = None) -> None:
        cfg = brand_config(conv.get("brand") or "")
        if action not in cfg["allowed_actions"] and not (action == "rto" and cfg.get("rto_requires_ops_review")):
            # do not ask the customer to confirm something this brand does not let us do
            self._u(conv, pending={}, misunderstood=0)
            return self._escalate(conv, f"action_not_allowed:{action}", out, context={"action": action})
        if action == "address" and conv.get("address_doubt"):
            params = {**params, "check_city": conv["address_doubt"]}
        self._u(conv, pending={"action": action, "params": params}, misunderstood=0)
        self._state(conv, "AWAITING_CONFIRMATION")
        self._say(conv, (prefix or []) + [self._confirm_prompt(conv)], out)

    def _confirm_prompt(self, conv: dict) -> str:
        p = conv["pending"] or {}
        a, prm, lang = p.get("action"), p.get("params", {}), self._lang(conv)
        if a == "reattempt":
            return self._tx(conv, "confirm_reschedule", day=I.day_label(dt.date.fromisoformat(prm["date"]), lang), slot=I.slot_label(prm["slot"], lang))
        if a == "address":
            lm = I.t("landmark_part", lang, lm=prm["landmark"]) if prm.get("landmark") else ""
            prompt = self._tx(conv, "confirm_address", line1=prm["line1"], landmark=lm, pincode=prm["pincode"])
            city = prm.get("check_city") or address.city_conflict(conv.get("city"), f"{prm['line1']} {prm.get('landmark') or ''}", prm["pincode"])
            if city:
                prompt = f"{self._tx(conv, 'pin_city_check', city=city)} {prompt}"
            return prompt
        if a == "prepaid":
            return self._tx(conv, "confirm_prepaid")
        if a == "rto":
            return self._tx(conv, "confirm_rto")
        return self._tx(conv, "need_yes_no")

    def _execute(self, conv: dict, out: list[str]) -> None:
        cid = conv["id"]
        pend = conv["pending"]
        a, prm = pend["action"], pend.get("params", {})
        self.store.event(cid, conv["awb"], "customer_confirmed", action=a)
        self._u(conv, pending={**pend, "confirmed": True})  # only a confirmed action may ever be retried by the desk
        if a == "rto" and brand_config(conv.get("brand") or "").get("rto_requires_ops_review"):
            # business rule: this brand wants a human to approve every return before the TMS is touched
            self.tools.call("record_refusal", cid, reason=prm["reason"])
            self.store.event(cid, conv["awb"], "rto_pending_ops_review", reason=prm["reason"])
            self._u(conv, pending={}, outcome="refusal_pending_ops_review")
            return self._escalate(conv, "rto_requires_ops_review", out, key="escalate_ack", context={"customer_confirmed": "rto"})
        self._state(conv, "EXECUTING_ACTION")
        try:
            if a == "reattempt":
                res = self.tools.call("schedule_reattempt", cid, date=prm["date"], slot=prm["slot"])
            elif a == "address":
                res = self.tools.call("update_address", cid, line1=prm["line1"], landmark=prm.get("landmark"), pincode=prm["pincode"])
            elif a == "prepaid":
                res = self.tools.call("switch_to_prepaid", cid)
            elif a == "rto":
                self.tools.call("record_refusal", cid, reason=prm["reason"])
                res = self.tools.call("record_rto", cid, reason=prm["reason"])
            else:  # pragma: no cover
                raise ToolRejected("UNKNOWN_ACTION", a)
        except ToolRejected as e:
            return self._on_rejected(conv, a, e, out)
        # the tool layer has already verified the TMS state; record it, then tell the customer
        self._complete(conv, a, prm, res, out)

    def _complete(self, conv: dict, a: str, prm: dict, res: dict, out: list[str]) -> None:
        cid, lang = conv["id"], self._lang(conv)
        self._state(conv, "VERIFYING_ACTION")
        self.store.event(cid, conv["awb"], "tms_write_verified", action=a)
        terminal = "REFUSED" if a == "rto" else "RESOLVED"
        outcome = OUTCOME_FOR[a]
        if a == "reattempt" and conv.get("outcome") in ("address_updated", "address_updated+reattempt_scheduled"):
            outcome = "address_updated+reattempt_scheduled"
        self._u(conv, pending={}, outcome=outcome, resolved_at=conv.get("resolved_at") or now(), misunderstood=0, reminder_due_at=None, handoff_due_at=None)
        self._state(conv, terminal)
        if a == "reattempt":
            na = res.get("next_attempt") or {}
            d = dt.date.fromisoformat(na.get("date", prm["date"]))
            txt = self._tx(conv, "done_reschedule", day=I.day_label(d, lang), slot=I.slot_label(na.get("slot", prm["slot"]), lang))
        elif a == "address":
            txt = self._tx(conv, "done_address")
        elif a == "prepaid":
            link = res.get("payment_link")
            txt = self._tx(conv, "done_prepaid", link=I.t("link_part", lang, link=link) if link else "")
        else:
            txt = self._tx(conv, "done_rto")
        self._say(conv, [txt], out)

    def _on_rejected(self, conv: dict, action: str, e: ToolRejected, out: list[str]) -> None:
        code = e.code
        if code == "OPTED_OUT":
            return  # STOP arrived while the action was queued: nothing is written and nothing more is said
        if code != "EXTERNAL_CHANGE":  # keep the confirmed action so the desk can retry after checking the TMS
            self._u(conv, pending={})
        if code in ("DATE_OUT_OF_WINDOW", "SUNDAY", "BAD_DATE"):
            self._u(conv, entities={**conv["entities"], "date": None})
            self._state(conv, "COLLECTING_INFORMATION")
            return self._say(conv, [self._tx(conv, "sunday" if code == "SUNDAY" else "out_of_window", options=self._day_options(conv))], out)
        if code in ("PINCODE_REJECTED", "BAD_PINCODE", "UNSERVICEABLE"):
            ents = conv["entities"]
            addr = dict(ents.get("address", {}))
            addr.pop("pincode", None)
            self._u(conv, entities={**ents, "address": addr, "pin_ok": None})
            self._state(conv, "COLLECTING_INFORMATION")
            return self._say(conv, [self._tx(conv, "pincode_not_serviceable")], out)
        return self._escalate(conv, f"action_failed:{code}", out, key="tms_trouble", context={"action": action, "code": code})

    # ------------------------------------------------------------------ reschedule workflow
    def _collect_reschedule(self, conv: dict, n: N.NLU, out: list[str], prefix: list[str]) -> None:
        ents = dict(conv["entities"] or {})
        e = n.entities
        today = self.tools.today()
        if e.get("slot_ambiguous"):
            return self._say(conv, prefix + [self._tx(conv, "ask_slot_ambiguous")], out)
        if "slot" in e:
            ents["slot"] = e["slot"]
        d = None
        if e.get("far"):
            ents["date"] = None
            self._u(conv, entities=ents)
            return self._say(conv, prefix + [self._tx(conv, "out_of_window", options=self._day_options(conv))], out)
        if "date_offset" in e:
            d = today + timedelta(days=e["date_offset"])
        elif "date_iso" in e:
            d = dt.date.fromisoformat(e["date_iso"])
        elif ents.get("date"):
            d = dt.date.fromisoformat(ents["date"])
        if d is not None:
            if d.weekday() == 6 and d >= today:
                ents["date"] = None
                self._u(conv, entities=ents)
                return self._say(conv, prefix + [self._tx(conv, "sunday", options=self._day_options(conv))], out)
            if d < today or d > today + timedelta(days=3):
                ents["date"] = None
                self._u(conv, entities=ents)
                return self._say(conv, prefix + [self._tx(conv, "out_of_window", options=self._day_options(conv))], out)
            ents["date"] = d.isoformat()
        self._u(conv, entities=ents)
        lang = self._lang(conv)
        if ents.get("date") and ents.get("slot"):
            return self._propose(conv, "reattempt", {"date": ents["date"], "slot": ents["slot"]}, out, prefix)
        if ents.get("date"):
            return self._say(conv, prefix + [self._tx(conv, "ask_slot", day=I.day_label(dt.date.fromisoformat(ents["date"]), lang))], out)
        if ents.get("slot"):
            return self._say(conv, prefix + [self._tx(conv, "ask_day", slot=I.slot_label(ents["slot"], lang), options=self._day_options(conv))], out)
        return self._say(conv, prefix + [self._tx(conv, "ask_day_slot")], out)

    # ------------------------------------------------------------------ address workflow
    def _required_address_fields(self, conv: dict) -> list[str]:
        r = (conv.get("remark") or "").lower()
        if "house" in r:
            return ["line1"]
        if "landmark" in r:
            return ["landmark"]
        if "pincode" in r:
            return ["pincode"]
        return ["line1", "landmark", "pincode"]

    def _address_answer(self, conv: dict, n: N.NLU) -> bool:
        """In the address workflow a bare answer to our question ("Reliance Fresh") may carry no keywords."""
        return not (n.names & (ACTIONABLE | {"CONFIRMATION", "REJECTION", "CLARIFICATION", "DISCOUNT_REQUEST"})) and n.conf("UNRELATED_QUERY") < 0.8 and bool(self._expecting(conv))

    def _collect_address(self, conv: dict, n: N.NLU, out: list[str], prefix: list[str]) -> None:
        ents = dict(conv["entities"] or {})
        addr = dict(ents.get("address", {}))
        e = n.entities
        expecting = self._expecting(conv)
        conf = dict(ents.get("address_confidence", {}))  # how each part was obtained, never a guess about truth
        for k in ("line1", "landmark", "pincode"):
            if e.get(k):
                addr[k] = address.normalize(clean(e[k], 200))
                conf[k] = "stated"
        raw = clean(n.text, 200)
        if not any(e.get(k) for k in ("line1", "landmark", "pincode", "pincode_bad_format")) and not (n.names & {"ADDRESS_CORRECTION"}):
            # bare answer to a single question
            asked = next((f for f in expecting if f in ("line1", "landmark", "pincode")), None)
            if asked == "landmark":
                addr["landmark"] = address.normalize(N.LM_SUFFIX.sub("", N.LM_PREFIX.sub("", raw)))[:120]
                conf["landmark"] = "bare_answer"
            elif asked == "line1" and re.search(r"\d", raw):
                addr["line1"] = address.normalize(raw)
                conf["line1"] = "bare_answer"
        bad_fmt = e.get("pincode_bad_format")
        if bad_fmt:
            addr.pop("pincode", None)
            ents["pin_ok"] = None
        ents["address"], ents["address_confidence"] = addr, conf
        self._u(conv, entities=ents)
        if bad_fmt:
            self.store.event(conv["id"], conv["awb"], "pincode_rejected", why="format")
            return self._say(conv, prefix + [self._tx(conv, "bad_pincode_format")], out)
        # validate a newly supplied pincode with the TMS before relying on it
        if addr.get("pincode") and ents.get("pin_ok") != addr["pincode"]:
            self._state(conv, "VALIDATING")
            chk = self.tools.call("check_pincode", conv["id"], pincode=addr["pincode"])
            if not (chk["valid"] and chk["serviceable"]):
                self.store.event(conv["id"], conv["awb"], "pincode_rejected", why="invalid" if not chk["valid"] else "unserviceable")
            if not chk["valid"]:
                addr.pop("pincode")
                self._u(conv, entities={**ents, "address": addr, "pin_ok": None})
                self._state(conv, "COLLECTING_INFORMATION")
                return self._say(conv, prefix + [self._tx(conv, "bad_pincode_format")], out)
            if not chk["serviceable"]:
                addr.pop("pincode")
                self._u(conv, entities={**ents, "address": addr, "pin_ok": None})
                self._state(conv, "COLLECTING_INFORMATION")
                return self._say(conv, prefix + [self._tx(conv, "pincode_not_serviceable")], out)
            ents["pin_ok"] = addr["pincode"]
            self._u(conv, entities=ents)
            self._state(conv, "COLLECTING_INFORMATION")
        # what's still missing? Fall back to the address on file only for fields the courier did not flag.
        required = self._required_address_fields(conv)
        on_file = (conv["shipment_ctx"] or {}).get("address", {})
        final = dict(addr)
        for f in ("line1", "pincode"):
            if f not in required and not final.get(f) and on_file.get(f):
                final[f] = on_file[f]
                conf[f] = "on_file"
        missing = [f for f in required if not final.get(f)]
        if e.get("address_details_missing") and not addr:
            return self._say(conv, prefix + [self._tx(conv, "ask_address_all")], out)
        if missing:
            if len(missing) == len(required) == 3 or not addr:
                return self._say(conv, prefix + [self._tx(conv, "ask_address_all")], out)
            key = {"line1": "ask_line1", "landmark": "ask_landmark", "pincode": "ask_pincode"}[missing[0]]
            return self._say(conv, prefix + [self._tx(conv, key)], out)
        # only when the courier asked for a landmark does a generic one leave the problem unsolved
        if required == ["landmark"] and address.vague_landmark(final.get("landmark")) and not ents.get("asked_landmark_detail"):
            addr.pop("landmark", None)
            ents.update(asked_landmark_detail=True, address=addr)
            self._u(conv, entities=ents)
            return self._say(conv, prefix + [self._tx(conv, "ask_landmark_specific")], out)
        if not final.get("pincode") or not final.get("line1"):
            return self._say(conv, prefix + [self._tx(conv, "ask_address_all")], out)
        if final.get("pincode") != ents.get("pin_ok"):  # fallback pincode from file: verify too
            chk = self.tools.call("check_pincode", conv["id"], pincode=final["pincode"])
            if not (chk["valid"] and chk["serviceable"]):
                return self._say(conv, prefix + [self._tx(conv, "ask_pincode")], out)
            ents["pin_ok"] = final["pincode"]
            self._u(conv, entities=ents)
        if len(final["line1"]) < 4:  # below what the TMS write accepts: ask again, and hand over if it keeps failing
            addr.pop("line1", None)
            self._u(conv, entities={**ents, "address": addr, "asked_house_no": True})
            return self._misunderstood(conv, out, self._tx(conv, "ask_line1"), prefix_key="didnt_understand", prefix=prefix)
        chk2 = self.tools.call("validate_address", conv["id"], line1=final["line1"], landmark=final.get("landmark"), pincode=final["pincode"])
        incomplete = conf.get("line1") != "on_file" and address.incomplete_line(final["line1"])
        if (incomplete or not chk2["ok"]) and not ents.get("asked_house_no"):
            ents["asked_house_no"] = True
            self._u(conv, entities=ents)
            return self._say(conv, prefix + [self._tx(conv, "ask_line1")], out)
        self.store.event(conv["id"], conv["awb"], "address_proposed", confidence={f: conf.get(f, "stated") for f in ("line1", "landmark", "pincode") if final.get(f)})
        doubt = self.geocoder.doubt(conv.get("city"), final["line1"], final.get("landmark"), final["pincode"])
        if doubt:
            conv["address_doubt"] = doubt
        return self._propose(conv, "address", {"line1": final["line1"], "landmark": final.get("landmark"), "pincode": final["pincode"]}, out, prefix)

    # ------------------------------------------------------------------ re-asking
    def _reask(self, conv: dict) -> str:
        if (conv["pending"] or {}).get("action"):
            return self._confirm_prompt(conv)
        wf, ents, lang = conv.get("workflow"), conv["entities"] or {}, self._lang(conv)
        if wf == "address":
            missing = self._expecting(conv)
            if missing and missing[0] in ("line1", "landmark", "pincode") and (ents.get("address") or {}):
                return self._tx(conv, {"line1": "ask_line1", "landmark": "ask_landmark", "pincode": "ask_pincode"}[missing[0]])
            return self._tx(conv, "ask_address_all")
        if wf == "reschedule":
            if ents.get("date") and not ents.get("slot"):
                return self._tx(conv, "ask_slot", day=I.day_label(dt.date.fromisoformat(ents["date"]), lang))
            if ents.get("slot") and not ents.get("date"):
                return self._tx(conv, "ask_day", slot=I.slot_label(ents["slot"], lang), options=self._day_options(conv))
            return self._tx(conv, "reask_day_slot")
        return self._tx(conv, "options_generic")

    def _no_promise(self, conv: dict, with_options: bool = True, confirm: bool = False) -> str:
        opts = (self._confirm_prompt(conv) if confirm else self._tx(conv, "options_generic")) if with_options else ""
        return self._tx(conv, "no_promise", options=opts).strip()

    # ================================================================== special outcomes
    def _close_abuse(self, conv: dict, out: list[str]) -> None:
        self._say(conv, [self._tx(conv, "abuse_close", contact=self.s.support_contact)], out)
        self._u(conv, pending={}, outcome="closed_abusive", reminder_due_at=None, handoff_due_at=None)
        self.store.event(conv["id"], conv["awb"], "closed_politely", reason="abusive_message")
        self._state(conv, "CLOSED")

    def _opt_out(self, conv: dict, out: list[str]) -> None:
        cid, awb = conv["id"], conv["awb"]
        for other in self.store.opt_out(conv):  # durable first; every automated path checks this before sending
            self.store.event(other, awb, "opted_out", via="STOP")
        conv.update(self.store.get(cid))
        ack = self.tools.call("send_opt_out_ack", cid, text=self._tx(conv, "opt_out_ack"))  # at most once per conversation
        if ack.get("text"):
            out.append(ack["text"])
        if not self.store.one("SELECT 1 AS x FROM tool_runs WHERE conv_id=? AND tool='opt_out_customer' AND status IN ('success','noop')", (cid,)):
            self.sync_opt_out(conv)

    def sync_opt_out(self, conv: dict) -> bool:
        """Write the opt-out to the TMS. Local opt-out is already in force; if the TMS is down we retry from the scheduler."""
        try:
            self.tools.call("opt_out_customer", conv["id"])
            return True
        except (ToolUnavailable, ToolRejected, TMSUnavailable, TMSError) as e:
            self.store.event(conv["id"], conv["awb"], "opt_out_sync_pending", error=str(e)[:160])
            return False

    def _escalate(self, conv: dict, reason: str, out: list[str], key: str = "escalate_ack", context: dict | None = None) -> None:
        self._say(conv, [self._tx(conv, key)], out) if key else None
        self.tools.call(
            "escalate_to_human",
            conv["id"],
            reason=reason,
            blocking=True,
            context={
                "workflow": conv.get("workflow"),
                "entities_keys": sorted((conv["entities"] or {}).keys()),
                "pending_action": (conv["pending"] or {}).get("action"),
                **(context or {}),
            },
        )
        conv["state"] = "ESCALATED"

    # ================================================================== ops (human) actions
    def ops_takeover(self, cid: str, user: str) -> dict:
        with self._lock(cid):
            conv = self.store.get(cid)
            if not conv:
                raise NotFound(cid)
            if conv["opted_out"]:
                raise ToolRejected("OPTED_OUT", "customer opted out; no messages may be sent")
            prior = conv["prior_state"] if conv["state"] == "ESCALATED" else conv["state"]
            self._u(conv, human_owner=user, prior_state=prior, state="ESCALATED", reminder_due_at=None, handoff_due_at=None)
            self.store.event(cid, conv["awb"], "human_takeover", by=user)
            self.store.x("UPDATE escalations SET status='taken', owner=? WHERE conv_id=? AND status='open'", (user, cid))
            self.tools.call("send_message", cid, text=self._tx(conv, "ops_joined"), role="system")
            return self.store.get(cid)

    def ops_send(self, cid: str, user: str, text: str) -> dict:
        with self._lock(cid):
            conv = self.store.get(cid)
            if not conv:
                raise NotFound(cid)
            if conv["human_owner"] != user and conv["human_owner"]:
                raise ToolRejected("NOT_OWNER", f"conversation is owned by {conv['human_owner']}")
            if conv["opted_out"]:
                raise ToolRejected("OPTED_OUT", "customer opted out; no messages may be sent")
            r = self.tools.call("send_message", cid, text=text, role="ops")
            self.store.event(cid, conv["awb"], "ops_message", by=user)
            return r

    def ops_resume(self, cid: str, user: str) -> dict:
        """Hand the conversation back to automation. If a customer-confirmed action was in flight (crash, ambiguous TMS write,
        takeover mid-action) we first READ the TMS to learn whether it actually happened; we never blindly re-execute."""
        with self._lock(cid):
            conv = self.store.get(cid)
            if not conv:
                raise NotFound(cid)
            if conv["opted_out"]:
                raise ToolRejected("OPTED_OUT", "customer opted out; automation cannot resume")
            if conv.get("workflow") == HUMAN_REVIEW:
                raise ToolRejected("HUMAN_REVIEW_ONLY", "no automated workflow exists for this NDR reason; handle it manually or close it")
            pend = conv["pending"] or {}
            prior = conv.get("prior_state")
            executing = ("EXECUTING_ACTION", "VERIFYING_ACTION")
            unsettled = any(r["status"] in ("pending", "unknown") for r in self.store.tool_runs(cid))
            in_flight = bool(pend.get("action")) and (prior in executing or conv["state"] in executing or unsettled)
            observed = None
            if in_flight:
                try:  # read first: if the TMS cannot be read we change nothing and the resume is refused
                    observed = norm_state(self.tools.call("get_shipment", cid))
                except (ToolUnavailable, ToolRejected, TMSUnavailable, TMSError):
                    raise ToolRejected("CANNOT_VERIFY", "TMS unreachable: cannot tell whether the previous action was applied; try again shortly")
            new = prior if prior and prior not in ("ESCALATED", "OPTED_OUT", "EXECUTING_ACTION", "VERIFYING_ACTION", "INITIALIZED") else "AWAITING_RESPONSE"
            if pend.get("action") and not in_flight:
                # the operator may have asked other questions since: a later "yes" must not execute the old proposal
                self._u(conv, pending={})
                new = "COLLECTING_INFORMATION" if new == "AWAITING_CONFIRMATION" else new
            self._u(conv, human_owner=None, state=new)
            self.store.close_escalations(cid, user)
            self.store.event(cid, conv["awb"], "automation_resumed", by=user, state=new, reconciled=in_flight)
            if in_flight:
                out: list[str] = []
                if ToolBox.reached(pend["action"], pend.get("params", {}), observed):
                    self.store.event(cid, conv["awb"], "resume_reconciled", action=pend["action"], result="already_applied_in_tms")
                    self._complete(conv, pend["action"], pend.get("params", {}), observed, out)
                else:
                    # Not applied (or changed by a human meanwhile): drop the stale confirmation and ask again.
                    self.store.event(cid, conv["awb"], "resume_reconciled", action=pend["action"], result="not_applied_reconfirm")
                    self._u(conv, pending={}, misunderstood=0)
                    self._state(conv, "COLLECTING_INFORMATION")
                    self._say(conv, [self._reask(conv)], out)
            return self.store.get(cid)

    def ops_close(self, cid: str, user: str, note: str = "") -> dict:
        with self._lock(cid):
            conv = self.store.get(cid)
            if not conv:
                raise NotFound(cid)
            self._u(
                conv,
                human_owner=None,
                state="CLOSED",
                pending={},
                reminder_due_at=None,
                handoff_due_at=None,
                outcome=conv.get("outcome") or "closed_by_ops",
                resolved_at=conv.get("resolved_at") or now(),
            )
            self.store.close_escalations(cid, user)
            self.store.event(cid, conv["awb"], "closed_by_ops", by=user, note=clean(note, 200))
            return self.store.get(cid)

    def ops_retry_pending(self, cid: str, user: str) -> list[str]:
        """Re-run the customer-confirmed pending action (same idempotency key, verified before and after)."""
        with self._lock(cid):
            conv = self.store.get(cid)
            pend = (conv or {}).get("pending") or {}
            if not pend.get("action") or not pend.get("confirmed"):
                raise ToolRejected("NOTHING_PENDING", "no confirmed action to retry")
            out: list[str] = []
            if conv["opted_out"]:
                raise ToolRejected("OPTED_OUT", "customer opted out; no further changes")
            self.store.event(cid, conv["awb"], "ops_retry", by=user)
            current = self.tools.call("get_shipment", cid)
            ctx = {**(conv["shipment_ctx"] or {}), "seen": {k: current.get(k) for k in SEEN_FIELDS if k in current}}
            self._u(conv, shipment_ctx=ctx)
            self._execute(conv, out)
            return out

    # ================================================================== scheduler: reminders and hand-off
    def tick(self, force: bool = False, only: str | None = None) -> dict:
        res = {"reminders": 0, "handoffs": 0, "opt_out_synced": 0, "delivery_checked": 0}
        reminded_now: set[str] = set()
        nowd = dt.datetime.now(dt.timezone.utc)
        cutoff = nowd.isoformat(timespec="seconds")
        flt, fa = (" AND id=?", (only,)) if only else ("", ())
        if not automation_allowed(self.store, self.s):  # explicit chats may still be reminded; ingested ones are held
            flt += " AND COALESCE(source,'') NOT IN ('webhook','poll')"
        rows = self.store.q(
            "SELECT id FROM conversations WHERE reminder_due_at IS NOT NULL AND reminder_sent=0 AND opted_out=0 "
            "AND human_owner IS NULL" + ("" if force else " AND reminder_due_at<=?") + flt,
            ((() if force else (cutoff,)) + fa),
        )
        for r in rows:
            with self._lock(r["id"]):
                conv = self.store.get(r["id"])
                if conv["state"] not in ACTIVE or conv["reminder_sent"] or conv["opted_out"] or conv["human_owner"]:
                    continue
                if conv.get("last_customer_at") and conv.get("last_agent_at") and conv["last_customer_at"] > conv["last_agent_at"]:
                    continue
                if self.store.one("SELECT 1 AS x FROM conversations WHERE awb=? AND id!=? AND reminder_sent=1", (conv["awb"], conv["id"])):
                    self._u(conv, reminder_sent=1, reminder_due_at=None)  # one reminder per shipment, across conversations
                    continue
                text = self._tx(conv, "reminder", name=conv["customer_first_name"], brand=conv["brand"], item=conv["item"], reask=self._reask(conv))
                if (
                    self.store.x(
                        "UPDATE conversations SET reminder_sent=1, reminder_due_at=NULL, handoff_due_at=?, updated_at=? "
                        "WHERE id=? AND reminder_sent=0 AND opted_out=0 AND human_owner IS NULL",
                        ((nowd + timedelta(seconds=self.s.handoff_after_reminder_s)).isoformat(timespec="seconds"), now(), conv["id"]),
                    )
                    != 1
                ):
                    continue  # another worker claimed it, or STOP / takeover got there first
                try:
                    self.tools.call("send_message", conv["id"], text=text)
                except ToolRejected:
                    continue
                self.store.event(conv["id"], conv["awb"], "reminder_sent")
                res["reminders"] += 1
                reminded_now.add(conv["id"])
        rows = self.store.q(
            "SELECT id FROM conversations WHERE handoff_due_at IS NOT NULL AND reminder_sent=1 AND opted_out=0 "
            "AND human_owner IS NULL" + ("" if force else " AND handoff_due_at<=?") + flt,
            ((() if force else (cutoff,)) + fa),
        )
        for r in rows:
            with self._lock(r["id"]):
                conv = self.store.get(r["id"])
                if conv["state"] not in ACTIVE or conv["id"] in reminded_now:
                    continue
                if conv.get("last_customer_at") and conv.get("last_agent_at") and conv["last_customer_at"] > conv["last_agent_at"]:
                    self._u(conv, handoff_due_at=None)
                    continue
                if self.voice and self.voice.eligible(conv):
                    if not self.s.voice_test_number and self.tools.clock().astimezone(IST).hour not in CALL_HOURS:
                        continue  # stays due: called (or handed over) once calling hours start
                    if self.voice.call(conv) == "placed":
                        later = nowd + timedelta(seconds=self.s.handoff_after_reminder_s)
                        self._u(conv, handoff_due_at=later.isoformat(timespec="seconds"))
                        res["calls"] = res.get("calls", 0) + 1
                        continue
                self.tools.call(
                    "escalate_to_human",
                    conv["id"],
                    reason="no_reply_after_reminder",
                    blocking=True,
                    context={"note": "customer did not respond to the opening message or the reminder"},
                )
                res["handoffs"] += 1
        for r in self.store.q(
            "SELECT id FROM conversations WHERE opted_out=1 AND outcome='opted_out' AND id NOT IN "
            "(SELECT conv_id FROM tool_runs WHERE tool='opt_out_customer' AND status IN ('success','noop'))"
        ):
            conv = self.store.get(r["id"])
            if self.sync_opt_out(conv):
                res["opt_out_synced"] += 1
        res["interrupted"] = self._flag_interrupted(force=force, only=only)
        if isinstance(self.tools.channel, WhatsAppChannel):
            self.tools.channel.flush()
        res["delivery_checked"] = self.check_deliveries(force=force, only=only)
        return res

    def _flag_interrupted(self, force: bool = False, only: str | None = None, after_s: int = 300) -> int:
        """A conversation left in an executing state (crash mid-write) is handed to the desk, never re-executed."""
        cutoff = (dt.datetime.now(dt.timezone.utc) - timedelta(seconds=after_s)).isoformat(timespec="milliseconds")
        rows = self.store.q(
            "SELECT id FROM conversations WHERE state IN ('EXECUTING_ACTION','VERIFYING_ACTION') AND opted_out=0"
            + (" AND id=?" if only else "")
            + ("" if force else " AND updated_at<=?"),
            ((only,) if only else ()) + (() if force else (cutoff,)),
        )
        n = 0
        for r in rows:
            with self._lock(r["id"]):
                conv = self.store.get(r["id"])
                if conv["state"] in ("EXECUTING_ACTION", "VERIFYING_ACTION"):
                    self.tools.call(
                        "escalate_to_human",
                        conv["id"],
                        reason="action_interrupted",
                        blocking=True,
                        context={"note": "processing stopped during a TMS write; verify in the TMS, then resume"},
                    )
                    n += 1
        return n

    def check_deliveries(self, force: bool = False, only: str | None = None, limit: int = 10, every_s: int = 900) -> int:
        """'Rescued' means the TMS says the shipment was delivered, not merely that the customer agreed to a new attempt.
        Re-read recovered shipments (rate-limited) and record the evidence when the TMS reports DELIVERED."""
        cutoff = (dt.datetime.now(dt.timezone.utc) - timedelta(seconds=every_s)).isoformat(timespec="milliseconds")
        rows = self.store.q(
            "SELECT id FROM conversations WHERE delivered_at IS NULL AND state='RESOLVED' AND opted_out=0 AND outcome IN "
            "('reattempt_scheduled','address_updated+reattempt_scheduled','address_updated','switched_to_prepaid')"
            + (" AND id=?" if only else "")
            + ("" if force else " AND (delivery_checked_at IS NULL OR delivery_checked_at<=?)")
            + " ORDER BY COALESCE(delivery_checked_at,'') LIMIT ?",
            ((only,) if only else ()) + (() if force else (cutoff,)) + (limit,),
        )
        n = 0
        for r in rows:
            conv = self.store.get(r["id"])
            try:
                st = (self.tools.call("get_shipment", conv["id"]).get("status") or "").upper()
            except (ToolUnavailable, ToolRejected, TMSUnavailable, TMSError):
                continue
            n += 1
            self._u(conv, delivery_checked_at=now())
            if st == "DELIVERED":
                self._u(conv, delivered_at=now())
                self.store.event(conv["id"], conv["awb"], "delivery_confirmed_by_tms")
            elif st == "RTO_CONFIRMED":
                self.store.event(conv["id"], conv["awb"], "rto_after_recovery", note="shipment returned despite the recovery action")
        return n
