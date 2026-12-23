"""Address checks, escalation context, analytics honesty and the channel helpers."""

import datetime as dt
import hashlib
import hmac

import pytest

from app import address, channels
from app.opsview import conversation_list, metrics
from conftest import build_client, ndr
from app.fake_tms import FakeTMS

ADMIN = {"x-ops-token": "adm"}


def address_world(tmp_path, remark, reason="ADDRESS_ISSUE", **extra):
    c = build_client(tmp_path, fake=FakeTMS([{**ndr(1, reason, remark), **extra}]))
    cid = c.post("/api/eval/conversations", json={"awb": "DLVT0001", "tms_api_key": "k"}).json()["conversation_id"]

    def say(text):
        return " ".join(m["text"] for m in c.post(f"/api/eval/conversations/{cid}/messages", json={"text": text}).json()["messages"])

    return c, cid, say


def test_incomplete_line_is_asked_again(tmp_path):
    c, _, say = address_world(tmp_path, "Address incomplete, house number missing")
    assert say("address is 4B") and not c.fake.write_log  # asks again instead of failing the request
    assert address.incomplete_line("4B") and not address.incomplete_line("4B Rosewood")


@pytest.mark.parametrize("pin", ["41100", "000000"])
def test_bad_or_unserviceable_pincode_is_never_written(tmp_path, pin):
    c, _, say = address_world(tmp_path, "Pincode mismatch")
    say(f"pincode {pin}")
    say("yes")
    assert not c.fake.write_log


def test_city_and_pincode_mismatch_is_pointed_out_before_confirming(tmp_path):
    c, _, say = address_world(tmp_path, "Pincode mismatch")  # the city on file is Pune
    assert "Pune" in say("pincode 560001")
    assert address.city_conflict("Pune", "12 MG Road, Mumbai", "411001") == "Mumbai"
    assert address.city_conflict("Pune", "12 MG Road", "411001") is None
    assert address.city_conflict("Unknownpur", "12 MG Road", "560001") is None  # no data, no claim


def test_vague_landmark_is_asked_once_when_the_courier_needs_one(tmp_path):
    c, cid, say = address_world(tmp_path, "Could not locate, landmark needed")
    assert "Which one" in say("near temple")
    assert "confirm" in say("near Ganesh temple on station road").lower()
    say("yes")
    assert c.fake.ship["DLVT0001"]["address"]["landmark"].lower().startswith("near ganesh") or "ganesh" in c.fake.ship["DLVT0001"]["address"]["landmark"].lower()
    proposed = [e for e in c.app.state.store.timeline(cid=cid) if e["kind"] == "address_proposed"]
    assert proposed and proposed[0]["detail"]["confidence"]["pincode"] == "on_file"
    assert "Ganesh" not in str(proposed)  # confidence labels only, no address text


def test_a_corrected_address_replaces_the_proposal(tmp_path):
    c, _, say = address_world(tmp_path, "Address incomplete, house number missing")
    say("Flat 4B, Rosewood Heights, MG Road, 411001")
    say("sorry, it is Flat 9C, Rosewood Heights, MG Road")
    assert not c.fake.write_log
    say("yes")
    assert c.fake.ship["DLVT0001"]["address"]["line1"].startswith("Flat 9C")


def test_case_summary_and_risk_priority_use_only_recorded_values(tmp_path):
    c, cid, say = address_world(tmp_path, "Phone off", reason="CUSTOMER_NOT_REACHABLE", attempt_no=3, cod_amount=4999)
    say("this is a scam, I want a person")
    case = c.get(f"/api/ops/conversations/{cid}", headers=ADMIN).json()["case"]
    assert case["why"] and case["action_required"] and case["context"]["cod_amount"] == 4999
    assert set(case["context"]["risk_flags"]) == {"repeated_delivery_failures", "high_value_cod"}
    row = c.get("/api/ops/conversations?urgent=true", headers=ADMIN).json()["conversations"][0]
    assert {"repeated_delivery_failures", "high_value_cod"} <= set(row["priority_reasons"])
    assert row["queue"] == "needs_human" and "shipment_ctx" not in row


def test_fraud_complaint_with_a_request_is_flagged_but_still_needs_confirmation(tmp_path):
    c, cid, say = address_world(tmp_path, "Phone off", reason="CUSTOMER_NOT_REACHABLE")
    say("fake delivery attempt! deliver tomorrow morning")
    assert not c.fake.write_log
    assert "fraud_concern" in [e["reason"] for e in c.app.state.store.escalations(cid)]


def test_language_analytics_show_counts_and_hide_percentages_for_small_samples(world):
    cid, _ = world.start(1)
    world.say(cid, "kal subah", "haan")
    lang = metrics(world.store)["language_analytics"]["hinglish"]
    assert lang["contacted"] == 1 and lang["confirmed_action"] == 1 and lang["pct"] is None and lang["messages_scored"] == 2


def test_time_range_and_brand_filters_apply_to_every_metric(world):
    cid, _ = world.start(1)
    world.say(cid, "kal subah", "haan")
    future = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=1)).isoformat()
    empty = metrics(world.store, since=future)
    assert empty["contacted"] == 0 and empty["tms_operations"]["total"] == 0 and empty["language_analytics"] == {}
    assert metrics(world.store, brand="Nobody")["tms_operations"]["total"] == 0
    assert conversation_list(world.store, since=future) == []


def test_ai_cost_is_unavailable_without_configured_prices(world, monkeypatch):
    cid, _ = world.start(1)
    world.store.add_llm_usage(cid, 100, 100, 0.0)
    monkeypatch.delenv("LLM_PRICE_IN_USD_PER_MTOK")
    m = metrics(world.store)
    assert m["llm"]["cost_inr"] is None and m["ai_cost_per_conversation_inr"] is None


def test_whatsapp_signature_parsing_status_and_window():
    body = b'{"a":1}'
    good = "sha256=" + hmac.new(b"secret", body, hashlib.sha256).hexdigest()
    assert channels.valid_signature("secret", body, good)
    assert not channels.valid_signature("secret", body + b" ", good) and not channels.valid_signature("", body, good)
    payload = {
        "entry": [
            {
                "changes": [
                    {
                        "value": {
                            "messages": [{"id": "m1", "from": "91x", "type": "text", "text": {"body": "STOP"}}, {"id": "m2", "type": "image"}],
                            "statuses": [{"id": "o1", "status": "read"}],
                        }
                    }
                ]
            },
            "junk",
        ]
    }
    inbound, statuses = channels.parse_webhook(payload)
    assert [m["message_id"] for m in inbound] == ["m1"] and statuses == [{"provider_message_id": "o1", "status": "read"}]
    assert channels.advance_status("read", "delivered") == "read" and channels.advance_status("sent", "failed") == "failed"
    now = dt.datetime.now(dt.timezone.utc)
    assert channels.outbound_kind("reminder", "hi", now - dt.timedelta(hours=1), now) == ("text", "hi")
    assert channels.outbound_kind("reminder", "hinglish", None, now) is None  # nothing is approved
    assert channels.outbound_kind("reminder", "hinglish", None, now, {("reminder", "en"): "APPROVED"}) == ("template", "en")


def test_trace_lines_keep_their_correlation_id_and_carry_no_customer_text(world, caplog):
    import logging
    from app.pii import mask_text
    from app.trace import trace_id

    with caplog.at_level(logging.INFO, logger="trace"):
        cid, _ = world.start(1)
        world.say(cid, "kal subah mere ghar Rosewood pe", "haan")
    lines = [r.getMessage() for r in caplog.records if r.name == "trace"]
    assert any("tms.write_verified" in x for x in lines) and all(mask_text(x) == x for x in lines)
    assert all(trace_id(cid) in x and cid not in x and "Rosewood" not in x for x in lines)
