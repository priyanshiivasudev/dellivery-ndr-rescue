"""TMS client (M2): rate limiting, retries with backoff, pagination, idempotent writes.

Design rules
* Reads are retried freely on 5xx / 429 / timeouts.
* Every write carries an Idempotency-Key and is retried ONLY with that same key, so a retry after a lost
  response is deduplicated by the TMS. If the outcome is still unknown after all retries we raise
  TMSAmbiguousWrite and the caller reconciles by reading the shipment back; we never blindly resend.
* All calls pass through a per-API-key sliding-window limiter (the TMS allows 30/min; we default to 28).
"""
from __future__ import annotations

import logging
import random
import threading
import time
from collections import deque
from typing import Any, Callable, Iterator

import httpx

from .config import get_settings

log = logging.getLogger("tms")


class TMSError(Exception):
    """A definitive, non-retryable answer from the TMS (4xx)."""

    def __init__(self, code: str, message: str, status: int = 0):
        super().__init__(f"{code}: {message}")
        self.code, self.message, self.status = code, message, status


class TMSUnavailable(Exception):
    """Reads: the TMS stayed unreachable/failing after all retries."""


class TMSAmbiguousWrite(Exception):
    """Writes: we do not know whether the write was applied."""

    def __init__(self, message: str, idem_key: str | None = None):
        super().__init__(message)
        self.idem_key = idem_key


class RateLimiter:
    """Sliding-window limiter, thread-safe, shared per API key."""

    def __init__(self, max_calls: int = 28, per: float = 60.0,
                 clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep):
        self.max_calls, self.per, self.clock, self.sleep = max_calls, per, clock, sleep
        self._calls: deque[float] = deque()
        self._blocked_until = 0.0
        self._lock = threading.Lock()

    def penalize(self, seconds: float) -> None:
        with self._lock:
            self._blocked_until = max(self._blocked_until, self.clock() + seconds)

    def acquire(self) -> float:
        """Block until a call is allowed. Returns total seconds waited."""
        waited = 0.0
        while True:
            with self._lock:
                now = self.clock()
                while self._calls and now - self._calls[0] >= self.per:
                    self._calls.popleft()
                wait = max(0.0, self._blocked_until - now)
                if wait == 0.0 and len(self._calls) < self.max_calls:
                    self._calls.append(now)
                    return waited
                if wait == 0.0:
                    wait = self.per - (now - self._calls[0])
            wait = max(wait, 0.01)
            self.sleep(wait)
            waited += wait


_limiters: dict[str, RateLimiter] = {}
_limiters_lock = threading.Lock()


def limiter_for(api_key: str, max_calls: int) -> RateLimiter:
    with _limiters_lock:
        lim = _limiters.get(api_key)
        if lim is None:
            lim = _limiters[api_key] = RateLimiter(max_calls=max_calls)
        return lim


class TMSClient:
    def __init__(self, api_key: str, base_url: str | None = None, *, transport: httpx.BaseTransport | None = None,
                 limiter: RateLimiter | None = None, sleep: Callable[[float], None] = time.sleep,
                 timeout: float | None = None, max_retries: int | None = None):
        s = get_settings()
        self.api_key = api_key
        self.base_url = (base_url or s.tms_base_url).rstrip("/")
        self.timeout = timeout if timeout is not None else s.tms_timeout_s
        self.max_retries = max_retries if max_retries is not None else s.tms_max_retries
        self.limiter = limiter or limiter_for(api_key, s.tms_rate_per_min)
        self.sleep = sleep
        self.http = httpx.Client(transport=transport, timeout=self.timeout)
        self.stats = {"calls": 0, "retries": 0, "replays": 0}

    # ------------------------------------------------------------------ core
    def _backoff(self, attempt: int) -> None:
        delay = min(8.0, 0.4 * (2 ** attempt)) * (0.75 + random.random() / 2)
        self.stats["retries"] += 1
        self.sleep(delay)

    def _request(self, method: str, path: str, *, body: Any = None, params: dict | None = None,
                 idem_key: str | None = None, write: bool = False) -> Any:
        headers = {"Authorization": f"Bearer {self.api_key}", "Accept": "application/json"}
        if idem_key:
            headers["Idempotency-Key"] = idem_key
        last = "no attempt"
        throttled = 0
        attempt = 0
        maybe_applied = False  # an earlier try of this request may have reached the server
        while attempt <= self.max_retries:
            self.limiter.acquire()
            self.stats["calls"] += 1
            try:
                r = self.http.request(method, self.base_url + path, json=body, params=params, headers=headers)
            except (httpx.TimeoutException, httpx.TransportError) as e:
                last = f"transport error: {type(e).__name__}"
                log.warning("tms %s %s -> %s (attempt %d)", method, path.split("?")[0], last, attempt)
                maybe_applied = True
                self._backoff(attempt)
                attempt += 1
                continue
            if r.status_code == 429:
                if throttled >= 20:  # still throttled: this is unavailability, never a definitive refusal
                    last = "429 rate limited"
                    break
                throttled += 1
                try:
                    ra = float(r.headers.get("Retry-After", "1"))
                except ValueError:
                    ra = 1.0
                self.limiter.penalize(min(ra, 30.0))
                last = "429 rate limited"
                continue  # 429 is not a failure of the request; does not consume a retry
            if r.status_code >= 500:
                last = f"HTTP {r.status_code}"
                log.warning("tms %s %s -> %s (attempt %d)", method, path.split("?")[0], last, attempt)
                maybe_applied = True
                self._backoff(attempt)
                attempt += 1
                continue
            try:
                data = r.json()
            except ValueError:
                data = {}
            if 200 <= r.status_code < 300:
                if not write and (not isinstance(data, dict) or not data):  # never act on a state we could not read
                    last = f"HTTP {r.status_code} without a readable body"
                    self._backoff(attempt)
                    attempt += 1
                    continue
                if r.headers.get("idempotent-replay", "").lower() == "true":
                    self.stats["replays"] += 1
                return data
            err = (data or {}).get("error", {}) if isinstance(data, dict) else {}
            if write and maybe_applied:  # the earlier try may have succeeded: the caller must read the shipment back
                raise TMSAmbiguousWrite(f"HTTP {r.status_code} after an unanswered attempt", idem_key)
            raise TMSError(err.get("code", f"HTTP_{r.status_code}"), err.get("message", r.text[:200]), r.status_code)
        if write:
            raise TMSAmbiguousWrite(f"write outcome unknown after {self.max_retries + 1} attempts ({last})", idem_key)
        raise TMSUnavailable(f"TMS unavailable after {self.max_retries + 1} attempts ({last})")

    # ------------------------------------------------------------------ reads
    def list_ndr(self, status: str = "open", per_page: int = 50, max_pages: int | None = None) -> Iterator[dict]:
        page: int | None = 1
        n = 0
        while page:
            body = self._request("GET", "/v1/ndr", params={"status": status, "page": page, "per_page": per_page})
            yield from body.get("data", [])
            page = body.get("next_page")
            n += 1
            if max_pages and n >= max_pages:
                return

    def get_ndr(self, awb: str) -> dict | None:
        body = self._request("GET", "/v1/ndr", params={"awb": awb})
        rows = body.get("data", [])
        return rows[0] if rows else None

    def get_shipment(self, awb: str) -> dict:
        return self._request("GET", f"/v1/shipments/{awb}")

    def pincode(self, pin: str) -> dict:
        return self._request("GET", f"/v1/pincodes/{pin}")

    # ------------------------------------------------------------------ writes (idempotent)
    def reattempt(self, awb: str, date: str, slot: str, note: str, idem_key: str) -> dict:
        return self._request("POST", f"/v1/shipments/{awb}/reattempt", body={"date": date, "slot": slot, "note": note},
                             idem_key=idem_key, write=True)

    def update_address(self, awb: str, line1: str, landmark: str | None, city: str, pincode: str, idem_key: str) -> dict:
        body = {"line1": line1, "city": city, "pincode": pincode}
        if landmark:
            body["landmark"] = landmark
        return self._request("POST", f"/v1/shipments/{awb}/address", body=body, idem_key=idem_key, write=True)

    def switch_prepaid(self, awb: str, idem_key: str) -> dict:
        return self._request("POST", f"/v1/shipments/{awb}/payment-mode", body={"mode": "prepaid"},
                             idem_key=idem_key, write=True)

    def confirm_rto(self, awb: str, reason: str, idem_key: str) -> dict:
        return self._request("POST", f"/v1/shipments/{awb}/rto", body={"reason": reason}, idem_key=idem_key, write=True)

    def opt_out(self, awb: str, idem_key: str) -> dict:
        return self._request("POST", f"/v1/shipments/{awb}/opt-out", body={}, idem_key=idem_key, write=True)
