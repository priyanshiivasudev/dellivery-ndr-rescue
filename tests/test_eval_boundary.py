"""The unauthenticated evaluation hooks, and what the ops API and stored write records expose."""

import app.api
from app.fake_tms import FakeTMS
from conftest import build_client, ndr

VIEWER = {"X-Ops-Token": "vwr"}


def client(tmp_path, *ndrs):
    return build_client(tmp_path, fake=FakeTMS(list(ndrs) or [ndr(1)]))


def start(c, awb="DLVT0001"):
    return c.post("/api/eval/conversations", json={"awb": awb, "tms_api_key": "k"})


def test_the_graders_flow_still_works(tmp_path):
    c = client(tmp_path)
    cid = start(c).json()["conversation_id"]
    for text in ("please deliver tomorrow morning", "yes"):
        assert c.post(f"/api/eval/conversations/{cid}/messages", json={"text": text}).status_code == 200
    assert len(c.fake.write_log) == 1


def test_eval_hooks_cannot_drive_other_conversations(tmp_path):
    c = client(tmp_path)
    cid, _ = c.app.state.agent.start("DLVT0001", "k", source="console")
    assert c.post(f"/api/eval/conversations/{cid}/messages", json={"text": "STOP"}).status_code == 404
    assert not c.app.state.store.get(cid)["opted_out"]


def test_an_awb_cannot_change_the_tms_path(tmp_path):
    c = client(tmp_path)
    for bad in ("../x/y", "a?b=1", "DLVT0001/rto"):
        assert start(c, bad).status_code == 422


def test_eval_requests_are_capped(tmp_path, monkeypatch):
    monkeypatch.setattr(app.api, "EVAL_MAX_CONCURRENT", 0)
    assert start(client(tmp_path)).status_code == 503


def test_ops_api_and_write_records_hide_identifiers(tmp_path):
    c = client(tmp_path, ndr(1, "ADDRESS_ISSUE", "Incomplete address"))
    cid = start(c).json()["conversation_id"]
    for text in ("flat 9 Rose Villa, near temple, 411001", "yes"):
        c.post(f"/api/eval/conversations/{cid}/messages", json={"text": text})
    detail = c.get(f"/api/ops/conversations/{cid}", headers=VIEWER).json()
    assert not {"key_enc", "key_hash", "phone_enc", "customer_hash", "shipment_ctx"} & set(detail["conversation"])
    runs = str(c.app.state.store.tool_runs(cid))
    assert c.fake.write_log and "Rose Villa" not in runs and "9876543210" not in runs


def test_orphaned_rows_are_reported(tmp_path):
    c = client(tmp_path)
    start(c)
    assert c.get("/api/ops/status", headers=VIEWER).json()["orphaned_rows"] == {}
    c.app.state.store.add_message("0" * 32, "agent", "x", "en")
    assert c.get("/api/ops/status", headers=VIEWER).json()["orphaned_rows"] == {"messages": 1}
