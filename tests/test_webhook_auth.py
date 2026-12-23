import pytest

from conftest import build_client

BODY = {"event_id": "e1", "data": {"awb": "DLVT0001"}}
SECRET = "s3cret-s3cret-s3cret"


def test_correct_secret_is_accepted(tmp_path):
    c = build_client(tmp_path, app_env="production", webhook_secret=SECRET, secret_key="x" * 32)
    r = c.post("/api/webhooks/tms", json=BODY, headers={"x-webhook-secret": SECRET})
    assert r.status_code == 200 and r.json()["status"] == "accepted"
    assert c.fake.ship["DLVT0001"]["status"] == "NDR"  # accepted and processed (conversation opened, no TMS write yet)
    assert c.app.state.store.q("SELECT id FROM conversations WHERE awb='DLVT0001'")


@pytest.mark.parametrize("headers", [{"x-webhook-secret": "wrong-secret-wrong-secret"}, {"x-webhook-secret": ""}, {"x-webhook-secret": SECRET + "x"},
                                     {"authorization": f"Bearer {SECRET}"}, {}])
def test_wrong_or_missing_header_is_rejected_and_nothing_is_stored(tmp_path, headers):
    c = build_client(tmp_path, app_env="production", webhook_secret=SECRET, secret_key="x" * 32)
    r = c.post("/api/webhooks/tms", json=BODY, headers=headers)
    assert r.status_code == 401
    assert c.app.state.store.event_counts()["received"] == 0 and not c.app.state.store.q("SELECT id FROM conversations")


def test_production_without_configured_secret_rejects_everything(tmp_path):
    c = build_client(tmp_path, app_env="production", webhook_secret=None, secret_key="x" * 32)
    for h in ({}, {"x-webhook-secret": ""}, {"x-webhook-secret": "anything"}):
        assert c.post("/api/webhooks/tms", json=BODY, headers=h).status_code == 503
    assert not c.app.state.store.q("SELECT id FROM conversations")


def test_development_without_secret_is_open_only_because_env_says_so(tmp_path):
    c = build_client(tmp_path, app_env="development", webhook_secret=None)
    assert c.post("/api/webhooks/tms", json=BODY).status_code == 200
    # a configured secret is still enforced in development
    c2 = build_client(tmp_path / "b", app_env="development", webhook_secret=SECRET) if (tmp_path / "b").mkdir() is None else None
    assert c2.post("/api/webhooks/tms", json=BODY).status_code == 401


def test_secret_comparison_is_constant_time():
    import inspect
    from app import api
    assert "hmac.compare_digest" in inspect.getsource(api.create_app)


def test_malformed_payloads_are_rejected(tmp_path):
    c = build_client(tmp_path)
    assert c.post("/api/webhooks/tms", content=b"not json", headers={"content-type": "application/json"}).status_code == 422
    assert c.post("/api/webhooks/tms", json={"data": {}}).status_code == 422
    assert c.post("/api/webhooks/tms", json={"data": {"awb": 12345}}).status_code == 422
    assert c.post("/api/webhooks/tms", json=["x"]).status_code == 422
    assert c.post("/api/webhooks/tms", content=b"x" * 70000).status_code == 413
