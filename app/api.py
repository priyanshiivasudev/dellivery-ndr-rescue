"""HTTP surface: eval hooks, customer chat, TMS webhook, ops console API, static pages."""
from __future__ import annotations

import logging
import statistics
import threading
import time
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Callable

from fastapi import BackgroundTasks, Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel, Field

from .config import Settings, get_settings
from .db import Store, key_hash
from .engine import Agent, NotFound
from .llm import LLMNLU
from .pii import install_log_masking
from .tms import TMSClient, TMSError, TMSUnavailable
from .tools import ToolBox, ToolRejected, ToolUnavailable

log = logging.getLogger("api")
STATIC = Path(__file__).parent / "static"
RANK = {"viewer": 1, "agent": 2, "admin": 3}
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


def create_app(settings: Settings | None = None, tms_factory: Callable[[str], TMSClient] | None = None,
               llm: LLMNLU | None = None, background: bool | None = None) -> FastAPI:
    s = settings or get_settings()
    store = Store(s.db_path)
    tools = ToolBox(store, s, tms_factory)
    llm = llm if llm is not None else (LLMNLU(store, s) if s.llm_enabled else None)
    agent = Agent(store, tools, s, llm)
    stop = threading.Event()

    def loop():
        last_poll = 0.0
        while not stop.wait(15):
            try:
                agent.tick()
                if s.poll_enabled and s.tms_default_key and time.time() - last_poll > s.poll_interval_s:
                    last_poll = time.time()
                    ingest(s.tms_default_key, 10)
            except Exception:  # never let the scheduler die
                log.exception("scheduler iteration failed")

    def ingest(api_key: str, limit: int) -> dict:
        tms = tools.client_for_key(api_key)
        kh = key_hash(api_key)
        started = skipped = 0
        try:
            for ndr in tms.list_ndr("open"):
                if started >= limit:
                    break
                if store.one("SELECT id FROM conversations WHERE awb=? AND key_hash=?", (ndr["awb"], kh)):
                    skipped += 1
                    continue
                if store.seen_webhook(f"poll:{ndr['ndr_id']}"):
                    skipped += 1
                    continue
                try:
                    agent.start(ndr["awb"], api_key, source="poll")
                    started += 1
                except (NotFound, TMSError, TMSUnavailable) as e:
                    log.warning("could not start conversation: %s", type(e).__name__)
        except TMSUnavailable as e:
            return {"started": started, "skipped": skipped, "error": str(e)}
        return {"started": started, "skipped": skipped}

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
        def eval_start(body: EvalStart):
            try:
                cid, msgs = agent.start(body.awb, body.tms_api_key, source="eval")
            except Exception as e:
                err(e)
            return {"conversation_id": cid, "messages": [{"text": m} for m in msgs]}

        @app.post("/api/eval/conversations/{cid}/messages")
        def eval_message(cid: str, body: EvalMessage):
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
    def chat_messages(cid: str, after: int = 0):
        conv = store.get(cid)
        if not conv:
            raise HTTPException(404, "not found")
        return {"state": conv["state"], "messages": store.messages(cid, after),
                "header": {"brand": conv["brand"], "language": conv["language"]}}

    @app.post("/api/chat/{cid}/messages")
    def chat_send(cid: str, body: EvalMessage):
        try:
            replies = agent.handle(cid, body.text, body.message_id)
        except Exception as e:
            err(e)
        return {"messages": [{"text": m} for m in replies]}

    # ------------------------------------------------------------------ TMS webhook (dedupes, then starts a conversation)
    @app.post("/api/webhooks/tms")
    async def tms_webhook(request: Request, bg: BackgroundTasks, x_webhook_secret: str | None = Header(default=None)):
        import os
        secret = os.getenv("WEBHOOK_SECRET")
        if secret and x_webhook_secret != secret:
            raise HTTPException(401, "bad webhook secret")
        body = await request.json()
        ev = body.get("data", body) if isinstance(body, dict) else {}
        awb = ev.get("awb")
        event_id = str(body.get("event_id") or ev.get("ndr_id") or awb)
        if not awb:
            raise HTTPException(422, "awb missing")
        if store.seen_webhook(f"hook:{event_id}"):
            return {"status": "duplicate_ignored"}
        if not s.tms_default_key:
            raise HTTPException(503, "no default TMS key configured")
        bg.add_task(lambda: agent.start(awb, s.tms_default_key, source="webhook"))
        return {"status": "accepted"}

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
        return ingest(key, body.limit)

    @app.post("/api/ops/tick")
    def ops_tick(force: bool = False, _: dict = Depends(ops("admin"))):
        return agent.tick(force=force)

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
    where, args = ("WHERE brand=?", (brand,)) if brand else ("", ())
    rows = store.q(f"SELECT id,brand,reason_code,state,outcome,contacted_at,resolved_at,last_customer_at,reminder_sent,opted_out FROM conversations {where}", args)
    contacted = [r for r in rows if r["contacted_at"]]
    rescued = [r for r in contacted if r["outcome"] in RESCUE_OUTCOMES]
    rto = [r for r in contacted if r["outcome"] == "rto_confirmed"]
    ttr = sorted(m for m in (_mins(r["contacted_at"], r["resolved_at"]) for r in rescued) if m is not None)
    esc = [r for r in contacted if store.one("SELECT 1 AS x FROM escalations WHERE conv_id=? AND blocking=1", (r["id"],))]
    runs = store.q("SELECT status FROM tool_runs")
    ok_runs = [r for r in runs if r["status"] in ("success", "noop")]
    cost = store.one("SELECT COALESCE(SUM(cost_inr),0) AS c, COALESCE(SUM(in_tokens),0) AS i, COALESCE(SUM(out_tokens),0) AS o, COUNT(*) AS n FROM llm_usage")
    n = len(contacted)

    def by(field):
        out = {}
        for r in contacted:
            d = out.setdefault(r[field] or "unknown", {"contacted": 0, "rescued": 0})
            d["contacted"] += 1
            d["rescued"] += r["outcome"] in RESCUE_OUTCOMES
        for d in out.values():
            d["rescued_pct"] = round(100 * d["rescued"] / d["contacted"], 1)
        return out

    return {
        "contacted": n,
        "responded": len([r for r in contacted if r["last_customer_at"]]),
        "resolved": len([r for r in contacted if r["state"] in ("RESOLVED", "REFUSED")]),
        "rescued": len(rescued),
        "rescued_pct": round(100 * len(rescued) / n, 1) if n else 0.0,
        "rto_confirmed": len(rto),
        "escalated": len(esc),
        "escalation_rate_pct": round(100 * len(esc) / n, 1) if n else 0.0,
        "opted_out": len([r for r in contacted if r["opted_out"]]),
        "no_reply_reminded": len([r for r in contacted if r["reminder_sent"]]),
        "open": len([r for r in contacted if r["state"] in ("AWAITING_RESPONSE", "COLLECTING_INFORMATION", "AWAITING_CONFIRMATION", "CONTACTED")]),
        "time_to_resolve_min": {"median": round(statistics.median(ttr), 2) if ttr else None,
                                "p90": round(ttr[int(0.9 * (len(ttr) - 1))], 2) if ttr else None},
        "tool_success_rate_pct": round(100 * len(ok_runs) / len(runs), 1) if runs else None,
        "llm": {"calls": cost["n"], "tokens_in": cost["i"], "tokens_out": cost["o"], "cost_inr": round(cost["c"], 4)},
        "cost_per_rescue_inr": round(cost["c"] / len(rescued), 4) if rescued else None,
        "estimated_rto_saved_inr": len(rescued) * RTO_SAVING_INR,
        "by_brand": by("brand"), "by_reason": by("reason_code"),
    }


app = None


def get_app() -> FastAPI:  # uvicorn app.api:get_app --factory
    return create_app()
