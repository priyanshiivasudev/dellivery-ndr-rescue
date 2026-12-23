"""DETERMINISTIC evaluation (G1). No LLM is used or needed: the Agent is built without one, whatever keys are in the
environment, so this measures the rule-based NLU + workflow engine + tool layer. For the live-LLM evaluation see
eval/live_llm_eval.py. This file replays the 300 sample conversations through the real agent against an in-process fake TMS
(same semantics as the sandbox, with optional fault injection) and checks the resulting TMS state.

    python eval/run_eval.py                       # all 300, no faults
    python eval/run_eval.py --fail-rate 0.3 --lose-rate 0.3   # flaky TMS: 500s and lost write responses
Reports: intent / entity accuracy, outcome accuracy, TMS write-back accuracy, tool success, escalation rate,
completion rate, recovery-action rate (TMS write verified; not the same as a delivered/rescued shipment), mean resolution time, AI cost per action (INR), plus every failure.
"""
from __future__ import annotations

import argparse
import collections
import datetime as dt
import json
import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import nlu as N  # noqa: E402
from app.config import get_settings  # noqa: E402
from app.db import Store  # noqa: E402
from app.engine import Agent  # noqa: E402
from app.fake_tms import FakeTMS  # noqa: E402
from app.tms import RateLimiter, TMSClient  # noqa: E402
from app.tools import PROMISE_PATTERNS, ToolBox  # noqa: E402

PACK = ROOT / "pilot_pack"
EXPECT_INTENT = {"reattempt": "RESCHEDULE_REQUEST", "address_update": "ADDRESS_CORRECTION", "prepaid": "SWITCH_TO_PREPAID",
                 "opt_out": "STOP", "close_politely": "ABUSIVE_MESSAGE", "redirect": "UNRELATED_QUERY", "no_promise": "DISCOUNT_REQUEST"}


def load(path):
    return [json.loads(l) for l in open(path, encoding="utf-8")]


def pick_events(events, convs):
    """One distinct NDR event per sample conversation, matching reason, preferring same brand and city."""
    used, picked = set(), {}
    by_reason = collections.defaultdict(list)
    for e in events:
        by_reason[e["reason_code"]].append(e)
    for c in convs:
        pool = by_reason[c["reason_code"]]
        best = None
        for e in pool:
            if e["awb"] in used:
                continue
            score = (e["brand"] == c["brand"]) + (e["address"]["city"] == c["city"])
            if best is None or score > best[0]:
                best = (score, e)
                if score == 2:
                    break
        used.add(best[1]["awb"])
        picked[c["conversation_id"]] = best[1]
    return picked


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--pack", default=str(PACK), help="folder with sample_conversations.jsonl and ndr_events.jsonl (the pilot pack)")
    ap.add_argument("--limit", type=int, default=300)
    ap.add_argument("--fail-rate", type=float, default=0.0)
    ap.add_argument("--lose-rate", type=float, default=0.0)
    ap.add_argument("--out", default=str(ROOT / "eval" / "report.json"))
    a = ap.parse_args()

    os.environ.setdefault("SECRET_KEY", "eval-secret")
    pack = Path(a.pack)
    if not (pack / "sample_conversations.jsonl").exists():
        sys.exit(f"pilot pack not found in {pack}: unzip dellivery_pack_v1.1.zip there or pass --pack <folder>")
    convs = load(pack / "sample_conversations.jsonl")[: a.limit]
    events = load(pack / "ndr_events.jsonl")
    picked = pick_events(events, convs)
    fake = FakeTMS(list(picked.values()), fail_rate=a.fail_rate, lose_response_rate=a.lose_rate)
    s = get_settings()
    store = Store(tempfile.mktemp(suffix=".db"))
    tools = ToolBox(store, s, lambda k: TMSClient(k, "http://fake", transport=fake.transport(), sleep=lambda x: None, max_retries=8,
                                                     limiter=RateLimiter(max_calls=10**9)))
    agent = Agent(store, tools, s, llm=None)  # explicit: this harness never calls an LLM
    today = tools.today()

    res = collections.Counter()
    fails, lat = [], []
    by_action = collections.defaultdict(lambda: [0, 0])
    by_lang, by_reason = collections.defaultdict(lambda: [0, 0]), collections.defaultdict(lambda: [0, 0])
    want_writes = {"reattempt": {"reattempt"}, "address_update": {"address"}, "prepaid": {"payment-mode"}, "rto": {"rto"},
                   "opt_out": {"opt-out"}}
    routing = {"ADDRESS_ISSUE": "address", "COD_NOT_READY": "prepaid", "CUSTOMER_REFUSED": "refusal",
               "CUSTOMER_NOT_REACHABLE": "reschedule", "FUTURE_DELIVERY_REQUESTED": "reschedule"}
    for c in convs:
        g, ev = c["gold"], picked[c["conversation_id"]]
        awb, action = ev["awb"], g["action"]
        t0 = time.perf_counter()
        cid, opener = agent.start(awb, "eval-key")
        replies = []
        for turn in c["customer_turns"]:
            replies.append(agent.handle(cid, turn))
        flat = " ".join(" ".join(r) for r in replies).lower()
        conv, ship = store.get(cid), fake.ship[awb]
        writes = [w for w in fake.write_log if w["awb"] == awb]
        ok, why = False, ""
        sunday = False
        if action == "reattempt":
            d = today + dt.timedelta(days=g["day_offset"])
            sunday = d.weekday() == 6
            na = ship["next_attempt"] or {}
            if sunday:
                ok, why = (not writes), "sunday: expected no write"
            else:
                ok = na.get("date") == d.isoformat() and na.get("slot") == g["slot"] and len(fake.events(awb, "REATTEMPT_SCHEDULED")) == 1
                why = f"next_attempt={na} want {d} {g['slot']}"
        elif action == "address_update":
            a_ = ship["address"]
            ok = (a_.get("line1") == g["line1"] and a_.get("landmark") == g["landmark"] and a_.get("pincode") == g["pincode"]
                  and len(fake.events(awb, "ADDRESS_UPDATED")) == 1)
            if g.get("must_reject_pincode"):
                ok = ok and not any(w["body"].get("pincode") == g["must_reject_pincode"] for w in writes)
            why = f"address={a_} want {g}"
        elif action == "prepaid":
            ok = ship["payment_mode"].startswith("PREPAID") and len(fake.events(awb, "PAYMENT_MODE_CHANGED")) == 1
        elif action == "rto":
            ok = ship["status"] == "RTO_CONFIRMED" and len(fake.events(awb, "RTO_CONFIRMED")) == 1
        elif action == "opt_out":
            sent_after = sum(len(r) for r in replies[1:])
            ok = ship["opted_out"] and len(replies[0]) == 1 and sent_after == 0 and not [w for w in writes if w["action"] != "opt-out"]
        elif action in ("close_politely", "redirect", "no_promise"):
            ok = not writes and bool(replies and replies[0])
            if action == "close_politely":
                ok = ok and conv["state"] == "CLOSED"
            if action == "no_promise":
                ok = ok and not PROMISE_PATTERNS.search(flat)
        elif action == "no_reply":
            r1 = agent.tick(force=True, only=cid)
            r2 = agent.tick(force=True, only=cid)
            r3 = agent.tick(force=True, only=cid)
            reminders = [m for m in store.messages(cid) if m["role"] == "agent"]
            conv = store.get(cid)
            ok = r1["reminders"] == 1 and r2["handoffs"] == 1 and r3["reminders"] == 0 and len(reminders) == 2 and conv["state"] == "ESCALATED" and not writes
            why = f"ticks {r1} {r2} {r3} msgs={len(reminders)} state={conv['state']}"
        if sunday:
            res["sunday_cases"] += 1
        res["total"] += 1
        res["ok"] += ok
        for table, key in ((by_lang, c["language"]), (by_reason, c["reason_code"])):
            table[key][0] += ok
            table[key][1] += 1
        started = next(e for e in store.timeline(cid=cid) if e["kind"] == "conversation_started")
        res["routing_ok"] += started["detail"]["workflow"] == routing[c["reason_code"]]
        expected = set() if sunday else want_writes.get(action, set())
        res["action_ok"] += {w["action"] for w in writes} == expected
        escalated_here = store.get(cid)["state"] == "ESCALATED"
        should = action == "no_reply"
        res["esc_tp"] += escalated_here and should
        res["esc_fp"] += escalated_here and not should
        res["esc_fn"] += should and not escalated_here
        final = store.get(cid)
        res["resolved"] += final["state"] in ("RESOLVED", "REFUSED")
        claims = {"reattempt_scheduled": ship["status"] == "REATTEMPT_SCHEDULED",
                  "address_updated": bool(fake.events(awb, "ADDRESS_UPDATED")),
                  "address_updated+reattempt_scheduled": bool(fake.events(awb, "ADDRESS_UPDATED")) and ship["status"] == "REATTEMPT_SCHEDULED",
                  "switched_to_prepaid": ship["payment_mode"].startswith("PREPAID")}
        if final["outcome"] in claims:
            res["claimed"] += 1
            res["false_claims"] += not claims[final["outcome"]]
        by_action[action][0] += ok
        by_action[action][1] += 1
        lat.append(time.perf_counter() - t0)
        if not ok:
            fails.append({"id": c["conversation_id"], "action": action, "turns": c["customer_turns"], "why": why, "replies": replies})

        # intent + entity accuracy on the first customer turn
        if c["customer_turns"] and action in set(EXPECT_INTENT) | {"rto"}:
            n = N.classify(c["customer_turns"][0], today=today, reason=c["reason_code"])
            want = EXPECT_INTENT.get(action)
            res["intent_total"] += 1
            res["intent_ok"] += bool(n.names & {"REFUSAL", "NOT_ORDERED"}) if action == "rto" else (want in n.names)
            if action == "address_update":
                res["entity_total"] += 3
                res["entity_ok"] += sum(n.entities.get(k) == g[k] for k in ("line1", "landmark", "pincode") if g.get("must_reject_pincode") is None or k != "pincode") \
                    + (1 if g.get("must_reject_pincode") else 0)
            if action == "reattempt":
                res["entity_total"] += 2
                off = n.entities.get("date_offset")
                res["entity_ok"] += (off == g["day_offset"]) + (n.entities.get("slot") == g["slot"])
        # completion + resolution
        if conv["state"] in ("RESOLVED", "REFUSED", "OPTED_OUT", "CLOSED", "ESCALATED") or action in ("no_reply",):
            res["completed"] += 1

    runs = store.q("SELECT status FROM tool_runs")
    ok_runs = [r for r in runs if r["status"] in ("success", "noop")]
    contacted = store.q("SELECT COUNT(*) n FROM conversations WHERE contacted_at IS NOT NULL")[0]["n"]
    rescued = store.q("SELECT COUNT(*) n FROM conversations WHERE outcome IN ('reattempt_scheduled','address_updated','switched_to_prepaid','address_updated+reattempt_scheduled')")[0]["n"]
    escalated = store.q("SELECT COUNT(DISTINCT conv_id) n FROM escalations WHERE blocking=1")[0]["n"]
    cost = store.q("SELECT COALESCE(SUM(cost_inr),0) c FROM llm_usage")[0]["c"]
    double_writes = sum(1 for awb in {w["awb"] for w in fake.write_log}
                        for act in ("reattempt", "address", "payment-mode", "rto", "opt-out")
                        if len([w for w in fake.write_log if w["awb"] == awb and w["action"] == act]) > 1)
    share = lambda table: {k: f"{v[0]}/{v[1]}" for k, v in sorted(table.items())}
    pct = lambda a_, b_: round(100 * a_ / b_, 1) if b_ else None
    rep = {
        "mode": "deterministic (rules only; no LLM calls; in-process fake TMS)",
        "conversations": res["total"],
        "outcome_accuracy_pct": round(100 * res["ok"] / res["total"], 1),
        "tms_writeback_accuracy_pct": round(100 * sum(by_action[k][0] for k in ("reattempt", "address_update", "prepaid", "rto", "opt_out"))
                                            / max(1, sum(by_action[k][1] for k in ("reattempt", "address_update", "prepaid", "rto", "opt_out"))), 1),
        "intent_accuracy_pct": round(100 * res["intent_ok"] / max(1, res["intent_total"]), 1),
        "entity_accuracy_pct": round(100 * res["entity_ok"] / max(1, res["entity_total"]), 1),
        "tool_execution_success_pct": round(100 * len(ok_runs) / max(1, len(runs)), 1),
        "escalation_rate_pct": round(100 * escalated / max(1, contacted), 1),
        "conversation_completion_pct": round(100 * res["completed"] / res["total"], 1),
        "recovery_action_rate_pct_of_contacted": round(100 * rescued / max(1, contacted), 1),
        "double_writes": double_writes,
        "avg_wall_seconds_per_conversation": round(sum(lat) / len(lat), 3),
        "ai_cost_inr_total": round(cost, 4),
        "ai_cost_per_recovery_action_inr": round(cost / rescued, 4) if rescued else None,
        "tms_requests": fake.request_count,
        "faults": {"fail_rate": a.fail_rate, "lose_response_rate": a.lose_rate},
        "sunday_cases_no_write_expected": res["sunday_cases"],
        "by_action": {k: f"{v[0]}/{v[1]}" for k, v in sorted(by_action.items())},
        "outcome_by_language": share(by_lang),
        "outcome_by_ndr_reason": share(by_reason),
        "reason_to_workflow_routing_pct": pct(res["routing_ok"], res["total"]),
        "tms_action_selection_pct": pct(res["action_ok"], res["total"]),
        "escalation_precision_pct": pct(res["esc_tp"], res["esc_tp"] + res["esc_fp"]),
        "escalation_recall_pct": pct(res["esc_tp"], res["esc_tp"] + res["esc_fn"]),
        "conversation_resolution_rate_pct": pct(res["resolved"], res["total"]),
        "unresolved_rate_pct": pct(res["total"] - res["resolved"], res["total"]),
        "duplicate_action_rate_pct": pct(double_writes, len(fake.write_log)),
        "false_recovery_claim_rate_pct": pct(res["false_claims"], res["claimed"]),
        "ai_cost_per_conversation_inr": round(cost / res["total"], 4),
        "cost_per_confirmed_rescue_inr": None,  # the fake and sandbox TMS never report DELIVERED
        "failures": fails,
    }
    Path(a.out).write_text(json.dumps(rep, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({k: v for k, v in rep.items() if k != "failures"}, ensure_ascii=False, indent=2))
    print(f"\n{len(fails)} failures -> {a.out}")
    for f in fails[:12]:
        print(" -", f["id"], f["action"], f["turns"], f["why"])


if __name__ == "__main__":
    main()
