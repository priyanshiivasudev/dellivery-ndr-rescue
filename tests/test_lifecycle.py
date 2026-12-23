"""End-to-end recovery lifecycle over HTTP: webhook in, chat, TMS write-back, outcome and metrics."""

import httpx

from app.fake_tms import FakeTMS
from conftest import build_client, ndr

H = {"x-ops-token": "adm"}
AWB = "DLVT0001"


class Run:
    def __init__(self, tmp_path, lang=None):
        self.c = build_client(tmp_path, fake=FakeTMS([ndr(1, lang=lang)]))
        self.fake, self.store = self.c.fake, self.c.app.state.store

    def webhook(self, ndr_id="NDRT0001"):
        return self.c.post("/api/webhooks/tms", json={"data": {"awb": AWB, "ndr_id": ndr_id}}).json()

    def poll(self):
        return self.c.post("/api/ops/ingest", json={}, headers=H).json()

    def say(self, text):
        return [m["text"] for m in self.c.post(f"/api/chat/{self.cid}/messages", json={"text": text}).json()["messages"]]

    @property
    def cid(self):
        return self.store.one("SELECT id FROM conversations ORDER BY created_at DESC LIMIT 1")["id"]

    @property
    def conv(self):
        return self.store.get(self.cid)

    def agent_messages(self):
        return self.store.one("SELECT COUNT(*) AS n FROM messages WHERE role='agent'")["n"]

    def writes(self):
        return [w["action"] for w in self.fake.write_log]

    def metrics(self):
        return self.c.get("/api/ops/metrics", headers=H).json()


def test_a_normal_recovery(tmp_path):
    r = Run(tmp_path)
    assert r.webhook()["status"] == "accepted" and r.agent_messages() == 1
    r.say("can you come tomorrow evening")
    assert r.writes() == []
    assert "Done" in r.say("yes")[-1]
    assert r.writes() == ["reattempt"] and r.fake.ship[AWB]["next_attempt"]["slot"] == "evening"
    assert (r.conv["state"], r.conv["outcome"]) == ("RESOLVED", "reattempt_scheduled")
    assert any(e["kind"] == "tms_write_verified" for e in r.store.timeline(cid=r.cid))
    m = r.metrics()
    assert m["recovery_actions_confirmed"] == 1 and m["delivered_confirmed"] == 0  # booked is not delivered


def test_b_duplicate_ingestion(tmp_path):
    r = Run(tmp_path)
    r.webhook()
    r.poll()
    assert len(r.store.q("SELECT id FROM conversations")) == 1 and r.agent_messages() == 1
    r.say("tomorrow morning")
    r.say("yes")
    r.webhook()
    r.poll()
    assert r.writes() == ["reattempt"] and r.agent_messages() == 3


def test_c_multiple_attempts(tmp_path):
    r = Run(tmp_path)
    r.webhook()
    r.say("tomorrow morning")
    r.say("yes")
    first = r.cid
    r.fake.ndrs[AWB] = {**ndr(1), "ndr_id": "NDRT0002", "attempt_no": 2, "attempted_at": "2026-12-25T09:00:00Z"}
    r.fake.ship[AWB]["status"] = "NDR"
    r.webhook("NDRT0002")
    assert r.cid != first and r.conv["state"] == "AWAITING_RESPONSE" and r.agent_messages() == 4
    assert r.store.get(first)["outcome"] == "reattempt_scheduled"


def test_d_refusal_in_hinglish(tmp_path):
    r = Run(tmp_path, lang="hinglish")
    r.webhook()
    r.say("Mujhe ab delivery nahi chahiye")
    assert r.writes() == [] and r.conv["pending"]["action"] == "rto"
    r.say("haan")
    assert r.writes() == ["rto"] and r.conv["state"] == "REFUSED"
    assert r.metrics()["recovery_actions_attempted"] == 0


def test_e_ambiguous_confirmation(tmp_path):
    r = Run(tmp_path)
    r.webhook()
    r.say("tomorrow morning")
    again = r.say("okay")
    assert r.writes() == [] and "To confirm" in again[-1]
    r.say("yes")
    assert r.writes() == ["reattempt"]


def test_f_stop(tmp_path):
    r = Run(tmp_path)
    r.webhook()
    r.say("tomorrow morning")
    real = r.fake._route
    down = lambda method, path, *a: httpx.Response(503, json={}) if path.endswith("/opt-out") else real(method, path, *a)
    r.fake._route = down
    assert len(r.say("STOP")) == 1
    assert r.store.q("SELECT skey FROM suppressions")
    conv = r.conv
    assert (conv["state"], conv["pending"], conv["reminder_due_at"], conv["handoff_due_at"]) == ("OPTED_OUT", {}, None, None)
    for text in ("STOP", "tomorrow morning", "yes"):
        assert r.say(text) == []
    sent = r.agent_messages()
    r.c.app.state.agent.tick(force=True)
    r.webhook()
    r.poll()
    assert r.agent_messages() == sent and r.writes() == []
    assert not r.fake.ship[AWB]["opted_out"]  # the TMS never heard it, and nothing was sent anyway
    r.fake._route = real  # the TMS recovers
    r.c.app.state.agent.tick(force=True)
    assert r.writes() == ["opt-out"] and r.fake.ship[AWB]["opted_out"] and r.agent_messages() == sent
