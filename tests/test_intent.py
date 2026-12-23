"""Refusal and confirmation: the two readings that can lead to an irreversible write."""

import datetime as dt

import pytest

from app import nlu as N
from app.tools import ToolRejected

TODAY = dt.date(2026, 12, 23)


def names(text):
    return N.classify(text, today=TODAY, state="AWAITING_CONFIRMATION").names


@pytest.mark.parametrize(
    "text",
    [
        "I don't want this parcel.",
        "I don't need it anymore.",
        "Please cancel it.",
        "I refuse to accept it.",
        "Don't send it again.",
        "I have changed my mind.",
        "I no longer want the order.",
        "No, I don't want the parcel at all.",
        "मुझे पार्सल नहीं चाहिए।",
        "अब इसकी जरूरत नहीं है।",
        "इसे वापस भेज दीजिए।",
        "मुझे यह ऑर्डर नहीं चाहिए।",
        "Mujhe parcel nahi chahiye.",
        "Ab order nahi lena.",
        "Isko wapas bhej do.",
        "Maine order cancel kar diya hai.",
        "Mujhe ab delivery nahi chahiye.",
        "எனக்கு இந்த பார்சல் வேண்டாம்.",
        "இந்த ஆர்டர் வேண்டாம்.",
        "இதை திருப்பி அனுப்புங்கள்.",
    ],
)
def test_refusals(text):
    assert "REFUSAL" in names(text) and "STOP" not in names(text) and "CONFIRMATION" not in names(text)


@pytest.mark.parametrize(
    "text",
    [
        "I don't want delivery today; deliver tomorrow.",
        "I don't want to cancel the order.",
        "I don't want to pay online; I will pay cash.",
        "No, not tomorrow. Deliver on Friday.",
        "आज नहीं चाहिए, कल भेजिए",
        "aaj nahi chahiye, kal bhejo",
        "இன்று வேண்டாம், நாளை வாருங்கள்",
        "UPI se nahi, cash dunga",
    ],
)
def test_negative_words_that_are_not_refusals(text):
    assert not names(text) & {"REFUSAL", "NOT_ORDERED", "UNCLEAR_REFUSAL", "SWITCH_TO_PREPAID"}


@pytest.mark.parametrize("text", ["I don't want it if it arrives damaged.", "cancel it, come tomorrow morning", "I don't need it now"])
def test_conditional_or_contradicting_refusals_are_unclear(text):
    assert "UNCLEAR_REFUSAL" in names(text) and "REFUSAL" not in names(text)


@pytest.mark.parametrize("text", ["Yes.", "Confirm.", "go ahead", "haan", "Haan, kal bhej do.", "हाँ, कल भेज दीजिए।", "ஆமாம்", "சரி, நாளை அனுப்புங்கள்."])
def test_explicit_confirmations(text):
    assert "CONFIRMATION" in names(text)


@pytest.mark.parametrize(
    "text",
    [
        "Okay.",
        "Fine.",
        "Hmm.",
        "Maybe.",
        "Dekhte hain.",
        "சரி.",
        "ठीक है",
        "is that correct",
        "yes but wait",
        "why do you need me to confirm",
        "please confirm the charges first",
        "हाँ लेकिन रुकिए",
        "haan? nahi",
        "No.",
        "Not tomorrow.",
        "Nahi, abhi nahi.",
        "नहीं, अभी नहीं।",
        "வேண்டாம்.",
        "yes but not now",
    ],
)
def test_not_consent(text):
    assert "CONFIRMATION" not in names(text) and "REFUSAL" not in names(text)


def proposed(world, i=1, *turns):
    cid, _ = world.start(i)
    world.say(cid, *(turns or ("tomorrow morning",)))
    return cid


@pytest.mark.parametrize("reply", ["okay", "fine", "hmm", "maybe", "dekhte hain", "சரி", "is that correct", "yes but wait"])
def test_an_ambiguous_reply_never_writes_and_asks_again(world, reply):
    cid = proposed(world)
    said = world.say(cid, reply)[0]
    conv = world.store.get(cid)
    assert not world.fake.write_log and said and conv["state"] == "AWAITING_CONFIRMATION" and conv["pending"]["action"] == "reattempt"
    world.say(cid, "yes")
    assert [w["action"] for w in world.fake.write_log] == ["reattempt"]


def test_a_no_drops_the_proposal(world):
    cid = proposed(world)
    world.say(cid, "yes but not now")
    world.say(cid, "yes")
    assert not world.fake.write_log


def test_a_changed_date_voids_the_earlier_proposal(world):
    cid = proposed(world)
    said = world.say(cid, "yes, but make it the evening")[0]
    assert not world.fake.write_log and "evening" in said[-1]
    world.say(cid, "yes")
    assert [w["body"]["slot"] for w in world.fake.write_log] == ["evening"]


def test_an_acknowledgement_that_restates_the_proposal_confirms_exactly_it(world):
    cid = proposed(world)
    world.say(cid, "Okay, deliver tomorrow.")
    assert [w["body"]["slot"] for w in world.fake.write_log] == ["morning"]


def test_a_changed_address_needs_a_new_yes(world):
    cid = proposed(world, 2, "Flat 4A, Rose Heights, near SBI ATM, pincode 411001")
    world.say(cid, "haan, but it is Flat 9B, Rose Heights, near SBI ATM, pincode 411001")
    assert not world.fake.write_log
    world.say(cid, "yes")
    assert "9B" in world.fake.ship["DLVT0002"]["address"]["line1"] and len(world.fake.write_log) == 1


def test_refusal_replaces_a_pending_reschedule_and_still_needs_a_yes(world):
    cid = proposed(world)
    world.say(cid, "मुझे यह ऑर्डर नहीं चाहिए")
    assert not world.fake.write_log and world.store.get(cid)["pending"]["action"] == "rto"
    world.say(cid, "हाँ")
    assert [w["action"] for w in world.fake.write_log] == ["rto"]


def test_a_clear_refusal_is_not_argued_with_forever(world):
    cid = proposed(world, 1, "I don't want it")
    for _ in range(3):
        world.say(cid, "I don't want it")
    assert not world.fake.write_log and world.store.get(cid)["state"] == "ESCALATED"


def test_cash_instead_of_online_drops_the_prepaid_proposal(world):
    cid = proposed(world, 3, "I will pay online")
    world.say(cid, "actually I don't want to pay online, cash dunga")
    world.say(cid, "yes")
    assert not world.fake.write_log


def test_conditional_refusal_asks_and_writes_nothing(world):
    cid = proposed(world)
    said = world.say(cid, "I don't want it if it arrives damaged")[0]
    world.say(cid, "yes")
    assert "Do you still want this order" in said[-1] and not world.fake.write_log


def test_yes_after_a_takeover_cannot_execute_the_old_proposal(world):
    cid = proposed(world)
    world.agent.ops_takeover(cid, "op")
    world.agent.ops_send(cid, "op", "Is someone at home on weekdays?")
    world.agent.ops_resume(cid, "op")
    world.say(cid, "yes")
    assert not world.fake.write_log


def test_the_desk_cannot_retry_something_the_customer_never_confirmed(world):
    cid = proposed(world)
    with pytest.raises(ToolRejected):
        world.agent.ops_retry_pending(cid, "op")
    assert not world.fake.write_log


def test_a_model_cannot_supply_consent():
    from app.llm import LLMNLU

    base = N.classify("okay", today=TODAY)
    out = LLMNLU._parse('{"intents":[{"intent":"CONFIRMATION","confidence":0.99}]}', base)
    assert not out.has("CONFIRMATION")
