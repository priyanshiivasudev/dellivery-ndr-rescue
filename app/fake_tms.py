"""In-process fake of the Dellivery TMS sandbox, used by tests and the offline eval harness.

It mirrors what we observed from the real sandbox: idempotency replay header, date window validation,
6-digit pincode rule, the same response shapes, and (importantly) NO state guards, e.g. a re-attempt
after RTO succeeds. Fault injection: random 500s, and "lost response" (write applied, response dropped).
"""

from __future__ import annotations

import datetime as dt
import json
import random
import re
from zoneinfo import ZoneInfo

import httpx

IST = ZoneInfo("Asia/Kolkata")


def _now() -> dt.datetime:
    return dt.datetime.now(IST)


class FakeTMS:
    def __init__(
        self,
        ndrs: list[dict] | None = None,
        *,
        fail_rate: float = 0.0,
        lose_response_rate: float = 0.0,
        seed: int = 7,
        unserviceable: set[str] | None = None,
        today: dt.date | None = None,
    ):
        self.rng = random.Random(seed)
        self.fail_rate, self.lose_response_rate = fail_rate, lose_response_rate
        self.today = today
        self.unserviceable = unserviceable or {"000000"}
        self.ndrs: dict[str, dict] = {}
        self.ship: dict[str, dict] = {}
        self.idem: dict[tuple, dict] = {}
        self.write_log: list[dict] = []  # every APPLIED write
        self.request_count = 0
        for n in ndrs or []:
            self.add(n)

    def add(self, ndr: dict) -> None:
        self.ndrs[ndr["awb"]] = ndr
        self.ship[ndr["awb"]] = {
            "awb": ndr["awb"],
            "brand": ndr["brand"],
            "status": "NDR",
            "payment_mode": ndr.get("payment_mode", "COD"),
            "cod_amount": ndr.get("cod_amount"),
            "address": dict(ndr["address"]),
            "next_attempt": None,
            "opted_out": False,
            "payment_link": None,
            "timeline": [{"at": _now().isoformat(), "event": "DELIVERY_FAILED", "detail": ndr["reason_code"]}],
        }

    # -- helpers
    def _today(self) -> dt.date:
        return self.today or _now().date()

    def _state(self, s: dict) -> dict:
        return {k: s.get(k) for k in ("awb", "status", "next_attempt", "address", "payment_mode", "payment_link", "opted_out")}

    def _event(self, s: dict, event: str, detail: str) -> None:
        s["timeline"].append({"at": _now().isoformat(), "event": event, "detail": detail})

    def events(self, awb: str, kind: str) -> list[dict]:
        return [t for t in self.ship[awb]["timeline"] if t["event"] == kind]

    # -- transport
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.request_count += 1
        path = request.url.path
        method = request.method
        is_write = method == "POST"
        if self.fail_rate and self.rng.random() < self.fail_rate:
            return httpx.Response(500, json={"error": {"code": "INTERNAL", "message": "Upstream timeout"}})
        body = json.loads(request.content) if request.content else {}
        resp = self._route(method, path, dict(request.url.params), body, request.headers.get("Idempotency-Key"))
        if is_write and resp.status_code < 300 and self.lose_response_rate and self.rng.random() < self.lose_response_rate:
            return httpx.Response(500, json={"error": {"code": "INTERNAL", "message": "Upstream timeout"}})
        return resp

    def _err(self, status: int, code: str, msg: str) -> httpx.Response:
        return httpx.Response(status, json={"error": {"code": code, "message": msg}})

    def _route(self, method, path, params, body, idem) -> httpx.Response:
        if method == "GET" and path == "/v1/ndr":
            if "awb" in params:
                row = self.ndrs.get(params["awb"])
                return httpx.Response(200, json={"data": [row] if row else [], "page": 1, "per_page": 50, "total": 1 if row else 0, "next_page": None})
            per = int(params.get("per_page", 50))
            page = int(params.get("page", 1))
            rows = [n for a, n in self.ndrs.items() if self.ship[a]["status"] == "NDR"] if params.get("status", "open") == "open" else []
            chunk = rows[(page - 1) * per : page * per]
            nxt = page + 1 if page * per < len(rows) else None
            return httpx.Response(200, json={"data": chunk, "page": page, "per_page": per, "total": len(rows), "next_page": nxt})
        m = re.fullmatch(r"/v1/pincodes/(\w+)", path)
        if method == "GET" and m:
            pin = m.group(1)
            if not (pin.isdigit() and len(pin) == 6):
                return httpx.Response(200, json={"pincode": pin, "valid": False, "serviceable": False})
            return httpx.Response(200, json={"pincode": pin, "valid": True, "serviceable": pin not in self.unserviceable})
        m = re.fullmatch(r"/v1/shipments/([\w-]+)(?:/(\w[\w-]*))?", path)
        if not m:
            return self._err(404, "NOT_FOUND", "no route")
        awb, action = m.group(1), m.group(2)
        s = self.ship.get(awb)
        if s is None:
            return self._err(404, "NOT_FOUND", "No such shipment")
        if method == "GET" and action is None:
            return httpx.Response(200, json=dict(s))
        if method != "POST":
            return self._err(405, "METHOD", "bad method")
        cache_key = (awb, action, idem) if idem else None
        if cache_key and cache_key in self.idem:
            return httpx.Response(200, json=self.idem[cache_key], headers={"Idempotent-Replay": "true"})
        out = self._apply(s, awb, action, body)
        if isinstance(out, httpx.Response):
            return out
        if cache_key:
            self.idem[cache_key] = out
        self.write_log.append({"awb": awb, "action": action, "body": body})
        return httpx.Response(200, json=out)

    def _apply(self, s: dict, awb: str, action: str, body: dict):
        if action == "reattempt":
            try:
                d = dt.date.fromisoformat(body.get("date", ""))
            except ValueError:
                return self._err(400, "BAD_DATE", "date must be YYYY-MM-DD")
            t = self._today()
            if not (t <= d <= t + dt.timedelta(days=3)) or d.weekday() == 6:
                return self._err(400, "BAD_DATE", f"date must be between {t} and {t + dt.timedelta(days=3)}")
            if body.get("slot") not in ("morning", "afternoon", "evening"):
                return self._err(400, "BAD_SLOT", "slot must be morning, afternoon or evening")
            s["status"] = "REATTEMPT_SCHEDULED"
            s["next_attempt"] = {"date": body["date"], "slot": body["slot"]}
            self._event(s, "REATTEMPT_SCHEDULED", f"{body['date']} {body['slot']}: {body.get('note', '')}")
        elif action == "address":
            pin = str(body.get("pincode", ""))
            if not (pin.isdigit() and len(pin) == 6):
                return self._err(400, "BAD_PINCODE", "pincode must be 6 digits")
            if pin in self.unserviceable:
                return self._err(400, "UNSERVICEABLE", "pincode not serviceable")
            s["address"] = {k: body[k] for k in ("line1", "landmark", "city", "pincode") if body.get(k)}
            self._event(s, "ADDRESS_UPDATED", f"{body.get('line1')}, {pin}")
        elif action == "payment-mode":
            if body.get("mode") != "prepaid":
                return self._err(400, "BAD_MODE", "mode must be prepaid")
            s["payment_mode"] = "PREPAID_PENDING"
            s["payment_link"] = f"https://pay.dellivery.example/{awb}"
            self._event(s, "PAYMENT_MODE_CHANGED", "prepaid")
        elif action == "rto":
            s["status"] = "RTO_CONFIRMED"
            self._event(s, "RTO_CONFIRMED", body.get("reason", ""))
        elif action == "opt-out":
            s["opted_out"] = True
            self._event(s, "CUSTOMER_OPTED_OUT", "")
        else:
            return self._err(404, "NOT_FOUND", "no such action")
        return self._state(s)
