import datetime as dt

from app import nlu as N

TODAY = dt.date(2026, 12, 23)


def c(text, **kw):
    return N.classify(text, today=TODAY, **kw)


def test_address_chatter_is_not_part_of_line1():
    n = c("my flat number was missing, it's 4B Rosewood Heights, opposite the petrol pump, 560001", reason="ADDRESS_ISSUE")
    assert n.entities["line1"] == "4B Rosewood Heights" and n.entities["landmark"] == "the petrol pump" and n.entities["pincode"] == "560001"


def test_soft_refusal_phrasings():
    for t in ("I don't think I want this anymore honestly", "no longer need it", "मुझे अब नहीं चाहिए"):
        assert c(t).has("REFUSAL"), t


def test_stop_only_when_it_is_an_opt_out_not_an_idiom():
    assert c("STOP").has("STOP") and c("stop messaging me").has("STOP")
    assert not c("You people are useless idiots, stop wasting my time").has("STOP")
    assert c("You people are useless idiots, stop wasting my time").has("ABUSIVE_MESSAGE")


def test_language_detection_and_switching_signals():
    assert c("Haan sahi hai").language == "hinglish" and c("Yes, correct").language == "en"
    assert c("ஆம், சரி").language == "ta" and c("हाँ, सही है").language == "hi"
    assert c("ok", prev_lang="hi").language == "hi"  # no signal: keep the previous language


def test_day_slot_extraction():
    n = c("parso subah theek hai")
    assert n.entities["date_offset"] == 2 and n.entities["slot"] == "morning"
    n = c("நாளை மறுநாள் மாலை வாருங்கள்")
    assert n.entities["date_offset"] == 2 and n.entities["slot"] == "evening"
    assert c("Deliver on Saturday afternoon").entities["date_iso"] == "2026-12-26"
    assert c("aaj match kaun jeeta?").has("UNRELATED_QUERY") and not c("aaj match kaun jeeta?").has("RESCHEDULE_REQUEST")


def test_five_digit_pincode_is_flagged_not_accepted():
    n = c("Address galat hai. Flat 302, Shanti Apartments, SBI ATM ke paas, pincode 41102", reason="ADDRESS_ISSUE")
    assert "pincode" not in n.entities and n.entities["pincode_bad_format"] == "41102"
