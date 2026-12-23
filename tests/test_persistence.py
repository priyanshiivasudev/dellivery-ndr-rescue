import sqlite3

import pytest

from app.db import SCHEMA, Store
from conftest import PG_URL, build_client, ndr
from app.fake_tms import FakeTMS


def test_state_survives_a_restart_and_reinit_does_not_destroy_data(tmp_path):
    fake = FakeTMS([ndr(1), ndr(2)])
    c1 = build_client(tmp_path, fake=fake)
    cid = c1.post("/api/eval/conversations", json={"awb": "DLVT0001", "tms_api_key": "k"}).json()["conversation_id"]
    c1.post(f"/api/eval/conversations/{cid}/messages", json={"text": "kal subah"})
    c1.post(f"/api/eval/conversations/{cid}/messages", json={"text": "haan"})
    c1.post("/api/webhooks/tms", json={"event_id": "e7", "data": {"awb": "DLVT0002"}})
    writes = len(fake.write_log)
    c1.post(f"/api/eval/conversations/{cid}/messages", json={"text": "STOP"})
    del c1  # "restart": a brand-new app/process over the same database file

    c2 = build_client(tmp_path, fake=fake)
    st = c2.app.state.store
    conv = st.get(cid)
    assert conv["outcome"] == "opted_out" and conv["opted_out"] == 1 and conv["key_enc"]            # opt-out survives
    assert st.event_get("hook:e7")["status"] == "processed"                                         # event state survives
    assert any(r["status"] in ("success", "noop") for r in st.tool_runs(cid))                       # idempotency records survive
    assert c2.post("/api/webhooks/tms", json={"event_id": "e7", "data": {"awb": "DLVT0002"}}).json()["status"] == "duplicate_ignored"
    assert c2.post(f"/api/eval/conversations/{cid}/messages", json={"text": "haan"}).json()["messages"] == []  # still opted out
    assert len(fake.write_log) == writes + 1  # only the STOP sync (opt-out), no second reschedule
    assert c2.get("/api/ops/metrics", headers={"x-ops-token": "vwr"}).json()["contacted"] == 2


def test_restart_does_not_resend_or_restart_an_existing_conversation(tmp_path):
    fake = FakeTMS([ndr(1)])
    c1 = build_client(tmp_path, fake=fake)
    a = c1.post("/api/eval/conversations", json={"awb": "DLVT0001", "tms_api_key": "k"}).json()
    c2 = build_client(tmp_path, fake=fake)
    b = c2.post("/api/eval/conversations", json={"awb": "DLVT0001", "tms_api_key": "k"}).json()
    assert a["conversation_id"] == b["conversation_id"] and len(c2.app.state.store.q("SELECT id FROM messages")) == 1


@pytest.mark.skipif(bool(PG_URL), reason="builds a SQLite file by hand; PostgreSQL upgrade is tested below")
def test_old_database_is_migrated_in_place(tmp_path):
    path = str(tmp_path / "old.db")
    old = SCHEMA.replace(", delivered_at TEXT, delivery_checked_at TEXT", "")
    con = sqlite3.connect(path)
    con.executescript(old)
    con.execute("INSERT INTO conversations(id,awb,state,created_at) VALUES('c1','AWB1','RESOLVED','2026-01-01')")
    con.commit()
    con.close()
    st = Store(path)
    assert st.get("c1")["awb"] == "AWB1" and "delivered_at" in st.get("c1")
    Store(path)  # idempotent
    assert st.event_counts()["received"] == 0


def test_added_columns_are_restored_on_an_older_schema(tmp_path):
    st = Store(str(tmp_path / "up.db"))
    st.x("ALTER TABLE conversations DROP COLUMN customer_hash")
    st.x("ALTER TABLE ingest_events DROP COLUMN hook_event_id")
    again = Store(str(tmp_path / "up.db"))
    again.create_conversation(awb="A1", customer_hash="h")
    assert again.one("SELECT customer_hash FROM conversations")["customer_hash"] == "h"
    assert again.event_receive("e", "webhook", "A1", hook_event_id="w1")["hook_event_id"] == "w1"


def test_opt_outs_from_an_older_database_are_backfilled(tmp_path):
    st = Store(str(tmp_path / "bf.db"))
    st.create_conversation(awb="A1", key_hash="k1", opted_out=1)
    assert not st.is_suppressed("k1", "A1")
    assert Store(str(tmp_path / "bf.db")).is_suppressed("k1", "A1")


def test_render_blueprint_plan_and_disk_are_consistent():
    """Render rejects a disk on the free plan, and a paid pilot without one loses its data: the two must agree."""
    from pathlib import Path
    root = Path(__file__).resolve().parent.parent
    y = (root / "render.yaml").read_text()
    plan = next(l.split(":", 1)[1].strip() for l in y.splitlines() if l.strip().startswith("plan:"))
    has_disk = any(l.startswith("    disk:") for l in y.splitlines())
    assert has_disk == (plan != "free")
    assert "DB_PATH" in y and "/data/ndr.db" in y
    assert "DB_PATH=/data/ndr.db" in (root / "Dockerfile").read_text()  # /data exists and is writable in the image
