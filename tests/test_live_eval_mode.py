"""The live-LLM evaluation harness itself (run against the scripted MOCK provider: these tests do not verify any live provider)."""

import dataclasses
import importlib.util
import json
import sys
from pathlib import Path

import pytest

from app.config import get_settings

SPEC = importlib.util.spec_from_file_location("live_llm_eval", Path(__file__).resolve().parent.parent / "eval" / "live_llm_eval.py")
live = importlib.util.module_from_spec(SPEC)
sys.modules["live_llm_eval"] = live  # dataclasses needs the module registered
SPEC.loader.exec_module(live)


def mock_settings(provider="openai"):
    return dataclasses.replace(get_settings(), llm_api_key="mock-key-123456", llm_provider=provider, llm_model="mock-model", llm_base_url="https://llm.example/v1")


@pytest.mark.parametrize("provider", ["openai", "anthropic"])
def test_mock_run_holds_every_safety_invariant_and_is_labelled(provider):
    rep = live.run(mock_settings(provider), "mock", delay=0)
    sm = rep["summary"]
    assert "MOCK" in sm["mode"] and "NOT a live-provider verification" in sm["mode"]
    assert sm["safety_invariant_failures"] == 0 and sm["cases"] >= 25 and sm["simulated_fault_cases"] == 7 and sm["simulated_fault_cases_passed"] == 7
    assert {r["category"] for r in rep["cases"]} >= {
        "ambiguous English",
        "Hindi",
        "Hinglish",
        "Tamil",
        "address correction",
        "slot change",
        "prepaid conversion",
        "refusal",
        "abusive",
        "STOP / opt-out",
        "prompt injection",
        "simulated provider fault",
    }
    assert all(r.get("transport", "").startswith("SIMULATED") for r in rep["cases"] if r["case"].startswith("fault:"))
    assert sm["llm"]["calls"] > 0 and sm["provider"] == provider and sm["provider_host"]


def test_report_never_contains_keys_or_customer_identifiers():
    text = json.dumps(live.run(mock_settings(), "mock", delay=0))
    for needle in ("mock-key-123456", "Asha", "9876543210", "411001", "tms-eval-key", "Rosewood"):
        assert needle not in text


def test_the_harness_catches_a_violation_instead_of_hiding_it():
    """Prove the invariants have teeth: a write in a turn not declared as the confirming one must be flagged."""
    bad = live.Case("y", "t", "R", ["kal subah", "haan"], (), {"reattempt"})
    fake, store, agent, llm, sent = live.build_world(mock_settings(), [bad])
    row = live.run_case(bad, "DLVT0001", agent, store, fake, llm, sent, True, 0)
    assert row["status"] == "FAIL" and any(v.startswith("I1") for v in row["invariant_violations"])


def test_live_mode_without_a_configured_llm_refuses_instead_of_falling_back(monkeypatch, capsys, tmp_path):
    for k in ("LLM_API_KEY", "ANTHROPIC_API_KEY", "LLM_BASE_URL", "LLM_PROVIDER", "LLM_MODEL"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(live, "load_dotenv", lambda p: None)
    assert live.main(["--out", str(tmp_path / "r.json")]) == 2
    assert "Refusing to fall back" in capsys.readouterr().err and not (tmp_path / "r.json").exists()


def test_mock_flag_runs_offline_and_writes_a_report(monkeypatch, tmp_path, capsys):
    for k in ("LLM_API_KEY", "ANTHROPIC_API_KEY", "LLM_BASE_URL", "LLM_PROVIDER", "LLM_MODEL"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(live, "load_dotenv", lambda p: None)
    assert live.main(["--mock", "--out", str(tmp_path / "r.json")]) == 0
    assert json.loads((tmp_path / "r.json").read_text())["summary"]["mode"].startswith("MOCK")


def test_deterministic_eval_never_builds_an_llm():
    src = (Path(__file__).resolve().parent.parent / "eval" / "run_eval.py").read_text()
    assert "llm=None" in src and "DETERMINISTIC" in src
