import json

import httpx
import pytest

from app.tms import RateLimiter, TMSAmbiguousWrite, TMSClient, TMSError, TMSUnavailable


def client(handler, **kw):
    sleeps = []
    c = TMSClient("k", "http://t", transport=httpx.MockTransport(handler), sleep=sleeps.append,
                  limiter=RateLimiter(max_calls=10**9), **kw)
    c.sleeps = sleeps
    return c


def test_retries_5xx_with_exponential_backoff_then_succeeds():
    calls = []

    def h(req):
        calls.append(1)
        return httpx.Response(500, json={}) if len(calls) < 3 else httpx.Response(200, json={"awb": "A"})

    c = client(h)
    assert c.get_shipment("A")["awb"] == "A"
    assert len(calls) == 3 and len(c.sleeps) == 2 and c.sleeps[1] > c.sleeps[0] * 0.9


def test_429_honours_retry_after_and_does_not_consume_retries():
    n = {"i": 0}

    def h(req):
        n["i"] += 1
        return httpx.Response(429, headers={"Retry-After": "2"}, json={}) if n["i"] < 4 else httpx.Response(200, json={"ok": 1})

    sleeps = []
    lim = RateLimiter(max_calls=10**9, sleep=sleeps.append)
    c = TMSClient("k", "http://t", transport=httpx.MockTransport(h), sleep=lambda s: None, limiter=lim, max_retries=1)
    assert c.get_shipment("A") == {"ok": 1}
    assert any(s >= 1.5 for s in sleeps)


def test_pagination_follows_next_page():
    def h(req):
        p = int(req.url.params["page"])
        return httpx.Response(200, json={"data": [{"awb": f"A{p}"}], "next_page": p + 1 if p < 3 else None})

    assert [r["awb"] for r in client(h).list_ndr()] == ["A1", "A2", "A3"]


def test_write_sends_idempotency_key_and_reuses_it_on_retry():
    keys = []

    def h(req):
        keys.append(req.headers.get("Idempotency-Key"))
        return httpx.Response(500, json={}) if len(keys) < 3 else httpx.Response(200, json={"status": "REATTEMPT_SCHEDULED"})

    c = client(h)
    c.reattempt("A", "2026-12-24", "morning", "n", "key-123")
    assert keys == ["key-123"] * 3


def test_write_with_unknown_outcome_raises_ambiguous_not_unavailable():
    c = client(lambda r: httpx.Response(500, json={}), max_retries=2)
    with pytest.raises(TMSAmbiguousWrite):
        c.switch_prepaid("A", "k1")
    with pytest.raises(TMSUnavailable):
        c.get_shipment("A")


def test_4xx_is_definitive_and_not_retried():
    n = []

    def h(req):
        n.append(1)
        return httpx.Response(400, json={"error": {"code": "BAD_DATE", "message": "x"}})

    with pytest.raises(TMSError) as e:
        client(h).reattempt("A", "2020-01-01", "morning", "", "k")
    assert e.value.code == "BAD_DATE" and len(n) == 1


def test_rate_limiter_sliding_window_never_exceeds_limit():
    t = {"now": 0.0}
    slept = []

    def sleep(s):
        slept.append(s)
        t["now"] += s

    lim = RateLimiter(max_calls=5, per=60, clock=lambda: t["now"], sleep=sleep)
    stamps = []
    for _ in range(12):
        lim.acquire()
        stamps.append(t["now"])
    # in any 60s window there are at most 5 calls
    for i, s in enumerate(stamps):
        assert len([x for x in stamps if s <= x < s + 60]) <= 5
    assert sum(slept) >= 60
