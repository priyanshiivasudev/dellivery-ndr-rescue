import json

import httpx
import pytest
from fastapi.testclient import TestClient

from app.api import create_app
from app.config import get_settings
from app.fake_tms import FakeTMS
from app.tms import RateLimiter, TMSClient
from conftest import ndr
import dataclasses


@pytest.fixture
def client(tmp_path, monkeypatch):
    fake = FakeTMS([ndr(1), ndr(2, "ADDRESS_ISSUE", "Address incomplete, house number missing")])
    s = dataclasses.replace(get_settings(), eval_enabled=True, db_path=str(tmp_path / "t.db"),
                            ops_tokens={"adm": "admin", "agt": "agent", "vwr": "viewer"})
    app = create_app(s, lambda k: TMSClient(k, "http://f", transport=fake.transport(), sleep=lambda x: None,
                                            limiter=RateLimiter(max_calls=10**9)), background=False)
    c = TestClient(app)
    c.fake = fake
    return c


def test_eval_hooks_exact_schema_and_flow(client):
    r = client.post("/api/eval/conversations", json={"awb": "DLVT0001", "tms_api_key": "k"})
    assert r.status_code == 200
    body = r.json()
    assert set(body) == {"conversation_id", "messages"} and body["messages"][0].keys() == {"text"}
    cid = body["conversation_id"]
    r = client.post(f"/api/eval/conversations/{cid}/messages", json={"text": "kal subah"})
    assert r.json().keys() == {"messages"}
    r = client.post(f"/api/eval/conversations/{cid}/messages", json={"text": "haan"})
    assert r.json()["messages"][0]["text"]
    # write-back is complete by the time the call returns
    assert client.fake.ship["DLVT0001"]["status"] == "REATTEMPT_SCHEDULED"


def test_eval_unknown_awb_is_404_and_bad_body_is_422(client):
    assert client.post("/api/eval/conversations", json={"awb": "NOPE", "tms_api_key": "k"}).status_code == 404
    assert client.post("/api/eval/conversations", json={"awb": "x"}).status_code == 422
    assert client.post("/api/eval/conversations/zzz/messages", json={"text": "hi"}).status_code == 404


def test_eval_endpoints_disabled_without_flag(tmp_path):
    s = dataclasses.replace(get_settings(), eval_enabled=False, db_path=str(tmp_path / "x.db"))
    c = TestClient(create_app(s, background=False))
    assert c.post("/api/eval/conversations", json={"awb": "a", "tms_api_key": "b"}).status_code == 404


def test_ops_auth_and_roles(client):
    assert client.get("/api/ops/conversations").status_code == 401
    assert client.get("/api/ops/conversations", headers={"x-ops-token": "bad"}).status_code == 401
    assert client.get("/api/ops/conversations", headers={"x-ops-token": "vwr"}).status_code == 200
    cid = client.post("/api/eval/conversations", json={"awb": "DLVT0001", "tms_api_key": "k"}).json()["conversation_id"]
    assert client.post(f"/api/ops/conversations/{cid}/takeover", headers={"x-ops-token": "vwr"}).status_code == 403
    assert client.post(f"/api/ops/conversations/{cid}/takeover", headers={"x-ops-token": "agt", "x-ops-user": "priya"}).status_code == 200
    assert client.post("/api/ops/ingest", json={"limit": 1}, headers={"x-ops-token": "agt"}).status_code == 403


def test_ops_console_data_and_secrets_never_exposed(client):
    cid = client.post("/api/eval/conversations", json={"awb": "DLVT0001", "tms_api_key": "super-secret-key"}).json()["conversation_id"]
    client.post(f"/api/eval/conversations/{cid}/messages", json={"text": "kal subah"})
    H = {"x-ops-token": "vwr"}
    lst = client.get("/api/ops/conversations?state=AWAITING_CONFIRMATION", headers=H).json()
    assert lst["count"] == 1 and lst["conversations"][0]["awb"] == "DLVT0001"
    detail = client.get(f"/api/ops/conversations/{cid}", headers=H)
    assert "super-secret-key" not in detail.text and "key_enc" not in detail.text
    assert detail.json()["timeline"] and detail.json()["messages"]
    m = client.get("/api/ops/metrics", headers=H).json()
    assert m["contacted"] == 1 and m["recovery_actions"] == 0
    client.post(f"/api/eval/conversations/{cid}/messages", json={"text": "haan"})
    m = client.get("/api/ops/metrics", headers=H).json()
    # a verified reschedule is a recovery action, NOT a rescued shipment: that needs delivery evidence from the TMS
    assert m["recovery_actions"] == 1 and m["attempt_scheduled"] == 1 and m["agreed_to_new_attempt"] == 1
    assert m["rescued"] == 0 and m["rescued_pct"] == 0.0 and m["estimated_rto_saved_inr"] == 0 and m["time_to_resolve_min"]["median"] is not None
    tl = client.get("/api/ops/shipments/DLVT0001/timeline?tms=true", headers=H).json()
    assert any(e["kind"] == "tms_write_verified" for e in tl["events"])
    assert any(e["event"] == "REATTEMPT_SCHEDULED" for e in tl["tms_timeline"])


def test_chat_channel_polling_and_pages(client):
    cid = client.post("/api/eval/conversations", json={"awb": "DLVT0001", "tms_api_key": "k"}).json()["conversation_id"]
    j = client.get(f"/api/chat/{cid}/messages").json()
    assert j["messages"][0]["role"] == "agent"
    assert client.get(f"/chat/{cid}").status_code == 200 and client.get("/console").status_code == 200


def test_webhook_duplicates_are_ignored(client, monkeypatch):
    s = client.app.state.settings
    object.__setattr__(s, "tms_default_key", "k")
    a = client.post("/api/webhooks/tms", json={"event_id": "e1", "data": {"awb": "DLVT0002"}}).json()
    b = client.post("/api/webhooks/tms", json={"event_id": "e1", "data": {"awb": "DLVT0002"}}).json()
    assert a["status"] == "accepted" and b["status"] == "duplicate_ignored"
    assert len(client.app.state.store.q("SELECT id FROM conversations WHERE awb='DLVT0002'")) == 1


def test_ingest_paginates_and_skips_existing(client):
    H = {"x-ops-token": "adm"}
    r = client.post("/api/ops/ingest", json={"limit": 10, "tms_api_key": "k"}, headers=H).json()
    assert r["started"] == 2
    r = client.post("/api/ops/ingest", json={"limit": 10, "tms_api_key": "k"}, headers=H).json()
    assert r["started"] == 0


def test_health(client):
    assert client.get("/health").json()["eval_endpoints"] is True
