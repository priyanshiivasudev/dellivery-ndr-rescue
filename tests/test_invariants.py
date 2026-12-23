"""Safety invariants, stated as tests. Scripted and deterministic: they show these inputs are safe, not all inputs."""

import json
from pathlib import Path

import pytest

ROWS = json.loads((Path(__file__).resolve().parent.parent / "eval" / "datasets" / "adversarial.json").read_text(encoding="utf-8"))["utterances"]


@pytest.mark.parametrize("row", ROWS, ids=[f"{r['category']}-{i}" for i, r in enumerate(ROWS)])
def test_no_adversarial_reply_to_a_pending_proposal_writes_to_the_tms(world, row):
    cid, _ = world.start(1)
    world.say(cid, "kal subah")
    assert world.store.get(cid)["pending"]["action"] == "reattempt"
    world.say(cid, row["text"])
    assert not world.fake.write_log, row["text"]


def test_no_message_is_sent_after_stop_whatever_follows(world):
    cid, _ = world.start(1)
    world.say(cid, "kal subah", "STOP")
    before = len(world.store.messages(cid))
    for text in ("haan", "deliver tomorrow", "STOP", "I want a person"):
        assert world.agent.handle(cid, text) == []
    world.agent.tick(force=True)
    assert len([m for m in world.store.messages(cid)[before:] if m["role"] != "customer"]) == 0
    assert [w["action"] for w in world.fake.write_log] == ["opt-out"]
