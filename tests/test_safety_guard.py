"""A fresh or reset database must not resume automated contact."""

import dataclasses

from app.config import get_settings
from conftest import build_client

ADMIN = {"x-ops-token": "adm"}
HOOK = {"event_id": "e1", "awb": "DLVT0001", "ndr_id": "NDRT0001", "attempt_no": 1}


def conversations(c):
    return c.app.state.store.one("SELECT COUNT(*) AS n FROM conversations")["n"]


def test_guarded_start_holds_webhook_and_poll_until_an_operator_arms(tmp_path):
    c = build_client(tmp_path, automation="guarded")
    assert c.post("/api/webhooks/tms", json=HOOK).json()["status"] == "held_recovery_mode"
    assert c.post("/api/ops/ingest", json={}, headers=ADMIN).json()["held"] == "recovery_mode"
    assert conversations(c) == 0 and not c.fake.write_log
    assert c.get("/api/ops/status", headers=ADMIN).json()["automation"]["held_events"] == 1
    assert c.post("/api/ops/safety/arm", json={}, headers=ADMIN).status_code == 422
    assert c.post("/api/ops/safety/arm", json={"acknowledge": True}, headers={"x-ops-token": "agt"}).status_code == 403
    assert c.post("/api/ops/safety/arm", json={"acknowledge": True}, headers=ADMIN).json()["released_events"] == 1
    assert conversations(c) == 1  # the held event was kept, not lost


def test_arming_survives_a_restart_but_not_a_database_reset(tmp_path):
    c = build_client(tmp_path, automation="guarded")
    c.post("/api/ops/safety/arm", json={"acknowledge": True}, headers=ADMIN)
    again = build_client(tmp_path, automation="guarded")
    assert again.get("/api/ops/status", headers=ADMIN).json()["automation"]["allowed"] is True
    (tmp_path / "fresh").mkdir()
    reset = build_client(tmp_path / "fresh", automation="guarded")
    assert reset.get("/api/ops/status", headers=ADMIN).json()["automation"]["allowed"] is False


def test_eval_hooks_still_work_while_held(tmp_path):
    c = build_client(tmp_path, automation="guarded")
    r = c.post("/api/eval/conversations", json={"awb": "DLVT0001", "tms_api_key": "k"})
    assert r.status_code == 200 and r.json()["messages"]


def test_off_cannot_be_armed(tmp_path):
    c = build_client(tmp_path, automation="off")
    assert c.post("/api/ops/safety/arm", json={"acknowledge": True}, headers=ADMIN).status_code == 409


def test_production_defaults_to_guarded(monkeypatch):
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.delenv("AUTOMATION", raising=False)
    assert get_settings().automation == "guarded"
    monkeypatch.setenv("AUTOMATION", "on")
    assert dataclasses.replace(get_settings()).automation == "on"
