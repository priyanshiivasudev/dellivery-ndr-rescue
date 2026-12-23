"""Event ingestion lifecycle: received -> processing -> processed | failed (backoff) | dead; duplicates, crashes, credentials."""
import threading

import httpx
import pytest

from conftest import build_client, ndr
from app.fake_tms import FakeTMS


class Flaky(httpx.BaseTransport):
    def __init__(self, inner):
        self.inner, self.down = inner, True

    def handle_request(self, request):
        return httpx.Response(503, request=request, json={"error": "down"}) if self.down else self.inner.handle_request(request)


@pytest.fixture
def flaky(tmp_path):
    holder = {}

    def wrap(t):
        holder.setdefault("t", Flaky(t))
        return holder["t"]

    c = build_client(tmp_path, transport_wrap=wrap)
    c.net = lambda: holder["t"]
    return c


def hook(c, awb="DLVT0001", **extra):
    return c.post("/api/webhooks/tms", json={"event_id": "e1", "data": {"awb": awb}, **extra})


def due(c):  # skip the backoff wait
    c.app.state.store.x("UPDATE ingest_events SET next_attempt_at=NULL WHERE status='failed'")


def agent_msgs(c, awb="DLVT0001"):
    return c.app.state.store.q("SELECT m.id FROM messages m JOIN conversations v ON v.id=m.conv_id WHERE v.awb=? AND m.role='agent'", (awb,))


def test_agent_start_fails_first_then_succeeds_on_retry(flaky):
    r = hook(flaky)
    assert r.json()["status"] == "accepted"  # accepted for processing; it did not succeed yet
    st = flaky.app.state.store
    ev = st.event_get("hook:e1")
    assert ev["status"] == "failed" and ev["attempts"] == 1 and ev["last_error"] and not st.q("SELECT id FROM conversations")
    flaky.app.state.processor.recover()  # backoff has not elapsed: nothing happens, nothing is lost
    assert st.event_get("hook:e1")["status"] == "failed" and st.event_get("hook:e1")["attempts"] == 1
    flaky.net().down = False
    due(flaky)
    assert flaky.app.state.processor.recover() == 1
    ev = st.event_get("hook:e1")
    assert ev["status"] == "processed" and ev["conv_id"] and len(agent_msgs(flaky)) == 1


def test_duplicate_webhook_delivery_creates_one_conversation_and_one_message(tmp_path):
    c = build_client(tmp_path)
    a, b = hook(c).json(), hook(c).json()
    assert a["status"] == "accepted" and b["status"] == "duplicate_ignored"
    assert len(c.app.state.store.q("SELECT id FROM conversations")) == 1 and len(agent_msgs(c)) == 1


def test_duplicate_polling_event_and_poll_vs_webhook_are_one_event(tmp_path):
    c = build_client(tmp_path)
    H = {"x-ops-token": "adm"}
    assert c.post("/api/ops/ingest", json={"limit": 10}, headers=H).json()["started"] == 2
    again = c.post("/api/ops/ingest", json={"limit": 10}, headers=H).json()
    assert again["started"] == 0 and again["skipped"] == 2
    # the same NDR announced by webhook afterwards is a duplicate of the polled event (same id scheme)
    r = c.post("/api/webhooks/tms", json={"data": {"awb": "DLVT0001", "ndr_id": "NDRT0001"}}).json()
    assert r["status"] == "duplicate_ignored"
    assert len(c.app.state.store.q("SELECT id FROM conversations")) == 2 and len(agent_msgs(c)) == 1


def test_concurrent_duplicate_processing_runs_the_agent_once(tmp_path):
    c = build_client(tmp_path)
    proc = c.app.state.processor
    proc.submit("hook:race", "webhook", "DLVT0001")
    calls, results, gate = [], [], threading.Barrier(8)
    real = proc.agent.start

    def counted(*a, **k):
        calls.append(1)
        return real(*a, **k)

    proc.agent.start = counted

    def work():
        gate.wait()
        results.append(proc.process("hook:race"))

    ts = [threading.Thread(target=work) for _ in range(8)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert results.count("processed") == 1 and len(calls) == 1
    assert set(results) <= {"processed", "busy", "duplicate"}
    assert len(c.app.state.store.q("SELECT id FROM conversations")) == 1 and len(agent_msgs(c)) == 1


def test_concurrent_start_for_same_shipment_from_different_events_is_one_conversation(tmp_path):
    c = build_client(tmp_path)
    proc = c.app.state.processor
    for i in range(6):
        proc.submit(f"hook:x{i}", "webhook", "DLVT0001")
    gate = threading.Barrier(6)

    def work(i):
        gate.wait()
        proc.process(f"hook:x{i}")

    ts = [threading.Thread(target=work, args=(i,)) for i in range(6)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert len(c.app.state.store.q("SELECT id FROM conversations")) == 1 and len(agent_msgs(c)) == 1


def test_missing_tms_credentials_never_loses_the_event(tmp_path):
    c = build_client(tmp_path, tms_default_key=None)
    assert hook(c).status_code == 200
    st = c.app.state.store
    ev = st.event_get("hook:e1")
    assert ev["status"] == "failed" and ev["last_error"] == "no_tms_credentials" and ev["attempts"] == 0
    assert not st.q("SELECT id FROM conversations")
    object.__setattr__(c.app.state.settings, "tms_default_key", "k")  # operator fixes the config
    due(c)
    assert c.app.state.processor.recover() == 1 and st.event_get("hook:e1")["status"] == "processed"
    assert st.event_get("hook:e1")["attempts"] == 1


def test_stale_processing_event_is_recovered_but_a_live_one_is_left_alone(tmp_path):
    c = build_client(tmp_path)
    st, proc = c.app.state.store, c.app.state.processor
    proc.submit("hook:crash", "webhook", "DLVT0001")
    assert st.event_claim("hook:crash", 5, 300)  # a worker claims it ... and dies
    assert proc.process("hook:crash") == "busy" and proc.recover() == 0  # lock is fresh: do not steal it
    st.x("UPDATE ingest_events SET locked_at='2000-01-01T00:00:00.000+00:00' WHERE event_id='hook:crash'")
    assert proc.recover() == 1
    ev = st.event_get("hook:crash")
    assert ev["status"] == "processed" and ev["attempts"] == 2 and len(agent_msgs(c)) == 1


def test_crash_after_conversation_created_but_before_message_does_not_duplicate(tmp_path):
    c = build_client(tmp_path)
    proc, st = c.app.state.processor, c.app.state.store
    real, state = proc.agent._opener, {"boom": True}

    def opener(*a, **k):
        if state.pop("boom", False):
            raise RuntimeError("process died")
        return real(*a, **k)

    proc.agent._opener = opener
    proc.submit("hook:half", "webhook", "DLVT0001")
    assert proc.process("hook:half") == "failed"
    convs = st.q("SELECT id,state FROM conversations")
    assert len(convs) == 1 and not agent_msgs(c)  # created, customer not yet contacted
    due(c)
    assert proc.recover() == 1
    convs2 = st.q("SELECT id FROM conversations")
    assert [x["id"] for x in convs2] == [convs[0]["id"]] and len(agent_msgs(c)) == 1
    assert st.get(convs[0]["id"])["state"] == "AWAITING_RESPONSE"


def test_processed_event_is_never_repeated(tmp_path):
    c = build_client(tmp_path)
    proc = c.app.state.processor
    proc.submit("hook:once", "webhook", "DLVT0001")
    assert proc.process("hook:once") == "processed"
    proc.agent.start = lambda *a, **k: pytest.fail("agent.start must not run again for a processed event")
    assert proc.process("hook:once") == "duplicate" and proc.recover() == 0


def test_retries_are_bounded_then_dead_then_manually_retryable(flaky):
    hook(flaky)
    st, proc = flaky.app.state.store, flaky.app.state.processor
    for _ in range(10):
        due(flaky)
        proc.recover()
    ev = st.event_get("hook:e1")
    assert ev["status"] == "dead" and ev["attempts"] == flaky.settings.event_max_attempts
    due(flaky)
    assert proc.recover() == 0  # dead events are not retried automatically
    flaky.net().down = False
    H = {"x-ops-token": "adm"}
    assert flaky.post("/api/ops/events/hook:e1/retry", headers={"x-ops-token": "vwr"}).status_code == 403
    assert flaky.post("/api/ops/events/hook:e1/retry", headers=H).json()["status"] == "processed"
    assert st.event_get("hook:e1")["status"] == "processed"


def test_unknown_shipment_goes_dead_without_retry_storm(tmp_path):
    c = build_client(tmp_path)
    c.post("/api/webhooks/tms", json={"event_id": "ghost", "data": {"awb": "NOPE9999"}})
    ev = c.app.state.store.event_get("hook:ghost")
    assert ev["status"] == "dead" and ev["attempts"] == 1 and "not_found" in ev["last_error"]


def test_events_are_observable_without_secrets(tmp_path):
    c = build_client(tmp_path, tms_default_key=None)
    hook(c)
    r = c.get("/api/ops/events", headers={"x-ops-token": "vwr"})
    assert r.json()["counts"]["failed"] == 1 and r.json()["events"][0]["last_error"] == "no_tms_credentials"
    assert "key_enc" not in r.text
    assert c.get("/api/ops/metrics", headers={"x-ops-token": "vwr"}).json()["events"]["failed"] == 1
    assert c.get("/api/ops/events").status_code in (200, 401)
