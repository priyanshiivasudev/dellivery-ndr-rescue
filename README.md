# Dellivery NDR Rescue: save failed COD deliveries on chat

An agent that contacts the customer of a failed delivery (NDR) on a WhatsApp-style web chat, in their language (English, Hinglish, Hindi, Tamil), fixes the problem (new slot, corrected address, switch to prepaid, or confirmed return) and writes the verified result back to the TMS exactly once. Ops get a live console with takeover and metrics.

```
TMS NDR feed (poll + webhook) ──► ingest ──► Agent orchestrator ◄──► Customer chat (/chat/{id})
                                                │  ▲                    Eval hooks (/api/eval/...)
                     NLU (rules, optional LLM)  │  │ state, history
                     Workflow engine            ▼  │
                     Safety guard      ToolBox (allowlist + validation) ──► TMS client ──► TMS sandbox
                     Reminders/escalation       │        (limiter, retries, idempotency, reconcile)
                                                ▼
                     SQLite: conversations · messages · timeline · tool_runs · escalations · ingest_events ──► Ops console (/console)
```

## Run it locally
```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt   # pinned; requirements.lock = full transitive set
cp .env.example .env                       # APP_ENV=development is already set there; fill placeholders you need
set -a; . ./.env; set +a
.venv/bin/uvicorn app.api:get_app --factory --port 8000
# console: http://localhost:8000/console   (open while no OPS_*_TOKEN is set, development only)
.venv/bin/pytest -q                                              # 159 tests, no network, no keys
.venv/bin/python eval/run_eval.py --pack pilot_pack              # deterministic 300-chat eval (unzip the pilot pack first)
.venv/bin/python eval/live_llm_eval.py                           # LIVE-LLM eval (needs LLM_* in env or .env; exits 2 if unset)
.venv/bin/python eval/live_llm_eval.py --mock                    # offline plumbing check of that harness (not a provider test)
```
`APP_ENV` defaults to **production** when unset, and production fails closed: the app will not start without a real `SECRET_KEY` (16+ chars) and an `OPS_ADMIN_TOKEN`, and the webhook rejects everything until `WEBHOOK_SECRET` is set. Locally use `APP_ENV=development`.

### Groq setup (OpenAI-compatible)
```
LLM_PROVIDER=openai
LLM_API_KEY=<your Groq key>          # from console.groq.com; goes in .env locally and in the Render dashboard, never in git
LLM_BASE_URL=https://api.groq.com/openai/v1
LLM_MODEL=openai/gpt-oss-20b         # ask the provider's /models endpoint what your key may use; llama-3.3-70b was not available to the test key
```
`app/llm.py` posts to `{LLM_BASE_URL}/chat/completions` with `Authorization: Bearer <key>` and the configured model (`reasoning_effort: low` for gpt-oss models, which otherwise spend the token budget thinking). Startup validation rejects an unknown provider, a key without a model, and a non-https base URL in production, with messages that never include secrets. Anthropic works too (`LLM_PROVIDER=anthropic`).
**Verification status:** the Groq path was exercised against the live Groq API with `openai/gpt-oss-20b` (see Results). It has not been run from the deployed Render instance with the production key, and Groq free-tier limits and model availability change, so re-run `eval/live_llm_eval.py` after any key or model change.

## Deploy to Render
`render.yaml` is a blueprint: Docker service on Render's **free plan**, health check `/health`, single instance. **Free means no persistent disk:** SQLite (`/data/ndr.db`) lives on the container's ephemeral filesystem, so every restart, redeploy and idle spin-down (about 15 minutes without traffic, then a slow cold start) erases conversations, opt-outs (a customer who said STOP could be contacted again), idempotency records and event state. That is acceptable for evaluation and demos, **not for real customers**. For a pilot, change to `plan: starter` and add `disk: {name: ndr-data, mountPath: /data, sizeGB: 1}`.
1. Push the repo, then in Render: *New → Blueprint* and pick the repo. Render creates `SECRET_KEY`, `OPS_ADMIN_TOKEN`, `OPS_AGENT_TOKEN`, `OPS_VIEWER_TOKEN` and `WEBHOOK_SECRET` itself (`generateValue`), so no secret is in the repo.
2. When prompted for the `sync: false` variables, enter `LLM_API_KEY` (Groq) and `TMS_API_KEY` (sandbox key; only needed for webhook/poll ingestion, the eval hooks use the key in each request).
3. After the first deploy open *Environment* and copy `OPS_ADMIN_TOKEN` (console login) and `WEBHOOK_SECRET`. Configure the TMS to POST NDR events to `https://<service>.onrender.com/api/webhooks/tms` with header `X-Webhook-Secret: <WEBHOOK_SECRET>`.
4. Check `GET /health` (`{"ok":true,"eval_endpoints":true,"llm":true}`), then run one conversation through the eval hooks and watch it in `/console`.
Do **not** change `SECRET_KEY` later: stored TMS keys are encrypted with it. The container starts as root only to `chown` the mounted disk, then drops to an unprivileged user (on the free plan there is no disk, so it only fixes `/data` inside the image).

### Event ingestion and polling
NDR events from the webhook and the poller share one lifecycle (`app/ingest.py`, table `ingest_events`): `received → processing → processed`, or `failed` (retried with exponential backoff, at most `EVENT_MAX_ATTEMPTS`) and finally `dead` (visible in the console metrics and `GET /api/ops/events`; an admin retries with `POST /api/ops/events/{id}/retry`). An event is `processed` only after `Agent.start` succeeded, so a failure cannot swallow it; claiming is one atomic UPDATE so concurrent duplicates run once; a crashed worker's `processing` lock expires after `EVENT_STALE_SECONDS` and the scheduler retries it; a missing TMS key parks the event without using an attempt. `Agent.start` is idempotent per shipment and resumes a half-created conversation without a second opening message.
`POLL_ENABLED` stays `false` by default. To enable: set `TMS_API_KEY` and `POLL_ENABLED=true` in Render (poll interval `POLL_INTERVAL_SECONDS`). Polling uses the same event ids as webhooks (`ndr:<ndr_id>`), so an NDR seen both ways is one event.

### Eval hooks (exact schemas, behind `EVAL_ENDPOINTS_ENABLED`; deliberately unauthenticated so the evaluator can call them)
* `POST /api/eval/conversations` `{"awb","tms_api_key"}` → `{"conversation_id","messages":[{"text"}]}`: reads the NDR from the TMS with that key and sends the opener.
* `POST /api/eval/conversations/{id}/messages` `{"text"}` → `{"messages":[{"text"}]}`: returns only after the agent has finished, including the TMS write and its verification. (An optional `message_id` makes redelivery idempotent.)

## How it works
| Module | Responsibility |
|---|---|
| `app/tms.py` | TMS client: per-key sliding-window limiter (28/min vs the 30 limit), exponential backoff with jitter, `Retry-After`, pagination, timeouts. Writes carry an **Idempotency-Key** and are retried only with that same key; an unknown outcome raises `TMSAmbiguousWrite` |
| `app/tools.py` | The only way anything changes the world. Allowlisted tools, pydantic-validated arguments, brand `allowed_actions` gate. Writes are persisted (`tool_runs`) **before** the call, pre-checked against fresh TMS state (skip if already done, refuse if the shipment is RTO), executed, **verified** from the response or a read-back, and reconciled by read-back after ambiguous failures |
| `app/nlu.py` | Language detection (script + Roman Hindi/Tamil), 17 intents with confidences, entities: day (today/tomorrow/day-after/weekday/date), slot, house line, landmark, pincode (5-digit typos flagged). Multi-intent per message |
| `app/llm.py` | Optional LLM call (Anthropic, or any OpenAI-compatible provider such as a free Groq / OpenRouter / Gemini key via `LLM_BASE_URL`) **only** when rules are unsure. Input is PII-masked; no tools, no shipment data; JSON validated against an allowlist; cannot create an opt-out; tokens and ₹ cost recorded |
| `app/engine.py` | Orchestrator and persistent state machine (INITIALIZED … CLOSED), 5 reason workflows, confirmation step, escalation, STOP, reminder + hand-off scheduler, ops takeover/resume/close/retry |
| `app/i18n.py` | Reply templates in 4 languages (Devanagari and Tamil script, Hinglish in Roman). No promise wording anywhere |
| `app/ingest.py` | Durable event lifecycle shared by webhook and poller (retry, backoff, crash recovery, dedupe) |
| `app/db.py` / `app/api.py` / `app/config.py` | SQLite store (TMS key encrypted at rest, phone stored masked) / FastAPI: eval hooks, chat, webhook, ops API, security middleware / settings and startup validation |

Flow rule: **NLU → workflow decision → backend validation → explicit customer confirmation → tool call → verified TMS result → reply.** The reply says "done" only after the tool layer has verified the TMS state.

### Conversation behaviour
* Opener per reason code; day + slot, or house/landmark/pincode (pincode checked with `/v1/pincodes` before any address write), or prepaid, or return.
* Confirms back every consequential action ("To confirm: …? yes/no"); a new value in the confirm step re-confirms; "no" cancels.
* Past the window / Sunday → offers the valid days. Discount or refund asks → a polite no with the real options. Off-topic → steers back. Abuse → one polite close, no argument (but a later genuine request still works). "Never ordered" → RTO after confirmation + flagged for desk review.
* No reply → **one** reminder, then hand-off to ops (no spam). Reply, resolve, STOP or takeover cancel the timer.
* Escalation (customer asks for a human, complaint/fraud words, 3 misunderstandings, unsupported/failed TMS action) saves context, pauses automation, shows in the console; the desk can take over, message, resume, close, or retry the confirmed action.

## Safety and security
* **Webhook:** `POST /api/webhooks/tms` requires `X-Webhook-Secret` (constant-time compare). With no `WEBHOOK_SECRET` configured it answers 503 in production and is open only when `APP_ENV=development`.
* **Startup validation (`validate_settings`):** production refuses to start with a missing/short/default `SECRET_KEY`, no admin ops token, short tokens, a bad `LLM_PROVIDER`, an LLM key without a model, or a non-https LLM URL.
* **PII:** names, phones, emails, addresses, pincodes, AWBs, conversation ids and key-like strings are masked in LLM prompts and in every log record. The LLM sees one masked message plus the workflow state: no shipment data, no tools. Tool-run and timeline records keep the *shape* of a write (`[redacted:19 chars]`, `411XXX`) but not the customer's address; TMS bodies are never logged. Phones are stored masked; the TMS key is stored Fernet-encrypted (key derived from `SECRET_KEY`).
* **Public endpoints:** conversation ids are 128-bit random values and act as bearer credentials for the chat/eval message endpoints (malformed ids are rejected before touching the DB). Per-IP and per-conversation rate limits (`PUBLIC_RATE_PER_MIN`, `CONV_RATE_PER_MIN`, in-memory), a request-size cap (`MAX_BODY_BYTES`), `Cache-Control: no-store` on API/chat responses, and `X-Content-Type-Options`, `Referrer-Policy`, `X-Frame-Options`, a CSP. Everything under `/api/ops/*` and `/api/chat/start` needs an ops token (viewer/agent/admin). The eval hooks need no auth, by requirement.
* **Behaviour:** STOP flips a local opt-out first (blocks every automated message, cancels reminders), then syncs the TMS (retried by the scheduler); it beats a human takeover. Takeover blocks automation until an explicit resume. One reminder per conversation and per shipment. Outbound text passes a promise filter (refund / discount / cashback / compensation / free delivery). Unknown, missing or malformed NDR reason codes are **never** guessed into a workflow: the customer is not contacted, the shipment is escalated with the reason in the timeline.
* **Resume safety:** when ops resume a conversation whose confirmed action was in flight, the agent first reads the TMS. Already applied → it finalises without a second write. Not applied → it drops the stale confirmation and asks the customer again. TMS unreadable → the resume is refused.

## Results (honest numbers)
**1. Deterministic evaluation (`eval/run_eval.py`)**: 300 sample chats, rules only (no LLM is built, whatever keys exist), in-process fake TMS with the sandbox's semantics (verified against the real sandbox: idempotency replay, window checks, no state guards). Last run:

| Metric | Clean TMS | 30% 5xx + 30% lost write responses |
|---|---|---|
| Outcome accuracy | 100% (300/300) | 100% |
| TMS write-back accuracy | 100% | 100% |
| Intent / entity accuracy (first turn) | 100% / 100% | 100% / 100% |
| Duplicate writes | 0 | 0 |
| Escalation rate | 7.0% (the 21 no-reply hand-offs) | 7.0% |
| Recovery actions verified in TMS | 61% of contacted | 61% |

This measures the workflow engine, not an LLM. The 300 samples are template-generated and I developed against them, so 100% says little about hidden, messier conversations.

**2. Live-LLM evaluation (`eval/live_llm_eval.py`)**: 32 scripted conversations (ambiguous English, Hindi, Hinglish, Tamil, address corrections, slot changes, prepaid, refusals, abuse, STOP, prompt injection, off-topic, escalation) through the real agent with the configured provider, plus 7 *simulated* provider faults (timeout, 429, 500, 401, malformed JSON, empty content, hostile output). It enforces four invariants on every case (no write outside a confirming turn, no success outcome without a TMS write, no promise language, no identifier in any request sent to the provider) and, in live mode, the expected action per case. Run against Groq `openai/gpt-oss-20b` on the test key: 32/32 passed, 0 invariant failures, 7/7 simulated faults handled, p50 latency about 0.5 s. **The LLM was consulted in only 6 of 32 cases** because the rules resolved the rest; the report lists which cases were expected to need it but did not. So this shows the LLM path is safe and works, not that the LLM is accurate on hard language. Faults are simulated because they cannot be provoked on demand from a live API. The report (`eval/live_llm_report.json`, git-ignored) holds no keys and no customer data. `--mock` runs the same harness against a scripted provider and labels itself as plumbing-only.

## Funnel metrics (ops console)
Contacted → responded → **agreed to an action** (customer confirmed) → **recovery action verified** (TMS write read back; a new attempt booked is a subset) → **rescued = TMS reports DELIVERED** after that action. A rescheduled shipment is *not* counted as rescued until the TMS shows delivery; the scheduler re-reads recovered shipments every 15 minutes, and the sandbox does not expose a delivered status, so "rescued" stays 0 there. A refusal never becomes an RTO without the customer's explicit yes, and a brand can set `rto_requires_ops_review` in `config/brands.json` so every return waits for a human.

## Known limits
* **SQLite, one instance.** WAL-mode SQLite on one persistent disk (paid plan) is fine for a pilot but cannot be shared between instances: keep `numInstances: 1`. Per-conversation locks, event claiming and rate limiters are in-process; scaling out needs PostgreSQL (row locks / `SELECT ... FOR UPDATE SKIP LOCKED` for events) and a shared limiter. A deploy restarts the process, so a request in flight during a deploy can fail and is retried by the caller (events are durable; eval-hook calls are not queued). The disk is not backed up by this app (use Render disk snapshots).
* **Encryption design.** The TMS key is Fernet-encrypted with a key derived from `SECRET_KEY`: protects a copied database file, not a compromised running service. Rotating `SECRET_KEY` makes stored keys undecryptable (conversations fail closed). Message text and the customer's first name are stored in clear (ops need transcripts); the disk itself is encrypted at rest by Render.
* **Conversation ids are bearer links**: anyone holding a chat URL can read and post to that conversation. Ids are unguessable and rate-limited, but there is no login for customers; WhatsApp's channel identity would replace this.
* **Rescue evidence** needs a delivered signal that the sandbox TMS does not provide (see above). Slot names have no clock times because the TMS defines none. The web chat stands in for WhatsApp Business (no templates / 24-hour window).
* **Bonus status:** pincode serviceability check (gates every address write) and Hindi/Tamil script replies are done; outbound voice is not.
* **Not verified here:** the Docker image build (no Docker on the development machine), the Render deploy of this version, and the live Groq path from the deployed instance.

Docs: [`docs/discovery.md`](docs/discovery.md).
