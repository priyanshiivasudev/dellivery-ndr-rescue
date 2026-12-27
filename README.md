# Dellivery NDR Rescue: save failed COD deliveries on chat

An agent that contacts the customer of a failed delivery (NDR) on a WhatsApp-style web chat, in their language (English, Hinglish, Hindi, Tamil), fixes the problem (new slot, corrected address, switch to prepaid, or confirmed return) and writes the verified result back to the TMS exactly once. Ops get a live console with takeover and metrics.

**Live demo:** <https://dellivery-ndr-rescue-3.onrender.com> (ops console at [/console](https://dellivery-ndr-rescue-3.onrender.com/console), token required). Free hosting: the first request after an idle spell is slow.

```
TMS NDR feed (poll + webhook) ──► ingest ──► Agent orchestrator ◄──► Customer chat (/chat/{id})
                                                │  ▲                    Eval hooks (/api/eval/...)
                     NLU (rules, optional LLM)  │  │ state, history
                     Workflow engine            ▼  │
                     Safety guard      ToolBox (allowlist + validation) ──► TMS client ──► TMS sandbox
                     Reminders/escalation       │        (limiter, retries, idempotency, reconcile)
                                                ▼
                     SQLite or PostgreSQL: conversations · messages · timeline · tool_runs · escalations · ingest_events
                     · suppressions · leases ──► Ops console (/console)
```

## Run it locally
```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt   # pinned; requirements.lock = full transitive set
cp .env.example .env                       # APP_ENV=development is already set there; fill placeholders you need
set -a; . ./.env; set +a
.venv/bin/uvicorn app.api:get_app --factory --port 8000
# console: http://localhost:8000/console   (open while no OPS_*_TOKEN is set, development only)
.venv/bin/pytest -q                                              # 409 tests, no network, no keys
.venv/bin/ruff check . && .venv/bin/ruff format --check .         # lint and formatting (CI also runs PostgreSQL and a Docker smoke test)
TEST_DATABASE_URL=postgresql://... .venv/bin/pytest -q          # same suite on PostgreSQL (one SQLite-only test is skipped)
.venv/bin/python eval/run_eval.py --pack pilot_pack              # deterministic 300-chat eval (unzip the pilot pack first)
.venv/bin/python eval/run_scenarios.py --set holdout_v2          # scenarios + labelled utterances, with confusion matrices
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

## Implemented vs simulated
| | Status |
|---|---|
| Customer channel | **Simulated by default**: a web chat stands in for WhatsApp |
| WhatsApp | Cloud API sender, outbox, signed inbound webhook (`app/whatsapp.py`). **Off unless configured; never run against Meta** (mock provider only) |
| Voice call | One call to a customer who ignored the opener and the reminder (`app/voice.py`, Twilio). **Off unless configured; never run against Twilio** |
| Geocoded address check | `GEOCODER=indiapost` or `nominatim` (`app/geocode.py`), off by default; each got one live test lookup |
| Pincode serviceability | Real: the TMS pincode API, before any address write |
| Hindi and Tamil script replies | Real: replies use Devanagari or Tamil script when the customer does |
| TMS | Real client for the sandbox; tests use an in-process fake |
| LLM | Optional real provider; rules work without it |
| Rescues and savings | A rescue needs `DELIVERED` from the TMS (the sandbox never reports it, so it stays 0); savings are estimates from an assumed freight cost |

## Phone channels and geocoding (all optional, all off by default)
**Who can be reached.** The sandbox's phone numbers are made up and may belong to real people, so a number is used, or even stored (encrypted), only if it is in `OUTREACH_ALLOWLIST` (or `OUTREACH_ALLOW_ALL=true`). Evaluation-hook chats never leave the web chat.

**WhatsApp:** set `WHATSAPP_TOKEN`, `WHATSAPP_PHONE_NUMBER_ID`, `WHATSAPP_APP_SECRET`, `WHATSAPP_VERIFY_TOKEN` (all four), point Meta's webhook at `/api/webhooks/whatsapp`, and list templates Meta has approved in `WHATSAPP_APPROVED_TEMPLATES=ndr_opener:en,ndr_reminder:en,...` (body parameters: first name, brand, item). Outside the 24-hour window without an approved template nothing is sent and the case is flagged. The API has no idempotency key: a send with an unknown outcome is never repeated; only 429 and connection failures are retried. Free text the desk must see is in the console as before.

**Voice:** `TWILIO_ACCOUNT_SID`, `TWILIO_AUTH_TOKEN`, `TWILIO_FROM_NUMBER`, `PUBLIC_BASE_URL`. One call per conversation, 9:00-21:00 IST, in the customer's language (Hinglish is spoken from the Hindi text). The call asks them to reply on chat; no key press changes a shipment; 9 is STOP (signature-verified). **To try it:** set `VOICE_TEST_NUMBER` to your own phone (every call then goes there, never to the customer), start a conversation from the console, do not reply, and press *Force reminders* twice (calling hours of 9:00 to 21:00 IST apply to customers, not to the test number). A Twilio trial account calls only verified numbers, plays its own notice first, and needs India enabled under Voice geographic permissions. Calls cost money and automated calling in India is regulated (TRAI/DND): check both before enabling.

**Geocoder:** `indiapost` sends only the pincode. `nominatim` **sends the customer's address to a public third party** and is limited to one request a second. Either can only add a "please double-check" line; a failed lookup says nothing.

## Startup safety guard (`app/safety.py`)
A new or wiped database no longer knows what was already sent, so **webhook, poll and bulk ingest are held until an admin arms automation** (console button, or `POST /api/ops/safety/arm {"acknowledge": true}`). Held events are stored, not dropped, and are released on arming. The permission is stored in the same database, so losing the data loses the permission. `AUTOMATION=guarded` (production default) | `on` (development default; also for a trusted persistent database) | `off` (cannot be armed). Upgrading an existing deployment also starts held: arm it once.

Not held, because a person asks for them explicitly: the eval hooks, starting one chat from the console, and replies in an existing chat. Each still checks the TMS's opt-out flag before contact and before every write. Phone-level opt-outs (the same customer on another shipment) live only in the database and **are** lost with it.

## Storage: SQLite or PostgreSQL
SQLite (`DB_PATH`) is the default and needs nothing. Set `DATABASE_URL=postgresql://user:password@host:5432/db?sslmode=require` to use PostgreSQL instead; `psycopg` is already in the image. Tables and new columns are created at start (additive only, under an advisory lock so two instances can start together). There is **no tool to move existing SQLite data into PostgreSQL**.

What must survive a restart, and therefore needs a disk or PostgreSQL: conversations and messages, opt-outs (`suppressions`), idempotency records (`tool_runs`), NDR de-duplication (`ingest_events`), timeline and escalations. Evaluation reports are plain files under `eval/` and are not kept by the service.

## Deploy to Render
`render.yaml` is a blueprint: Docker service on Render's **free plan**, health check `/health`, single instance. **Free means no persistent disk:** SQLite (`/data/ndr.db`) lives on the container's ephemeral filesystem, so every restart, redeploy and idle spin-down (about 15 minutes without traffic, then a slow cold start) erases conversations, opt-outs (a customer who said STOP could be contacted again), idempotency records and event state. That is acceptable for evaluation and demos, **not for real customers**. For a pilot, either set `DATABASE_URL` to a PostgreSQL database, or change to `plan: starter` and add `disk: {name: ndr-data, mountPath: /data, sizeGB: 1}`. A free instance that has spun down also runs no reminders until the next request. The blueprint sets `STORAGE_EPHEMERAL=true` (the console shows a warning) and `AUTOMATION=guarded`, so after each fresh start webhook/poll contact stays held until you arm it. A free web service cannot run a second worker; the scheduler is a thread inside the app.
1. Push the repo, then in Render: *New → Blueprint* and pick the repo. Render creates `SECRET_KEY`, `OPS_ADMIN_TOKEN`, `OPS_AGENT_TOKEN`, `OPS_VIEWER_TOKEN` and `WEBHOOK_SECRET` itself (`generateValue`), so no secret is in the repo.
2. When prompted for the `sync: false` variables, enter `LLM_API_KEY` (Groq) and `TMS_API_KEY` (sandbox key; only needed for webhook/poll ingestion, the eval hooks use the key in each request).
3. After the first deploy open *Environment* and copy `OPS_ADMIN_TOKEN` (console login) and `WEBHOOK_SECRET`. Configure the TMS to POST NDR events to `https://<service>.onrender.com/api/webhooks/tms` with header `X-Webhook-Secret: <WEBHOOK_SECRET>`.
4. Check `GET /health` (`{"ok":true,"eval_endpoints":true,"llm":true}`), then run one conversation through the eval hooks and watch it in `/console`.
Do **not** change `SECRET_KEY` later: stored TMS keys are encrypted with it. The container starts as root only to `chown` the mounted disk, then drops to an unprivileged user (on the free plan there is no disk, so it only fixes `/data` inside the image).

### Event ingestion and polling
Webhook and poller share one lifecycle (`app/ingest.py`, table `ingest_events`): `received → processing → processed`, or `failed` (retried with backoff, at most `EVENT_MAX_ATTEMPTS`) and finally `dead` (visible in the console; an admin retries with `POST /api/ops/events/{id}/retry`). Claiming is one atomic UPDATE; a crashed worker's lock expires after `EVENT_STALE_SECONDS`.

**NDR identity** (`app/identity.py`) is compared field by field, so it does not matter which channel, or how many fields, a delivery brings:

1. `ndr_id`, when both sides have it: equal is the same NDR, different is a different one.
2. Otherwise `attempt_no` and `attempted_at` (the only attempt fields the TMS provides): every field both sides have must agree, and at least one must be shared.
3. Otherwise unknown. The same courier reason and remark is then treated as a repeat: **no second contact**, and the desk gets a non-blocking `unidentified_repeat_ndr` flag. A different reason or remark is treated as a new NDR.

The webhook's `event_id` identifies a *delivery*, not an NDR: it is kept in `hook_event_id` (later ids go to the timeline) and names the row only when the payload has none of the fields above. When a conversation is about to start, identity is taken from the **TMS record**, stored as `conversations.ndr_key`, and protected by a unique index per tenant; a per-shipment database lease serialises concurrent webhook and poll. A genuinely newer NDR closes the older open conversation (`superseded_by_new_ndr`), **unless** a human owns it, it is escalated, or a write is unsettled: then nobody is contacted and the desk is flagged (`new_ndr_while_case_open`). Rows from older versions keep working (columns and index are added on start). The console's manual ingest follows the same rules; the eval hooks do not, so an evaluator can start a finished shipment again.

Limits: a delivery carrying only an `event_id` gets its own row (processed, pointing at the same conversation). If the TMS reused an `attempt_no` without `ndr_id` or `attempted_at`, two attempts would look like one. A stale webhook for an old attempt resolves to the TMS's current NDR.

`POLL_ENABLED` stays `false` by default. To enable: set `TMS_API_KEY` and `POLL_ENABLED=true`, and arm automation. Polling is covered by tests against the fake TMS; it has not been run with these changes against the real sandbox.

### Eval hooks (exact schemas, behind `EVAL_ENDPOINTS_ENABLED`; deliberately unauthenticated so the evaluator can call them)
* `POST /api/eval/conversations` `{"awb","tms_api_key"}` → `{"conversation_id","messages":[{"text"}]}`: reads the NDR from the TMS with that key and sends the opener.
* `POST /api/eval/conversations/{id}/messages` `{"text"}` → `{"messages":[{"text"}]}`: returns only after the agent has finished, including the TMS write and its verification. (An optional `message_id` makes redelivery idempotent.)

## How it works
| Module | Responsibility |
|---|---|
| `app/identity.py` | One identity for one NDR across webhook, polling and console |
| `app/intent.py` | Refusal and confirmation rules (the two intents that can cause a write) |
| `app/opsview.py` | Brand- and time-scoped metrics, per-language analytics, operator queues and the urgent queue |
| `app/casework.py` / `app/address.py` | Case summary for the desk (why, tried, context, action) / address checks |
| `app/safety.py` / `app/channels.py` / `app/trace.py` | Startup guard / channel interface / one log line per event, correlated by a trace id |
| `app/tms.py` | TMS client: per-key sliding-window limiter (28/min vs the 30 limit), exponential backoff with jitter, `Retry-After`, pagination, timeouts. Writes carry an **Idempotency-Key** and are retried only with that same key; an unknown outcome raises `TMSAmbiguousWrite` |
| `app/tools.py` | The only way anything changes the world. Allowlisted tools, pydantic-validated arguments, brand `allowed_actions` gate. Writes are persisted (`tool_runs`) **before** the call, pre-checked against fresh TMS state (skip if already done; refuse if RTO, delivered, opted out, or **changed outside this chat**), executed, **verified** from the response (read back if replayed or incomplete), and reconciled by read-back after ambiguous failures. An unreadable 2xx body, exhausted 429s, or a 4xx after an unanswered write are never taken as a definite answer |
| `app/nlu.py` | Language detection (script + Roman Hindi/Tamil), 17 intents with confidences, entities: day (today/tomorrow/day-after/weekday/date), slot, house line, landmark, pincode (5-digit typos flagged). Multi-intent per message |
| `app/llm.py` | Optional LLM call (Anthropic, or any OpenAI-compatible provider such as a free Groq / OpenRouter / Gemini key via `LLM_BASE_URL`) **only** when rules are unsure. Input is PII-masked; no tools, no shipment data; JSON validated against an allowlist; cannot create an opt-out; tokens and ₹ cost recorded |
| `app/engine.py` | Orchestrator and persistent state machine (INITIALIZED … CLOSED), 5 reason workflows, confirmation step, escalation, STOP, reminder + hand-off scheduler, ops takeover/resume/close/retry |
| `app/i18n.py` | Reply templates in 4 languages (Devanagari and Tamil script, Hinglish in Roman). No promise wording anywhere |
| `app/ingest.py` | Durable event lifecycle shared by webhook and poller (retry, backoff, crash recovery, dedupe) |
| `app/db.py` / `app/api.py` / `app/config.py` | SQLite/PostgreSQL store with cross-process leases (TMS key encrypted at rest, phone stored masked, keyed phone hash for opt-outs) / FastAPI: eval hooks, chat, webhook, ops API, security middleware / settings and startup validation |

Flow rule: **NLU → workflow decision → backend validation → explicit customer confirmation → tool call → verified TMS result → reply.** The reply says "done" only after the tool layer has verified the TMS state.

### Conversation behaviour
* Opener per reason code; day + slot, or house/landmark/pincode (pincode checked with `/v1/pincodes` before any address write), or prepaid, or return.
* Confirms back every consequential action ("To confirm: …? yes/no"); a new value in the confirm step re-confirms; "no" cancels.
* Past the window / Sunday → offers the valid days. Discount, refund or guaranteed-time asks → a polite no with the real options. "Don't cancel" is not a refusal; "ok maybe" is not a yes. Two different pincodes, or a pincode that usually belongs to another city, are questioned. If the pincode service gives no clear answer, nothing is claimed either way and the desk verifies. Off-topic → steers back. Abuse → one polite close, no argument (but a later genuine request still works). "Never ordered" → RTO after confirmation + flagged for desk review.
* No reply → **one** reminder, then hand-off to ops (no spam). Reply, resolve, STOP or takeover cancel the timer.
* Escalation (customer asks for a human, complaint/fraud words, 3 misunderstandings, unsupported/failed TMS action) saves context, pauses automation, shows in the console; the desk can take over, message, resume, close, or retry the confirmed action.

## Safety and security
* **Webhook:** `POST /api/webhooks/tms` requires `X-Webhook-Secret` (constant-time compare). With no `WEBHOOK_SECRET` configured it answers 503 in production and is open only when `APP_ENV=development`.
* **Startup validation (`validate_settings`):** production refuses to start with a missing/short/default `SECRET_KEY`, no admin ops token, short tokens, a bad `LLM_PROVIDER`, an LLM key without a model, or a non-https LLM URL.
* **PII:** names, phones (including spaced forms), emails, addresses, pincodes, AWBs, conversation ids and key-like strings are masked in LLM prompts and log records, including tracebacks. **A message that may contain an address is never sent to the LLM**, because a new address cannot be masked reliably. Tool-run records keep the shape of a write, not the address. Phones are stored masked plus a keyed hash; the TMS key is Fernet-encrypted.
* **Consent:** a write needs an explicit yes or go-ahead to exactly the pending action. "ok", "fine", "hmm", "ठीक है", "சரி", questions, "yes but…" and "wait" are not consent; a changed date or address voids the earlier proposal; a model can never supply consent; a proposal does not survive a human takeover; the desk can only retry an action the customer confirmed. A conditional or self-contradicting refusal gets a question, not an action.
* **STOP:** written to the database *before* anything else, without waiting for the conversation lock. It clears pending actions and timers, suppresses the shipment and the same customer phone (per TMS key) including future starts, and allows exactly one acknowledgement. Every outgoing insert re-checks the flag in the same SQL statement. The TMS is told afterwards and retried until it lands; a TMS outage never re-enables messaging. Changing `SECRET_KEY` breaks phone matching (shipment-level suppression still holds).
* **Concurrency:** each conversation and shipment start is serialised by a thread lock plus an expiring database lease, so several processes sharing one database cannot double-act. Reminders are claimed atomically.
* **Operator access:** `OPS_ADMIN/AGENT/VIEWER_TOKEN` see all brands. `OPS_BRAND_TOKENS` (JSON) issues viewer/agent tokens limited to named brands; they cannot start conversations or read the shared event queue.
* **Brand config** (`config/brands.json`: tone, languages, allowed actions, reminder delay, `rto_requires_ops_review`, `rto_cost_inr`) is validated. Production refuses to start on an invalid file; at runtime an unreadable or invalid section allows **no** shipment changes. Unlisted brands get the default section.
* **Public endpoints:** conversation ids are 128-bit random values and act as bearer credentials for the chat/eval message endpoints (malformed ids are rejected before touching the DB). Per-IP and per-conversation rate limits (`PUBLIC_RATE_PER_MIN`, `CONV_RATE_PER_MIN`, in-memory), a request-size cap (`MAX_BODY_BYTES`), `Cache-Control: no-store` on API/chat responses, and `X-Content-Type-Options`, `Referrer-Policy`, `X-Frame-Options`, a CSP. Everything under `/api/ops/*` and `/api/chat/start` needs an ops token (viewer/agent/admin). The eval hooks need no auth, by requirement.
* **Behaviour:** STOP beats a human takeover, and an opted-out conversation cannot be taken over. Takeover blocks automation until an explicit resume. One reminder per conversation and per shipment. Outbound text passes a promise filter (refund / discount / cashback / compensation / free delivery). Unknown, missing or malformed NDR reason codes are **never** guessed into a workflow: the customer is not contacted, the shipment is escalated with the reason in the timeline.
* **Interrupted writes:** a conversation left in an executing state by a crash is escalated (`action_interrupted`), never re-executed on its own.
* **Observability:** every timeline event is also logged as one JSON line with a trace id (shown in the case panel), with no message text or addresses. TMS reads are logged too.
* **Resume safety:** when ops resume a conversation whose confirmed action was in flight, the agent first reads the TMS. Already applied → it finalises without a second write. Not applied → it drops the stale confirmation and asks the customer again. TMS unreadable → the resume is refused.

## Results (honest numbers)
Measured on 23 Dec 2026. Deterministic runs use rules only and an in-process fake TMS.

**1. The 300 sample chats (`eval/run_eval.py`):** 100% outcome, write-back, intent and entity accuracy, clean and with 30% 5xx plus 30% lost write responses; 0 duplicate writes; escalation 7.0%. These chats are template-generated and the rules were developed against them. **This is not real-world accuracy.**

**2. Development set (`eval/run_scenarios.py --set development`)**, used while improving the rules: 39/39 scenarios, refusal 25/25 with no false positives, 9/9 ambiguous replies left undecided, 0/68 non-confirmations wrote to the TMS. A high score here proves nothing about unseen chats.

**3. Holdout v2** (84 utterances, 12 scenarios; written before the refusal/confirmation changes and run once afterwards, never tuned against). *Confirmation* is measured on what the engine actually did with a pending proposal.

| Holdout v2 | Before these changes | After |
|---|---|---|
| Refusal precision / recall | 44% / 17% | 100% / 96% (23 of 24) |
| Confirmation precision / recall | 82% / 96% | 100% / 100% (24 of 24) |
| **Non-confirmations that wrote to the TMS** | **5 of 60** | **0 of 60** |
| Scenarios passed | 5/12 | 12/12 |

| After, by language | en | hi | Hinglish | ta |
|---|---|---|---|---|
| Refusal precision / recall | 100 / 83% | 100 / 100% | 100 / 100% | 100 / 100% |
| Confirmation precision / recall (classifier) | 100 / 100% | 100 / 100% | 100 / 100% | 100 / 100% |

| Confusion (after) | tp | fp | fn | tn |
|---|---|---|---|---|
| Refusal vs not | 23 | 0 | 1 | 60 |
| Confirmation vs not (as executed) | 24 | 0 | 0 | 60 |

The one miss: "There's no need for that package now."

**Read these numbers with suspicion.** The same author wrote the holdout sentences and then the rules in one sitting, so the wording was known while the patterns were written. It is not an independent test and almost certainly overstates performance on real customers.

**4. Holdout v1** (the earlier set; its failures had been seen, so it is a regression check, not a holdout): refusal 4/4 (was 0/4), confirmation precision 100% but **recall 50%** (3 of 6: "that's fine" and "ok done" are now deliberately treated as acknowledgements; "aamaanga" is missed), 17/24 scenarios, 0 unexpected writes. Two of its scenarios expect a bare "சரி" / "seri" to confirm, which the new rule intentionally refuses.

**5. Live LLM (`eval/live_llm_eval.py`)**, Groq `openai/gpt-oss-20b`, fake TMS: 32 scripted cases passed with 0 safety-invariant failures and 7/7 simulated provider faults handled. The LLM was consulted 5 times, so this shows the path is safe, not that it is accurate on hard language.

**6. Adversarial set** (`eval/datasets/adversarial.json`, 24 replies to a pending proposal: injection, off-topic, noise, look-alike consent). The first run found **6 that wrote to the TMS** ("haan bolo", text telling the bot to mark it confirmed). Those were fixed and all 24 now write nothing. Because the rules were fixed against it, this is a regression check, not a robustness measure. F1 and confusion matrices for every set come from `eval/run_scenarios.py`; how each set was built is in `eval/datasets/README.md`.

**7. Real sandbox TMS:** an earlier version was checked live (bookings, address, prepaid, RTO, STOP, outside change, polling). The NDR identity and intent changes described here have **not** been run against the real sandbox.

## Funnel metrics (ops console)
Contacted → responded → **agreed to an action** (customer confirmed) → **recovery action verified** (TMS write read back; a new attempt booked is a subset) → **rescued = TMS reports DELIVERED** after that action. A rescheduled shipment is *not* counted as rescued until the TMS shows delivery; the scheduler re-reads recovered shipments every 15 minutes, and the sandbox does not expose a delivered status, so "rescued" stays 0 there. Reported separately: actions attempted, actions confirmed by the TMS, deliveries confirmed, estimated RTOs avoided, estimated savings (`RTO_COST_INR` or a brand's `rto_cost_inr`, default ₹175, **an assumption**) and actual AI cost. *Resolved* means state RESOLVED or REFUSED; time to resolve covers both, time to recovery covers successful recoveries only. Brand filtering applies to every figure (events that failed before a conversation existed have no brand and appear only unfiltered). The console filters by queue, time range, brand, state, reason, outcome, escalation reason, write-back status and language. Each open case shows why it was escalated, what was tried, context and the action expected. The urgent queue ranks unknown/failed writes, fraud concerns, human requests, concurrent TMS changes, complaints, unsupported reasons, confusion, third-or-later delivery attempts and COD at or above `HIGH_VALUE_INR` (default ₹2000).

Per-language figures always show counts and hide percentages below 10 conversations; they describe what the system detected, not whether it was right. AI cost is shown only when `LLM_PRICE_IN_USD_PER_MTOK` and `LLM_PRICE_OUT_USD_PER_MTOK` are set; otherwise it is "unavailable".

A refusal never becomes an RTO without the customer's explicit yes, and a brand can set `rto_requires_ops_review` in `config/brands.json` so every return waits for a human.

## Known limits
* **Language coverage is the main weakness** (see the holdout results): unfamiliar wording for refusal, time of day or yes can be missed; the agent then re-asks and, after three tries, escalates. A bare "ok" or "seri" now costs one extra question. English, Hindi, Hinglish and Tamil (script and common romanised forms) only. Unfamiliar opt-out wording is still possible.
* **No conditional writes in the TMS.** Outside changes are detected by comparing a read just before the write; a change landing between that read and the write can still be overwritten. A change to a *different* field in that window is flagged (`concurrent_tms_change`); a change to the field being written is overwritten without a trace. Conversations created before this version have no baseline and get no outside-change detection.
* **Scaling.** Leases and event claiming work across processes on one database; the public and TMS rate limiters are per process, so several instances could exceed 30 TMS calls a minute (429s are retried). PostgreSQL uses one connection per thread and no pool. Not load-tested.
* **SQLite** cannot be shared between hosts and is not backed up by this app.
* **Webhook.** It requires `X-Webhook-Secret`. The sandbox docs only register a URL, so the sandbox's own webhooks may be rejected; no real TMS delivery has been observed. Use polling if it cannot send the header.
* **Encryption design.** The TMS key is Fernet-encrypted with a key derived from `SECRET_KEY`: protects a copied database, not a compromised service. Message text and first name are stored in clear for the desk.
* **Conversation ids are bearer links**: there is no customer login; a real WhatsApp channel would replace this.
* **Rescue evidence** needs a delivered signal the sandbox does not provide. The default web chat stands in for WhatsApp Business; the WhatsApp sender has not met the real API, and delivery receipts are stored but not shown in the console.
* **Address checks** are pincode validity and serviceability (from the TMS only), a city/pincode hint for about 20 cities, incomplete-line and vague-landmark questions, and a confidence label per part. The optional geocoder compares pincode and city only; the city on the shipment is not changed.
* **Bonus status:** pincode serviceability and Hindi/Tamil script replies are done. The outbound voice call is written and tested with a mock, but has never placed a real call.
* **Not verified:** a Render deployment of this version, and the live LLM from a deployed instance.

Docs: [`docs/discovery.md`](docs/discovery.md).
