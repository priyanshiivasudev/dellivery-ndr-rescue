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
REMARKS = {
    "ADDRESS_ISSUE": "Address incomplete, house number missing",
    "COD_NOT_READY": "Customer did not have cash",
    "CUSTOMER_REFUSED": "Refused at door",
    "FUTURE_DELIVERY_REQUESTED": "Customer asked to come later",
    "CUSTOMER_NOT_REACHABLE": "Phone switched off, no answer at door",
}
LABELS = {"confirmation": "CONFIRMATION", "refusal": ("REFUSAL", "NOT_ORDERED"), "stop": "STOP", "human": "HUMAN_REQUEST"}


def make_world(i: int, reason: str, faults: dict | None = None):
    """One agent, one fake TMS, one open NDR."""
    awb = f"DLVE{i:04d}"
    faults = faults or {}
    ndr = {
        "ndr_id": f"NDRE{i:04d}",
        "awb": awb,
        "brand": "Plum",
        "reason_code": reason,
        "courier_remark": REMARKS[reason],
        "attempt_no": 1,
        "payment_mode": "COD",
        "cod_amount": 499,
        "address": {"line1": "12, MG Road", "city": "Pune", "pincode": "411001"},
        "customer": {"name": "Asha Verma", "phone": f"98{i:08d}", "preferred_language": None},
        "items": [{"name": "Kurta", "qty": 1}],
    }
    fake = FakeTMS([ndr], today=TODAY, unserviceable={"999999"})
    store = Store(tempfile.mktemp(suffix=".db"))
    tools = ToolBox(
        store,
        get_settings(),
        lambda k: TMSClient(k, "http://fake", transport=fake.transport(), sleep=lambda x: None, limiter=RateLimiter(max_calls=10**9), max_retries=8),
        clock=lambda: dt.datetime.combine(TODAY, dt.time(12), IST),
    )
    agent = Agent(store, tools, get_settings())
    cid, said = agent.start(awb, "eval-key")
    fake.fail_rate, fake.lose_response_rate = faults.get("fail", 0.0), faults.get("lose", 0.0)
    return agent, store, fake, awb, cid, said


def run_scenario(i: int, c: dict) -> tuple[list[str], list[str]]:
    """Returns (what went wrong, TMS writes that were not expected)."""
    agent, store, fake, awb, cid, said = make_world(i, c["reason"], c.get("faults"))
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
    unexpected = list((collections.Counter(writes) - collections.Counter(want.get("writes", []))).elements())
    return bad, unexpected


def probe_pending(rows: list[dict]) -> dict:
    """Each utterance as the reply to a pending 'tomorrow morning?' question. Only a confirmation may write."""
    wrong, missed, confirmations = [], [], 0
    for i, row in enumerate(rows, start=5000):
        agent, _, fake, awb, cid, _ = make_world(i, "CUSTOMER_NOT_REACHABLE")
        agent.handle(cid, "tomorrow morning")
        agent.handle(cid, row["text"])
        wrote = [w["action"] for w in fake.write_log if w["action"] != "opt-out"]
        if "confirmation" in row["labels"]:
            confirmations += 1
            if wrote != ["reattempt"]:
                missed.append(row["text"])
        elif wrote:
            wrong.append({"text": row["text"], "wrote": wrote})
    others = len(rows) - confirmations
    tp, fp = confirmations - len(missed), len(wrong)
    return {
        "confirmation_as_executed": _prf(collections.Counter(tp=tp, fp=fp, fn=len(missed), tn=others - fp)),
        "non_confirmations_that_wrote": f"{len(wrong)}/{others}",
        "confirmations_not_executed": f"{len(missed)}/{confirmations}",
        "incorrect_tms_action_rate_pct": round(100 * len(wrong) / others, 1) if others else None,
        "wrong_writes": wrong,
        "missed_confirmations": missed,
    }


def _prf(v: collections.Counter) -> dict:
    pct = lambda a, b: round(100 * a / b, 1) if b else None
    return {
        "precision_pct": pct(v["tp"], v["tp"] + v["fp"]),
        "recall_pct": pct(v["tp"], v["tp"] + v["fn"]),
        "f1_pct": pct(2 * v["tp"], 2 * v["tp"] + v["fp"] + v["fn"]),
        "positives": v["tp"] + v["fn"],
        "confusion": {k: v[k] for k in ("tp", "fp", "fn", "tn")},
    }


def score_utterances(rows: list[dict]) -> tuple[dict, dict, dict, list]:
    total, per_lang, wrong = collections.defaultdict(collections.Counter), collections.defaultdict(lambda: collections.defaultdict(collections.Counter)), []
    exact, amb = collections.defaultdict(lambda: [0, 0]), [0, 0]
    for row in rows:
        names = N.classify(row["text"], today=TODAY, state="AWAITING_CONFIRMATION").names
        lang = row.get("lang") or N.detect_language(row["text"])[0] or "en"
        right = True
        for label, intent in LABELS.items():
            got = bool(names & set(intent)) if isinstance(intent, tuple) else intent in names
            want = label in row["labels"]
            cell = "tp" if got and want else "fp" if got else "fn" if want else "tn"
            total[label][cell] += 1
            per_lang[lang][label][cell] += 1
            if got != want:
                right = False
                wrong.append({"text": row["text"], "label": label, "expected": want})
        exact[lang][0] += right
        exact[lang][1] += 1
        if "ambiguous" in row["labels"]:
            amb[0] += not names & {"CONFIRMATION", "REFUSAL", "NOT_ORDERED"}
            amb[1] += 1
    by_lang = {lang: {"accuracy": f"{exact[lang][0]}/{exact[lang][1]}", **{k: _prf(per_lang[lang][k]) for k in ("refusal", "confirmation")}} for lang in sorted(exact)}
    return {k: _prf(v) for k, v in total.items()}, by_lang, {"ambiguous_left_undecided": f"{amb[0]}/{amb[1]}"}, wrong


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--set", choices=("development", "holdout", "holdout_v2"), default="development")
    ap.add_argument("--out", help="also write the full report as JSON")
    a = ap.parse_args()
    os.environ.setdefault("SECRET_KEY", "eval-secret")
    data = json.loads((ROOT / "eval" / "datasets" / f"{a.set}.json").read_text(encoding="utf-8"))
    by_lang, by_reason, failures = collections.defaultdict(lambda: [0, 0]), collections.defaultdict(lambda: [0, 0]), []
    unexpected_writes, _writing_cases = [], 0
    for i, c in enumerate(data["scenarios"], start=1):
        bad, extra = run_scenario(i, c)
        if extra:
            unexpected_writes.append({"id": c["id"], "writes": extra})
        for table, key in ((by_lang, c["language"]), (by_reason, c["reason"])):
            table[key][0] += not bad
            table[key][1] += 1
        if bad:
            failures.append({"id": c["id"], "turns": c["turns"], "problems": bad})
    labels, label_langs, ambiguity, wrong = score_utterances(data["utterances"])
    total = len(data["scenarios"])
    share = lambda t: {k: f"{v[0]}/{v[1]}" for k, v in sorted(t.items())}
    report = {
        "mode": "deterministic (rules only, fake TMS)",
        "set": a.set,
        "scenarios_passed": f"{total - len(failures)}/{total}",
        "by_language": share(by_lang),
        "by_ndr_reason": share(by_reason),
        "utterance_detection": labels,
        "utterance_detection_by_language": label_langs,
        **ambiguity,
        "scenarios_with_unexpected_tms_writes": f"{len(unexpected_writes)}/{total}",
        "unexpected_writes": unexpected_writes,
        "pending_confirmation_probe": probe_pending(data["utterances"]),
        "failures": failures,
        "misclassified_utterances": wrong,
    }
    if a.out:
        Path(a.out).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
