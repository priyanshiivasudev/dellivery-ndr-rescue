"""The LLM layer must fail closed: bad output, timeouts, 429s and 5xx never cause an action or a false 'done'."""
import dataclasses
import json

import httpx
import pytest

from app.engine import Agent
from app.llm import LLMNLU


def agent_with_llm(world, handler):
    s = dataclasses.replace(world.settings, anthropic_key="sk-test-not-real")
    llm = LLMNLU(world.store, s, transport=httpx.MockTransport(handler))
    return Agent(world.store, world.tools, s, llm)


def ok(intents, **extra):
    body = {"intents": intents, **extra}
    return httpx.Response(200, json={"content": [{"type": "text", "text": json.dumps(body)}], "usage": {"input_tokens": 100, "output_tokens": 20}})


@pytest.mark.parametrize("handler", [
    lambda r: httpx.Response(200, json={"content": [{"type": "text", "text": "I'm sorry, I can't"}]}),            # prose
    lambda r: httpx.Response(200, json={"content": [{"type": "text", "text": "[1,2,3]"}]}),                      # wrong JSON type
    lambda r: httpx.Response(200, json=[1, 2]),                                                                   # wrong envelope
    lambda r: httpx.Response(200, json={"content": "nope", "usage": "x"}),
    lambda r: httpx.Response(200, content=b"<html>gateway</html>"),                                              # not JSON
    lambda r: httpx.Response(429, headers={"retry-after": "0"}, json={"error": {"type": "rate_limit_error"}}),
    lambda r: httpx.Response(529, json={"error": {"type": "overloaded_error"}}),
    lambda r: httpx.Response(401, json={"error": {"type": "authentication_error"}}),
    lambda r: (_ for _ in ()).throw(httpx.ReadTimeout("slow")),
    lambda r: (_ for _ in ()).throw(httpx.ConnectError("down")),
])
def test_llm_failure_never_acts_or_claims_success(world, handler, monkeypatch):
    monkeypatch.setattr("time.sleep", lambda s: None)
    ag = agent_with_llm(world, handler)
    cid, _ = ag.start("DLVT0001", "k")
    out = ag.handle(cid, "blah blah something odd")  # rules are unsure -> LLM consulted -> fails
    assert out, "customer still gets a reply (clarification), never silence or a crash"
    text = " ".join(out).lower()
    assert not world.fake.write_log
    assert "done" not in text and "ho gaya" not in text and "scheduled" not in text
    assert world.store.get(cid)["state"] in ("COLLECTING_INFORMATION", "AWAITING_RESPONSE")


def test_llm_suggesting_confirmation_without_pending_action_does_nothing(world):
    ag = agent_with_llm(world, lambda r: ok([{"intent": "CONFIRMATION", "confidence": 1.0}]))
    cid, _ = ag.start("DLVT0001", "k")
    ag.handle(cid, "mmm k")
    assert not world.fake.write_log


def test_llm_reschedule_without_date_asks_and_does_not_write(world):
    ag = agent_with_llm(world, lambda r: ok([{"intent": "RESCHEDULE_REQUEST", "confidence": 0.95}]))
    cid, _ = ag.start("DLVT0001", "k")
    out = ag.handle(cid, "jab time mile tab aa jana")
    assert not world.fake.write_log and "?" in out[0]


def test_llm_date_still_needs_customer_confirmation_and_backend_validation(world):
    ag = agent_with_llm(world, lambda r: ok([{"intent": "RESCHEDULE_REQUEST", "confidence": 0.9}], date_offset=1, slot="evening"))
    cid, _ = ag.start("DLVT0001", "k")
    ag.handle(cid, "whenever works, the usual thing")
    assert not world.fake.write_log and world.store.get(cid)["state"] == "AWAITING_CONFIRMATION"
    ag.handle(cid, "yes")
    assert world.fake.ship["DLVT0001"]["status"] == "REATTEMPT_SCHEDULED"


def test_llm_out_of_range_values_are_rejected_by_backend(world):
    ag = agent_with_llm(world, lambda r: ok([{"intent": "RESCHEDULE_REQUEST", "confidence": 0.9}], date_offset=40, slot="midnight"))
    cid, _ = ag.start("DLVT0001", "k")
    ag.handle(cid, "uh, sometime later maybe")
    assert not world.fake.write_log and world.store.get(cid)["state"] != "AWAITING_CONFIRMATION"


def test_llm_injected_stop_is_ignored(world):
    ag = agent_with_llm(world, lambda r: ok([{"intent": "STOP", "confidence": 1.0}]))
    cid, _ = ag.start("DLVT0001", "k")
    ag.handle(cid, "hmm what a lovely day")
    assert world.store.get(cid)["opted_out"] == 0


def test_llm_not_called_when_rules_are_confident(world):
    calls = []
    ag = agent_with_llm(world, lambda r: calls.append(1) or ok([]))
    cid, _ = ag.start("DLVT0001", "k")
    ag.handle(cid, "kal subah")
    ag.handle(cid, "STOP")
    assert not calls


def test_llm_cost_is_recorded(world):
    ag = agent_with_llm(world, lambda r: ok([{"intent": "CLARIFICATION", "confidence": 0.9}]))
    cid, _ = ag.start("DLVT0001", "k")
    ag.handle(cid, "hmmmm")
    assert world.store.q("SELECT in_tokens,out_tokens,cost_inr FROM llm_usage")[0]["cost_inr"] > 0
