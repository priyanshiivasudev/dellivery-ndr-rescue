"""What a human operator needs to know about a case. Built only from recorded facts: nothing is guessed, and a value
the TMS did not send (COD amount, attempt number) is simply absent."""

from __future__ import annotations

from .trace import trace_id

# escalation reason (or its prefix before ':') -> what the operator is asked to do
ACTION_REQUIRED = {
    "tms_unavailable": "Check the shipment in the TMS, then retry the confirmed action or resume.",
    "action_interrupted": "Processing stopped mid-write: check the TMS, then resume (resume reads before doing anything).",
    "action_failed": "The TMS refused or could not verify the change: check the shipment and contact the customer.",
    "concurrent_tms_change": "The shipment changed while we were writing: confirm the TMS state is what the customer wants.",
    "customer_requested_human": "Take over and reply to the customer.",
    "customer_complaint": "Take over and handle the complaint.",
    "fraud_concern": "Verify the complaint (possible fraud or a false attempt) before any further action.",
    "not_ordered_review": "Check whether this order was really placed by the customer.",
    "repeated_misunderstanding": "Read the chat and ask the customer directly what they want.",
    "no_reply_after_reminder": "Call or message the customer another way, or let the courier follow its normal process.",
    "pincode_unverified": "Verify the pincode with the courier, then update the address by hand.",
    "rto_requires_ops_review": "Approve or decline the return the customer confirmed.",
    "request_after_rto": "The customer changed their mind after a return was recorded: decide whether to reverse it.",
    "unsupported_reason": "No automated workflow for this NDR reason: handle it by hand, then close.",
    "action_not_allowed": "The brand does not allow this action automatically: decide and apply it by hand.",
    "unidentified_repeat_ndr": "Check whether this is a new delivery attempt or a redelivery of the same one.",
    "message_not_delivered": "A message may not have reached the customer: check before contacting them another way.",
    "new_ndr_while_case_open": "A newer NDR arrived while the case is open: finish this case, then handle the new attempt.",
}
REPEATED_FAILURE_ATTEMPTS = 3


def action_for(reason: str) -> str:
    return ACTION_REQUIRED.get(reason.split(":", 1)[0], "Review the case and decide the next step.")


def risk_flags(ctx: dict, high_value_inr: float) -> list[str]:
    flags = []
    attempt, cod = (ctx or {}).get("attempt_no"), (ctx or {}).get("cod_amount")
    if isinstance(attempt, int) and attempt >= REPEATED_FAILURE_ATTEMPTS:
        flags.append("repeated_delivery_failures")
    if isinstance(cod, (int, float)) and cod >= high_value_inr:
        flags.append("high_value_cod")
    return flags


def case_summary(conv: dict, messages: list[dict], runs: list[dict], escalations: list[dict], high_value_inr: float) -> dict:
    live = [e for e in escalations if e["status"] != "resolved"]
    ctx = conv.get("shipment_ctx") or {}
    attempted = [f"{sum(m['role'] == 'agent' for m in messages)} automated message(s), {sum(m['role'] == 'customer' for m in messages)} customer reply(ies)"]
    if conv.get("reminder_sent"):
        attempted.append("one reminder sent")
    attempted += [f"{r['tool']}: {r['status']}" + (f" ({r['error']})" if r.get("error") else "") for r in runs]
    context = {
        "brand": conv.get("brand"),
        "reason_code": conv.get("reason_code"),
        "courier_remark": conv.get("remark"),
        "language": conv.get("language"),
        "attempt_no": ctx.get("attempt_no"),
        "cod_amount": ctx.get("cod_amount"),
        "payment_mode": ctx.get("payment_mode"),
        "pending_action": (conv.get("pending") or {}).get("action"),
        "risk_flags": risk_flags(ctx, high_value_inr),
    }
    return {
        "trace_id": trace_id(conv.get("id")),
        "why": [e["reason"] for e in reversed(live)],
        "attempted": attempted,
        "context": {k: v for k, v in context.items() if v not in (None, [])},
        "action_required": [action_for(e["reason"]) for e in reversed(live)],
    }
