"""Regression tests for failure paths where a wrong assumption would mean a wrong write or a wrong contact."""

import httpx
import pytest

from app.fake_tms import FakeTMS
from app.ingest import EventProcessor
from app.llm import LLMNLU
from app import nlu as N
from app.tms import RateLimiter, TMSAmbiguousWrite, TMSClient, TMSError, TMSUnavailable
from conftest import ndr


def client(handler, retries=2):
    return TMSClient(
        "k",
        "http://f",
        transport=httpx.MockTransport(handler),
        sleep=lambda x: None,
        limiter=RateLimiter(max_calls=10**9, sleep=lambda x: None, clock=iter(range(0, 10**7, 100)).__next__),
        max_retries=retries,
    )


@pytest.mark.parametrize("response", [httpx.Response(200, text="<html>"), httpx.Response(200, json={}), httpx.Response(200, json=[])])
def test_unreadable_success_body_is_not_treated_as_a_shipment(response):
    with pytest.raises(TMSUnavailable):
        client(lambda r: response).get_shipment("A1")


def test_endless_429_is_unavailability_on_read_and_unknown_on_write():
    tms = client(lambda r: httpx.Response(429, headers={"Retry-After": "0"}))
    with pytest.raises(TMSUnavailable):
        tms.get_shipment("A1")
    with pytest.raises(TMSAmbiguousWrite):
        tms.switch_prepaid("A1", "i1")


def test_4xx_after_a_lost_write_response_is_ambiguous_but_a_plain_4xx_is_definitive():
    calls = []

    def lost_then_conflict(r):
        calls.append(1)
        if len(calls) == 1:
            raise httpx.ReadTimeout("lost")
        return httpx.Response(409, json={"error": {"code": "CONFLICT", "message": "already"}})

    with pytest.raises(TMSAmbiguousWrite):
        client(lost_then_conflict).switch_prepaid("A1", "i1")
    with pytest.raises(TMSError):
        client(lambda r: httpx.Response(409, json={"error": {"code": "CONFLICT"}})).switch_prepaid("A1", "i2")


def test_opt_out_held_only_by_the_tms_blocks_a_confirmed_write(world):
    cid, _ = world.start(1)
    world.say(cid, "kal subah")
    world.fake.ship["DLVT0001"]["opted_out"] = True
    world.say(cid, "haan")
    assert not world.fake.write_log


def test_new_ndr_does_not_restart_contact_under_a_human(world):
    proc = EventProcessor(world.store, world.agent, world.tools, world.settings)
    cid, _ = world.agent.start("DLVT0001", "key-1", source="webhook", dedupe=True)
    world.agent.ops_takeover(cid, "asha")
    world.fake.ndrs["DLVT0001"] = {**ndr(1), "ndr_id": "NDR-NEW", "attempt_no": 2}
    again, said = world.agent.start("DLVT0001", "key-1", source="webhook", dedupe=True)
    assert again == cid and said == [] and world.store.get(cid)["human_owner"] == "asha"
    assert [e["reason"] for e in world.store.escalations(cid)].count("new_ndr_while_case_open") == 1
    assert proc.store.one("SELECT COUNT(*) AS n FROM conversations")["n"] == 1


@pytest.mark.parametrize("via", ["message", "scheduler"])
def test_a_crash_mid_write_is_handed_to_the_desk_not_re_executed(world, via):
    cid, _ = world.start(1)
    world.say(cid, "kal subah")
    world.store.update(cid, state="EXECUTING_ACTION")
    if via == "message":
        world.say(cid, "haan")
    else:
        assert world.agent.tick(force=True)["interrupted"] == 1
    conv = world.store.get(cid)
    assert conv["state"] == "ESCALATED" and not world.fake.write_log
    assert world.store.escalations(cid)[0]["reason"] == "action_interrupted"


def test_closing_a_case_keeps_an_unknown_write_in_the_urgent_queue(world):
    from app.opsview import conversation_list

    cid, _ = world.start(1)
    run = world.store.create_tool_run(cid, "DLVT0001", "schedule_reattempt", "k#0", "i", {})
    world.store.finish_tool_run(run["id"], "unknown")
    world.agent.ops_close(cid, "asha")
    assert "tms_outcome_unknown" in conversation_list(world.store, urgent=True)[0]["priority_reasons"]


@pytest.mark.parametrize("consent", ["CONFIRMATION", "ACKNOWLEDGEMENT"])
def test_a_model_can_never_supply_consent(consent):
    base = N.NLU(text="hmm kal", language="hinglish", lang_conf=0.9, intents=[("UNRELATED_QUERY", 0.4)], entities={"date_offset": 1})
    out = LLMNLU._parse('{"intents":[{"intent":"%s","confidence":0.99}]}' % consent, base)
    assert out is None or not out.has(consent)


def test_one_malformed_record_does_not_abort_a_poll(world):
    world.fake = FakeTMS([ndr(1), ndr(2)])
    original = world.fake._route

    def route(method, path, params, body, idem):
        if path == "/v1/ndr" and "awb" not in params:
            return httpx.Response(200, json={"data": [{"ndr_id": "x"}, "junk", ndr(1)], "next_page": None})
        return original(method, path, params, body, idem)

    world.fake._route = route
    world.tools = world.make_tools()
    world.agent.tools = world.tools
    res = EventProcessor(world.store, world.agent, world.tools, world.settings).poll("key-1", 10)
    assert res["started"] == 1 and res["invalid"] == 2


def test_a_change_to_another_field_during_a_write_is_reported(world):
    cid, _ = world.start(1)
    original = world.fake._apply

    def apply(s, awb, action, body):
        s["address"] = {**s["address"], "line1": "changed elsewhere"}
        return original(s, awb, action, body)

    world.fake._apply = apply
    world.say(cid, "kal subah", "haan")
    assert "concurrent_tms_change" in [e["reason"] for e in world.store.escalations(cid)]
