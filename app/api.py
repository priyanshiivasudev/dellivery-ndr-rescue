"""HTTP surface: eval hooks, customer chat, TMS webhook, ops console API, static pages."""

from __future__ import annotations

import hmac
import json
import logging
import re
import threading
import time
from collections import defaultdict, deque
from contextlib import asynccontextmanager, contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable
from urllib.parse import parse_qsl

from fastapi import BackgroundTasks, Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, PlainTextResponse, Response
from pydantic import BaseModel, Field

from . import trace
from .casework import case_summary
from .channels import parse_webhook, valid_signature
from .config import Settings, get_settings, validate_settings
from .db import Busy, Store, customer_hash
from .engine import Agent, NotFound
from .identity import identity
from .ingest import EventProcessor
from .llm import LLMNLU
from .opsview import conversation_list, metrics
from .pii import install_log_masking
from .safety import arm, automation_allowed, automation_state, disarm
from .tms import TMSClient, TMSError, TMSUnavailable
from .tools import ToolBox, ToolRejected, ToolUnavailable
from .voice import valid_signature as voice_signature

log = logging.getLogger("api")
STATIC = Path(__file__).parent / "static"
RANK = {"viewer": 1, "agent": 2, "admin": 3}
CID_RE = re.compile(r"[0-9a-f]{32}")  # conversation ids are 128-bit random values: they act as bearer credentials


class EvalStart(BaseModel):
    awb: str = Field(min_length=3, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")  # it becomes part of a TMS URL path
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


class Arm(BaseModel):
    acknowledge: bool = False


class Ingest(BaseModel):
    limit: int = Field(default=20, ge=1, le=500)
    tms_api_key: str | None = None


EVAL_MAX_CONCURRENT = 24  # of about 40 worker threads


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


def create_app(settings: Settings | None = None, tms_factory: Callable[[str], TMSClient] | None = None, llm: LLMNLU | None = None, background: bool | None = None) -> FastAPI:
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
    if s.app_env == "production" and s.automation == "on" and s.storage_ephemeral:
        log.warning("AUTOMATION=on with ephemeral storage: after a restart, earlier contacts and opt-outs are forgotten")
    if not automation_allowed(store, s):
        log.warning("automation is held (mode=%s): webhook and poll events are stored but nobody is contacted", s.automation)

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
        trace.configure()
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
        resp.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; frame-ancestors 'none'"
        )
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
        if not limiter.allow(f"ip:{client_ip(request)}", s.public_rate_per_min) or (cid is not None and not limiter.allow(f"cid:{cid}", s.conv_rate_per_min)):
            raise HTTPException(429, "too many requests", headers={"Retry-After": "30"})

    def valid_cid(cid: str) -> None:
        if not CID_RE.fullmatch(cid):  # also avoids touching the DB for junk ids
            raise HTTPException(404, "not found")

    # ------------------------------------------------------------------ auth
    def ops(min_role: str):
        def dep(authorization: str | None = Header(default=None), x_ops_token: str | None = Header(default=None), x_ops_user: str | None = Header(default=None)) -> dict:
            if not s.ops_tokens and not s.ops_brand_tokens:  # dev mode (no tokens configured): open, as admin
                return {"role": "admin", "user": x_ops_user or "dev", "brands": None}
            token = x_ops_token or (authorization or "").removeprefix("Bearer ").strip()
            scoped = s.ops_brand_tokens.get(token)
            role = s.ops_tokens.get(token) or (scoped or {}).get("role")
            if not role:
                raise HTTPException(401, "invalid or missing ops token")
            if RANK[role] < RANK[min_role]:
                raise HTTPException(403, f"role '{role}' may not do this")
            brands = None if token in s.ops_tokens else scoped["brands"]
            return {"role": role, "user": x_ops_user or role, "brands": brands}

        return dep

    def scoped_conv(cid: str, u: dict) -> dict:
        """The conversation, if this operator may see it. Another brand's conversation looks like a missing one."""
        conv = store.get(cid)
        if not conv or (u["brands"] is not None and conv["brand"] not in u["brands"]):
            raise HTTPException(404, "not found")
        return conv

    def err(e: Exception):
        if isinstance(e, Busy):
            raise HTTPException(503, "conversation is busy, retry shortly", headers={"Retry-After": "5"})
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
    async def health():  # async: answers even when every worker thread is waiting on the TMS
        return {"ok": True, "eval_endpoints": s.eval_enabled, "llm": s.llm_enabled}

    # ------------------------------------------------------------------ eval hooks (flag-gated, exact schemas)
    if s.eval_enabled:
        # Unauthenticated by requirement, so they may not use up every worker thread.
        eval_slots = threading.BoundedSemaphore(EVAL_MAX_CONCURRENT)

        @contextmanager
        def eval_slot():
            if not eval_slots.acquire(blocking=False):
                raise HTTPException(503, "too many evaluation requests in progress", headers={"Retry-After": "5"})
            try:
                yield
            finally:
                eval_slots.release()

        @app.post("/api/eval/conversations")
        def eval_start(body: EvalStart, request: Request):
            limit_public(request)
            with eval_slot():
                try:
                    cid, msgs = agent.start(body.awb, body.tms_api_key, source="eval")
                except Exception as e:
                    err(e)
            return {"conversation_id": cid, "messages": [{"text": m} for m in msgs]}

        @app.post("/api/eval/conversations/{cid}/messages")
        def eval_message(cid: str, body: EvalMessage, request: Request):
            valid_cid(cid)
            limit_public(request, cid)
            conv = store.get(cid)
            if not conv or conv["source"] != "eval":  # kept apart from console, webhook and poll conversations
                raise HTTPException(404, "not found")
            with eval_slot():
                try:
                    replies = agent.handle(cid, body.text, body.message_id)
                except Exception as e:
                    err(e)
            return {"messages": [{"text": m} for m in replies]}

    # ------------------------------------------------------------------ customer chat channel
    @app.post("/api/chat/start")
    def chat_start(body: ChatStart, u: dict = Depends(ops("agent"))):
        if u["brands"] is not None:
            raise HTTPException(403, "brand-limited tokens cannot start conversations")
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
        return {"state": conv["state"], "messages": store.messages(cid, after), "header": {"brand": conv["brand"], "language": conv["language"]}}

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
        explicit = str(explicit)[:100] if explicit is not None else None
        eid = processor.resolve(awb, ev, explicit)
        prev = store.event_get(eid)
        if prev and prev["status"] == "processed" and (identity(ev) or eid.startswith("hook:")):
            if explicit:
                store.event_receive(eid, "webhook", awb, hook_event_id=explicit)  # audit only; the row is unchanged
                if prev.get("conv_id"):  # the row keeps the first id; every later delivery id is on the timeline
                    store.event(prev["conv_id"], awb, "duplicate_delivery_ignored", hook_event_id=explicit)
            return {"status": "duplicate_ignored", "event_id": eid}
        processor.submit(eid, "webhook", awb, hook_event_id=explicit, record=ev)  # durable before anything else can fail
        if not automation_allowed(store, s):
            processor.process(eid)  # records the hold; contacts nobody
            return {"status": "held_recovery_mode", "event_id": eid}
        if prev and prev["status"] == "processing":
            return {"status": "in_progress", "event_id": eid}
        bg.add_task(processor.process, eid)
        return {"status": "accepted", "event_id": eid}

    # ------------------------------------------------------------------ WhatsApp (registered only when configured)
    if s.whatsapp_token:

        @app.get("/api/webhooks/whatsapp")
        def whatsapp_verify(request: Request):
            q = request.query_params
            if q.get("hub.mode") != "subscribe" or not hmac.compare_digest(q.get("hub.verify_token", "").encode(), s.whatsapp_verify_token.encode()):
                raise HTTPException(403, "verification failed")
            return PlainTextResponse(q.get("hub.challenge", ""))

        def whatsapp_inbound(payload: dict) -> None:
            inbound, statuses = parse_webhook(payload)
            tools.channel.receipts(statuses)
            for m in inbound:
                found = store.one("SELECT id FROM conversations WHERE customer_hash=? AND phone_enc IS NOT NULL ORDER BY updated_at DESC LIMIT 1", (customer_hash(m["from"]),))
                if found:
                    agent.handle(found["id"], m["text"], f"wa:{m['message_id']}"[:100])
                else:
                    log.info("whatsapp: message from a number with no conversation ignored")

        @app.post("/api/webhooks/whatsapp")
        async def whatsapp_receive(request: Request, x_hub_signature_256: str | None = Header(default=None)):
            raw = await request.body()
            if not valid_signature(s.whatsapp_app_secret, raw, x_hub_signature_256):
                raise HTTPException(401, "invalid signature")
            try:
                payload = json.loads(raw)
                if not isinstance(payload, dict):
                    raise ValueError
            except ValueError:
                raise HTTPException(422, "body must be a JSON object")
            try:  # answered only after processing, so the provider redelivers if we fail (message ids de-duplicate)
                await run_in_threadpool(whatsapp_inbound, payload)
            except Busy:
                raise HTTPException(503, "busy, redeliver", headers={"Retry-After": "5"})
            return {"ok": True}

    # ------------------------------------------------------------------ voice key press (registered only when configured)
    if s.twilio_sid:

        @app.post("/api/webhooks/voice/{cid}")
        async def voice_keypress(cid: str, request: Request, x_twilio_signature: str | None = Header(default=None)):
            valid_cid(cid)
            params = dict(parse_qsl((await request.body()).decode("utf-8", "replace"), keep_blank_values=True))
            if not voice_signature(s.twilio_token, f"{s.public_base_url}/api/webhooks/voice/{cid}", params, x_twilio_signature):
                raise HTTPException(401, "invalid signature")
            if params.get("Digits") == "9" and store.get(cid):
                await run_in_threadpool(agent.handle, cid, "STOP", f"voice-stop:{cid}")
            return Response("<Response><Hangup/></Response>", media_type="application/xml")

    # ------------------------------------------------------------------ ops console API
    def since_days(days: int | None) -> str | None:
        if not days:
            return None
        return (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="milliseconds")

    def public(conv: dict) -> dict:
        d = {k: v for k, v in conv.items() if k not in ("key_enc", "key_hash", "shipment_ctx", "phone_enc", "customer_hash")}
        return d

    @app.get("/api/ops/conversations")
    def ops_list(
        state: str | None = None,
        brand: str | None = None,
        reason: str | None = None,
        outcome: str | None = None,
        q: str | None = None,
        needs_attention: bool = False,
        language: str | None = None,
        escalation: str | None = None,
        writeback: str | None = None,
        urgent: bool = False,
        limit: int = Query(100, ge=1, le=500),
        queue: str | None = None,
        days: int | None = Query(None, ge=1, le=365),
        u: dict = Depends(ops("viewer")),
    ):
        rows = conversation_list(
            store,
            brands=u["brands"],
            state=state,
            brand=brand,
            reason=reason,
            outcome=outcome,
            language=language,
            escalation=escalation,
            writeback=writeback,
            q=q,
            needs_attention=needs_attention,
            urgent=urgent,
            limit=limit,
            queue=queue,
            since=since_days(days),
        )
        return {"count": len(rows), "conversations": rows}

    @app.get("/api/ops/conversations/{cid}")
    def ops_get(cid: str, u: dict = Depends(ops("viewer"))):
        conv = scoped_conv(cid, u)
        messages, runs, escs = store.messages(cid), store.tool_runs(cid), store.escalations(cid)
        return {
            "conversation": public(conv),
            "messages": messages,
            "timeline": store.timeline(cid=cid),
            "tool_runs": runs,
            "escalations": escs,
            "case": case_summary(conv, messages, runs, escs, s.high_value_inr),
        }

    @app.get("/api/ops/shipments/{awb}/timeline")
    def ops_timeline(awb: str, tms: bool = False, u: dict = Depends(ops("viewer"))):
        local = store.timeline(awb=awb)
        conv = store.one("SELECT * FROM conversations WHERE awb=? ORDER BY created_at DESC LIMIT 1", (awb,))
        if u["brands"] is not None:
            allowed = {r["id"] for r in store.q("SELECT id,brand FROM conversations WHERE awb=?", (awb,)) if r["brand"] in u["brands"]}
            local = [e for e in local if e["conv_id"] in allowed]
            conv = conv if conv and conv["id"] in allowed else None
        out = {"awb": awb, "events": local}
        if tms and conv:
            try:
                out["tms_timeline"] = tools.call("get_shipment", conv["id"]).get("timeline", [])
            except Exception as e:
                out["tms_timeline_error"] = type(e).__name__
        return out

    @app.post("/api/ops/conversations/{cid}/takeover")
    def ops_takeover(cid: str, u: dict = Depends(ops("agent"))):
        scoped_conv(cid, u)
        try:
            return public(agent.ops_takeover(cid, u["user"]))
        except Exception as e:
            err(e)

    @app.post("/api/ops/conversations/{cid}/send")
    def ops_send(cid: str, body: OpsSend, u: dict = Depends(ops("agent"))):
        scoped_conv(cid, u)
        try:
            return agent.ops_send(cid, u["user"], body.text)
        except Exception as e:
            err(e)

    @app.post("/api/ops/conversations/{cid}/resume")
    def ops_resume(cid: str, u: dict = Depends(ops("agent"))):
        scoped_conv(cid, u)
        try:
            return public(agent.ops_resume(cid, u["user"]))
        except Exception as e:
            err(e)

    @app.post("/api/ops/conversations/{cid}/close")
    def ops_close(cid: str, body: OpsNote | None = None, u: dict = Depends(ops("agent"))):
        scoped_conv(cid, u)
        try:
            return public(agent.ops_close(cid, u["user"], (body.note if body else "")))
        except Exception as e:
            err(e)

    @app.post("/api/ops/conversations/{cid}/retry")
    def ops_retry(cid: str, u: dict = Depends(ops("agent"))):
        scoped_conv(cid, u)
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
    def ops_events(status: str | None = None, limit: int = Query(100, le=500), u: dict = Depends(ops("viewer"))):
        if u["brands"] is not None:
            raise HTTPException(403, "brand-limited tokens cannot read the shared event queue")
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

    @app.get("/api/ops/status")
    def ops_status(u: dict = Depends(ops("viewer"))):
        return {
            "channel": "whatsapp" if s.whatsapp_token else "simulated",
            "voice_calls": bool(s.twilio_sid),
            "storage_ephemeral": s.storage_ephemeral,
            "database": "postgresql" if store.postgres else "sqlite",
            "automation": automation_state(store, s),
            "eval_endpoints": s.eval_enabled,
            "polling": s.poll_enabled,
            "orphaned_rows": store.orphans(),
        }

    @app.post("/api/ops/safety/arm")
    def ops_arm(body: Arm, u: dict = Depends(ops("admin"))):
        if s.automation == "off":
            raise HTTPException(409, "AUTOMATION=off: change the configuration to enable automation")
        if not body.acknowledge:
            raise HTTPException(422, "set acknowledge=true after checking opt-outs and unfinished actions")
        released = arm(store, u["user"])
        for eid in store.events_due(10, s.event_max_attempts, s.event_stale_s):
            processor.process(eid)
        return {"released_events": released, "automation": automation_state(store, s)}

    @app.post("/api/ops/safety/disarm")
    def ops_disarm(u: dict = Depends(ops("admin"))):
        disarm(store)
        return {"automation": automation_state(store, s)}

    @app.get("/api/ops/metrics")
    def ops_metrics(brand: str | None = None, days: int | None = Query(None, ge=1, le=365), u: dict = Depends(ops("viewer"))):
        if u["brands"] is not None:
            if brand and brand not in u["brands"]:
                raise HTTPException(403, "not your brand")
            return metrics(store, brand or u["brands"], since=since_days(days))
        return metrics(store, brand, since=since_days(days))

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


app = None


def get_app() -> FastAPI:  # uvicorn app.api:get_app --factory
    return create_app()
