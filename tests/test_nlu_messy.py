"""Messy, code-mixed and contradictory messages, and address edge cases."""
import datetime as dt

import httpx
import pytest

from app import nlu as N
from app.tools import ToolUnavailable

TODAY = dt.date(2026, 12, 23)


def read(text, **kw):
    return N.classify(text, today=TODAY, **kw)


@pytest.mark.parametrize("text", ["please don't cancel, I want it. tomorrow morning", "cancel mat karo, kal subah aa jao",
                                  "कैंसिल मत करो, कल सुबह आइए", "cancel pannadhinga, naalaikku kaalai vaanga", "do not return it"])
def test_negated_refusal_is_not_a_refusal(text):
    assert not read(text).names & {"REFUSAL", "NOT_ORDERED", "REJECTION"}


@pytest.mark.parametrize("text,offset,slot", [("not tomorrow, day after tomorrow evening", 2, "evening"),
                                              ("kal nahi parso shaam ko", 2, "evening"), ("aaj nahi kal subah", 1, "morning"),
                                              ("not in the evening, tomorrow morning", 1, "morning"),
                                              ("naalaikku kaalai vaanga", 1, "morning"), ("naalai maalai", 1, "evening")])
def test_day_and_slot_in_code_mixed_messages(text, offset, slot):
    ents = read(text).entities
    assert (ents.get("date_offset"), ents.get("slot")) == (offset, slot)


@pytest.mark.parametrize("text", ["ok maybe", "haan shayad", "yes but not sure", "ஆம் தெரியவில்லை"])
def test_hesitation_is_not_consent(text):
    assert "CONFIRMATION" not in read(text, state="AWAITING_CONFIRMATION").names


@pytest.mark.parametrize("text", ["please stop the delivery at the gate", "stop by tomorrow evening", "bus stop ke paas", "don't stop trying",
                                  "the lift stops at floor 3", "don't message me before 10, I sleep late", "call mat karo abhi, shaam ko aana",
                                  "send me a message when you are near"])
def test_stop_inside_a_sentence_is_not_an_opt_out(text):
    assert not N.is_stop(text)


def test_address_prefix_is_stripped():
    for text in ("Address is Flat 4A, Rose Heights", "my new address is Flat 4A, Rose Heights", "mera pata hai Flat 4A, Rose Heights"):
        assert N.parse_address(text)["line1"] == "Flat 4A, Rose Heights"


def test_two_pincodes_are_never_resolved_by_guessing(world):
    cid, _ = world.start(2)
    world.say(cid, "Flat 4A, Rose Heights, near SBI ATM, pincode 411001 or 411045")
    assert not world.store.get(cid)["pending"] and not world.fake.write_log


def test_pincode_from_another_city_is_flagged_before_confirmation(world):
    cid, _ = world.start(2)  # NDR city is Pune
    reply = world.say(cid, "Flat 4A, Rose Heights, near SBI ATM, pincode 560038")[0][0]
    assert "Pune" in reply and "?" in reply and not world.fake.write_log


@pytest.mark.parametrize("answer", [httpx.Response(500, json={}), httpx.Response(200, json={"valid": True})])
def test_unknown_serviceability_is_escalated_not_invented(world, answer):
    cid, _ = world.start(2)
    original = world.fake._route
    world.fake._route = lambda m, p, *a: answer if p.startswith("/v1/pincodes") else original(m, p, *a)
    reply = world.say(cid, "Flat 4A, Rose Heights, near SBI ATM, pincode 411001")[0][-1]
    assert "couldn't check" in reply and world.store.get(cid)["state"] == "ESCALATED" and not world.fake.write_log


def test_guarantee_request_is_declined_and_the_flow_continues(world):
    cid, _ = world.start(1)
    reply = world.say(cid, "can you guarantee the exact time?")[0][0]
    assert "can't promise" in reply
    world.say(cid, "tomorrow morning", "yes")
    assert world.fake.ship["DLVT0001"]["status"] == "REATTEMPT_SCHEDULED"
