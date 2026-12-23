"""HTTP surface: eval hooks, customer chat, TMS webhook, ops console API, static pages."""
from __future__ import annotations

import hmac
import json
import logging
import re
import statistics
import threading
import time
from collections import defaultdict, deque
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Callable

from fastapi import BackgroundTasks, Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel, Field

from .config import Settings, get_settings, validate_settings
from .db import Store
from .engine import Agent, NotFound
from .ingest import EventProcessor, event_id_for
from .llm import LLMNLU
from .pii import install_log_masking
from .tms import TMSClient, TMSError, TMSUnavailable
from .tools import ToolBox, ToolRejected, ToolUnavailable

log = logging.getLogger("api")
STATIC = Path(__file__).parent / "static"
RANK = {"viewer": 1, "agent": 2, "admin": 3}
CID_RE = re.compile(r"[0-9a-f]{32}")  # conversation ids are 128-bit random values: they act as bearer credentials
RESCUE_OUTCOMES = ("reattempt_scheduled", "address_updated", "switched_to_prepaid", "address_updated+reattempt_scheduled")
RTO_SAVING_INR = 175  # midpoint of the INR 150-200 two-way freight cost quoted in the brief


class EvalStart(BaseModel):
    awb: str = Field(min_length=3, max_length=64)
    tms_api_key: str = Field(min_length=1, max_length=300)


class EvalMessage(BaseModel):
    text: str = Field(max_length=4000)
    message_id: str | None = Field(default=None, max_length=100)


class ChatStart(BaseModel):
    awb: str
    tms_api_key: str | None = None


class OpsSend(BaseModel):
    text: str = Field(min_length=1, max_length=2000)


class OpsNote(BaseModel):
    note: str = ""


class Ingest(BaseModel):
    limit: int = Field(default=20, ge=1, le=500)
    tms_api_key: str | None = None


class SlidingLimiter:
    """In-memory sliding-window limiter for the public endpoints (single-instance, see README)."""

    def __init__(self):
        self._hits: dict[str, deque] = defaultdict(deque)
        self._lock = threading.Lock()

    def allow(self, key: str, limit: int, window: float = 60.0) -> bool:
        t = time.monotonic()
        with self._lock:
            if len(self._hits) > 20000:
                self._hits.clear()
            q = self._hits[key]
            while q and q[0] <= t - window:
                q.popleft()
            if len(q) >= limit:
                return False
            q.append(t)
            return True


def create_app(settings: Settings | None = None, tms_factory: Callable[[str], TMSClient] | None = None,
               llm: LLMNLU | None = None, background: bool | None = None) -> FastAPI:
    s = settings or get_settings()
    for w in validate_settings(s):  # raises ConfigError (startup fails) for unsafe production config
        log.warning("config: %s", w)
    store = Store(s.db_path)
    tools = ToolBox(store, s, tms_factory)
    llm = llm if llm is not None else (LLMNLU(store, s) if s.llm_enabled else None)
    agent = Agent(store, tools, s, llm)
    processor = EventProcessor(store, agent, tools, s)
    limiter = SlidingLimiter()
    stop = threading.Event()

    def loop():
        last_poll = 0.0
        while not stop.wait(15):
            try:
                agent.tick()
                processor.recover()
                if s.poll_enabled and s.tms_default_key and time.time() - last_poll > s.poll_interval_s:
                    last_poll = time.time()
                    processor.poll(s.tms_default_key, 10)
            except Exception:  # never let the scheduler die
                log.exception("scheduler iteration failed")

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        install_log_masking()
        th = None
        if background if background is not None else True:
            th = threading.Thread(target=loop, daemon=True, name="scheduler")
            th.start()
        yield
        stop.set()

    app = FastAPI(title="Dellivery NDR Rescue", lifespan=lifespan)
    app.state.agent, app.state.store, app.state.tools, app.state.settings = agent, store, tools, s
    app.state.processor = processor

    # ------------------------------------------------------------------ transport security
    @app.middleware("http")
    async def security(request: Request, call_next):
        cl = request.headers.get("content-length")
        if cl and cl.isdigit() and int(cl) > s.max_body_bytes:
            return JSONResponse({"error": "request body too large"}, status_code=413)
        resp = await call_next(request)
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["Referrer-Policy"] = "no-referrer"
        resp.headers["X-Frame-Options"] = "DENY"
        resp.headers["Content-Security-Policy"] = ("default-src 'self'; script-src 'self' 'unsafe-inline'; "
                                                   "style-src 'self' 'unsafe-inline'; img-src 'self' data:; frame-ancestors 'none'")
        if request.url.path.startswith(("/api/", "/chat/")):
            resp.headers["Cache-Control"] = "no-store"
        return resp

    def client_ip(request: Request) -> str:
        if s.trust_proxy:
            fwd = request.headers.get("x-forwarded-for", "")
            if fwd:
                return fwd.split(",")[-1].strip() or "unknown"  # last hop = the address our proxy saw
        return request.client.host if request.client else "unknown"

    def limit_public(request: Request, cid: str | None = None) -> None:
        if not limiter.allow(f"ip:{client_ip(request)}", s.public_rate_per_min) or \
                (cid is not None and not limiter.allow(f"cid:{cid}", s.conv_rate_per_min)):
            raise HTTPException(429, "too many requests", headers={"Retry-After": "30"})

    def valid_cid(cid: str) -> None:
        if not CID_RE.fullmatch(cid):  # also avoids touching the DB for junk ids
            raise HTTPException(404, "not found")

    # ------------------------------------------------------------------ auth
    def ops(min_role: str):
        def dep(authorization: str | None = Header(default=None), x_ops_token: str | None = Header(default=None),
                x_ops_user: str | None = Header(default=None)) -> dict:
            if not s.ops_tokens:  # dev mode (no tokens configured): open, as admin
                return {"role": "admin", "user": x_ops_user or "dev"}
            token = x_ops_token or (authorization or "").removeprefix("Bearer ").strip()
            role = s.ops_tokens.get(token)
            if not role:
                raise HTTPException(401, "invalid or missing ops token")
            if RANK[role] < RANK[min_role]:
                raise HTTPException(403, f"role '{role}' may not do this")
            return {"role": role, "user": x_ops_user or role}
        return dep

    def err(e: Exception):
        if isinstance(e, NotFound):
            raise HTTPException(404, f"not found: {e}")
        if isinstance(e, ToolRejected):
            raise HTTPException(409, f"{e.code}: {e.message}")
        if isinstance(e, (TMSUnavailable, ToolUnavailable)):
            raise HTTPException(503, "TMS unavailable")
        if isinstance(e, TMSError):
            raise HTTPException(404 if e.status == 404 else 502, f"TMS: {e.code}")
        raise e

    @app.get("/health")
    def health():
        return {"ok": True, "eval_endpoints": s.eval_enabled, "llm": s.llm_enabled}

    # ------------------------------------------------------------------ eval hooks (flag-gated, exact schemas)
    if s.eval_enabled:
        @app.post("/api/eval/conversations")
        def eval_start(body: EvalStart, request: Request):
            limit_public(request)
            try:
                cid, msgs = agent.start(body.awb, body.tms_api_key, source="eval")
            except Exception as e:
                err(e)
            return {"conversation_id": cid, "messages": [{"text": m} for m in msgs]}

        @app.post("/api/eval/conversations/{cid}/messages")
        def eval_message(cid: str, body: EvalMessage, request: Request):
            valid_cid(cid)
            limit_public(request, cid)
            try:
                replies = agent.handle(cid, body.text, body.message_id)
            except Exception as e:
                err(e)
            return {"messages": [{"text": m} for m in replies]}

    # ------------------------------------------------------------------ customer chat channel
    @app.post("/api/chat/start")
    def chat_start(body: ChatStart, _: dict = Depends(ops("agent"))):
        key = body.tms_api_key or s.tms_default_key
        if not key:
            raise HTTPException(400, "no TMS API key supplied and none configured")
        try:
            cid, msgs = agent.start(body.awb, key, source="console")
        except Exception as e:
            err(e)
        return {"conversation_id": cid, "chat_url": f"/chat/{cid}", "messages": [{"text": m} for m in msgs]}

    @app.get("/api/chat/{cid}/messages")
    def chat_messages(cid: str, request: Request, after: int = 0):
        valid_cid(cid)
        limit_public(request, cid)
        conv = store.get(cid)
        if not conv:
            raise HTTPException(404, "not found")
        return {"state": conv["state"], "messages": store.messages(cid, after),
                "header": {"brand": conv["brand"], "language": conv["language"]}}

    @app.post("/api/chat/{cid}/messages")
    def chat_send(cid: str, body: EvalMessage, request: Request):
        valid_cid(cid)
        limit_public(request, cid)
        try:
            replies = agent.handle(cid, body.text, body.message_id)
        except Exception as e:
            err(e)
        return {"messages": [{"text": m} for m in replies]}

    # ------------------------------------------------------------------ TMS webhook (authenticated, durable, idempotent)
    def check_webhook_auth(provided: str | None) -> None:
        secret = s.webhook_secret
        if not secret:
            if s.app_env == "development":
                return  # explicit local-development convenience; never reachable in production (the default env)
            raise HTTPException(503, "webhook authentication is not configured")
        if not provided or not hmac.compare_digest(provided.encode(), secret.encode()):
            raise HTTPException(401, "invalid webhook credentials")

    @app.post("/api/webhooks/tms")
    async def tms_webhook(request: Request, bg: BackgroundTasks, x_webhook_secret: str | None = Header(default=None)):
        check_webhook_auth(x_webhook_secret)
        raw = await request.body()
        if len(raw) > s.max_body_bytes:
            raise HTTPException(413, "request body too large")
        try:
            body = json.loads(raw or b"{}")
        except ValueError:
            raise HTTPException(422, "body must be JSON")
        ev = (body.get("data") if isinstance(body, dict) and isinstance(body.get("data"), dict) else body) if isinstance(body, dict) else {}
        awb = ev.get("awb") if isinstance(ev, dict) else None
        if not isinstance(awb, str) or not (3 <= len(awb) <= 64):
            raise HTTPException(422, "awb missing or invalid")
        explicit = body.get("event_id") if isinstance(body.get("event_id"), (str, int)) else None
        ndr_id = ev.get("ndr_id") if isinstance(ev.get("ndr_id"), str) else None
        eid = event_id_for(ndr_id, awb, str(explicit)[:100] if explicit is not None else None)
        prev = store.event_get(eid)
        if prev and prev["status"] == "processed":
            return {"status": "duplicate_ignored", "event_id": eid}
        processor.submit(eid, "webhook", awb)  # durable before anything else can fail
        if prev and prev["status"] == "processing":
            return {"status": "in_progress", "event_id": eid}
        bg.add_task(processor.process, eid)
        return {"status": "accepted", "event_id": eid}

    # ------------------------------------------------------------------ ops console API
    def public(conv: dict) -> dict:
        d = {k: v for k, v in conv.items() if k not in ("key_enc", "key_hash", "shipment_ctx")}
        return d

    @app.get("/api/ops/conversations")
    def ops_list(state: str | None = None, brand: str | None = None, reason: str | None = None, outcome: str | None = None,
                 q: str | None = None, needs_attention: bool = False, limit: int = Query(100, le=500), _: dict = Depends(ops("viewer"))):
        sql, args = ("SELECT c.id,c.awb,c.brand,c.reason_code,c.state,c.workflow,c.language,c.outcome,c.human_owner,c.customer_first_name,"
                     "c.created_at,c.updated_at,c.contacted_at,c.resolved_at,c.misunderstood,c.reminder_sent,c.review_flag,"
                     "(SELECT COUNT(*) FROM escalations e WHERE e.conv_id=c.id AND e.status IN ('open','taken')) AS open_escalations,"
                     "(SELECT text FROM messages m WHERE m.conv_id=c.id ORDER BY m.id DESC LIMIT 1) AS last_message "
                     "FROM conversations c WHERE 1=1"), []
        for col, val in (("c.state", state), ("c.brand", brand), ("c.reason_code", reason), ("c.outcome", outcome)):
            if val:
                sql += f" AND {col}=?"; args.append(val)
        if q:
            sql += " AND (c.awb LIKE ? OR c.id=?)"; args += [f"%{q}%", q]
        if needs_attention:
            sql += " AND c.state='ESCALATED' AND c.human_owner IS NULL"
        rows = store.q(sql + " ORDER BY c.updated_at DESC LIMIT ?", (*args, limit))
        return {"count": len(rows), "conversations": rows}

    @app.get("/api/ops/conversations/{cid}")
    def ops_get(cid: str, _: dict = Depends(ops("viewer"))):
        conv = store.get(cid)
        if not conv:
            raise HTTPException(404, "not found")
        return {"conversation": public(conv), "messages": store.messages(cid), "timeline": store.timeline(cid=cid),
                "tool_runs": store.tool_runs(cid), "escalations": store.escalations(cid)}

    @app.get("/api/ops/shipments/{awb}/timeline")
    def ops_timeline(awb: str, tms: bool = False, _: dict = Depends(ops("viewer"))):
        local = store.timeline(awb=awb)
        out = {"awb": awb, "events": local}
        if tms:
            conv = store.one("SELECT * FROM conversations WHERE awb=? ORDER BY created_at DESC LIMIT 1", (awb,))
            if conv:
                try:
                    out["tms_timeline"] = tools.call("get_shipment", conv["id"]).get("timeline", [])
                except Exception as e:
                    out["tms_timeline_error"] = type(e).__name__
        return out

    @app.post("/api/ops/conversations/{cid}/takeover")
    def ops_takeover(cid: str, u: dict = Depends(ops("agent"))):
        try:
            return public(agent.ops_takeover(cid, u["user"]))
        except Exception as e:
            err(e)

    @app.post("/api/ops/conversations/{cid}/send")
    def ops_send(cid: str, body: OpsSend, u: dict = Depends(ops("agent"))):
        try:
            return agent.ops_send(cid, u["user"], body.text)
        except Exception as e:
            err(e)

    @app.post("/api/ops/conversations/{cid}/resume")
    def ops_resume(cid: str, u: dict = Depends(ops("agent"))):
        try:
            return public(agent.ops_resume(cid, u["user"]))
        except Exception as e:
            err(e)

    @app.post("/api/ops/conversations/{cid}/close")
    def ops_close(cid: str, body: OpsNote | None = None, u: dict = Depends(ops("agent"))):
        try:
            return public(agent.ops_close(cid, u["user"], (body.note if body else "")))
        except Exception as e:
            err(e)

    @app.post("/api/ops/conversations/{cid}/retry")
    def ops_retry(cid: str, u: dict = Depends(ops("agent"))):
        try:
            return {"messages": [{"text": m} for m in agent.ops_retry_pending(cid, u["user"])]}
        except Exception as e:
            err(e)

    @app.post("/api/ops/ingest")
    def ops_ingest(body: Ingest, _: dict = Depends(ops("admin"))):
        key = body.tms_api_key or s.tms_default_key
        if not key:
            raise HTTPException(400, "no TMS API key supplied and none configured")
        return processor.poll(key, body.limit, source="console")

    @app.get("/api/ops/events")
    def ops_events(status: str | None = None, limit: int = Query(100, le=500), _: dict = Depends(ops("viewer"))):
        return {"counts": store.event_counts(), "events": store.events(status, limit)}

    @app.post("/api/ops/events/{event_id}/retry")
    def ops_event_retry(event_id: str, _: dict = Depends(ops("admin"))):
        if not store.event_reset(event_id):
            raise HTTPException(409, "event is not in a retryable (failed/dead) state")
        return {"status": processor.process(event_id)}

    @app.post("/api/ops/tick")
    def ops_tick(force: bool = False, _: dict = Depends(ops("admin"))):
        res = agent.tick(force=force)
        res["events_recovered"] = processor.recover()
        return res

    @app.get("/api/ops/metrics")
    def ops_metrics(brand: str | None = None, _: dict = Depends(ops("viewer"))):
        return metrics(store, brand)

    # ------------------------------------------------------------------ static pages
    @app.get("/")
    def root():
        return RedirectResponse("/console")

    @app.get("/console")
    def console():
        return FileResponse(STATIC / "console.html")

    @app.get("/chat/{cid}")
    def chat_page(cid: str):
        return FileResponse(STATIC / "chat.html")

    @app.exception_handler(Exception)
    async def unhandled(_: Request, exc: Exception):
        log.exception("unhandled error")
        return JSONResponse({"error": "internal error"}, status_code=500)

    return app


def _mins(a: str | None, b: str | None) -> float | None:
    try:
        return (datetime.fromisoformat(b) - datetime.fromisoformat(a)).total_seconds() / 60
    except (TypeError, ValueError):
        return None


def metrics(store: Store, brand: str | None = None) -> dict:
    """Funnel metrics. Each stage is a different claim:
    contacted -> responded -> agreed (customer confirmed an action) -> recovery_actions (TMS write verified)
    -> attempt_scheduled (subset: a new delivery attempt is booked) -> delivered_confirmed (TMS reports DELIVERED).
    Only the last one is called 'rescued'; an agreed or scheduled attempt is not a rescued shipment."""
    where, args = ("WHERE brand=?", (brand,)) if brand else ("", ())
    rows = store.q(f"SELECT id,brand,reason_code,state,outcome,workflow,review_flag,contacted_at,resolved_at,last_customer_at,reminder_sent,"
                   f"opted_out,delivered_at FROM conversations {where}", args)
    contacted = [r for r in rows if r["contacted_at"]]
    acted = [r for r in contacted if r["outcome"] in RESCUE_OUTCOMES]
    scheduled = [r for r in acted if "reattempt_scheduled" in r["outcome"]]
    delivered = [r for r in acted if r["delivered_at"]]
    rto = [r for r in contacted if r["outcome"] == "rto_confirmed"]
    ids = {r["id"] for r in contacted}
    agreed = {e["conv_id"] for e in store.q("SELECT DISTINCT conv_id FROM timeline WHERE kind='customer_confirmed'")} & ids
    agreed_reattempt = {e["conv_id"] for e in store.q(
        "SELECT DISTINCT conv_id FROM timeline WHERE kind='customer_confirmed' AND json_extract(detail,'$.action')='reattempt'")} & ids
    ttr = sorted(m for m in (_mins(r["contacted_at"], r["resolved_at"]) for r in acted) if m is not None)
    esc = [r for r in contacted if store.one("SELECT 1 AS x FROM escalations WHERE conv_id=? AND blocking=1", (r["id"],))]
    runs = store.q("SELECT status FROM tool_runs")
    ok_runs = [r for r in runs if r["status"] in ("success", "noop")]
    cost = store.one("SELECT COALESCE(SUM(cost_inr),0) AS c, COALESCE(SUM(in_tokens),0) AS i, COALESCE(SUM(out_tokens),0) AS o, COUNT(*) AS n FROM llm_usage")
    review = [r for r in rows if r["workflow"] == "human_review"]
    n = len(contacted)

    def pct(k):
        return round(100 * k / n, 1) if n else 0.0

    def by(field):
        out = {}
        for r in contacted:
            d = out.setdefault(r[field] or "unknown", {"contacted": 0, "recovery_actions": 0, "rescued": 0})
            d["contacted"] += 1
            d["recovery_actions"] += r["outcome"] in RESCUE_OUTCOMES
            d["rescued"] += bool(r["delivered_at"]) and r["outcome"] in RESCUE_OUTCOMES
        for d in out.values():
            d["recovery_action_pct"] = round(100 * d["recovery_actions"] / d["contacted"], 1)
            d["rescued_pct"] = round(100 * d["rescued"] / d["contacted"], 1)
        return out

    reasons: dict[str, int] = {}
    for r in review:
        reasons[r["review_flag"] or "unsupported_reason:unknown"] = reasons.get(r["review_flag"] or "unsupported_reason:unknown", 0) + 1
    return {
        "contacted": n,
        "responded": len([r for r in contacted if r["last_customer_at"]]),
        "agreed_to_action": len(agreed),
        "agreed_to_new_attempt": len(agreed_reattempt),
        "attempt_scheduled": len(scheduled),
        "recovery_actions": len(acted),
        "recovery_action_pct": pct(len(acted)),
        "delivered_confirmed": len(delivered),
        "rescued": len(delivered),
        "rescued_pct": pct(len(delivered)),
        "rescue_evidence": "TMS shipment status DELIVERED after a recovery action; the sandbox TMS exposes no delivered event, so this stays 0 there",
        "resolved": len([r for r in contacted if r["state"] in ("RESOLVED", "REFUSED")]),
        "rto_confirmed": len(rto),
        "escalated": len(esc),
        "escalation_rate_pct": pct(len(esc)),
        "needs_review_unsupported_reason": {"count": len(review), "by_reason": reasons},
        "opted_out": len([r for r in contacted if r["opted_out"]]),
        "no_reply_reminded": len([r for r in contacted if r["reminder_sent"]]),
        "open": len([r for r in contacted if r["state"] in ("AWAITING_RESPONSE", "COLLECTING_INFORMATION", "AWAITING_CONFIRMATION", "CONTACTED")]),
        "time_to_resolve_min": {"median": round(statistics.median(ttr), 2) if ttr else None,
                                "p90": round(ttr[int(0.9 * (len(ttr) - 1))], 2) if ttr else None},
        "tool_success_rate_pct": round(100 * len(ok_runs) / len(runs), 1) if runs else None,
        "events": store.event_counts(),
        "llm": {"calls": cost["n"], "tokens_in": cost["i"], "tokens_out": cost["o"], "cost_inr": round(cost["c"], 4)},
        "cost_per_recovery_action_inr": round(cost["c"] / len(acted), 4) if acted else None,
        "cost_per_rescue_inr": round(cost["c"] / len(delivered), 4) if delivered else None,
        "potential_rto_saved_inr": len(acted) * RTO_SAVING_INR,  # if every recovered shipment is delivered
        "estimated_rto_saved_inr": len(delivered) * RTO_SAVING_INR,  # only with delivery evidence
        "by_brand": by("brand"), "by_reason": by("reason_code"),
    }


app = None


def get_app() -> FastAPI:  # uvicorn app.api:get_app --factory
    return create_app()
