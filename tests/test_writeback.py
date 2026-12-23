"""TMS write-back under repeats, outside changes, lost responses, and concurrency."""

import datetime as dt
import threading

import httpx
import pytest

from app.db import Busy


def day(world, n):
    return (world.tools.today() + dt.timedelta(days=n)).isoformat()


def next_attempt(world):
    return world.fake.ship["DLVT0001"]["next_attempt"]


def test_going_back_to_an_earlier_slot_really_writes_it(world):
    cid, _ = world.start(1)
    world.say(cid, "tomorrow morning", "yes")
    world.say(cid, "actually make it tomorrow evening", "yes")
    world.say(cid, "no, tomorrow morning", "yes")
    assert next_attempt(world) == {"date": day(world, 1), "slot": "morning"}
    assert len(world.fake.events("DLVT0001", "REATTEMPT_SCHEDULED")) == 3
    assert len({r["idem_key"] for r in world.store.tool_runs(cid)}) == 3


def test_going_back_to_an_earlier_address_really_writes_it(world):
    cid, _ = world.start(2)
    for flat in ("4A", "7C", "4A"):
        world.say(cid, f"Address is Flat {flat}, Rose Heights, near SBI ATM, pincode 411001", "yes")
    assert world.fake.ship["DLVT0002"]["address"]["line1"].startswith("Flat 4A")
    assert len(world.fake.events("DLVT0002", "ADDRESS_UPDATED")) == 3


def test_outside_change_is_not_overwritten_and_can_be_retried_by_the_desk(world):
    cid, _ = world.start(1)
    world.say(cid, "tomorrow morning")
    world.fake.ship["DLVT0001"].update(status="REATTEMPT_SCHEDULED", next_attempt={"date": day(world, 2), "slot": "evening"})
    out = world.say(cid, "yes")[0]
    assert not world.fake.write_log and next_attempt(world)["slot"] == "evening" and out
    conv = world.store.get(cid)
    assert conv["state"] == "ESCALATED" and conv["pending"]["action"] == "reattempt"
    assert any("EXTERNAL_CHANGE" in (r["error"] or "") for r in world.store.tool_runs(cid))
    from app.opsview import metrics

    assert metrics(world.store)["recovery_actions_attempted"] == 0  # the guard stopped it before anything was sent
    world.agent.ops_retry_pending(cid, "meena")  # the operator has seen the TMS and decides to apply it
    assert next_attempt(world) == {"date": day(world, 1), "slot": "morning"}


def test_delivered_shipment_is_never_written(world):
    cid, _ = world.start(1)
    world.say(cid, "tomorrow morning")
    world.fake.ship["DLVT0001"]["status"] = "DELIVERED"
    world.say(cid, "yes")
    assert not world.fake.write_log and world.store.get(cid)["state"] == "ESCALATED"


def test_read_back_failure_after_a_sent_write_is_recorded_as_unknown(world):
    cid, _ = world.start(1)
    world.say(cid, "tomorrow morning")
    original, state = world.fake._route, {"written": False}

    def route(method, path, params, body, idem):
        if method == "POST":
            original(method, path, params, body, idem)  # applied, response lost
            state["written"] = True
            return httpx.Response(500, json={})
        if state["written"]:
            return httpx.Response(500, json={})
        return original(method, path, params, body, idem)

    world.fake._route = route
    out = world.say(cid, "yes")[0]
    run = world.store.tool_runs(cid)[-1]
    assert run["status"] == "unknown" and out and world.store.get(cid)["state"] == "ESCALATED"
    world.fake._route = original
    world.agent.ops_resume(cid, "meena")  # reads first, sees it landed, writes nothing more
    assert world.store.get(cid)["state"] == "RESOLVED"
    assert len(world.fake.events("DLVT0001", "REATTEMPT_SCHEDULED")) == 1


def test_concurrent_confirmations_write_once(world):
    cid, _ = world.start(1)
    world.say(cid, "tomorrow morning")
    gate = threading.Barrier(6)

    def confirm():
        gate.wait()
        world.agent.handle(cid, "yes")

    ts = [threading.Thread(target=confirm) for _ in range(6)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert len(world.fake.events("DLVT0001", "REATTEMPT_SCHEDULED")) == 1


def test_concurrent_schedulers_send_one_reminder(world):
    cid, _ = world.start(1)
    gate, results = threading.Barrier(5), []

    def tick():
        gate.wait()
        results.append(world.agent.tick(force=True)["reminders"])

    ts = [threading.Thread(target=tick) for _ in range(5)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert sum(results) == 1


def test_lease_excludes_another_process_and_expires_if_the_holder_dies(world):
    st = world.store
    assert st.lease_acquire("conv:x", "dead-worker", 30)
    with pytest.raises(Busy):
        with st.lease("conv:x", wait_s=0.05):
            pass
    st.x("UPDATE locks SET expires_at='2000-01-01T00:00:00.000+00:00'")
    with st.lease("conv:x", wait_s=0.05):
        assert not st.lease_acquire("conv:x", "other", 30)
    assert st.lease_acquire("conv:x", "other", 30)


def test_two_app_instances_on_one_database_do_not_double_act(world):
    """Separate Agent objects share no in-process locks, like two worker processes: only the database protects them."""
    from app.db import Store
    from app.engine import Agent

    store2 = Store(world.store.path)
    tools2 = world.make_tools()
    tools2.store = store2
    other = Agent(store2, tools2, world.settings)

    def race(fn_a, fn_b):
        gate = threading.Barrier(2)
        ts = [threading.Thread(target=lambda f=f: (gate.wait(), f())) for f in (fn_a, fn_b)]
        [t.start() for t in ts]
        [t.join() for t in ts]

    race(lambda: world.agent.start("DLVT0001", "k"), lambda: other.start("DLVT0001", "k"))
    convs = world.store.q("SELECT id FROM conversations")
    assert len(convs) == 1 and len(world.store.messages(convs[0]["id"])) == 1
    cid = convs[0]["id"]
    world.store.x("UPDATE conversations SET reminder_due_at='2000-01-01T00:00:00+00:00' WHERE id=?", (cid,))
    race(world.agent.tick, other.tick)  # not forced: forcing would also make the hand-off timer due
    assert len([e for e in world.store.timeline(cid=cid) if e["kind"] == "reminder_sent"]) == 1
    world.agent.handle(cid, "tomorrow morning")
    race(lambda: world.agent.handle(cid, "yes"), lambda: other.handle(cid, "yes"))
    assert len(world.fake.events("DLVT0001", "REATTEMPT_SCHEDULED")) == 1
