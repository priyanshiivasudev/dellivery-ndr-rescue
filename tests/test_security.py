import logging
import re

from conftest import PG_URL, build_client, ndr
from app.fake_tms import FakeTMS

SECRET_KEY = "super-secret-tms-key-0123456789"


def start(c, key="k"):
    return c.post("/api/eval/conversations", json={"awb": "DLVT0001", "tms_api_key": key})


def test_security_headers_and_cache_control(tmp_path):
    c = build_client(tmp_path)
    r = c.get("/health")
    assert r.headers["x-content-type-options"] == "nosniff" and r.headers["referrer-policy"] == "no-referrer"
    assert r.headers["x-frame-options"] == "DENY" and "default-src 'self'" in r.headers["content-security-policy"]
    assert start(c).headers["cache-control"] == "no-store"
    cid = start(c).json()["conversation_id"]
    assert c.get(f"/api/chat/{cid}/messages").headers["cache-control"] == "no-store"
    assert c.get(f"/chat/{cid}").headers["cache-control"] == "no-store"


def test_conversation_ids_must_be_well_formed_bearer_tokens(tmp_path):
    c = build_client(tmp_path)
    cid = start(c).json()["conversation_id"]
    assert re.fullmatch(r"[0-9a-f]{32}", cid)  # 128 random bits: unguessable
    for bad in ("zzz", "1", "../etc/passwd", "A" * 32, cid[:-1]):
        assert c.get(f"/api/chat/{bad}/messages").status_code == 404
        assert c.post(f"/api/chat/{bad}/messages", json={"text": "hi"}).status_code in (404, 405)
        assert c.post(f"/api/eval/conversations/{bad}/messages", json={"text": "hi"}).status_code == 404
    assert c.get(f"/api/chat/{cid}/messages").status_code == 200


def test_ops_and_internal_endpoints_are_not_public_in_production(tmp_path):
    c = build_client(tmp_path, app_env="production", secret_key="x" * 32, webhook_secret="w" * 20)
    cid = start(c).json()["conversation_id"]  # eval endpoints stay open for the evaluator
    assert c.post(f"/api/eval/conversations/{cid}/messages", json={"text": "kal subah"}).status_code == 200
    for method, path in [
        ("get", "/api/ops/conversations"),
        ("get", f"/api/ops/conversations/{cid}"),
        ("get", "/api/ops/metrics"),
        ("get", "/api/ops/events"),
        ("post", "/api/ops/tick"),
        ("post", "/api/ops/ingest"),
        ("post", f"/api/ops/conversations/{cid}/takeover"),
        ("post", "/api/chat/start"),
        ("get", "/api/ops/shipments/DLVT0001/timeline"),
    ]:
        assert getattr(c, method)(path).status_code == 401, path
    assert c.get("/api/ops/metrics", headers={"x-ops-token": "wrong-token-wrong-token"}).status_code == 401


def test_public_endpoints_are_rate_limited(tmp_path):
    c = build_client(tmp_path, public_rate_per_min=5, conv_rate_per_min=3)
    codes = [start(c).status_code for _ in range(7)]
    assert codes[:5] == [200] * 5 and codes[5] == 429
    assert start(c).headers["retry-after"]
    c2 = build_client(tmp_path / "x" if (tmp_path / "x").mkdir() is None else tmp_path, public_rate_per_min=1000, conv_rate_per_min=3)
    cid = start(c2).json()["conversation_id"]
    codes = [c2.post(f"/api/eval/conversations/{cid}/messages", json={"text": "hi"}).status_code for _ in range(5)]
    assert codes.count(429) >= 2


def test_request_size_limits(tmp_path):
    c = build_client(tmp_path)
    assert c.post("/api/eval/conversations", content=b"x" * 70000, headers={"content-type": "application/json"}).status_code == 413
    cid = start(c).json()["conversation_id"]
    assert c.post(f"/api/eval/conversations/{cid}/messages", json={"text": "a" * 5000}).status_code == 422


def test_tms_key_is_never_stored_in_clear_or_returned(tmp_path):
    c = build_client(tmp_path, fake=FakeTMS([ndr(1)]))
    cid = start(c, SECRET_KEY).json()["conversation_id"]
    c.post(f"/api/eval/conversations/{cid}/messages", json={"text": "kal subah"})
    c.post(f"/api/eval/conversations/{cid}/messages", json={"text": "haan"})
    for body in (
        c.get(f"/api/chat/{cid}/messages").text,
        c.get(f"/api/ops/conversations/{cid}", headers={"x-ops-token": "vwr"}).text,
        c.get("/api/ops/metrics", headers={"x-ops-token": "vwr"}).text,
    ):
        assert SECRET_KEY not in body
    if PG_URL:  # no database file to read: dump every column of the tables that could hold it
        st = c.app.state.store
        raw = "".join(str(st.q(f"SELECT * FROM {t}")) for t in ("conversations", "messages", "timeline", "tool_runs", "ingest_events")).encode()
    else:
        raw = b"".join(p.read_bytes() for p in tmp_path.glob("t.db*"))
    assert SECRET_KEY.encode() not in raw and b"gAAAA" in raw  # Fernet token present, plaintext absent


def test_persisted_tool_records_do_not_hold_the_customers_address(tmp_path):
    c = build_client(tmp_path, fake=FakeTMS([ndr(1, "ADDRESS_ISSUE", "Address incomplete, house number missing")]))
    cid = start(c).json()["conversation_id"]
    c.post(f"/api/eval/conversations/{cid}/messages", json={"text": "Flat 4B, Rosewood Heights, MG Road, near petrol pump, 411001"})
    c.post(f"/api/eval/conversations/{cid}/messages", json={"text": "haan sahi hai"})
    st = c.app.state.store
    assert c.fake.ship["DLVT0001"]["address"]["line1"].startswith("Flat 4B")  # the write itself worked
    dump = " ".join(str(r) for r in st.q("SELECT request,response,error FROM tool_runs")) + " ".join(str(e["detail"]) for e in st.timeline(cid=cid))
    for needle in ("Rosewood", "Flat 4B", "petrol pump", "411001", "9876543210", "Asha Verma"):
        assert needle not in dump, needle


def test_log_masking_covers_conversation_ids_and_llm_keys(caplog):
    from app.pii import install_log_masking, mask_text

    install_log_masking()
    assert "[CONV]" in mask_text("GET /api/chat/" + "ab" * 16 + "/messages") and "gsk_" not in mask_text("key gsk_abcdefghijklmnopqrstuvwx")
    with caplog.at_level(logging.INFO):
        logging.getLogger("x").info("call from 9876543210 for conv %s with %s", "cd" * 16, "gsk_abcdefghijklmnopqrstuvwx")
    assert "9876543210" not in caplog.text and "cd" * 16 not in caplog.text and "gsk_abcdef" not in caplog.text
