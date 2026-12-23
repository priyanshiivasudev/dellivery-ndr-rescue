"""Two brands with different permissions and languages; brand-scoped metrics and operator access; privacy regressions."""
import json
import logging

import pytest

from app.api import metrics
from app.config import ConfigError, brand_config, get_settings, validate_settings
from app.fake_tms import FakeTMS
from app.opsview import _mins
from app.pii import install_log_masking, mask_text
from conftest import build_client, ndr

ALPHA = {"allowed_actions": ["reattempt"], "languages": ["en"], "rto_cost_inr": 100}
BETA = {"allowed_actions": ["reattempt", "prepaid", "rto"], "languages": ["hi", "en"]}


@pytest.fixture
def two_brands(tmp_path, monkeypatch):
    cfg = tmp_path / "brands.json"
    cfg.write_text(json.dumps({"default": {}, "brands": {"Alpha": ALPHA, "Beta": BETA}}))
    monkeypatch.setenv("BRAND_CONFIG_PATH", str(cfg))
    fake = FakeTMS([ndr(1, "COD_NOT_READY", brand="Alpha"), ndr(2, "COD_NOT_READY", brand="Beta"), ndr(3, brand="Alpha")])
    tokens = {"alpha-viewer-token-01": {"role": "viewer", "brands": ["Alpha"]}, "alpha-agent-token-001": {"role": "agent", "brands": ["Alpha"]}}
    c = build_client(tmp_path, fake=fake, ops_brand_tokens=tokens)

    def chat(n, *texts):
        cid = c.post("/api/eval/conversations", json={"awb": f"DLVT{n:04d}", "tms_api_key": "k"}).json()["conversation_id"]
        out = [c.post(f"/api/eval/conversations/{cid}/messages", json={"text": t}).json()["messages"] for t in texts]
        return cid, out

    c.chat = chat
    return c


def get(c, path, token="adm"):
    return c.get(path, headers={"x-ops-token": token})


def test_brands_get_only_their_allowed_actions_and_languages(two_brands):
    c = two_brands
    a, _ = c.chat(1, "I will pay online")
    b, _ = c.chat(2, "I will pay online", "yes")
    st = c.app.state.store
    assert st.get(a)["state"] == "ESCALATED" and not st.get(a)["pending"]
    assert st.get(b)["outcome"] == "switched_to_prepaid"
    assert [w["awb"] for w in c.fake.write_log] == ["DLVT0002"]
    _, out = c.chat(3, "कल सुबह आ जाइए")  # Alpha is English-only
    assert "To confirm" in out[0][0]["text"]


def test_brand_filtered_metrics_do_not_leak_other_brands(two_brands):
    c = two_brands
    st = c.app.state.store
    a, _ = c.chat(3, "kal subah", "haan")
    b, _ = c.chat(2, "I will pay online", "yes")
    st.add_llm_usage(a, 10, 1, 1.5)
    st.add_llm_usage(b, 500, 50, 40.0)
    alpha, beta, both = metrics(st, "Alpha"), metrics(st, "Beta"), metrics(st)
    assert alpha["llm"] == {"calls": 1, "tokens_in": 10, "tokens_out": 1, "cost_inr": 1.5}
    assert beta["llm"]["cost_inr"] == 40.0 and both["llm"]["cost_inr"] == 41.5
    assert alpha["tms_operations"]["total"] + beta["tms_operations"]["total"] == both["tms_operations"]["total"] == 2
    assert alpha["total_conversations"] == alpha["shipments_handled"] == 1 and list(alpha["by_brand"]) == ["Alpha"]
    assert alpha["potential_rto_saved_inr"] == 100 and beta["potential_rto_saved_inr"] == 175  # per-brand assumption
    assert alpha["estimated_rto_saved_inr"] == 0 and alpha["cost_per_rescue_inr"] is None


def test_refusals_count_as_resolved_time_but_not_recovery_time(two_brands):
    c = two_brands
    c.chat(2, "I don't want it", "yes")
    m = metrics(c.app.state.store, "Beta")
    assert m["resolved"] == 1 and m["time_to_resolve_min"]["count"] == 1 and m["time_to_recovery_min"]["count"] == 0
    assert _mins(None, "2026-01-01T00:00:00+00:00") is None and _mins("garbage", "also") is None
    assert _mins("2026-01-02T00:00:00+00:00", "2026-01-01T00:00:00+00:00") is None


def test_brand_limited_operators_cannot_cross_brands(two_brands):
    c = two_brands
    a, _ = c.chat(3, "kal subah")
    b, _ = c.chat(2, "I will pay online")
    seen = get(c, "/api/ops/conversations", "alpha-viewer-token-01").json()["conversations"]
    assert [x["id"] for x in seen] == [a]
    assert get(c, f"/api/ops/conversations/{b}", "alpha-viewer-token-01").status_code == 404
    assert c.post(f"/api/ops/conversations/{b}/takeover", headers={"x-ops-token": "alpha-agent-token-001"}).status_code == 404
    assert get(c, "/api/ops/metrics?brand=Beta", "alpha-viewer-token-01").status_code == 403
    assert list(get(c, "/api/ops/metrics", "alpha-viewer-token-01").json()["by_brand"]) == ["Alpha"]
    assert get(c, "/api/ops/events", "alpha-viewer-token-01").status_code == 403
    assert get(c, "/api/ops/shipments/DLVT0002/timeline", "alpha-viewer-token-01").json()["events"] == []


def test_console_list_filters_and_urgent_queue(two_brands):
    c = two_brands
    human, _ = c.chat(3, "I want to talk to a manager")
    waiting, _ = c.chat(2, "I will pay online")
    urgent = get(c, "/api/ops/conversations?urgent=true").json()["conversations"]
    assert [x["id"] for x in urgent] == [human] and "human_requested" in urgent[0]["priority_reasons"]
    c.app.state.store.x("UPDATE conversations SET last_customer_at='2000-01-01T00:00:00+00:00' WHERE id=?", (waiting,))
    urgent = get(c, "/api/ops/conversations?urgent=true").json()["conversations"]
    assert [x["id"] for x in urgent] == [human, waiting] and urgent[1]["priority_reasons"] == ["stuck_awaiting_confirmation"]
    assert urgent[1]["pending_action"] == "prepaid" and urgent[1]["status_label"] == "in_progress"
    assert [x["id"] for x in get(c, "/api/ops/conversations?escalation=customer_requested_human").json()["conversations"]] == [human]
    c.post(f"/api/eval/conversations/{waiting}/messages", json={"text": "yes"})
    done = get(c, "/api/ops/conversations?writeback=confirmed").json()["conversations"]
    assert [x["id"] for x in done] == [waiting] and done[0]["status_label"] == "action_confirmed_by_tms"


@pytest.mark.parametrize("content", ["not json", json.dumps({"brands": {"Plum": {"allowed_actions": ["refund"]}}}),
                                     json.dumps({"brands": {"Plum": {"languages": []}}}), None])
def test_untrustworthy_brand_config_fails_safe(tmp_path, monkeypatch, content):
    cfg = tmp_path / "brands.json"
    if content is not None:
        cfg.write_text(content)
    monkeypatch.setenv("BRAND_CONFIG_PATH", str(cfg))
    assert brand_config("Plum")["allowed_actions"] == [] and brand_config("Plum")["rto_requires_ops_review"]
    import dataclasses
    prod = dataclasses.replace(get_settings(), app_env="production", secret_key="x" * 32, ops_tokens={"a" * 20: "admin"})
    with pytest.raises(ConfigError, match="brand config"):
        validate_settings(prod)


def test_phone_formats_are_masked():
    for text in ("call 98765 43210", "987-654-3210", "+91 98765-43210", "my mail is a.b@x.co"):
        out = mask_text(text)
        assert "43210" not in out and "3210" not in out and "a.b@" not in out


def test_tracebacks_are_masked_in_logs(caplog):
    install_log_masking()
    with caplog.at_level(logging.ERROR):
        try:
            raise ValueError("bad phone 9876543210")
        except ValueError:
            logging.getLogger("t").exception("boom")
    assert "9876543210" not in caplog.text


class Spy:
    def __init__(self):
        self.calls = []

    def classify(self, conv, text, *a):
        self.calls.append(text)


def test_possible_addresses_never_reach_the_llm(world):
    world.agent.llm = spy = Spy()
    cid, _ = world.start(2)  # address workflow
    world.say(cid, "woh wali gali mein jo neela darwaza hai")
    cid2, _ = world.start(1)
    world.say(cid2, "send it to my sector colony wala flat whenever")
    assert spy.calls == []
    world.say(cid2, "hmm let us see how things go")
    assert spy.calls == ["hmm let us see how things go"]
