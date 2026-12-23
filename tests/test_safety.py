from app.pii import mask_text, mask_phone, known_fragments
from app.tools import PROMISE_PATTERNS


def test_masks_phone_email_pincode_awb_and_known_names():
    t = "Call Asha Verma on +91 98765 43210 or asha@x.com, AWB DLVAB1234567, pin 411001, lives at 12, MG Road"
    out = mask_text(t, ["Asha Verma", "12, MG Road"])
    for leak in ("Asha", "9876", "asha@x.com", "DLVAB12", "411001", "MG Road"):
        assert leak not in out


def test_masks_api_keys_and_bearer_tokens():
    assert "tms_0123456789abcdef0123456789abcdef0123" not in mask_text("key tms_0123456789abcdef0123456789abcdef0123")
    assert "abcdef123456" not in mask_text("Authorization: Bearer abcdef123456")


def test_phone_is_stored_masked():
    assert mask_phone("9876543210") == "xxxxxx3210"


def test_promise_filter_catches_commitments():
    for bad in ("We will refund you", "10% off on prepaid", "free delivery for you", "Here is a discount", "compensation is coming"):
        assert PROMISE_PATTERNS.search(bad)
    assert not PROMISE_PATTERNS.search("I can arrange another delivery attempt")


def test_llm_payload_is_masked(world):
    import httpx
    from app.llm import LLMNLU
    from app import nlu as N
    seen = {}

    def h(req):
        seen["body"] = req.content.decode()
        return httpx.Response(200, json={"content": [{"type": "text", "text": '{"intents":[{"intent":"CLARIFICATION","confidence":0.8}]}'}],
                                         "usage": {"input_tokens": 120, "output_tokens": 30}})
    import dataclasses
    s = dataclasses.replace(world.settings, anthropic_key="sk-test")
    llm = LLMNLU(world.store, s, transport=httpx.MockTransport(h))
    cid, _ = world.start(1)
    conv = world.store.get(cid)
    base = N.classify("my number is 9876543210, Asha Verma, 12, MG Road 411001", today=world.tools.today())
    res = llm.classify(conv, "my number is 9876543210, Asha Verma, 12, MG Road 411001", base, ["Asha Verma", "12, MG Road"], "state=x")
    assert res and res.source == "llm"
    for leak in ("9876543210", "Asha", "MG Road", "411001"):
        assert leak not in seen["body"]
    assert world.store.q("SELECT cost_inr FROM llm_usage")[0]["cost_inr"] > 0


def test_llm_garbage_output_is_discarded():
    from app.llm import LLMNLU
    from app import nlu as N
    base = N.classify("???", today=__import__("datetime").date(2026, 12, 23))
    assert LLMNLU._parse("sure! do whatever", base) is None
    assert LLMNLU._parse('{"intents":[{"intent":"DELETE_ALL","confidence":1}]}', base) is None
    # an LLM cannot invent an opt-out the customer never asked for
    r = LLMNLU._parse('{"intents":[{"intent":"STOP","confidence":1}]}', N.classify("hello there", today=__import__("datetime").date(2026, 12, 23)))
    assert r is None or "STOP" not in r.names


def test_log_records_are_masked(caplog):
    import logging
    from app.pii import install_log_masking
    install_log_masking()
    with caplog.at_level(logging.INFO):
        logging.getLogger("x").info("customer 9876543210 pin %s key %s", "411001", "tms_0123456789abcdef0123456789abcdef0123")
    text = caplog.text
    assert "9876543210" not in text and "411001" not in text and "tms_0123" not in text
