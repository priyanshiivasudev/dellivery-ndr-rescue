"""Controlled backend tools. The orchestrator (and nothing else) calls these through ToolBox.call().

* Allowlist: only names in ToolBox.ALLOWED can be invoked; unknown names raise.
* Every argument set is validated (pydantic) before anything touches the TMS or the database.
* Writes are persisted as tool_runs *before* the call, carry a deterministic Idempotency-Key, are
  pre-checked against fresh TMS state, verified afterwards, and reconciled (never blindly retried)
  when the outcome is unknown.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import logging
import re
from typing import Callable, Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field, ValidationError, field_validator

from . import trace
from .channels import Channel, SimulatedChannel
from .config import Settings, brand_config
from .db import Store, TERMINAL, STATES
from .tms import TMSAmbiguousWrite, TMSClient, TMSError, TMSUnavailable
from .whatsapp import WhatsAppChannel

log = logging.getLogger("tools")
IST = ZoneInfo("Asia/Kolkata")
Slot = Literal["morning", "afternoon", "evening"]

PROMISE_PATTERNS = re.compile(
    r"\b(refund(ed|s)?|discount(s|ed)?|cashback|compensat\w+|coupon|free delivery|voucher|waive[dr]?|money back|% off|"
    r"we (will|'ll) (pay|credit|reimburse))\b|छूट|रिफंड|तள்ளுபடி|தள்ளுபடி|ரீஃபண்ட்",
    re.I,
)
CTRL = re.compile(r"[\x00-\x1f\x7f]")


def clean(s: str, n: int = 200) -> str:
    return CTRL.sub(" ", s or "").strip()[:n]


class ToolError(Exception):
    def __init__(self, code: str, message: str = ""):
        super().__init__(f"{code}: {message}")
        self.code, self.message = code, message


class ToolRejected(ToolError):
    """Backend validation or a definitive TMS refusal; nothing was changed."""


class ToolUnavailable(ToolError):
    """The TMS was unreachable or the write outcome could not be verified."""


# ----------------------------------------------------------------------- argument models
class ReattemptArgs(BaseModel):
    date: dt.date
    slot: Slot


class AddressArgs(BaseModel):
    line1: str = Field(min_length=4, max_length=200)
    landmark: str | None = Field(default=None, max_length=120)
    pincode: str

    @field_validator("pincode")
    @classmethod
    def _pin(cls, v: str) -> str:
        if not re.fullmatch(r"[1-9]\d{5}", v):
            raise ValueError("pincode must be 6 digits")
        return v

    @field_validator("line1", "landmark")
    @classmethod
    def _clean(cls, v):
        return clean(v) if v is not None else v


class LandmarkArgs(BaseModel):
    landmark: str = Field(min_length=2, max_length=120)


class PincodeArgs(BaseModel):
    pincode: str


class RtoArgs(BaseModel):
    reason: str = Field(min_length=3, max_length=120)


class EmptyArgs(BaseModel):
    pass


class MessageArgs(BaseModel):
    text: str = Field(min_length=1, max_length=2000)
    role: Literal["agent", "ops", "system"] = "agent"


class StateArgs(BaseModel):
    state: str

    @field_validator("state")
    @classmethod
    def _s(cls, v):
        if v not in STATES:
            raise ValueError("unknown state")
        return v


class EscalateArgs(BaseModel):
    reason: str = Field(min_length=2, max_length=200)
    blocking: bool = True
    context: dict = Field(default_factory=dict)


class ReminderArgs(BaseModel):
    due_at: str


class TimelineArgs(BaseModel):
    kind: str = Field(min_length=2, max_length=60)
    detail: dict = Field(default_factory=dict)


class HistoryArgs(BaseModel):
    limit: int = Field(default=10, ge=1, le=50)


def sha(*parts) -> str:
    return hashlib.sha256(json.dumps(parts, sort_keys=True, default=str).encode()).hexdigest()[:16]


def redact_payload(payload: dict) -> dict:
    """What we persist about a write request: enough for ops to see what was asked, without the customer's address."""
    out = dict(payload)
    for k in ("line1", "landmark"):
        if out.get(k):
            out[k] = f"[redacted:{len(str(out[k]))} chars]"
    if out.get("pincode"):
        out["pincode"] = str(out["pincode"])[:3] + "XXX"
    return out


def _keep(state):
    """Persist TMS states without the address block (customer PII); callers only need status/next_attempt/payment fields."""
    return {k: v for k, v in state.items() if k != "address"} if isinstance(state, dict) else state


def norm_state(s: dict) -> dict:
    return {k: s.get(k) for k in ("status", "next_attempt", "address", "payment_mode", "payment_link", "opted_out")}


class ToolBox:
    ALLOWED = {
        "get_shipment",
        "get_conversation_history",
        "check_brand_config",
        "check_pincode",
        "validate_address",
        "check_delivery_slots",
        "schedule_reattempt",
        "update_address",
        "update_landmark",
        "switch_to_prepaid",
        "record_refusal",
        "record_rto",
        "opt_out_customer",
        "send_message",
        "send_opt_out_ack",
        "schedule_reminder",
        "cancel_reminders",
        "escalate_to_human",
        "update_conversation_state",
        "record_timeline_event",
    }

    def __init__(self, store: Store, settings: Settings, tms_factory: Callable[[str], TMSClient] | None = None, clock: Callable[[], dt.datetime] | None = None):
        self.store, self.s = store, settings
        self._factory = tms_factory or (lambda key: TMSClient(key, settings.tms_base_url))
        self._clients: dict[str, TMSClient] = {}
        self.channel: Channel = WhatsAppChannel(store, settings) if settings.whatsapp_token else SimulatedChannel()
        self.clock = clock or (lambda: dt.datetime.now(IST))

    @staticmethod
    def reached(action: str, p: dict, s: dict) -> bool:
        """Does this (normalised) TMS state show that the confirmed action has been applied? Read-only; used on resume."""
        if action == "reattempt":
            na = s.get("next_attempt") or {}
            return s.get("status") == "REATTEMPT_SCHEDULED" and na.get("date") == p.get("date") and na.get("slot") == p.get("slot")
        if action == "address":
            a = s.get("address") or {}
            return a.get("line1") == p.get("line1") and a.get("pincode") == p.get("pincode") and (not p.get("landmark") or a.get("landmark") == p.get("landmark"))
        if action == "prepaid":
            return str(s.get("payment_mode", "")).upper().startswith("PREPAID")
        if action == "rto":
            return s.get("status") == "RTO_CONFIRMED"
        return False

    # ------------------------------------------------------------------ plumbing
    def today(self) -> dt.date:
        return self.clock().astimezone(IST).date()

    def client_for_key(self, api_key: str) -> TMSClient:
        from .db import key_hash

        kh = key_hash(api_key)
        if kh not in self._clients:
            self._clients[kh] = self._factory(api_key)
        return self._clients[kh]

    def tms(self, conv: dict) -> TMSClient:
        key = self.store.api_key_for(conv)
        if not key:
            raise ToolUnavailable("NO_TMS_KEY", "no API key stored for this conversation")
        return self.client_for_key(key)

    def call(self, name: str, cid: str, **kwargs):
        if name not in self.ALLOWED:
            raise ToolRejected("TOOL_NOT_ALLOWED", name)
        conv = self.store.get(cid)
        if conv is None:
            raise ToolRejected("NO_SUCH_CONVERSATION", cid)
        model = getattr(self, f"_args_{name}", None)
        if model is not None:
            try:
                kwargs = model(**kwargs).model_dump()
            except ValidationError as e:
                raise ToolRejected("INVALID_ARGUMENTS", "; ".join(f"{'.'.join(map(str, x['loc']))}: {x['msg']}" for x in e.errors()))
        brand_cfg = brand_config(conv.get("brand") or "")
        gate = {"schedule_reattempt": "reattempt", "update_address": "address", "update_landmark": "address", "switch_to_prepaid": "prepaid", "record_rto": "rto"}.get(name)
        if gate and gate not in brand_cfg["allowed_actions"]:
            self.store.event(cid, conv["awb"], "tool_blocked", tool=name, reason="action not allowed for brand")
            raise ToolRejected("ACTION_NOT_ALLOWED", f"{gate} is not enabled for {conv.get('brand')}")
        return getattr(self, f"t_{name}")(conv, **kwargs)

    _args_schedule_reattempt = ReattemptArgs
    _args_update_address = AddressArgs
    _args_update_landmark = LandmarkArgs
    _args_check_pincode = PincodeArgs
    _args_validate_address = AddressArgs
    _args_record_rto = RtoArgs
    _args_record_refusal = RtoArgs
    _args_send_message = MessageArgs
    _args_send_opt_out_ack = MessageArgs
    _args_update_conversation_state = StateArgs
    _args_escalate_to_human = EscalateArgs
    _args_schedule_reminder = ReminderArgs
    _args_record_timeline_event = TimelineArgs
    _args_get_conversation_history = HistoryArgs

    # ------------------------------------------------------------------ reads
    def t_get_shipment(self, conv: dict) -> dict:
        trace.emit(conv["id"], "tms_read", {"tool": "get_shipment"})
        try:
            return self.tms(conv).get_shipment(conv["awb"])
        except TMSError as e:
            raise ToolRejected(e.code, e.message)
        except TMSUnavailable as e:
            raise ToolUnavailable("TMS_UNAVAILABLE", str(e))

    def t_get_conversation_history(self, conv: dict, limit: int = 10) -> list[dict]:
        """History for THIS shipment only (never another customer's)."""
        rows = self.store.q(
            "SELECT m.role,m.text,m.at FROM messages m JOIN conversations c ON c.id=m.conv_id WHERE c.awb=? AND COALESCE(c.key_hash,'')=COALESCE(?,'') ORDER BY m.id DESC LIMIT ?",
            (conv["awb"], conv.get("key_hash"), limit),
        )
        return list(reversed(rows))

    def t_check_brand_config(self, conv: dict) -> dict:
        return brand_config(conv.get("brand") or "")

    def t_check_pincode(self, conv: dict, pincode: str) -> dict:
        if not re.fullmatch(r"\d{6}", pincode or ""):
            return {"pincode": pincode, "valid": False, "serviceable": False, "reason": "format"}
        try:
            r = self.tms(conv).pincode(pincode)
        except (TMSError, TMSUnavailable) as e:
            raise ToolUnavailable("PINCODE_UNVERIFIED", str(e))
        valid, serviceable = (r or {}).get("valid"), (r or {}).get("serviceable")
        if not isinstance(valid, bool) or (valid and not isinstance(serviceable, bool)):
            raise ToolUnavailable("PINCODE_UNVERIFIED", "the pincode service gave no clear answer")  # never guess either way
        self.store.event(conv["id"], conv["awb"], "pincode_checked", valid=valid, serviceable=serviceable)
        return {"pincode": pincode, "valid": valid, "serviceable": bool(serviceable)}

    def t_validate_address(self, conv: dict, line1: str, landmark: str | None, pincode: str) -> dict:
        problems = []
        if not re.search(r"\d", line1) and not re.search(r"\b(house|flat|plot|door|no\.?)\b", line1, re.I):
            problems.append("line1_no_house_number")
        return {"ok": not problems, "problems": problems}

    def t_check_delivery_slots(self, conv: dict) -> list[dict]:
        t = self.today()
        days = [t + dt.timedelta(days=i) for i in range(4)]
        return [{"date": d.isoformat(), "offset": (d - t).days, "slots": ["morning", "afternoon", "evening"]} for d in days if d.weekday() != 6]

    # ------------------------------------------------------------------ writes
    # TMS fields each write depends on. If one changed outside this conversation since we last saw it, we do not overwrite.
    WATCHED = {
        "schedule_reattempt": ("status", "next_attempt"),
        "update_address": ("address",),
        "switch_to_prepaid": ("payment_mode",),
        "record_rto": ("status",),
        "opt_out_customer": (),
    }

    def _remember(self, cid: str, state: dict) -> None:
        """Record the TMS state we have verified, as the baseline for detecting outside changes."""
        ctx = dict(self.store.get(cid)["shipment_ctx"] or {})
        ctx["seen"] = {**ctx.get("seen", {}), **{k: state[k] for k in ("status", "next_attempt", "address", "payment_mode") if k in state}}
        self.store.update(cid, shipment_ctx=ctx)

    def _write(self, conv: dict, tool: str, payload: dict, call: Callable[[str], dict], reached: Callable[[dict], bool], guard: Callable[[dict], None] | None = None) -> dict:
        cid, awb = conv["id"], conv["awb"]
        tms = self.tms(conv)
        base = f"{tool}:{sha(payload)}"
        earlier = [r for r in self.store.tool_runs(cid) if r["tool"] == tool]
        last = earlier[-1] if earlier else None
        same = bool(last) and last["action_key"].startswith(base + "#")
        if same and last["status"] in ("pending", "unknown"):
            run = last  # outcome never settled: retry under the SAME idempotency key
        elif same and last["status"] in ("success", "noop") and self._still_applied(tms, awb, reached):
            self.store.event(cid, awb, "tool_result", tool=tool, status="already_done")
            return last["response"] or {}
        else:
            # A new request, including "go back to what I asked for before": it needs its own key, otherwise the TMS
            # (or we) would answer with the old result without changing anything.
            action_key = f"{base}#{len(earlier)}"
            idem = f"{cid[:10]}-{sha(awb, action_key)}"
            run = self.store.create_tool_run(cid, awb, tool, action_key, idem, redact_payload(payload))
        self.store.event(cid, awb, "tool_called", tool=tool, request=redact_payload(payload), idempotency_key=run["idem_key"])

        def finish(status: str, state: dict | None = None, error: str | None = None, result: str | None = None, **extra):
            self.store.finish_tool_run(run["id"], status, _keep(norm_state(state)) if state else None, error)
            self.store.event(cid, awb, "tool_result", tool=tool, status=result or status, **extra)

        def read_back() -> dict:
            try:
                return tms.get_shipment(awb)
            except (TMSError, TMSUnavailable) as e:  # the write was sent: its outcome is unknown, not "nothing happened"
                finish("unknown", error=f"write sent but read-back failed: {e}")
                raise ToolUnavailable("WRITE_UNKNOWN", "outcome of the TMS write could not be confirmed")

        try:
            pre = tms.get_shipment(awb)
            if tool != "opt_out_customer":
                if self.store.get(cid)["opted_out"]:
                    raise ToolRejected("OPTED_OUT", "customer opted out; no further changes")
                if pre.get("opted_out"):  # the TMS remembers an opt-out even if our own database was reset
                    raise ToolRejected("OPTED_OUT", "customer is opted out in the TMS; no further changes")
                if pre.get("status") == "DELIVERED":
                    raise ToolRejected("SHIPMENT_ALREADY_DELIVERED", "shipment is already delivered")
            if guard:
                guard(pre)
            if reached(pre):  # already in the desired state: do NOT write again
                finish("noop", pre, result="noop_already_in_desired_state")
                self._remember(cid, pre)
                return norm_state(pre)
            seen = (self.store.get(cid)["shipment_ctx"] or {}).get("seen") or {}
            changed = [f for f in self.WATCHED[tool] if f in seen and f in pre and pre[f] != seen[f]]
            if changed and run["status"] != "unknown":
                raise ToolRejected("EXTERNAL_CHANGE", f"changed in the TMS outside this conversation: {', '.join(changed)}")
            replays = tms.stats["replays"]
            try:
                resp = call(run["idem_key"])
            except TMSAmbiguousWrite:
                post = read_back()
                if reached(post):
                    finish("success", post, "reconciled_after_ambiguous_write", result="success_reconciled")
                    self._remember(cid, post)
                    return norm_state(post)
                odd = any(f in pre and f in post and pre[f] != post[f] for f in self.WATCHED[tool])
                finish("unknown", error="ambiguous write; read-back shows " + ("an unexpected state" if odd else "no change"))
                raise ToolUnavailable("WRITE_UNKNOWN", "outcome of the TMS write could not be confirmed")
            # A replayed or incomplete response does not describe the current shipment: verify with a read.
            if tms.stats["replays"] != replays or not reached(norm_state(resp)):
                resp = read_back()
            if not reached(norm_state(resp)):
                finish("failed", resp, "verification_failed")
                raise ToolUnavailable("VERIFY_FAILED", "TMS state does not reflect the requested change")
            finish("success", resp, result="success_verified")
            self._note_concurrent_change(conv, tool, pre, resp)
            self._remember(cid, resp)
            return norm_state(resp)
        except TMSError as e:  # a definitive refusal from the TMS
            finish("failed", error=f"{e.code}: {e.message}", result="rejected", code=e.code)
            raise ToolRejected(e.code, e.message)
        except TMSUnavailable as e:  # only the pre-read raises this here, so nothing was written
            finish("pending", error=str(e), result="tms_unavailable")
            raise ToolUnavailable("TMS_UNAVAILABLE", str(e))
        except ToolRejected as e:
            finish("failed", error=f"{e.code}: {e.message}", result="guard_rejected", code=e.code)
            raise

    def _note_concurrent_change(self, conv: dict, tool: str, pre: dict, post: dict) -> None:
        """The TMS has no conditional writes, so a change made between our pre-read and write cannot be prevented.
        What can be seen is a field we did not write moving in that window: tell the desk. A change to the very field
        we wrote is overwritten without a trace (documented limitation)."""
        if tool == "opt_out_customer":
            return
        moved = [f for f in ("address", "payment_mode", "opted_out") if f not in self.WATCHED[tool] and f in pre and f in post and pre[f] != post[f]]
        if moved:
            self.store.add_escalation(conv["id"], conv["awb"], "concurrent_tms_change", False, {"fields": moved, "during": tool})
            self.store.event(conv["id"], conv["awb"], "concurrent_tms_change", fields=moved, tool=tool)

    @staticmethod
    def _still_applied(tms: TMSClient, awb: str, reached: Callable[[dict], bool]) -> bool:
        try:
            return reached(tms.get_shipment(awb))
        except (TMSError, TMSUnavailable):
            return False

    @staticmethod
    def _not_rto(state: dict) -> None:
        if state.get("status") == "RTO_CONFIRMED":
            raise ToolRejected("SHIPMENT_ALREADY_RTO", "shipment is already marked return-to-origin")

    def t_schedule_reattempt(self, conv: dict, date: dt.date, slot: str) -> dict:
        today = self.today()
        if date < today or date > today + dt.timedelta(days=3):
            raise ToolRejected("DATE_OUT_OF_WINDOW", "re-attempts are allowed from today up to 3 days ahead")
        if date.weekday() == 6:
            raise ToolRejected("SUNDAY", "no deliveries on Sunday")
        iso = date.isoformat()
        return self._write(
            conv,
            "schedule_reattempt",
            {"date": iso, "slot": slot},
            lambda key: self.tms(conv).reattempt(conv["awb"], iso, slot, "customer-confirmed via chat", key),
            lambda s: s.get("status") == "REATTEMPT_SCHEDULED" and (s.get("next_attempt") or {}).get("date") == iso and (s.get("next_attempt") or {}).get("slot") == slot,
            guard=self._not_rto,
        )

    def t_update_address(self, conv: dict, line1: str, landmark: str | None, pincode: str) -> dict:
        city = conv.get("city") or ""
        pc = self.t_check_pincode(conv, pincode)
        if not pc["valid"] or not pc["serviceable"]:
            raise ToolRejected("PINCODE_REJECTED", "pincode invalid or not serviceable")
        payload = {"line1": line1, "landmark": landmark, "pincode": pincode, "city": city}

        def reached(s):
            a = s.get("address") or {}
            return a.get("line1") == line1 and a.get("pincode") == pincode and (not landmark or a.get("landmark") == landmark)

        return self._write(
            conv, "update_address", payload, lambda key: self.tms(conv).update_address(conv["awb"], line1, landmark, city, pincode, key), reached, guard=self._not_rto
        )

    def t_update_landmark(self, conv: dict, landmark: str) -> dict:
        cur = self.t_get_shipment(conv).get("address") or {}
        if not cur.get("line1") or not cur.get("pincode"):
            raise ToolRejected("NO_BASE_ADDRESS", "cannot add a landmark without an existing address")
        return self.t_update_address(conv, line1=cur["line1"], landmark=landmark, pincode=cur["pincode"])

    def t_switch_to_prepaid(self, conv: dict) -> dict:
        return self._write(
            conv,
            "switch_to_prepaid",
            {"mode": "prepaid"},
            lambda key: self.tms(conv).switch_prepaid(conv["awb"], key),
            lambda s: str(s.get("payment_mode", "")).upper().startswith("PREPAID"),
            guard=self._not_rto,
        )

    def t_record_refusal(self, conv: dict, reason: str) -> dict:
        self.store.event(conv["id"], conv["awb"], "refusal_recorded", reason=reason)
        return {"recorded": True}

    def t_record_rto(self, conv: dict, reason: str) -> dict:
        return self._write(conv, "record_rto", {"reason": reason}, lambda key: self.tms(conv).confirm_rto(conv["awb"], reason, key), lambda s: s.get("status") == "RTO_CONFIRMED")

    def t_opt_out_customer(self, conv: dict) -> dict:
        return self._write(conv, "opt_out_customer", {}, lambda key: self.tms(conv).opt_out(conv["awb"], key), lambda s: bool(s.get("opted_out")))

    # ------------------------------------------------------------------ messaging / state
    def t_send_message(self, conv: dict, text: str, role: str = "agent") -> dict:
        if conv.get("opted_out"):
            self.store.event(conv["id"], conv["awb"], "message_blocked", reason="opted_out")
            raise ToolRejected("OPTED_OUT", "customer opted out; no messages may be sent")
        if role == "agent" and conv.get("human_owner"):
            self.store.event(conv["id"], conv["awb"], "message_blocked", reason="human_takeover")
            raise ToolRejected("HUMAN_TAKEOVER", "a human operator owns this conversation")
        if role == "agent" and PROMISE_PATTERNS.search(text):
            self.store.event(conv["id"], conv["awb"], "message_blocked", reason="promise_language")
            text = "I'm sorry, I can't help with that here. I've asked our support team to follow up with you."
        # the insert itself re-checks opt-out / takeover, so a concurrent STOP cannot slip in between
        mid = self.store.add_outbound(conv["id"], role, text, conv.get("language"), block_owned=role == "agent")
        if mid is None:
            self.store.event(conv["id"], conv["awb"], "message_blocked", reason="opted_out_or_takeover")
            raise ToolRejected("BLOCKED", "the conversation may no longer receive this message")
        self.store.update(conv["id"], last_agent_at=_now())
        purpose = "reply" if conv.get("last_customer_at") else "reminder" if conv.get("reminder_sent") else "opener"
        sent = self.channel.deliver(conv, mid, text, purpose)
        self.store.event(conv["id"], conv["awb"], "message_sent", role=role, chars=len(text), channel=sent.channel, delivery=sent.status)
        return {"message_id": mid, "text": text}

    def t_send_opt_out_ack(self, conv: dict, text: str, role: str = "agent") -> dict:
        """The one message allowed after STOP. Claimed atomically, so it is sent at most once."""
        if self.store.x("UPDATE conversations SET opt_out_ack_sent=1 WHERE id=? AND opted_out=1 AND COALESCE(opt_out_ack_sent,0)=0", (conv["id"],)) != 1:
            return {}
        mid = self.store.add_message(conv["id"], "agent", text, conv.get("language"))
        self.store.update(conv["id"], last_agent_at=_now())
        sent = self.channel.deliver(self.store.get(conv["id"]), mid, text, "opt_out_ack")
        self.store.event(conv["id"], conv["awb"], "message_sent", role="agent", chars=len(text), purpose="opt_out_ack", channel=sent.channel)
        return {"message_id": mid, "text": text}

    def t_update_conversation_state(self, conv: dict, state: str) -> dict:
        if conv["state"] != state:
            self.store.update(conv["id"], state=state)
            self.store.event(conv["id"], conv["awb"], "state_changed", **{"from": conv["state"], "to": state})
        return {"state": state}

    def t_record_timeline_event(self, conv: dict, kind: str, detail: dict) -> dict:
        self.store.event(conv["id"], conv["awb"], kind, **detail)
        return {"ok": True}

    def t_schedule_reminder(self, conv: dict, due_at: str) -> dict:
        if conv.get("reminder_sent") or conv.get("opted_out") or conv.get("human_owner") or conv["state"] in TERMINAL:
            return {"scheduled": False}
        self.store.update(conv["id"], reminder_due_at=due_at)
        self.store.event(conv["id"], conv["awb"], "reminder_scheduled", due_at=due_at)
        return {"scheduled": True}

    def t_cancel_reminders(self, conv: dict) -> dict:
        if conv.get("reminder_due_at") or conv.get("handoff_due_at"):
            self.store.update(conv["id"], reminder_due_at=None, handoff_due_at=None)
            self.store.event(conv["id"], conv["awb"], "reminder_cancelled")
        return {"cancelled": True}

    def t_escalate_to_human(self, conv: dict, reason: str, blocking: bool, context: dict) -> dict:
        eid = self.store.add_escalation(conv["id"], conv["awb"], reason, blocking, context)
        self.store.event(conv["id"], conv["awb"], "escalated", reason=reason, blocking=blocking, escalation_id=eid)
        if blocking:
            self.store.update(conv["id"], state="ESCALATED", prior_state=conv["state"], reminder_due_at=None, handoff_due_at=None)
            self.store.event(conv["id"], conv["awb"], "state_changed", **{"from": conv["state"], "to": "ESCALATED"})
        return {"escalation_id": eid}


def _now() -> str:
    from .db import now

    return now()
