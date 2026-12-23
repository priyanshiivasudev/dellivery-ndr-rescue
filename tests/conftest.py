import json
import os
import sys
import tempfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ.setdefault("SECRET_KEY", "test-secret")

from app.config import get_settings  # noqa: E402
from app.db import Store  # noqa: E402
from app.engine import Agent  # noqa: E402
from app.fake_tms import FakeTMS  # noqa: E402
from app.tms import RateLimiter, TMSClient  # noqa: E402
from app.tools import ToolBox  # noqa: E402


def ndr(i, reason="CUSTOMER_NOT_REACHABLE", remark="Phone switched off, no answer at door", lang=None, brand="Plum"):
    return {"ndr_id": f"NDRT{i:04d}", "awb": f"DLVT{i:04d}", "brand": brand, "reason_code": reason, "courier_remark": remark,
            "attempt_no": 1, "attempted_at": "2026-12-22T10:00:00Z", "payment_mode": "COD", "cod_amount": 499,
            "customer": {"name": "Asha Verma", "phone": "9876543210", "preferred_language": lang},
            "address": {"line1": "12, MG Road", "city": "Pune", "pincode": "411001"}, "items": [{"sku": "S1", "name": "Kurta", "qty": 1}]}


@pytest.fixture
def world():
    """A fresh agent wired to an in-process fake TMS. Returns a namespace with helpers."""
    class W:
        pass
    w = W()
    w.fake = FakeTMS([ndr(1), ndr(2, "ADDRESS_ISSUE", "Address incomplete, house number missing"), ndr(3, "COD_NOT_READY", "Customer did not have cash"),
                      ndr(4, "CUSTOMER_REFUSED", "Customer says not ordered"), ndr(5, "FUTURE_DELIVERY_REQUESTED", "Customer asked to come later"),
                      ndr(6, "ADDRESS_ISSUE", "Could not locate, landmark needed"), ndr(7, "CUSTOMER_REFUSED", "Refused at door", brand="Snitch")])
    w.settings = get_settings()
    w.store = Store(tempfile.mktemp(suffix=".db"))
    w.make_tools = lambda fake=None: ToolBox(w.store, w.settings, lambda k: TMSClient(
        k, "http://fake", transport=(fake or w.fake).transport(), sleep=lambda x: None, limiter=RateLimiter(max_calls=10**9), max_retries=6))
    w.tools = w.make_tools()
    w.agent = Agent(w.store, w.tools, w.settings)
    w.start = lambda n, key="key-1": w.agent.start(f"DLVT{n:04d}", key)
    w.say = lambda cid, *texts: [w.agent.handle(cid, t) for t in texts]
    return w
