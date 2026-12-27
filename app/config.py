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
    llm_api_key: str | None  # the LLM API key (Anthropic, or any OpenAI-compatible provider)
    llm_provider: str  # anthropic | openai (OpenAI-compatible: Groq, OpenRouter, Gemini, ...)
    llm_base_url: str | None
    llm_model: str
    llm_price_in_usd_per_mtok: float
    llm_price_out_usd_per_mtok: float
    usd_inr: float
    reminder_after_s: int
    handoff_after_reminder_s: int
    ops_tokens: dict  # token -> role (all brands)
    ops_brand_tokens: dict  # token -> {"role", "brands"}: limited to those brands
    rto_cost_inr: float  # ASSUMPTION used for savings estimates, never a measured figure
    secret_key: str
    poll_enabled: bool
    poll_interval_s: int
    support_contact: str
    tms_rate_per_min: int
    tms_timeout_s: float
    tms_max_retries: int
    app_env: str  # "production" (default, fail-closed) | "development"
    webhook_secret: str | None
    trust_proxy: bool  # read the client IP from X-Forwarded-For (set on Render)
    public_rate_per_min: int  # per-IP limit on the public eval/chat endpoints
    conv_rate_per_min: int  # per-conversation limit on public message endpoints
    max_body_bytes: int
    event_max_attempts: int
    event_stale_s: int  # a 'processing' event older than this is considered crashed and is retried
    automation: str = "on"  # guarded | on | off: see app/safety.py
    storage_ephemeral: bool = False  # the database does not survive a restart (shown in the console)
    llm_price_known: bool = True  # False: no price configured, so AI cost is reported as unavailable, never as zero
    # real phone channels: all off unless configured (app/whatsapp.py, app/voice.py, app/outreach.py)
    whatsapp_token: str | None = None
    whatsapp_phone_id: str | None = None
    whatsapp_app_secret: str | None = None
    whatsapp_verify_token: str | None = None
    whatsapp_templates: tuple = ()  # approved by the provider, as "name:language"
    twilio_sid: str | None = None
    twilio_token: str | None = None
    twilio_from: str | None = None
    public_base_url: str | None = None
    twilio_trial: bool = False  # trial account: Twilio's template message instead of our script
    voice_test_number: str | None = None  # every voice call goes here instead of to the customer
    outreach_allowlist: frozenset = frozenset()  # last 10 digits
    outreach_allow_all: bool = False
    geocoder: str = "off"  # off | indiapost | nominatim (app/geocode.py)
    high_value_inr: float = 2000.0  # COD amount from which an escalation is raised in priority

    @property
    def llm_enabled(self) -> bool:
        return bool(self.llm_api_key) and _bool("LLM_ENABLED", True)


def _ops_tokens() -> dict:
    tokens = {}
    for env, role in (("OPS_ADMIN_TOKEN", "admin"), ("OPS_AGENT_TOKEN", "agent"), ("OPS_VIEWER_TOKEN", "viewer")):
        v = os.getenv(env)
        if v:
            tokens[v] = role
    return tokens


def _ops_brand_tokens() -> dict:
    """OPS_BRAND_TOKENS='{"<token>": {"role": "viewer", "brands": ["Plum"]}}'. Anything malformed stops startup."""
    raw = os.getenv("OPS_BRAND_TOKENS")
    if not raw:
        return {}
    try:
        data = json.loads(raw)
        out = {t: {"role": v["role"], "brands": list(v["brands"])} for t, v in data.items()}
        assert all(v["role"] in ("viewer", "agent") and v["brands"] and len(t) >= 16 for t, v in out.items())
        return out
    except (ValueError, KeyError, TypeError, AttributeError, AssertionError):
        raise ConfigError("OPS_BRAND_TOKENS must map tokens of 16+ characters to {role: viewer|agent, brands: [..]}") from None


def get_settings() -> Settings:
    return Settings(
        tms_base_url=os.getenv("TMS_BASE_URL", "https://d2fx6o52qv8n2b.cloudfront.net").rstrip("/"),
        tms_default_key=os.getenv("TMS_API_KEY") or None,
        db_path=os.getenv("DATABASE_URL") or os.getenv("DB_PATH", str(ROOT / "data" / "ndr.db")),
        eval_enabled=_bool("EVAL_ENDPOINTS_ENABLED", False),
        llm_api_key=os.getenv("LLM_API_KEY") or os.getenv("ANTHROPIC_API_KEY") or None,
        llm_provider=(os.getenv("LLM_PROVIDER") or ("openai" if os.getenv("LLM_BASE_URL") else "anthropic")).lower(),
        llm_base_url=os.getenv("LLM_BASE_URL") or None,
        llm_model=os.getenv("LLM_MODEL", "claude-haiku-5-5" if not os.getenv("LLM_BASE_URL") else ""),
        # Prices are configuration, not facts baked into code: set them to your contract rates.
        llm_price_in_usd_per_mtok=float(os.getenv("LLM_PRICE_IN_USD_PER_MTOK") or "0"),
        llm_price_out_usd_per_mtok=float(os.getenv("LLM_PRICE_OUT_USD_PER_MTOK") or "0"),
        usd_inr=float(os.getenv("USD_INR", "85")),
        reminder_after_s=_int("REMINDER_AFTER_SECONDS", 1800),
        handoff_after_reminder_s=_int("HANDOFF_AFTER_REMINDER_SECONDS", 3600),
        ops_tokens=_ops_tokens(),
        ops_brand_tokens=_ops_brand_tokens(),
        rto_cost_inr=float(os.getenv("RTO_COST_INR", "175")),
        secret_key=os.getenv("SECRET_KEY", ""),
        poll_enabled=_bool("POLL_ENABLED", False),
        poll_interval_s=_int("POLL_INTERVAL_SECONDS", 120),
        support_contact=os.getenv("SUPPORT_CONTACT", "the Dellivery support team"),
        tms_rate_per_min=_int("TMS_RATE_PER_MIN", 28),  # the TMS limit is 30; keep a margin
        tms_timeout_s=float(os.getenv("TMS_TIMEOUT_SECONDS", "10")),
        tms_max_retries=_int("TMS_MAX_RETRIES", 5),
        app_env=(os.getenv("APP_ENV") or "production").strip().lower(),
        webhook_secret=os.getenv("WEBHOOK_SECRET") or None,
        trust_proxy=_bool("TRUST_PROXY", False),
        public_rate_per_min=_int("PUBLIC_RATE_PER_MIN", 1200),
        conv_rate_per_min=_int("CONV_RATE_PER_MIN", 120),
        max_body_bytes=_int("MAX_BODY_BYTES", 65536),
        event_max_attempts=_int("EVENT_MAX_ATTEMPTS", 5),
        event_stale_s=_int("EVENT_STALE_SECONDS", 300),
        automation=(os.getenv("AUTOMATION") or ("on" if (os.getenv("APP_ENV") or "production").strip().lower() == "development" else "guarded")).strip().lower(),
        storage_ephemeral=_bool("STORAGE_EPHEMERAL", not os.getenv("DATABASE_URL")),
        llm_price_known=bool(os.getenv("LLM_PRICE_IN_USD_PER_MTOK") and os.getenv("LLM_PRICE_OUT_USD_PER_MTOK")),
        high_value_inr=float(os.getenv("HIGH_VALUE_INR", "2000")),
        whatsapp_token=os.getenv("WHATSAPP_TOKEN") or None,
        whatsapp_phone_id=os.getenv("WHATSAPP_PHONE_NUMBER_ID") or None,
        whatsapp_app_secret=os.getenv("WHATSAPP_APP_SECRET") or None,
        whatsapp_verify_token=os.getenv("WHATSAPP_VERIFY_TOKEN") or None,
        whatsapp_templates=tuple(t.strip() for t in os.getenv("WHATSAPP_APPROVED_TEMPLATES", "").split(",") if ":" in t),
        twilio_sid=os.getenv("TWILIO_ACCOUNT_SID") or None,
        twilio_token=os.getenv("TWILIO_AUTH_TOKEN") or None,
        twilio_from=os.getenv("TWILIO_FROM_NUMBER") or None,
        public_base_url=(os.getenv("PUBLIC_BASE_URL") or "").rstrip("/") or None,
        voice_test_number=os.getenv("VOICE_TEST_NUMBER") or None,
        twilio_trial=_bool("TWILIO_TRIAL", False),
        outreach_allowlist=frozenset(d[-10:] for d in ("".join(c for c in n if c.isdigit()) for n in os.getenv("OUTREACH_ALLOWLIST", "").split(",")) if len(d) >= 10),
        outreach_allow_all=_bool("OUTREACH_ALLOW_ALL", False),
        geocoder=(os.getenv("GEOCODER") or "off").strip().lower(),
    )


class ConfigError(RuntimeError):
    """Raised at startup for unsafe or inconsistent configuration. Messages never contain secret values."""


INSECURE_SECRETS = {"", "dev-insecure-secret-change-me", "test-secret", "changeme", "secret"}


def validate_settings(s: Settings) -> list[str]:
    """Fail closed. Returns non-fatal warnings; raises ConfigError for anything unsafe in production."""
    errors: list[str] = []
    warnings: list[str] = []
    prod = s.app_env == "production"
    (errors if prod else warnings).extend(f"brand config: {p}" for p in brand_config_errors())
    if s.app_env not in ("production", "development"):
        errors.append("APP_ENV must be 'production' or 'development'")
    whatsapp = (s.whatsapp_token, s.whatsapp_phone_id, s.whatsapp_app_secret, s.whatsapp_verify_token)
    if any(whatsapp) and not all(whatsapp):
        errors.append("WhatsApp needs WHATSAPP_TOKEN, WHATSAPP_PHONE_NUMBER_ID, WHATSAPP_APP_SECRET and WHATSAPP_VERIFY_TOKEN together")
    voice = (s.twilio_sid, s.twilio_token, s.twilio_from, s.public_base_url)
    if any(voice[:3]) and not all(voice):
        errors.append("voice calls need TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN, TWILIO_FROM_NUMBER and PUBLIC_BASE_URL together")
    if s.public_base_url and not s.public_base_url.startswith("https://"):
        errors.append("PUBLIC_BASE_URL must be an https:// URL")
    if s.voice_test_number and len("".join(ch for ch in s.voice_test_number if ch.isdigit())) < 10:
        errors.append("VOICE_TEST_NUMBER must be a phone number with at least 10 digits")
    if (s.whatsapp_token or (s.twilio_sid and not s.voice_test_number)) and not (s.outreach_allowlist or s.outreach_allow_all):
        warnings.append("a phone channel is configured but OUTREACH_ALLOWLIST is empty: no number will be contacted")
    if s.geocoder not in ("off", "indiapost", "nominatim"):
        errors.append("GEOCODER must be 'off', 'indiapost' or 'nominatim'")
    if s.automation not in ("guarded", "on", "off"):
        errors.append("AUTOMATION must be 'guarded', 'on' or 'off'")
    if s.llm_provider not in ("anthropic", "openai"):
        errors.append("LLM_PROVIDER must be 'anthropic' or 'openai' (use 'openai' for Groq and other OpenAI-compatible APIs)")
    if s.llm_api_key:
        if not s.llm_model:
            errors.append("LLM_MODEL is required when an LLM API key is set")
        if s.llm_base_url and not (s.llm_base_url.startswith("https://") or (not prod and s.llm_base_url.startswith("http://"))):
            errors.append("LLM_BASE_URL must be an https:// URL")
    elif s.llm_base_url or os.getenv("LLM_PROVIDER"):
        warnings.append("LLM provider settings are present but no LLM_API_KEY: the rule-based NLU will be used")
    if prod:
        if s.secret_key in INSECURE_SECRETS or len(s.secret_key) < 16:
            errors.append("SECRET_KEY must be set to a random value of at least 16 characters in production (it encrypts stored TMS API keys)")
        if not any(r == "admin" for r in s.ops_tokens.values()):
            errors.append("OPS_ADMIN_TOKEN must be set in production (the ops console and API must not be open)")
        if any(len(t) < 16 for t in s.ops_tokens):
            errors.append("ops tokens must be at least 16 characters in production")
        if s.webhook_secret is not None and len(s.webhook_secret) < 16:
            errors.append("WEBHOOK_SECRET must be at least 16 characters")
        if not s.webhook_secret:
            warnings.append("WEBHOOK_SECRET is not set: the TMS webhook endpoint will reject every request (fail-closed)")
    elif not s.secret_key or s.secret_key in INSECURE_SECRETS:
        warnings.append("development mode: using an insecure SECRET_KEY")
    if errors:
        raise ConfigError("invalid configuration: " + "; ".join(errors))
    return warnings


DEFAULT_BRAND = {
    "tone": "friendly",  # friendly | formal
    "allowed_actions": ["reattempt", "address", "prepaid", "rto"],
    "languages": ["en", "hinglish", "hi", "ta"],
    "reminder_after_seconds": None,  # None = global default
    "agent_name": "Dellivery assistant",
    "rto_requires_ops_review": False,  # True: a confirmed refusal goes to a human instead of writing RTO to the TMS
    "rto_cost_inr": None,  # ASSUMED return-freight cost per RTO for savings estimates; None = RTO_COST_INR
}
# used whenever configuration cannot be trusted: chat and escalate, but never change a shipment on its own
SAFE_BRAND = {**DEFAULT_BRAND, "allowed_actions": [], "rto_requires_ops_review": True}
ACTIONS, LANGUAGES, TONES = {"reattempt", "address", "prepaid", "rto"}, {"en", "hinglish", "hi", "ta"}, {"friendly", "formal"}


def brand_problems(cfg) -> list[str]:
    """What is wrong with one brand section (or the default section)."""
    if not isinstance(cfg, dict):
        return ["section must be an object"]
    bad = [f"unknown setting '{k}'" for k in cfg if k not in DEFAULT_BRAND]
    for key, allowed in (("allowed_actions", ACTIONS), ("languages", LANGUAGES)):
        v = cfg.get(key)
        if key in cfg and not (isinstance(v, list) and set(map(str, v)) <= allowed and (v or key == "allowed_actions")):
            bad.append(f"{key} must be a list drawn from {sorted(allowed)}")
    if "tone" in cfg and cfg["tone"] not in TONES:
        bad.append(f"tone must be one of {sorted(TONES)}")
    if "rto_requires_ops_review" in cfg and not isinstance(cfg["rto_requires_ops_review"], bool):
        bad.append("rto_requires_ops_review must be true or false")
    for key in ("reminder_after_seconds", "rto_cost_inr"):
        v = cfg.get(key)
        if v is not None and (isinstance(v, bool) or not isinstance(v, (int, float)) or v <= 0):
            bad.append(f"{key} must be a positive number")
    return bad


def _brand_file() -> dict | None:
    path = Path(os.getenv("BRAND_CONFIG_PATH", str(ROOT / "config" / "brands.json")))
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and isinstance(data.get("brands", {}), dict) else None


def brand_config_errors() -> list[str]:
    data = _brand_file()
    if data is None:
        return ["brand configuration file is missing or not valid JSON"]
    sections = {"default": data.get("default", {}), **data.get("brands", {})}
    return [f"{name}: {p}" for name, cfg in sections.items() for p in brand_problems(cfg)]


def brand_config(brand: str) -> dict:
    """Per-brand configuration (G2): tone, allowed actions, languages, reminder delay. A brand that is not listed gets the
    default section; a missing or invalid file or section gets SAFE_BRAND."""
    data = _brand_file()
    if data is None:
        return dict(SAFE_BRAND)
    default, own = data.get("default", {}), data.get("brands", {}).get(brand, {})
    if brand_problems(default) or brand_problems(own):
        return dict(SAFE_BRAND)
    return {**DEFAULT_BRAND, **default, **own}
