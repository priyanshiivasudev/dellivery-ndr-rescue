import pytest

from conftest import build_client, ndr
from app.fake_tms import FakeTMS
from app.engine import WORKFLOW_BY_REASON

H = {"x-ops-token": "vwr"}


def client_with(tmp_path, reason, **kw):
    e = ndr(1, reason)
    e["reason_code"] = reason  # ndr() keeps non-str values untouched
    return build_client(tmp_path, fake=FakeTMS([e]), **kw)


def start(c):
    return c.post("/api/eval/conversations", json={"awb": "DLVT0001", "tms_api_key": "k"})


def test_known_reason_codes_are_explicitly_mapped():
    assert WORKFLOW_BY_REASON == {
        "CUSTOMER_NOT_REACHABLE": "reschedule",
        "FUTURE_DELIVERY_REQUESTED": "reschedule",
        "ADDRESS_ISSUE": "address",
        "COD_NOT_READY": "prepaid",
        "CUSTOMER_REFUSED": "refusal",
    }


def test_known_reason_code_is_contacted(tmp_path):
    c = client_with(tmp_path, "CUSTOMER_NOT_REACHABLE")
    r = start(c)
    assert r.json()["messages"] and r.status_code == 200
    conv = c.app.state.store.q("SELECT * FROM conversations")[0]
    assert conv["workflow"] == "reschedule" and conv["state"] == "AWAITING_RESPONSE"


def test_lowercase_known_code_is_normalised(tmp_path):
    assert start(client_with(tmp_path, " customer_not_reachable ")).json()["messages"]


@pytest.mark.parametrize("raw", ["BRAND_NEW_REASON", None, "", "   ", 123, {"code": "X"}, ["ADDRESS_ISSUE"], "ROBBERY\n\x00"])
def test_unknown_missing_or_malformed_reason_goes_to_human_review_without_contacting_the_customer(tmp_path, raw):
    c = client_with(tmp_path, raw)
    r = start(c)
    assert r.status_code == 200 and r.json()["messages"] == []  # the customer is NOT contacted with a guessed workflow
    st = c.app.state.store
    conv = st.q("SELECT * FROM conversations")[0]
    assert conv["workflow"] == "human_review" and conv["state"] == "ESCALATED" and conv["contacted_at"] is None
    assert conv["outcome"] == "needs_review_unsupported_reason" and conv["review_flag"].startswith("unsupported_reason:")
    assert not st.q("SELECT id FROM messages") and not c.fake.write_log  # nothing sent, nothing written to the TMS
    tl = [e for e in st.timeline(cid=conv["id"]) if e["kind"] == "unsupported_reason"]
    assert len(tl) == 1 and "reason" in tl[0]["detail"]
    esc = st.escalations(conv["id"])
    assert len(esc) == 1 and esc[0]["reason"].startswith("unsupported_reason:") and esc[0]["blocking"] == 1


def test_unknown_reason_is_visible_to_ops_and_never_counts_as_resolved_or_rescued(tmp_path):
    c = client_with(tmp_path, "BRAND_NEW_REASON")
    start(c)
    lst = c.get("/api/ops/conversations?needs_attention=true", headers=H).json()["conversations"]
    assert len(lst) == 1 and lst[0]["review_flag"] == "unsupported_reason:BRAND_NEW_REASON" and lst[0]["reason_code"] == "BRAND_NEW_REASON"
    m = c.get("/api/ops/metrics", headers=H).json()
    assert m["contacted"] == 0 and m["resolved"] == 0 and m["rescued"] == 0 and m["recovery_actions"] == 0
    assert m["needs_review_unsupported_reason"] == {"count": 1, "by_reason": {"unsupported_reason:BRAND_NEW_REASON": 1}}


def test_human_review_is_safe_to_retry_and_cannot_be_resumed_into_automation(tmp_path):
    c = client_with(tmp_path, "BRAND_NEW_REASON")
    cid = start(c).json()["conversation_id"]
    again = start(c).json()
    assert again["conversation_id"] == cid and len(c.app.state.store.q("SELECT id FROM conversations")) == 1
    A = {"x-ops-token": "agt"}
    assert c.post(f"/api/ops/conversations/{cid}/takeover", headers=A).status_code == 200
    r = c.post(f"/api/ops/conversations/{cid}/resume", headers=A)
    assert r.status_code == 409 and "HUMAN_REVIEW_ONLY" in r.text
    assert c.post(f"/api/ops/conversations/{cid}/close", headers=A).status_code == 200


def test_customer_message_on_human_review_conversation_gets_no_automated_reply(tmp_path):
    c = client_with(tmp_path, "BRAND_NEW_REASON")
    cid = start(c).json()["conversation_id"]
    r = c.post(f"/api/eval/conversations/{cid}/messages", json={"text": "kal subah bhej do"})
    assert r.json()["messages"] == [] and not c.fake.write_log
