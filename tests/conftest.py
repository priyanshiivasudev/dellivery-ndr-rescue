import os
import sys
import tempfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("APP_ENV", "development")
os.environ.setdefault("LLM_PRICE_IN_USD_PER_MTOK", "1")  # test figures, not any provider's price
os.environ.setdefault("LLM_PRICE_OUT_USD_PER_MTOK", "5")

from app.config import get_settings  # noqa: E402
from app.db import Store  # noqa: E402
from app.engine import Agent  # noqa: E402
from app.fake_tms import FakeTMS  # noqa: E402
from app.tms import RateLimiter, TMSClient  # noqa: E402
from app.tools import ToolBox  # noqa: E402

# Run the whole suite against PostgreSQL:  TEST_DATABASE_URL=postgresql://... pytest
# Each test database path becomes its own schema, so the tests stay isolated and "restarts" see the same data.
PG_URL = os.environ.get("TEST_DATABASE_URL")
if PG_URL:
    import hashlib
    import psycopg

    _sqlite_init = Store.__init__

    def _pg_init(self, path):
        schema = "t_" + hashlib.sha1(str(path).encode()).hexdigest()[:20]
        with psycopg.connect(PG_URL, autocommit=True) as c:
            c.execute(f"CREATE SCHEMA IF NOT EXISTS {schema}")
        sep = "&" if "?" in PG_URL else "?"
        _sqlite_init(self, f"{PG_URL}{sep}options=-csearch_path%3D{schema}")

    Store.__init__ = _pg_init


def ndr(i, reason="CUSTOMER_NOT_REACHABLE", remark="Phone switched off, no answer at door", lang=None, brand="Plum"):
    return {
        "ndr_id": f"NDRT{i:04d}",
        "awb": f"DLVT{i:04d}",
        "brand": brand,
        "reason_code": reason,
        "courier_remark": remark,
        "attempt_no": 1,
        "attempted_at": "2026-12-22T10:00:00Z",
        "payment_mode": "COD",
        "cod_amount": 499,
        "customer": {"name": "Asha Verma", "phone": "9876543210", "preferred_language": lang},
        "address": {"line1": "12, MG Road", "city": "Pune", "pincode": "411001"},
        "items": [{"sku": "S1", "name": "Kurta", "qty": 1}],
    }


@pytest.fixture
def world():
    """A fresh agent wired to an in-process fake TMS. Returns a namespace with helpers."""

    class W:
        pass

    w = W()
    w.fake = FakeTMS(
        [
            ndr(1),
            ndr(2, "ADDRESS_ISSUE", "Address incomplete, house number missing"),
            ndr(3, "COD_NOT_READY", "Customer did not have cash"),
            ndr(4, "CUSTOMER_REFUSED", "Customer says not ordered"),
            ndr(5, "FUTURE_DELIVERY_REQUESTED", "Customer asked to come later"),
            ndr(6, "ADDRESS_ISSUE", "Could not locate, landmark needed"),
            ndr(7, "CUSTOMER_REFUSED", "Refused at door", brand="Snitch"),
        ]
    )
    w.settings = get_settings()
    w.store = Store(tempfile.mktemp(suffix=".db"))
    w.make_tools = lambda fake=None: ToolBox(
        w.store,
        w.settings,
        lambda k: TMSClient(k, "http://fake", transport=(fake or w.fake).transport(), sleep=lambda x: None, limiter=RateLimiter(max_calls=10**9), max_retries=6),
    )
    w.tools = w.make_tools()
    w.agent = Agent(w.store, w.tools, w.settings)
    w.start = lambda n, key="key-1": w.agent.start(f"DLVT{n:04d}", key)
    w.say = lambda cid, *texts: [w.agent.handle(cid, t) for t in texts]
    return w


def build_client(tmp_path, fake=None, transport_wrap=None, **overrides):
    """A TestClient over the real app, wired to the fake TMS. Settings overrides are applied with dataclasses.replace."""
    import dataclasses
    from fastapi.testclient import TestClient
    from app.api import create_app

    fake = fake or FakeTMS([ndr(1), ndr(2, "ADDRESS_ISSUE", "Address incomplete, house number missing")])
    base = dict(
        eval_enabled=True,
        db_path=str(tmp_path / "t.db"),
        ops_tokens={"adm": "admin", "agt": "agent", "vwr": "viewer"},
        app_env="development",
        webhook_secret=None,
        tms_default_key="k",
    )
    if overrides.get("app_env") == "production" and "ops_tokens" not in overrides:
        base["ops_tokens"] = {"admin-token-0123456789": "admin", "viewer-token-0123456789": "viewer"}
    s = dataclasses.replace(get_settings(), **{**base, **overrides})

    def factory(k):
        t = fake.transport()
        return TMSClient(k, "http://f", transport=transport_wrap(t) if transport_wrap else t, sleep=lambda x: None, limiter=RateLimiter(max_calls=10**9), max_retries=2)

    c = TestClient(create_app(s, factory, background=False))
    c.fake, c.settings = fake, s
    return c
