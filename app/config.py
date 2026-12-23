"""Runtime configuration. Everything comes from environment variables; secrets never get logged."""
from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _bool(name: str, default: bool = False) -> bool:
    v = os.getenv(name)
    return default if v is None else v.strip().lower() in ("1", "true", "yes", "on")


def _int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, default))
    except ValueError:
        return default


@dataclass(frozen=True)
class Settings:
    tms_base_url: str
    tms_default_key: str | None
    db_path: str
    eval_enabled: bool
    anthropic_key: str | None  # the LLM API key (Anthropic, or any OpenAI-compatible provider)
    llm_provider: str  # anthropic | openai (OpenAI-compatible: Groq, OpenRouter, Gemini, ...)
    llm_base_url: str | None
    llm_model: str
    llm_price_in_usd_per_mtok: float
    llm_price_out_usd_per_mtok: float
    usd_inr: float
    reminder_after_s: int
    handoff_after_reminder_s: int
    ops_tokens: dict  # token -> role
    secret_key: str
    poll_enabled: bool
    poll_interval_s: int
    support_contact: str
    tms_rate_per_min: int
    tms_timeout_s: float
    tms_max_retries: int

    @property
    def llm_enabled(self) -> bool:
        return bool(self.anthropic_key) and _bool("LLM_ENABLED", True)


def _ops_tokens() -> dict:
    tokens = {}
    for env, role in (("OPS_ADMIN_TOKEN", "admin"), ("OPS_AGENT_TOKEN", "agent"), ("OPS_VIEWER_TOKEN", "viewer")):
        v = os.getenv(env)
        if v:
            tokens[v] = role
    return tokens


def get_settings() -> Settings:
    return Settings(
        tms_base_url=os.getenv("TMS_BASE_URL", "https://d2fx6o52qv8n2b.cloudfront.net").rstrip("/"),
        tms_default_key=os.getenv("TMS_API_KEY") or None,
        db_path=os.getenv("DB_PATH", str(ROOT / "data" / "ndr.db")),
        eval_enabled=_bool("EVAL_ENDPOINTS_ENABLED", False),
        anthropic_key=os.getenv("LLM_API_KEY") or os.getenv("ANTHROPIC_API_KEY") or None,
        llm_provider=(os.getenv("LLM_PROVIDER") or ("openai" if os.getenv("LLM_BASE_URL") else "anthropic")).lower(),
        llm_base_url=os.getenv("LLM_BASE_URL") or None,
        llm_model=os.getenv("LLM_MODEL", "claude-haiku-5-5" if not os.getenv("LLM_BASE_URL") else ""),
        # Prices are configuration, not facts baked into code: set them to your contract rates.
        llm_price_in_usd_per_mtok=float(os.getenv("LLM_PRICE_IN_USD_PER_MTOK", "0.0" if os.getenv("LLM_BASE_URL") else "1.0")),
        llm_price_out_usd_per_mtok=float(os.getenv("LLM_PRICE_OUT_USD_PER_MTOK", "0.0" if os.getenv("LLM_BASE_URL") else "5.0")),
        usd_inr=float(os.getenv("USD_INR", "85")),
        reminder_after_s=_int("REMINDER_AFTER_SECONDS", 1800),
        handoff_after_reminder_s=_int("HANDOFF_AFTER_REMINDER_SECONDS", 3600),
        ops_tokens=_ops_tokens(),
        secret_key=os.getenv("SECRET_KEY", ""),
        poll_enabled=_bool("POLL_ENABLED", False),
        poll_interval_s=_int("POLL_INTERVAL_SECONDS", 120),
        support_contact=os.getenv("SUPPORT_CONTACT", "the Dellivery support team"),
        tms_rate_per_min=_int("TMS_RATE_PER_MIN", 28),  # the TMS limit is 30; keep a margin
        tms_timeout_s=float(os.getenv("TMS_TIMEOUT_SECONDS", "10")),
        tms_max_retries=_int("TMS_MAX_RETRIES", 5),
    )


DEFAULT_BRAND = {
    "tone": "friendly",  # friendly | formal
    "allowed_actions": ["reattempt", "address", "prepaid", "rto"],
    "languages": ["en", "hinglish", "hi", "ta"],
    "reminder_after_seconds": None,  # None = global default
    "agent_name": "Dellivery assistant",
}


def brand_config(brand: str) -> dict:
    """Per-brand configuration (G2): tone, allowed actions, languages, reminder delay."""
    cfg = dict(DEFAULT_BRAND)
    path = Path(os.getenv("BRAND_CONFIG_PATH", str(ROOT / "config" / "brands.json")))
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        cfg.update(data.get("default", {}))
        cfg.update(data.get("brands", {}).get(brand, {}))
    except (OSError, ValueError):
        pass
    return cfg
