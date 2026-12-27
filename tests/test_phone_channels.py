"""WhatsApp, voice and geocoder behaviour against mock providers. Nothing here shows the real providers accept it."""

import base64
import dataclasses
import datetime as dt
import hashlib
import hmac
import json
from urllib.parse import parse_qs

import httpx
import pytest

from app.config import ConfigError, get_settings, validate_settings
from app.fake_tms import FakeTMS
from app.geocode import Geocoder
from app.pii import mask_text
from app.tools import IST
from app.voice import VoiceCaller
from app.whatsapp import WhatsAppChannel
from conftest import build_client, ndr

NUMBER = "9876543210"  # the fixture NDR's customer
WHATSAPP = dict(whatsapp_token="t", whatsapp_phone_id="p", whatsapp_app_secret="app-secret", whatsapp_verify_token="verify-me")
VOICE = dict(twilio_sid="AC1", twilio_token="tw-token", twilio_from="+15550000000", public_base_url="https://app.example")
ALLOW = dict(outreach_allowlist=frozenset({NUMBER}))


class Provider:
    def __init__(self, *responses):
        self.responses, self.requests = list(responses), []

    def handler(self, request):
        self.requests.append(request)
        nxt = self.responses.pop(0) if self.responses else httpx.Response(200, json={"messages": [{"id": f"wamid.{len(self.requests)}"}]})
        if isinstance(nxt, Exception):
            raise nxt
        return nxt

    @property
    def transport(self):
        return httpx.MockTransport(self.handler)


def app_with(tmp_path, source="console", templates=(), provider=None, **settings):
    c = build_client(tmp_path, fake=FakeTMS([ndr(1)]), **{**WHATSAPP, **ALLOW, **settings}, whatsapp_templates=templates)
    provider = provider or Provider()
    agent = c.app.state.agent
    agent.tools.channel = WhatsAppChannel(c.app.state.store, c.settings, provider.transport)
    cid, _ = agent.start("DLVT0001", "k", source=source)
    return c, cid, provider


def outbox(c):
    return c.app.state.store.q("SELECT purpose,status,attempts FROM outbox ORDER BY message_id")


def signed(c, payload, secret="app-secret"):
    body = json.dumps(payload).encode()
    return c.post("/api/webhooks/whatsapp", content=body, headers={"X-Hub-Signature-256": "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()})


def inbound(text, mid="wamid.in1", sender="91" + NUMBER):
    return {"entry": [{"changes": [{"value": {"messages": [{"id": mid, "from": sender, "type": "text", "text": {"body": text}}]}}]}]}


def test_opener_needs_an_approved_template_and_is_flagged_without_one(tmp_path):
    c, cid, provider = app_with(tmp_path)
    assert outbox(c) == [{"purpose": "opener", "status": "blocked_no_template", "attempts": 1}] and not provider.requests
    assert "message_not_delivered" in [e["reason"] for e in c.app.state.store.escalations(cid)]


def test_approved_template_then_free_text_inside_the_window(tmp_path):
    c, cid, provider = app_with(tmp_path, templates=("ndr_opener:en", "ndr_opener:hi"))
    first = json.loads(provider.requests[0].content)
    assert first["type"] == "template" and first["to"] == "91" + NUMBER and first["template"]["name"] == "ndr_opener"
    assert signed(c, inbound("kal subah")).status_code == 200
    assert json.loads(provider.requests[-1].content)["type"] == "text"
    count = len(provider.requests)
    signed(c, inbound("kal subah"))  # redelivered by the provider
    assert len(provider.requests) == count


def test_stop_over_whatsapp_sends_one_acknowledgement(tmp_path):
    c, cid, provider = app_with(tmp_path, templates=("ndr_opener:en", "ndr_opener:hi"))
    signed(c, inbound("STOP"))
    signed(c, inbound("STOP", mid="wamid.in2"))
    assert c.app.state.store.get(cid)["opted_out"] == 1
    assert [r["purpose"] for r in outbox(c)] == ["opener", "opt_out_ack"]


def test_bad_signature_and_verification(tmp_path):
    c, cid, _ = app_with(tmp_path)
    assert signed(c, inbound("STOP"), secret="wrong").status_code == 401 and not c.app.state.store.get(cid)["opted_out"]
    ok = c.get("/api/webhooks/whatsapp", params={"hub.mode": "subscribe", "hub.verify_token": "verify-me", "hub.challenge": "42"})
    assert ok.text == "42"
    assert c.get("/api/webhooks/whatsapp", params={"hub.mode": "subscribe", "hub.verify_token": "no", "hub.challenge": "42"}).status_code == 403


@pytest.mark.parametrize("failure,status", [(httpx.ReadTimeout("x"), "unknown"), (httpx.Response(500), "unknown"), (httpx.Response(400), "failed")])
def test_an_uncertain_or_refused_send_is_never_repeated(tmp_path, failure, status):
    c, cid, provider = app_with(tmp_path, templates=("ndr_opener:en", "ndr_opener:hi"), provider=Provider(failure))
    c.app.state.agent.tools.channel.flush()
    assert outbox(c)[0]["status"] == status and len(provider.requests) == 1


def test_a_send_that_never_left_is_retried_once_due_and_receipts_never_go_backwards(tmp_path):
    c, cid, provider = app_with(tmp_path, templates=("ndr_opener:en", "ndr_opener:hi"), provider=Provider(httpx.Response(429)))
    store, channel = c.app.state.store, c.app.state.agent.tools.channel
    assert outbox(c)[0]["status"] == "retry"
    store.x("UPDATE outbox SET next_at=''")
    assert channel.flush() == 1 and outbox(c)[0] == {"purpose": "opener", "status": "accepted", "attempts": 2}
    pid = store.one("SELECT provider_id FROM outbox")["provider_id"]
    channel.receipts([{"provider_message_id": pid, "status": "read"}, {"provider_message_id": pid, "status": "delivered"}])
    assert outbox(c)[0]["status"] == "read"


@pytest.mark.parametrize("source,allow", [("eval", ALLOW), ("console", dict(outreach_allowlist=frozenset()))])
def test_eval_chats_and_unlisted_numbers_are_never_contacted_or_stored(tmp_path, source, allow):
    c, cid, provider = app_with(tmp_path, source=source, **allow)
    assert not provider.requests and c.app.state.store.get(cid)["phone_enc"] is None and not outbox(c)


def voice_app(tmp_path, hour=11, provider=None, **settings):
    c = build_client(tmp_path, fake=FakeTMS([ndr(1)]), **{**VOICE, **ALLOW, **settings})
    provider = provider or Provider(httpx.Response(201, json={"sid": "CA1"}))
    agent = c.app.state.agent
    agent.voice = VoiceCaller(c.app.state.store, c.settings, provider.transport)
    agent.tools.clock = lambda: dt.datetime(2026, 12, 23, hour, 0, tzinfo=IST)
    cid, _ = agent.start("DLVT0001", "k", source="console")
    agent.tick(force=True)  # reminder
    return c, cid, provider


def test_silent_customer_gets_one_call_and_then_the_desk(tmp_path):
    c, cid, provider = voice_app(tmp_path)
    agent = c.app.state.agent
    assert agent.tick(force=True)["calls"] == 1 and c.app.state.store.get(cid)["state"] != "ESCALATED"
    agent.tick(force=True)
    assert len(provider.requests) == 1 and c.app.state.store.get(cid)["state"] == "ESCALATED"
    sent = parse_qs(provider.requests[0].content.decode())
    assert sent["To"] == ["+91" + NUMBER] and "<Say" in sent["Twiml"][0] and "MG Road" not in sent["Twiml"][0]


def test_no_call_at_night_or_after_stop(tmp_path):
    c, cid, provider = voice_app(tmp_path, hour=23)
    c.app.state.agent.tick(force=True)
    assert not provider.requests
    c.app.state.agent.handle(cid, "STOP")
    c.app.state.agent.tools.clock = lambda: dt.datetime(2026, 12, 24, 11, 0, tzinfo=IST)
    c.app.state.agent.tick(force=True)
    assert not provider.requests


def test_pressing_nine_opts_out_only_with_a_valid_signature(tmp_path):
    c, cid, _ = voice_app(tmp_path)
    url = f"https://app.example/api/webhooks/voice/{cid}"
    sig = base64.b64encode(hmac.new(b"tw-token", (url + "Digits9").encode(), hashlib.sha1).digest()).decode()
    headers = {"content-type": "application/x-www-form-urlencoded"}
    assert c.post(f"/api/webhooks/voice/{cid}", content="Digits=9", headers={**headers, "X-Twilio-Signature": "no"}).status_code == 401
    assert c.post(f"/api/webhooks/voice/{cid}", content="Digits=9", headers={**headers, "X-Twilio-Signature": sig}).status_code == 200
    assert c.app.state.store.get(cid)["opted_out"] == 1


def geocoder(mode, handler):
    return Geocoder(dataclasses.replace(get_settings(), geocoder=mode), httpx.MockTransport(handler), sleep=lambda x: None)


def test_pincode_lookup_sends_only_the_pincode_and_claims_nothing_on_failure():
    seen = []

    def post(request):
        seen.append(str(request.url))
        return httpx.Response(200, json=[{"Status": "Success", "PostOffice": [{"Name": "Shivajinagar", "District": "Pune", "State": "Maharashtra"}]}])

    g = geocoder("indiapost", post)
    assert g.doubt("Pune", "12 MG Road", None, "411001") is None and g.doubt("Mumbai", "12 MG Road", None, "411001") == "Mumbai"
    assert seen == ["https://api.postalpincode.in/pincode/411001"]
    assert geocoder("indiapost", lambda r: httpx.Response(503)).doubt("Pune", "x", None, "411001") is None
    assert geocoder("off", post).doubt("Mumbai", "x", None, "411001") is None


def test_address_lookup_compares_the_found_postcode():
    g = geocoder("nominatim", lambda r: httpx.Response(200, json=[{"address": {"postcode": "560001"}}]))
    assert g.doubt("Pune", "12 MG Road", "near park", "411001") == "Pune"
    assert geocoder("nominatim", lambda r: httpx.Response(200, json=[])).doubt("Pune", "x", None, "411001") is None


def test_a_geocoder_doubt_is_shown_before_confirmation(tmp_path):
    c = build_client(tmp_path, fake=FakeTMS([ndr(1, "ADDRESS_ISSUE", "Pincode mismatch")]))
    c.app.state.agent.geocoder = geocoder("indiapost", lambda r: httpx.Response(200, json=[{"Status": "Success", "PostOffice": [{"District": "Thane"}]}]))
    cid, _ = c.app.state.agent.start("DLVT0001", "k")
    reply = " ".join(c.app.state.agent.handle(cid, "pincode 411002"))
    assert "Pune" in reply and not c.fake.write_log


@pytest.mark.parametrize("bad", [dict(whatsapp_token="t"), dict(twilio_sid="AC1"), dict(geocoder="google"), {**VOICE, "public_base_url": "http://x"}])
def test_partial_or_unsafe_configuration_stops_startup(bad):
    with pytest.raises(ConfigError):
        validate_settings(dataclasses.replace(get_settings(), **bad))


def test_hindi_and_tamil_script_get_script_replies(world):
    for n, text, low, high in ((1, "कल सुबह भेज दीजिए", "ऀ", "ॿ"), (5, "நாளை காலை அனுப்புங்கள்", "஀", "௿")):
        cid, _ = world.start(n)
        reply = " ".join(world.agent.handle(cid, text))
        assert sum(low <= ch <= high for ch in reply) > 10, reply


def test_the_test_number_receives_the_call_instead_of_the_customer(tmp_path):
    c, cid, provider = voice_app(tmp_path, outreach_allowlist=frozenset(), voice_test_number="+91 91234 56789")
    assert c.app.state.agent.tick(force=True)["calls"] == 1
    assert parse_qs(provider.requests[0].content.decode())["To"] == ["+919123456789"]
    assert c.app.state.store.get(cid)["phone_enc"] is None


def test_calling_hours_do_not_apply_to_your_own_test_number(tmp_path):
    c, cid, provider = voice_app(tmp_path, hour=23, voice_test_number="9123456789")
    assert c.app.state.agent.tick(force=True)["calls"] == 1


def test_a_trial_account_uses_the_provider_template_and_retries_without_from(tmp_path):
    provider = Provider(httpx.Response(400, json={"code": 0}), httpx.Response(201, json={"sid": "CA1"}))
    c, cid, _ = voice_app(tmp_path, provider=provider, twilio_trial=True)
    assert c.app.state.agent.tick(force=True)["calls"] == 1
    first, second = (parse_qs(r.content.decode()) for r in provider.requests)
    assert "Twiml" not in first and first["Url"] == second["Url"] and "From" in first and "From" not in second


def test_a_refused_call_records_the_provider_code_and_goes_to_the_desk(tmp_path):
    provider = Provider(httpx.Response(400, json={"code": 21219, "message": "+91 is unverified"}))
    c, cid, _ = voice_app(tmp_path, provider=provider)
    c.app.state.agent.tick(force=True)
    events = c.app.state.store.q("SELECT detail FROM timeline WHERE conv_id=? AND kind='voice_call'", (cid,))
    assert events[0]["detail"]["provider_code"] == 21219 and "unverified" not in str(events[0]["detail"])
    assert c.app.state.store.get(cid)["state"] == "ESCALATED"


def test_the_raw_phone_number_is_stored_nowhere(world):
    cid, _ = world.start(1)
    for text in ("please deliver tomorrow morning", "yes"):
        world.agent.handle(cid, text)
    store = world.agent.store
    tables = ("conversations", "messages", "timeline", "tool_runs", "escalations", "ingest_events", "llm_usage", "suppressions", "outbox")
    for table in tables:
        assert NUMBER not in str(store.q(f"SELECT * FROM {table}")), table
    assert NUMBER not in mask_text(f"call me on {NUMBER}") and "43210" not in mask_text("+91 98765 43210")
