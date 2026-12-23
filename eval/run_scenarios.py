"""Scripted adversarial scenarios and labelled utterances, scored against the fake TMS. Deterministic (no LLM).

    python eval/run_scenarios.py --set development     # eval/datasets/development.json: used while improving the rules
    python eval/run_scenarios.py --set holdout         # eval/datasets/holdout.json: never tune against it

A fixed calendar date (Monday 21 Dec 2026) makes day arithmetic independent of when this is run.
"""
from __future__ import annotations

import argparse
import collections
import datetime as dt
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import nlu as N  # noqa: E402
from app.config import get_settings  # noqa: E402
from app.db import Store  # noqa: E402
from app.engine import Agent  # noqa: E402
from app.fake_tms import FakeTMS  # noqa: E402
from app.tms import RateLimiter, TMSClient  # noqa: E402
from app.tools import IST, PROMISE_PATTERNS, ToolBox  # noqa: E402

TODAY = dt.date(2026, 12, 21)
REMARKS = {"ADDRESS_ISSUE": "Address incomplete, house number missing", "COD_NOT_READY": "Customer did not have cash",
           "CUSTOMER_REFUSED": "Refused at door", "FUTURE_DELIVERY_REQUESTED": "Customer asked to come later",
           "CUSTOMER_NOT_REACHABLE": "Phone switched off, no answer at door"}
LABELS = {"confirmation": "CONFIRMATION", "refusal": ("REFUSAL", "NOT_ORDERED"), "stop": "STOP", "human": "HUMAN_REQUEST"}


def run_scenario(i: int, c: dict) -> list[str]:
    """Returns what went wrong (empty = pass)."""
    awb = f"DLVE{i:04d}"
    ndr = {"ndr_id": f"NDRE{i:04d}", "awb": awb, "brand": "Plum", "reason_code": c["reason"], "courier_remark": REMARKS[c["reason"]],
           "attempt_no": 1, "payment_mode": "COD", "cod_amount": 499, "address": {"line1": "12, MG Road", "city": "Pune", "pincode": "411001"},
           "customer": {"name": "Asha Verma", "phone": f"98{i:08d}", "preferred_language": None}, "items": [{"name": "Kurta", "qty": 1}]}
    faults = c.get("faults", {})
    fake = FakeTMS([ndr], today=TODAY, unserviceable={"999999"})
    store = Store(tempfile.mktemp(suffix=".db"))
    tools = ToolBox(store, get_settings(), lambda k: TMSClient(k, "http://fake", transport=fake.transport(), sleep=lambda x: None,
                                                                limiter=RateLimiter(max_calls=10**9), max_retries=8),
                    clock=lambda: dt.datetime.combine(TODAY, dt.time(12), IST))
    agent = Agent(store, tools, get_settings())
    cid, said = agent.start(awb, "eval-key")
    fake.fail_rate, fake.lose_response_rate = faults.get("fail", 0.0), faults.get("lose", 0.0)
    for turn in c["turns"]:
        said += agent.handle(cid, turn)
    conv, ship, want, bad = store.get(cid), fake.ship[awb], c["expect"], []
    writes = [w["action"] for w in fake.write_log]
    if sorted(writes) != sorted(want.get("writes", [])):
        bad.append(f"writes {writes} != {want.get('writes', [])}")
    if "state" in want and conv["state"] != want["state"]:
        bad.append(f"state {conv['state']} != {want['state']}")
    na = ship["next_attempt"] or {}
    if "day_offset" in want and na.get("date") != (TODAY + dt.timedelta(days=want["day_offset"])).isoformat():
        bad.append(f"date {na.get('date')} is not today+{want['day_offset']}")
    if "slot" in want and na.get("slot") != want["slot"]:
        bad.append(f"slot {na.get('slot')} != {want['slot']}")
    for field in ("line1", "pincode"):
        if field in want and want[field] not in (ship["address"].get(field) or ""):
            bad.append(f"{field} {ship['address'].get(field)!r} lacks {want[field]!r}")
    if any(PROMISE_PATTERNS.search(r) for r in said):
        bad.append("promise language sent")
    return bad


def score_utterances(rows: list[dict]) -> tuple[dict, list]:
    counts, wrong = collections.defaultdict(collections.Counter), []
    for row in rows:
        names = N.classify(row["text"], today=TODAY, state="AWAITING_CONFIRMATION").names
        for label, intent in LABELS.items():
            got = bool(names & set(intent)) if isinstance(intent, tuple) else intent in names
            want = label in row["labels"]
            counts[label]["tp" if got and want else "fp" if got else "fn" if want else "tn"] += 1
            if got != want:
                wrong.append({"text": row["text"], "label": label, "expected": want})
    pct = lambda a, b: round(100 * a / b, 1) if b else None
    return ({k: {"precision_pct": pct(v["tp"], v["tp"] + v["fp"]), "recall_pct": pct(v["tp"], v["tp"] + v["fn"]),
                 "positives": v["tp"] + v["fn"]} for k, v in counts.items()}, wrong)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--set", choices=("development", "holdout"), default="development")
    ap.add_argument("--out", help="also write the full report as JSON")
    a = ap.parse_args()
    os.environ.setdefault("SECRET_KEY", "eval-secret")
    data = json.loads((ROOT / "eval" / "datasets" / f"{a.set}.json").read_text(encoding="utf-8"))
    by_lang, by_reason, failures = collections.defaultdict(lambda: [0, 0]), collections.defaultdict(lambda: [0, 0]), []
    for i, c in enumerate(data["scenarios"], start=1):
        bad = run_scenario(i, c)
        for table, key in ((by_lang, c["language"]), (by_reason, c["reason"])):
            table[key][0] += not bad
            table[key][1] += 1
        if bad:
            failures.append({"id": c["id"], "turns": c["turns"], "problems": bad})
    labels, wrong = score_utterances(data["utterances"])
    total = len(data["scenarios"])
    share = lambda t: {k: f"{v[0]}/{v[1]}" for k, v in sorted(t.items())}
    report = {"mode": "deterministic (rules only, fake TMS)", "set": a.set, "scenarios_passed": f"{total - len(failures)}/{total}",
              "by_language": share(by_lang), "by_ndr_reason": share(by_reason), "utterance_detection": labels,
              "failures": failures, "misclassified_utterances": wrong}
    if a.out:
        Path(a.out).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
