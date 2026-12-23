import dataclasses

import pytest

from app.config import ConfigError, get_settings, validate_settings
from conftest import build_client


def prod(**kw):
    base = dict(
        app_env="production",
        secret_key="a-long-random-secret-value",
        ops_tokens={"t" * 20: "admin"},
        webhook_secret="w" * 20,
        llm_api_key=None,
        llm_provider="anthropic",
        llm_base_url=None,
        llm_model="",
    )
    return dataclasses.replace(get_settings(), **{**base, **kw})


def test_valid_production_config_passes():
    assert validate_settings(prod()) == []


@pytest.mark.parametrize(
    "kw,needle",
    [
        (dict(secret_key=""), "SECRET_KEY"),
        (dict(secret_key="dev-insecure-secret-change-me"), "SECRET_KEY"),
        (dict(secret_key="short"), "SECRET_KEY"),
        (dict(ops_tokens={}), "OPS_ADMIN_TOKEN"),
        (dict(ops_tokens={"t" * 20: "viewer"}), "OPS_ADMIN_TOKEN"),
        (dict(ops_tokens={"short": "admin"}), "16 characters"),
        (dict(webhook_secret="short"), "WEBHOOK_SECRET"),
        (dict(app_env="staging"), "APP_ENV"),
        (dict(llm_provider="groq"), "LLM_PROVIDER"),
        (dict(llm_api_key="key-value-123", llm_model=""), "LLM_MODEL"),
        (dict(llm_api_key="key-value-123", llm_provider="openai", llm_model="m", llm_base_url="http://insecure.example"), "https"),
    ],
)
def test_unsafe_production_config_fails_closed_without_leaking_secrets(kw, needle):
    s = prod(**kw)
    with pytest.raises(ConfigError) as e:
        validate_settings(s)
    assert needle in str(e.value)
    for secret in ("a-long-random-secret-value", "t" * 20, "w" * 20, kw.get("llm_api_key") or "\0"):
        assert secret not in str(e.value)


def test_missing_webhook_secret_only_warns_at_startup_but_endpoint_fails_closed():
    assert any("WEBHOOK_SECRET" in w for w in validate_settings(prod(webhook_secret=None)))


def test_app_refuses_to_start_with_unsafe_production_config(tmp_path):
    with pytest.raises(ConfigError):
        build_client(tmp_path, app_env="production", secret_key="", ops_tokens={})


def test_groq_style_configuration_is_read_from_the_environment(monkeypatch):
    for k, v in {"LLM_PROVIDER": "openai", "LLM_API_KEY": "gsk_placeholder", "LLM_BASE_URL": "https://api.groq.com/openai/v1", "LLM_MODEL": "openai/gpt-oss-20b"}.items():
        monkeypatch.setenv(k, v)
    s = get_settings()
    assert (s.llm_provider, s.llm_base_url, s.llm_model, s.llm_enabled) == ("openai", "https://api.groq.com/openai/v1", "openai/gpt-oss-20b", True)
    from app.llm import LLMNLU

    assert LLMNLU(None, s).url == "https://api.groq.com/openai/v1/chat/completions"
    body, headers = LLMNLU(None, s)._request("hi")
    assert body["model"] == "openai/gpt-oss-20b" and headers["authorization"] == "Bearer gsk_placeholder"
