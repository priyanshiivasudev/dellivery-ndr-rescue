"""One NDR is one conversation, whichever channel(s) deliver it; different NDRs of one shipment stay distinct."""
from app.fake_tms import FakeTMS
from app.ingest import event_id_for
from conftest import build_client, ndr

H = {"x-ops-token": "adm"}


def convs(c):
    return c.app.state.store.q("SELECT id,ndr_id,state,outcome FROM conversations ORDER BY created_at")


def agent_count(c):
    return c.app.state.store.one("SELECT COUNT(*) AS n FROM messages WHERE role='agent'")["n"]


def one(tmp_path):
    return build_client(tmp_path, fake=FakeTMS([ndr(1)]))


def hook(c, **data):
    body = {"data": {"awb": "DLVT0001", **{k: v for k, v in data.items() if k != "event_id"}}}
    if "event_id" in data:
        body["event_id"] = data["event_id"]
    return c.post("/api/webhooks/tms", json=body).json()


def test_identity_is_the_ndr_not_the_channel():
    assert event_id_for("N1", "A1", "evt-9") == event_id_for("N1", "A1") == "ndr:N1"
    assert event_id_for(None, "A1", "evt-9") == "hook:evt-9"
    assert event_id_for(None, "A1", ndr={"attempt_no": 1}) != event_id_for(None, "A1", ndr={"attempt_no": 2})


def test_webhook_with_event_id_then_poll_is_one_conversation(tmp_path):
    c = one(tmp_path)
    assert hook(c, event_id="evt-1", ndr_id="NDRT0001")["status"] == "accepted"
    r = c.post("/api/ops/ingest", json={}, headers=H).json()
    assert r["started"] == 0 and r["skipped"] == 1
    assert hook(c, event_id="evt-1", ndr_id="NDRT0001")["status"] == "duplicate_ignored"
    assert len(convs(c)) == 1 and agent_count(c) == 1
    events = c.app.state.store.events()
    assert len(events) == 1 and events[0]["hook_event_id"] == "evt-1"


def test_poll_then_webhook_keeps_the_webhook_id_for_audit(tmp_path):
    c = one(tmp_path)
    c.post("/api/ops/ingest", json={}, headers=H)
    assert hook(c, event_id="evt-2", ndr_id="NDRT0001")["status"] == "duplicate_ignored"
    assert c.app.state.store.events()[0]["hook_event_id"] == "evt-2"


def test_webhook_without_ndr_id_is_still_deduplicated_after_the_conversation_finished(tmp_path):
    c = one(tmp_path)
    c.post("/api/ops/ingest", json={}, headers=H)
    cid = convs(c)[0]["id"]
    for text in ("kal subah", "haan"):
        c.post(f"/api/chat/{cid}/messages", json={"text": text})
    hook(c, event_id="evt-3")  # no ndr_id: identity is resolved from the TMS at processing time
    assert len(convs(c)) == 1
    hook(c)  # no identifiers at all
    assert len(convs(c)) == 1 and agent_count(c) == 3


def test_a_new_ndr_for_the_same_shipment_is_not_swallowed(tmp_path):
    fake = FakeTMS([ndr(1)])
    c = build_client(tmp_path, fake=fake)
    hook(c, ndr_id="NDRT0001")
    fake.ndrs["DLVT0001"] = {**ndr(1), "ndr_id": "NDRT9999", "attempt_no": 2}
    hook(c, ndr_id="NDRT9999")
    rows = convs(c)
    assert [r["ndr_id"] for r in rows] == ["NDRT0001", "NDRT9999"]
    assert rows[0]["state"] == "CLOSED" and rows[0]["outcome"] == "superseded_by_new_ndr"
    assert rows[1]["state"] == "AWAITING_RESPONSE"


def test_retry_after_interrupted_ingestion_does_not_duplicate(tmp_path):
    c = one(tmp_path)
    proc, st = c.app.state.processor, c.app.state.store
    proc.submit("ndr:NDRT0001", "webhook", "DLVT0001")
    assert st.event_claim("ndr:NDRT0001", 5, 300)
    assert proc.agent.start("DLVT0001", "k", dedupe=True, ndr_id="NDRT0001")  # worker dies before event_done
    st.x("UPDATE ingest_events SET locked_at='2000-01-01T00:00:00.000+00:00'")
    assert proc.recover() == 1 and len(convs(c)) == 1 and agent_count(c) == 1


def test_eval_hook_behaviour_is_unchanged_after_a_resolved_conversation(tmp_path):
    c = one(tmp_path)
    start = lambda: c.post("/api/eval/conversations", json={"awb": "DLVT0001", "tms_api_key": "k"}).json()
    first = start()
    for text in ("kal subah", "haan"):
        c.post(f"/api/eval/conversations/{first['conversation_id']}/messages", json={"text": text})
    again = start()
    assert again["conversation_id"] != first["conversation_id"]
