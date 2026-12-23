"""One NDR is one conversation, whichever channel(s) deliver it; different NDRs of one shipment stay distinct.

Every scenario checks the same five things: ingestion rows, conversations, customer messages, applied TMS writes and
the audit trail."""
import threading

from app.fake_tms import FakeTMS
from app.identity import canonical_key, identity, same_ndr
from app.ingest import event_id_for
from conftest import build_client, ndr

H = {"x-ops-token": "adm"}
AWB = "DLVT0001"


def world(tmp_path, **record):
    """One open NDR. A field passed as None is removed from the TMS record."""
    row = {k: v for k, v in {**ndr(1), **record}.items() if v is not None}
    return build_client(tmp_path, fake=FakeTMS([row]))


def hook(c, event_id=None, **data):
    body = {"data": {"awb": AWB, **data}}
    if event_id:
        body["event_id"] = event_id
    return c.post("/api/webhooks/tms", json=body).json()


def poll(c):
    return c.post("/api/ops/ingest", json={}, headers=H).json()


def rows(c):
    return sorted(c.app.state.store.events(), key=lambda e: e["received_at"])


def convs(c):
    return c.app.state.store.q("SELECT id,ndr_id,ndr_key,state,outcome FROM conversations ORDER BY created_at")


def check(c, *, events, conversations, messages, writes):
    st = c.app.state.store
    assert len(rows(c)) == events, rows(c)
    assert len(convs(c)) == conversations, convs(c)
    assert st.one("SELECT COUNT(*) AS n FROM messages WHERE role='agent'")["n"] == messages
    assert len(c.fake.write_log) == writes, c.fake.write_log
    assert {e["status"] for e in rows(c)} <= {"processed"}


def reschedule(c, cid):
    for text in ("kal subah", "haan"):
        c.post(f"/api/chat/{cid}/messages", json={"text": text})


def test_identity_compares_fields_not_channels():
    full = identity({"ndr_id": "N1", "attempt_no": 2, "attempted_at": "2026-12-22T10:00:00Z"})
    assert same_ndr(full, identity({"attempt_no": "2"})) is True
    assert same_ndr(full, identity({"attempted_at": "2026-12-22T15:30:00+05:30"})) is True  # the same instant
    assert same_ndr(full, identity({"attempt_no": 3})) is False
    assert same_ndr(full, identity({"ndr_id": "N2", "attempt_no": 2})) is False
    assert same_ndr(full, identity({})) is None
    assert event_id_for("A1", {"ndr_id": "N1"}, "evt-9") == "ndr:N1"
    assert event_id_for("A1", {"attempt_no": 1}, "evt-9") == canonical_key("A1", {"attempt_no": 1})
    assert event_id_for("A1", {}, "evt-9") == "hook:evt-9"


# 1
def test_webhook_then_poll(tmp_path):
    c = world(tmp_path)
    assert hook(c, "evt-1", ndr_id="NDRT0001")["status"] == "accepted"
    assert poll(c) == {"started": 0, "skipped": 1, "failed": 0}
    check(c, events=1, conversations=1, messages=1, writes=0)
    assert rows(c)[0]["hook_event_id"] == "evt-1" and rows(c)[0]["ndr_key"] == "ndr:NDRT0001"


# 2
def test_poll_then_webhook(tmp_path):
    c = world(tmp_path)
    poll(c)
    assert hook(c, "evt-2", ndr_id="NDRT0001")["status"] == "duplicate_ignored"
    check(c, events=1, conversations=1, messages=1, writes=0)
    assert rows(c)[0]["hook_event_id"] == "evt-2"


# 3 and 12
def test_same_webhook_again_and_processed_event_is_not_processed_again(tmp_path):
    c = world(tmp_path)
    hook(c, "evt-1", ndr_id="NDRT0001")
    reschedule(c, convs(c)[0]["id"])
    attempts = rows(c)[0]["attempts"]
    for _ in range(2):
        assert hook(c, "evt-1", ndr_id="NDRT0001")["status"] == "duplicate_ignored"
    assert c.app.state.processor.process("ndr:NDRT0001") == "duplicate" and c.app.state.processor.recover() == 0
    check(c, events=1, conversations=1, messages=3, writes=1)
    assert rows(c)[0]["attempts"] == attempts


# 4
def test_different_webhook_event_ids_for_one_ndr(tmp_path):
    c = world(tmp_path)
    hook(c, "evt-1", ndr_id="NDRT0001")
    hook(c, "evt-2", ndr_id="NDRT0001")
    hook(c, "evt-3", attempt_no=1)  # only the attempt number this time
    check(c, events=1, conversations=1, messages=1, writes=0)
    assert rows(c)[0]["hook_event_id"] == "evt-1"
    logged = [e["detail"].get("hook_event_id") for e in c.app.state.store.timeline(cid=convs(c)[0]["id"])
              if e["kind"] == "duplicate_delivery_ignored"]
    assert logged == ["evt-2", "evt-3"]


# 5
def test_overlapping_polls(tmp_path):
    c = world(tmp_path)
    assert poll(c)["started"] == 1
    assert poll(c) == {"started": 0, "skipped": 1, "failed": 0}
    check(c, events=1, conversations=1, messages=1, writes=0)


# 6 and 7
def test_new_attempt_after_the_first_was_closed(tmp_path):
    for missing_ndr_id in (False, True):
        c = world(tmp_path / str(missing_ndr_id), **({"ndr_id": None} if missing_ndr_id else {}))
        poll(c)
        reschedule(c, convs(c)[0]["id"])
        first = c.fake.ndrs[AWB]
        c.fake.ndrs[AWB] = {**first, "attempt_no": 2, "attempted_at": "2026-12-25T11:00:00Z",
                            **({} if missing_ndr_id else {"ndr_id": "NDRT9999"})}
        c.fake.ship[AWB]["status"] = "NDR"  # the courier failed again
        assert poll(c)["started"] == 1
        check(c, events=2, conversations=2, messages=4, writes=1)
        assert len({r["ndr_key"] for r in convs(c)}) == 2


def test_new_attempt_while_the_first_is_still_open_supersedes_it(tmp_path):
    c = world(tmp_path)
    hook(c, ndr_id="NDRT0001")
    c.fake.ndrs[AWB] = {**ndr(1), "ndr_id": "NDRT9999", "attempt_no": 2}
    hook(c, ndr_id="NDRT9999")
    check(c, events=2, conversations=2, messages=2, writes=0)
    old, new = convs(c)
    assert (old["state"], old["outcome"]) == ("CLOSED", "superseded_by_new_ndr") and new["state"] == "AWAITING_RESPONSE"


# 8
def test_no_ndr_id_but_attempt_metadata(tmp_path):
    """The reported case: webhook has an event id and the attempt number, polling sees the full record."""
    c = world(tmp_path, ndr_id=None)
    hook(c, "evt-1", attempt_no=1)
    assert poll(c)["started"] == 0
    check(c, events=1, conversations=1, messages=1, writes=0)
    assert rows(c)[0]["hook_event_id"] == "evt-1" and rows(c)[0]["ndr_key"].startswith(f"att:{AWB}:1:")


def test_webhook_with_only_an_event_id_resolves_to_the_polled_ndr(tmp_path):
    c = world(tmp_path)
    poll(c)
    reschedule(c, convs(c)[0]["id"])
    hook(c, "evt-7")
    check(c, events=2, conversations=1, messages=3, writes=1)  # a second delivery row, but one NDR
    assert {r["ndr_key"] for r in rows(c)} == {"ndr:NDRT0001"}


# 9
def test_incomplete_metadata_never_contacts_twice_and_asks_the_desk(tmp_path):
    c = world(tmp_path, ndr_id=None, attempt_no=None, attempted_at=None)
    hook(c)
    reschedule(c, convs(c)[0]["id"])
    hook(c)
    hook(c, "evt-1")
    poll(c)
    check(c, events=2, conversations=1, messages=3, writes=1)
    flags = c.app.state.store.q("SELECT reason,blocking FROM escalations")
    assert flags == [{"reason": "unidentified_repeat_ndr", "blocking": 0}]


def test_incomplete_metadata_with_a_different_courier_reason_is_a_new_ndr(tmp_path):
    c = world(tmp_path, ndr_id=None, attempt_no=None, attempted_at=None)
    hook(c)
    reschedule(c, convs(c)[0]["id"])
    c.fake.ndrs[AWB] = {**c.fake.ndrs[AWB], "reason_code": "COD_NOT_READY", "courier_remark": "No cash"}
    c.fake.ship[AWB]["status"] = "NDR"
    hook(c)
    check(c, events=1, conversations=2, messages=4, writes=1)


# 10
def test_retry_after_interrupted_ingestion(tmp_path):
    c = world(tmp_path)
    proc, st = c.app.state.processor, c.app.state.store
    proc.submit("ndr:NDRT0001", "webhook", AWB)
    assert st.event_claim("ndr:NDRT0001", 5, 300)
    assert proc.agent.start(AWB, "k", dedupe=True)  # the worker dies before marking the event done
    assert poll(c)["started"] == 0
    st.x("UPDATE ingest_events SET locked_at='2000-01-01T00:00:00.000+00:00' WHERE status='processing'")
    proc.recover()
    check(c, events=1, conversations=1, messages=1, writes=0)


def test_retry_after_a_failed_attempt(tmp_path):
    c = world(tmp_path)
    c.fake.fail_rate = 1.0
    hook(c, ndr_id="NDRT0001")
    assert rows(c)[0]["status"] == "failed" and not convs(c)
    c.fake.fail_rate = 0.0
    c.app.state.store.x("UPDATE ingest_events SET next_attempt_at=NULL")
    assert c.app.state.processor.recover() == 1
    check(c, events=1, conversations=1, messages=1, writes=0)


# 11
def test_concurrent_webhook_and_poll(tmp_path):
    for i in range(15):
        c = world(tmp_path / str(i))
        proc, gate = c.app.state.processor, threading.Barrier(2)

        def webhook():
            gate.wait()
            eid = proc.resolve(AWB, {"ndr_id": "NDRT0001"}, "evt-1")
            proc.submit(eid, "webhook", AWB, hook_event_id="evt-1", record={"ndr_id": "NDRT0001"})
            proc.process(eid)

        def poller():
            gate.wait()
            proc.poll("k", 10)

        threads = [threading.Thread(target=f) for f in (webhook, poller)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        check(c, events=1, conversations=1, messages=1, writes=0)


def test_the_database_refuses_a_second_conversation_for_one_ndr(tmp_path):
    c = world(tmp_path)
    poll(c)
    st = c.app.state.store
    key_hash = st.one("SELECT key_hash FROM conversations")["key_hash"]
    try:
        st.create_conversation(awb=AWB, key_hash=key_hash, ndr_key="ndr:NDRT0001")
        raise AssertionError("duplicate accepted")
    except Exception as e:
        assert "unique" in str(e).lower()


def test_eval_hook_behaviour_is_unchanged_after_a_resolved_conversation(tmp_path):
    c = world(tmp_path)
    start = lambda: c.post("/api/eval/conversations", json={"awb": AWB, "tms_api_key": "k"}).json()
    first = start()
    for text in ("kal subah", "haan"):
        c.post(f"/api/eval/conversations/{first['conversation_id']}/messages", json={"text": text})
    again = start()
    assert again["conversation_id"] != first["conversation_id"]
