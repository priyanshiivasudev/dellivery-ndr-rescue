"""Read models for the operations console: funnel / financial metrics and the conversation list with its priority queue.

Every query here is scoped to the requested brands: a brand-filtered view never includes another brand's tool calls,
AI cost, events or reminders.

Definitions
* contacted          the agent sent (or scheduled) an opening message.
* resolved           the chat reached a customer decision: state RESOLVED (recovery) or REFUSED (return confirmed).
                     Escalated, opted-out, abandoned and ops-closed chats are not "resolved".
* action attempted   a recovery write (re-attempt, address, prepaid) was sent to the TMS, whatever happened next.
* action confirmed   that write was verified against the TMS. This is not a rescue.
* rescued            the TMS reports DELIVERED after a confirmed action.
"""

from __future__ import annotations

import statistics
from datetime import datetime, timezone

from .casework import risk_flags
from .config import brand_config, get_settings
from .db import Store

RECOVERY_OUTCOMES = ("reattempt_scheduled", "address_updated", "switched_to_prepaid", "address_updated+reattempt_scheduled")
RECOVERY_TOOLS = ("schedule_reattempt", "update_address", "switch_to_prepaid")
BLOCKED = ("EXTERNAL_CHANGE", "SHIPMENT_ALREADY", "OPTED_OUT")  # our own guards stopped these: nothing was sent
OPEN_STATES = ("AWAITING_RESPONSE", "COLLECTING_INFORMATION", "AWAITING_CONFIRMATION", "CONTACTED")
STUCK_CONFIRMATION_MIN = 30
# highest first: the order of the urgent queue
PRIORITY = [
    ("tms_outcome_unknown", 90),
    ("tms_write_failed", 80),
    ("fraud_concern", 75),
    ("human_requested", 70),
    ("concurrent_tms_change", 65),
    ("abuse_or_complaint", 60),
    ("unsupported_reason", 55),
    ("repeated_confusion", 50),
    ("repeated_delivery_failures", 45),
    ("repeated_bad_address", 40),
    ("high_value_cod", 35),
    ("stuck_awaiting_confirmation", 30),
    ("escalated_unowned", 20),
]
MIN_SAMPLE = 10  # below this many conversations a percentage is not shown, only the counts
QUEUES = ("needs_human", "tms_problem", "awaiting_tms", "awaiting_customer", "new", "completed", "opted_out")


def _mins(a: str | None, b: str | None) -> float | None:
    """Minutes from a to b; None for missing, unparseable or negative spans."""
    try:
        m = (datetime.fromisoformat(b) - datetime.fromisoformat(a)).total_seconds() / 60
    except (TypeError, ValueError):
        return None
    return m if m >= 0 else None


def _spread(values: list) -> dict:
    v = sorted(m for m in values if m is not None)
    return {"median": round(statistics.median(v), 2) if v else None, "p90": round(v[int(0.9 * (len(v) - 1))], 2) if v else None, "count": len(v)}


def _in(column: str, values) -> tuple[str, tuple]:
    return f"{column} IN ({','.join('?' * len(values)) or 'NULL'})", tuple(values)


def _filter(brands: list[str] | None, since: str | None, until: str | None) -> tuple[str, tuple]:
    """Condition on the conversations table: brand scope and creation time (UTC ISO strings compare in order)."""
    parts, args = [], []
    if brands is not None:
        cond, a = _in("brand", brands)
        parts.append(cond)
        args += a
    for op, value in ((">=", since), ("<", until)):
        if value:
            parts.append(f"created_at{op}?")
            args.append(value)
    return " AND ".join(parts) or "1=1", tuple(args)


def _scope(brands: list[str] | None, column: str = "conv_id", since: str | None = None, until: str | None = None) -> tuple[str, tuple]:
    """SQL condition limiting child rows to the conversations in scope (no condition when unfiltered)."""
    if brands is None and not since and not until:
        return "1=1", ()
    cond, args = _filter(brands, since, until)
    return f"{column} IN (SELECT id FROM conversations WHERE {cond})", args


def metrics(store: Store, brand: str | list[str] | None = None, since: str | None = None, until: str | None = None) -> dict:
    """Funnel metrics. Each stage is a different claim:
    contacted -> responded -> agreed (customer confirmed) -> action attempted -> action confirmed by the TMS
    -> delivered. Only the last one is called 'rescued'."""
    brands = [brand] if isinstance(brand, str) and brand else (list(brand) if brand is not None and brand != "" else None)
    scope = _filter(brands, since, until)
    where, args = (f"WHERE {scope[0]}", scope[1]) if scope[1] or brands is not None else ("", ())
    rows = store.q(
        "SELECT id,awb,brand,reason_code,language,state,outcome,workflow,review_flag,contacted_at,resolved_at,"
        f"last_customer_at,reminder_sent,opted_out,delivered_at FROM conversations {where}",
        args,
    )
    cond, cargs = _scope(brands, since=since, until=until)
    runs = store.q(f"SELECT conv_id,tool,status,error FROM tool_runs WHERE {cond}", cargs)
    timeline = store.q(f"SELECT conv_id,kind,detail FROM timeline WHERE kind IN ('customer_confirmed','reminder_sent','intent_classified') AND {cond}", cargs)
    cost = store.one(f"SELECT COALESCE(SUM(cost_inr),0) AS c, COALESCE(SUM(in_tokens),0) AS i, COALESCE(SUM(out_tokens),0) AS o, COUNT(*) AS n FROM llm_usage WHERE {cond}", cargs)
    blocked = {r["conv_id"] for r in store.q(f"SELECT DISTINCT conv_id FROM escalations WHERE blocking=1 AND {cond}", cargs)}

    contacted = [r for r in rows if r["contacted_at"]]
    ids = {r["id"] for r in contacted}
    acted = [r for r in contacted if r["outcome"] in RECOVERY_OUTCOMES]
    scheduled = [r for r in acted if "reattempt_scheduled" in r["outcome"]]
    delivered = [r for r in acted if r["delivered_at"]]
    resolved = [r for r in contacted if r["state"] in ("RESOLVED", "REFUSED")]
    agreed = {e["conv_id"] for e in timeline if e["kind"] == "customer_confirmed"} & ids
    agreed_reattempt = {e["conv_id"] for e in timeline if e["kind"] == "customer_confirmed" and (e["detail"] or {}).get("action") == "reattempt"} & ids
    attempted = {r["conv_id"] for r in runs if r["tool"] in RECOVERY_TOOLS and not str(r["error"] or "").startswith(BLOCKED)} & ids
    confirmed = {r["conv_id"] for r in runs if r["tool"] in RECOVERY_TOOLS and r["status"] in ("success", "noop")} & ids
    ops = {
        k: len([r for r in runs if r["status"] in v])
        for k, v in (("successful", ("success", "noop")), ("failed", ("failed",)), ("unknown", ("unknown",)), ("pending", ("pending",)))
    }
    ops["total"] = len(runs)
    review = [r for r in rows if r["workflow"] == "human_review"]
    reasons: dict[str, int] = {}
    for r in review:
        key = r["review_flag"] or "unsupported_reason:unknown"
        reasons[key] = reasons.get(key, 0) + 1
    n = len(contacted)
    default_cost = get_settings().rto_cost_inr
    costs = {b: brand_config(b or "").get("rto_cost_inr") or default_cost for b in {r["brand"] for r in rows}}
    saved = lambda rs: round(sum(costs[r["brand"]] for r in rs), 2)

    def pct(k):
        return round(100 * k / n, 1) if n else 0.0

    def by(field):
        out = {}
        for r in contacted:
            d = out.setdefault(r[field] or "unknown", {"contacted": 0, "recovery_actions": 0, "rescued": 0})
            d["contacted"] += 1
            d["recovery_actions"] += r["outcome"] in RECOVERY_OUTCOMES
            d["rescued"] += bool(r["delivered_at"]) and r["outcome"] in RECOVERY_OUTCOMES
        for d in out.values():
            d["recovery_action_pct"] = round(100 * d["recovery_actions"] / d["contacted"], 1)
            d["rescued_pct"] = round(100 * d["rescued"] / d["contacted"], 1)
        return out

    priced = get_settings().llm_price_known
    spend = cost["c"] if priced or not cost["n"] else None  # unknown price is "unavailable", never zero

    def per(k):
        return round(spend / k, 4) if spend is not None and k else None

    return {
        "brand_filter": brands,
        "period": {"since": since, "until": until},
        "language_analytics": _by_language(contacted, timeline, blocked, runs),
        "total_conversations": len(rows),
        "shipments_handled": len({r["awb"] for r in rows}),
        "contacted": n,
        "responded": len([r for r in contacted if r["last_customer_at"]]),
        "agreed_to_action": len(agreed),
        "agreed_to_new_attempt": len(agreed_reattempt),
        "attempt_scheduled": len(scheduled),
        "recovery_actions_attempted": len(attempted),
        "recovery_actions_confirmed": len(confirmed),
        "recovery_actions": len(acted),
        "recovery_action_pct": pct(len(acted)),
        "delivered_confirmed": len(delivered),
        "rescued": len(delivered),
        "rescued_pct": pct(len(delivered)),
        "rescue_evidence": "TMS shipment status DELIVERED after a recovery action; the sandbox TMS exposes no delivered event, so this stays 0 there",
        "resolved": len(resolved),
        "refusals": len([r for r in contacted if r["outcome"] in ("rto_confirmed", "refusal_pending_ops_review")]),
        "rto_confirmed": len([r for r in contacted if r["outcome"] == "rto_confirmed"]),
        "escalated": len(blocked & ids),
        "escalation_rate_pct": pct(len(blocked & ids)),
        "needs_review_unsupported_reason": {"count": len(review), "by_reason": reasons},
        "opted_out": len([r for r in contacted if r["opted_out"]]),
        "reminders_sent": len([e for e in timeline if e["kind"] == "reminder_sent"]),
        "no_reply_reminded": len([r for r in contacted if r["reminder_sent"]]),
        "open": len([r for r in contacted if r["state"] in OPEN_STATES]),
        "time_to_resolve_min": _spread([_mins(r["contacted_at"], r["resolved_at"]) for r in resolved]),
        "time_to_recovery_min": _spread([_mins(r["contacted_at"], r["resolved_at"]) for r in acted]),
        "tms_operations": ops,
        "tool_success_rate_pct": round(100 * ops["successful"] / len(runs), 1) if runs else None,
        "events": store.event_counts(brands, since),
        "ai_price_configured": priced,
        "llm": {"calls": cost["n"], "tokens_in": cost["i"], "tokens_out": cost["o"], "cost_inr": None if spend is None else round(spend, 4)},
        "ai_cost_per_conversation_inr": per(n),
        "cost_per_recovery_action_inr": per(len(acted)),
        "cost_per_rescue_inr": per(len(delivered)),
        "estimated_rtos_avoided": len(delivered),
        "potential_rto_saved_inr": saved(acted),  # estimate IF every confirmed action ends in delivery
        "estimated_rto_saved_inr": saved(delivered),  # estimate for deliveries the TMS has confirmed
        "assumptions": {
            "rto_cost_inr": default_cost,
            "rto_cost_by_brand": costs,
            "note": "Savings are estimates: assumed freight cost per RTO, and every delivery counted would otherwise have returned.",
        },
        "by_brand": by("brand"),
        "by_reason": by("reason_code"),
        "by_language": by("language"),
    }


def _by_language(contacted: list[dict], timeline: list[dict], blocked: set, runs: list[dict]) -> dict:
    """What happened per language. These count what the system detected and did; they are not accuracy figures."""
    seen: dict[str, set] = {}
    confidence: dict[str, list] = {}
    confirmed = {e["conv_id"] for e in timeline if e["kind"] == "customer_confirmed"}
    for e in timeline:
        if e["kind"] == "intent_classified":
            found = (e["detail"] or {}).get("intents") or []
            seen.setdefault(e["conv_id"], set()).update(i["intent"] for i in found)
            confidence.setdefault(e["conv_id"], []).append(max((i["confidence"] for i in found), default=0.0))
    broken = {r["conv_id"] for r in runs if r["status"] in ("failed", "unknown")}
    out = {}
    for lang in sorted({r["language"] or "unknown" for r in contacted}):
        rows = [r for r in contacted if (r["language"] or "unknown") == lang]
        ids = {r["id"] for r in rows}
        count = {
            "responded": sum(bool(r["last_customer_at"]) for r in rows),
            "resolved": sum(r["state"] in ("RESOLVED", "REFUSED") for r in rows),
            "refusal_detected": sum(bool(seen.get(i, set()) & {"REFUSAL", "NOT_ORDERED"}) for i in ids),
            "confirmed_action": len(ids & confirmed),
            "unclear_reply": sum(bool(seen.get(i, set()) & {"ACKNOWLEDGEMENT", "UNCLEAR_REFUSAL"}) for i in ids),
            "escalated": len(ids & blocked),
            "failed_or_unknown_write": len(ids & broken),
        }
        scores = [s for i in ids for s in confidence.get(i, [])]
        out[lang] = {
            "contacted": len(rows),
            **count,
            "enough_data": len(rows) >= MIN_SAMPLE,
            "pct": {k: round(100 * v / len(rows), 1) for k, v in count.items()} if len(rows) >= MIN_SAMPLE else None,
            "mean_nlu_confidence": round(sum(scores) / len(scores), 2) if scores else None,
            "messages_scored": len(scores),
        }
    return out


def _queue(c: dict, writeback: str) -> str:
    """The one place an operator should look for this case."""
    if c["opted_out"]:
        return "opted_out"
    if writeback in ("failed", "unknown") and c["state"] != "CLOSED":
        return "tms_problem"
    if c["state"] == "ESCALATED":
        return "needs_human"
    if writeback in ("pending", "unknown") or c["state"] in ("EXECUTING_ACTION", "VERIFYING_ACTION"):
        return "awaiting_tms"
    if c["state"] in ("RESOLVED", "REFUSED", "CLOSED"):
        return "completed"
    return "awaiting_customer" if c["last_customer_at"] or c["contacted_at"] else "new"


def _writeback(runs: list[dict]) -> str:
    """State of the latest TMS write of each kind, worst first."""
    latest = {r["tool"]: r["status"] for r in runs}
    for status, label in (("unknown", "unknown"), ("failed", "failed"), ("pending", "pending")):
        if status in latest.values():
            return label
    return "confirmed" if latest else "none"


def _status_label(c: dict, writeback: str) -> str:
    if c["delivered_at"]:
        return "delivered"
    if c["opted_out"]:
        return "opted_out"
    if c["state"] == "ESCALATED":
        return "escalated"
    if c["state"] == "REFUSED":
        return "customer_refused"
    if c["outcome"] in RECOVERY_OUTCOMES and c["state"] == "RESOLVED":
        return "action_confirmed_by_tms"
    if writeback in ("unknown", "failed", "pending"):
        return "action_attempted_unconfirmed"
    return "closed" if c["state"] == "CLOSED" else "in_progress"


def _priority_reasons(c: dict, writeback: str, escalations: list[dict], bad_address: int, now: datetime) -> list[str]:
    found = set()
    live = [e for e in escalations if e["status"] != "resolved"]
    if c["state"] == "CLOSED" and not live and c["outcome"] != "closed_abusive" and writeback not in ("unknown", "pending"):
        return []
    if writeback in ("unknown", "pending"):
        found.add("tms_outcome_unknown")
    if writeback == "failed":
        found.add("tms_write_failed")
    reasons = [e["reason"] for e in live]
    kinds = {r.split(":", 1)[0] for r in reasons}
    found |= kinds & {"fraud_concern", "concurrent_tms_change", "unsupported_reason"}
    if live:  # risk factors raise a case already waiting for a person; on their own they are not a problem
        found |= set(risk_flags(c.get("shipment_ctx"), get_settings().high_value_inr))
    if "customer_requested_human" in reasons:
        found.add("human_requested")
    if "customer_complaint" in reasons or c["outcome"] == "closed_abusive":
        found.add("abuse_or_complaint")
    settled = c["state"] in ("RESOLVED", "REFUSED", "OPTED_OUT", "CLOSED")
    if "repeated_misunderstanding" in reasons or (c["misunderstood"] >= 2 and not settled):
        found.add("repeated_confusion")
    if bad_address >= 2 and not settled:
        found.add("repeated_bad_address")
    idle = _mins(c["last_customer_at"], now.isoformat())
    if c["state"] == "AWAITING_CONFIRMATION" and idle is not None and idle >= STUCK_CONFIRMATION_MIN:
        found.add("stuck_awaiting_confirmation")
    if c["state"] == "ESCALATED" and not c["human_owner"]:
        found.add("escalated_unowned")
    return [name for name, _ in PRIORITY if name in found]


def conversation_list(
    store: Store,
    *,
    brands: list[str] | None = None,
    state=None,
    brand=None,
    reason=None,
    outcome=None,
    language=None,
    escalation=None,
    writeback=None,
    q=None,
    needs_attention=False,
    urgent=False,
    limit: int = 100,
    queue=None,
    since=None,
) -> list[dict]:
    """`brands` is the caller's authorisation scope; `brand` is a filter chosen in the console."""
    sql = (
        "SELECT c.id,c.awb,c.brand,c.reason_code,c.state,c.workflow,c.language,c.outcome,c.human_owner,c.customer_first_name,"
        "c.created_at,c.updated_at,c.contacted_at,c.resolved_at,c.last_customer_at,c.last_agent_at,c.misunderstood,"
        "c.reminder_sent,c.reminder_due_at,c.review_flag,c.opted_out,c.delivered_at,c.pending,c.shipment_ctx,"
        "(SELECT COUNT(*) FROM escalations e WHERE e.conv_id=c.id AND e.status IN ('open','taken')) AS open_escalations,"
        "(SELECT text FROM messages m WHERE m.conv_id=c.id ORDER BY m.id DESC LIMIT 1) AS last_message "
        "FROM conversations c WHERE 1=1"
    )
    args: list = []
    if brands is not None:
        cond, a = _in("c.brand", brands)
        sql += f" AND {cond}"
        args += a
    for col, val in (("c.state", state), ("c.brand", brand), ("c.reason_code", reason), ("c.outcome", outcome), ("c.language", language)):
        if val:
            sql += f" AND {col}=?"
            args.append(val)
    if q:
        sql += " AND (c.awb LIKE ? OR c.id=?)"
        args += [f"%{q}%", q]
    if since:
        sql += " AND c.created_at>=?"
        args.append(since)
    if needs_attention:
        sql += " AND c.state='ESCALATED' AND c.human_owner IS NULL"
    derived = bool(escalation or writeback or urgent or queue)  # filters computed after the query: apply the limit afterwards
    rows = store.q(sql + " ORDER BY c.updated_at DESC LIMIT ?", (*args, 5000 if derived else limit))
    if not rows:
        return []
    cond, ids = _in("conv_id", [r["id"] for r in rows])
    runs, escs, bad = {}, {}, {}
    for r in store.q(f"SELECT conv_id,tool,status FROM tool_runs WHERE {cond} ORDER BY id", ids):
        runs.setdefault(r["conv_id"], []).append(r)
    for e in store.q(f"SELECT conv_id,reason,status FROM escalations WHERE {cond} ORDER BY id", ids):
        escs.setdefault(e["conv_id"], []).append(e)
    for e in store.q(f"SELECT conv_id, COUNT(*) AS n FROM timeline WHERE kind='pincode_rejected' AND {cond} GROUP BY conv_id", ids):
        bad[e["conv_id"]] = e["n"]
    now = datetime.now(timezone.utc)
    out = []
    for c in rows:
        mine = runs.get(c["id"], [])
        wb = _writeback(mine)
        live = [e["reason"] for e in escs.get(c["id"], []) if e["status"] != "resolved"]
        c["pending_action"] = (c.pop("pending") or {}).get("action")
        c.update(
            writeback=wb,
            failed_tool_runs=len([r for r in mine if r["status"] == "failed"]),
            escalation_reason=live[-1] if live else None,
            status_label=_status_label(c, wb),
            priority_reasons=_priority_reasons(c, wb, escs.get(c["id"], []), bad.get(c["id"], 0), now),
            minutes_since_customer=_mins(c["last_customer_at"], now.isoformat()),
            minutes_since_agent=_mins(c["last_agent_at"], now.isoformat()),
            reminder_scheduled=bool(c["reminder_due_at"]),
            queue=_queue(c, wb),
        )
        c.pop("shipment_ctx")  # holds the address: used for risk flags only, never returned
        if escalation and escalation not in [e["reason"] for e in escs.get(c["id"], [])]:
            continue
        if writeback and wb != writeback:
            continue
        if (queue and c["queue"] != queue) or (urgent and not c["priority_reasons"]):
            continue
        out.append(c)
    if urgent:
        weight = dict(PRIORITY)
        out.sort(key=lambda c: (-max(weight[r] for r in c["priority_reasons"]), -len(c["priority_reasons"])))
    return out[:limit]
