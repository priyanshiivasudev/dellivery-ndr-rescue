"""Operational behaviour: funnel metrics, reminders, STOP, takeover, resume reconciliation, refusal handling."""

import json

import pytest

from app.api import metrics
from app.tools import ToolRejected, ToolUnavailable


def agent_texts(w, cid):
    return [m["text"] for m in w.store.messages(cid) if m["role"] == "agent"]


def reschedule_to_confirmation(w, n=1):
    cid, _ = w.start(n)
    w.say(cid, "kal subah")
    return cid


# ---------------------------------------------------------------- metrics
def test_agreed_scheduled_and_delivered_are_different_claims(world):
    cid = reschedule_to_confirmation(world)
    m = metrics(world.store)
    assert m["contacted"] == 1 and m["agreed_to_action"] == 0 and m["recovery_actions"] == 0
    world.say(cid, "haan")
    m = metrics(world.store)
    assert (m["agreed_to_action"], m["agreed_to_new_attempt"], m["attempt_scheduled"], m["recovery_actions"]) == (1, 1, 1, 1)
    assert m["rescued"] == 0 and m["delivered_confirmed"] == 0 and m["estimated_rto_saved_inr"] == 0 and m["potential_rto_saved_inr"] == 175
    world.agent.tick(force=True)  # TMS still says REATTEMPT_SCHEDULED: not delivered, still not rescued
    assert metrics(world.store)["rescued"] == 0
    world.fake.ship["DLVT0001"]["status"] = "DELIVERED"  # delivery evidence arrives from the TMS
    world.agent.tick(force=True)
    m = metrics(world.store)
    assert m["rescued"] == 1 and m["rescued_pct"] == 100.0 and m["estimated_rto_saved_inr"] == 175
    assert any(e["kind"] == "delivery_confirmed_by_tms" for e in world.store.timeline(cid=cid))


def test_rto_after_a_recovery_is_recorded_not_counted_as_rescued(world):
    cid = reschedule_to_confirmation(world)
    world.say(cid, "haan")
    world.fake.ship["DLVT0001"]["status"] = "RTO_CONFIRMED"
    world.agent.tick(force=True)
    assert metrics(world.store)["rescued"] == 0
    assert any(e["kind"] == "rto_after_recovery" for e in world.store.timeline(cid=cid))


# ---------------------------------------------------------------- refusal is not an automatic RTO
def test_refusal_needs_explicit_confirmation_before_rto(world):
    cid, _ = world.start(4)  # CUSTOMER_REFUSED
    assert not world.fake.write_log
    out = world.say(cid, "I don't want it")[0]
    assert not world.fake.write_log and world.store.get(cid)["state"] == "AWAITING_CONFIRMATION" and "?" in out[0]
    world.say(cid, "no wait, deliver it kal subah")  # changing their mind never produces an RTO
    assert not [w for w in world.fake.write_log if w["action"] == "rto"]


def test_brand_can_require_ops_review_before_any_rto_write(world, tmp_path, monkeypatch):
    cfg = tmp_path / "brands.json"
    cfg.write_text(json.dumps({"default": {"rto_requires_ops_review": True}, "brands": {}}))
    monkeypatch.setenv("BRAND_CONFIG_PATH", str(cfg))
    cid, _ = world.start(4)
    world.say(cid, "I don't want it", "yes")
    conv = world.store.get(cid)
    assert not world.fake.write_log and conv["state"] == "ESCALATED" and conv["outcome"] == "refusal_pending_ops_review"
    kinds = [e["kind"] for e in world.store.timeline(cid=cid)]
    assert "rto_pending_ops_review" in kinds and "tms_write_verified" not in kinds
    assert metrics(world.store)["rto_confirmed"] == 0 and metrics(world.store)["recovery_actions"] == 0


# ---------------------------------------------------------------- reminders / STOP / takeover
def test_only_one_reminder_per_conversation(world):
    cid, _ = world.start(1)
    assert world.agent.tick(force=True)["reminders"] == 1
    assert world.agent.tick(force=True)["reminders"] == 0
    assert len([t for t in agent_texts(world, cid) if "reminder" in t.lower() or "waiting" in t.lower() or "still" in t.lower()]) <= 1
    assert len([e for e in world.store.timeline(cid=cid) if e["kind"] == "reminder_sent"]) == 1


def test_only_one_reminder_per_shipment_across_conversations(world):
    a, _ = world.start(1)
    world.agent.tick(force=True, only=a)
    world.agent.ops_close(a, "ops")
    b, _ = world.start(1)  # a new conversation for the same shipment
    assert world.agent.tick(force=True, only=b)["reminders"] == 0
    assert not [e for e in world.store.timeline(cid=b) if e["kind"] == "reminder_sent"]


def test_stop_cancels_reminders_and_all_future_messages(world):
    cid, _ = world.start(1)
    world.say(cid, "STOP")
    conv = world.store.get(cid)
    assert conv["opted_out"] == 1 and conv["reminder_due_at"] is None and conv["state"] == "OPTED_OUT"
    before = len(agent_texts(world, cid))
    assert world.agent.tick(force=True)["reminders"] == 0 and world.agent.tick(force=True)["handoffs"] == 0
    assert world.say(cid, "haan kal subah")[0] == [] and len(agent_texts(world, cid)) == before
    with pytest.raises(ToolRejected):
        world.tools.call("send_message", cid, text="hello again")
    with pytest.raises(ToolRejected):
        world.agent.ops_send(cid, "ops", "can we talk?")
    with pytest.raises(ToolRejected):
        world.agent.ops_resume(cid, "ops")
    assert world.fake.ship["DLVT0001"]["opted_out"] is True


def test_takeover_stops_automation_until_resume(world):
    cid, _ = world.start(1)
    world.agent.ops_takeover(cid, "priya")
    n = len(agent_texts(world, cid))
    assert world.agent.tick(force=True)["reminders"] == 0
    assert world.say(cid, "kal subah")[0] == [] and len(agent_texts(world, cid)) == n  # held for the human
    with pytest.raises(ToolRejected):
        world.tools.call("send_message", cid, text="automated reply")
    assert world.agent.ops_send(cid, "priya", "Hi, this is Priya from support")["text"]
    with pytest.raises(ToolRejected):
        world.agent.ops_send(cid, "someone-else", "hijack")


# ---------------------------------------------------------------- resume must reconcile, never blindly re-execute
def stuck_in_execution(w, applied: bool):
    cid = reschedule_to_confirmation(w)
    conv = w.store.get(cid)
    prm = conv["pending"]["params"]
    if applied:  # the write reached the TMS, then the process died before it recorded the result
        w.tools.client_for_key("key-1").reattempt("DLVT0001", prm["date"], prm["slot"], "x", "idem-lost")
    w.store.update(cid, state="EXECUTING_ACTION")
    w.agent.ops_takeover(cid, "priya")
    return cid, prm


def test_resume_after_applied_write_reconciles_without_a_second_write(world):
    cid, prm = stuck_in_execution(world, applied=True)
    writes = len(world.fake.write_log)
    conv = world.agent.ops_resume(cid, "priya")
    assert len(world.fake.write_log) == writes  # read-only reconciliation
    assert conv["state"] == "RESOLVED" and conv["outcome"] == "reattempt_scheduled" and conv["human_owner"] is None
    ev = [e for e in world.store.timeline(cid=cid) if e["kind"] == "resume_reconciled"]
    assert ev and ev[0]["detail"]["result"] == "already_applied_in_tms"
    assert agent_texts(world, cid)[-1]  # the customer is told the outcome


def test_resume_when_write_was_not_applied_asks_again_instead_of_executing(world):
    cid, _ = stuck_in_execution(world, applied=False)
    conv = world.agent.ops_resume(cid, "priya")
    assert not world.fake.write_log
    assert conv["state"] == "COLLECTING_INFORMATION" and not conv["pending"]
    ev = [e for e in world.store.timeline(cid=cid) if e["kind"] == "resume_reconciled"]
    assert ev[0]["detail"]["result"] == "not_applied_reconfirm"


def test_resume_is_refused_when_the_tms_cannot_be_read(world, monkeypatch):
    cid, _ = stuck_in_execution(world, applied=True)
    real = world.tools.call

    def down(name, c, **kw):
        if name == "get_shipment":
            raise ToolUnavailable("TMS_UNAVAILABLE", "down")
        return real(name, c, **kw)

    monkeypatch.setattr(world.tools, "call", down)
    with pytest.raises(ToolRejected) as e:
        world.agent.ops_resume(cid, "priya")
    assert e.value.code == "CANNOT_VERIFY"
    conv = world.store.get(cid)
    assert conv["human_owner"] == "priya" and conv["state"] == "ESCALATED"  # nothing changed


def test_resume_of_a_plain_escalation_keeps_working(world):
    cid, _ = world.start(1)
    world.agent.ops_takeover(cid, "priya")
    conv = world.agent.ops_resume(cid, "priya")
    assert conv["state"] == "AWAITING_RESPONSE" and conv["human_owner"] is None
