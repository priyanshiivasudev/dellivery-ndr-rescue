"""STOP / opt-out safety: durable first, one acknowledgement, nothing automated afterwards."""

import threading

import pytest

from app.tools import ToolRejected
from conftest import FakeTMS, build_client, ndr


def agent_msgs(store, cid):
    return [m["text"] for m in store.messages(cid) if m["role"] == "agent"]


def assert_silenced(world, cid, sent):
    world.agent.tick(force=True)
    world.agent.tick(force=True)
    assert len(agent_msgs(world.store, cid)) == sent
    conv = world.store.get(cid)
    assert conv["opted_out"] == 1 and conv["state"] == "OPTED_OUT" and not conv["pending"]
    assert conv["reminder_due_at"] is None and conv["handoff_due_at"] is None


@pytest.mark.parametrize(
    "text",
    [
        "STOP",
        "unsubscribe",
        "please stop",
        "Stop please",
        "stop messaging me",
        "मैसेज बंद करो",
        "take me off your list",
        "no more messages please",
        "quit texting me",
        "aur message mat karo",
        "bas karo, aage se message mat karna",
        "மெசேஜ் பண்ணாதீங்க",
        "do not text me again",
    ],
)
def test_recognised_opt_out_phrases(world, text):
    cid, _ = world.start(1)
    out = world.say(cid, text)[0]
    assert len(out) == 1
    assert_silenced(world, cid, 2)


def test_stop_mid_conversation_with_pending_confirmation_and_reminder(world):
    cid, _ = world.start(1)
    world.say(cid, "kal subah")
    assert world.store.get(cid)["pending"] and world.store.get(cid)["reminder_due_at"]
    world.say(cid, "STOP")
    assert world.say(cid, "haan")[0] == []  # the old confirmation is gone
    assert not [w for w in world.fake.write_log if w["action"] == "reattempt"]
    assert_silenced(world, cid, 3)


def test_duplicate_stop_gets_one_acknowledgement_and_one_tms_write(world):
    cid, _ = world.start(1)
    first, second, third = world.say(cid, "STOP", "STOP", "unsubscribe")
    assert len(first) == 1 and second == [] and third == []
    assert len([w for w in world.fake.write_log if w["action"] == "opt-out"]) == 1
    assert_silenced(world, cid, 2)


def test_stop_holds_when_tms_is_down_and_syncs_later(world):
    cid, _ = world.start(1)
    down = FakeTMS([ndr(1)], fail_rate=1.0)
    world.tools._clients.clear()
    world.tools._factory = world.make_tools(down)._factory
    assert len(world.say(cid, "STOP")[0]) == 1
    assert world.store.get(cid)["opted_out"] == 1 and not world.fake.ship["DLVT0001"]["opted_out"]
    assert_silenced(world, cid, 2)
    world.tools._clients.clear()
    world.tools._factory = world.make_tools(world.fake)._factory
    assert world.agent.tick(force=True)["opt_out_synced"] == 1
    assert world.fake.ship["DLVT0001"]["opted_out"] and world.agent.tick(force=True)["opt_out_synced"] == 0


def test_stop_is_effective_while_another_request_holds_the_conversation(world):
    cid, _ = world.start(1)
    holding, release = threading.Event(), threading.Event()

    def slow_request():
        with world.agent._lock(cid):
            holding.set()
            release.wait(5)

    t1 = threading.Thread(target=slow_request)
    t1.start()
    holding.wait(5)
    t2 = threading.Thread(target=world.agent.handle, args=(cid, "STOP"))
    t2.start()
    for _ in range(200):
        if world.store.get(cid)["opted_out"]:
            break
        threading.Event().wait(0.01)
    try:
        assert world.store.get(cid)["opted_out"] == 1, "suppression must not wait for the lock"
        with pytest.raises(ToolRejected):
            world.tools.call("send_message", cid, text="late automated message")
    finally:
        release.set()
        t1.join()
        t2.join()
    assert_silenced(world, cid, 2)


def test_stop_between_reminder_selection_and_send_blocks_the_reminder(world):
    cid, _ = world.start(1)
    original = world.agent._tx

    def stop_then_render(conv, key, **kw):
        if key == "reminder":  # the scheduler has already picked this conversation up
            world.store.opt_out(world.store.get(cid))
        return original(conv, key, **kw)

    world.agent._tx = stop_then_render
    assert world.agent.tick(force=True)["reminders"] == 0
    assert len(agent_msgs(world.store, cid)) == 1


def test_concurrent_scheduler_and_stop_never_sends_after_the_acknowledgement(world):
    for _ in range(5):
        world.store.x("DELETE FROM suppressions")
        world.fake.ship["DLVT0001"]["opted_out"] = False
        cid, _ = world.start(1)
        gate = threading.Barrier(3)

        def go(fn):
            gate.wait()
            fn()

        ts = [threading.Thread(target=go, args=(f,)) for f in (lambda: world.agent.tick(force=True), lambda: world.agent.tick(force=True), lambda: world.agent.handle(cid, "STOP"))]
        [t.start() for t in ts]
        [t.join() for t in ts]
        msgs = agent_msgs(world.store, cid)
        acks = [i for i, m in enumerate(msgs) if "won't" in m.lower() or "no more" in m.lower() or "opted out" in m.lower() or "unsubscri" in m.lower()]
        assert len(msgs) <= 3 and (not acks or acks[-1] == len(msgs) - 1)


def test_later_starts_and_takeover_are_suppressed_even_if_the_tms_never_learned(tmp_path):
    fake = FakeTMS([ndr(1), ndr(2)])  # both shipments belong to the same phone number
    c = build_client(tmp_path, fake=fake)
    start = lambda awb: c.post("/api/eval/conversations", json={"awb": awb, "tms_api_key": "k"}).json()
    cid = start("DLVT0001")["conversation_id"]
    c.post(f"/api/eval/conversations/{cid}/messages", json={"text": "STOP"})
    fake.ship["DLVT0001"]["opted_out"] = False  # as if the sync had never landed
    assert start("DLVT0001")["messages"] == []
    assert start("DLVT0002")["messages"] == []  # the customer, not just the shipment, opted out
    assert c.post(f"/api/ops/conversations/{cid}/takeover", headers={"x-ops-token": "adm"}).status_code == 409
    assert c.post(f"/api/ops/conversations/{cid}/send", json={"text": "hi"}, headers={"x-ops-token": "adm"}).status_code == 409
