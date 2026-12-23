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
                     SQLite: conversations · messages · timeline · tool_runs · escalations ──► Ops console (/console)
```

## Run it
```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
cp .env.example .env            # set at least SECRET_KEY; EVAL_ENDPOINTS_ENABLED=true for the test hooks
set -a; . ./.env; set +a
.venv/bin/uvicorn app.api:get_app --factory --port 8000
# console: http://localhost:8000/console   (open dev mode unless OPS_*_TOKEN are set)
.venv/bin/pytest -q                                   # 71 tests
.venv/bin/python eval/run_eval.py --pack pilot_pack   # 300-chat eval (unzip the pilot pack first)
```
Deploy: `Dockerfile` + `render.yaml` (Render blueprint). Set `ANTHROPIC_API_KEY` (optional), `TMS_API_KEY`, and `EVAL_ENDPOINTS_ENABLED=true`. SQLite lives at `DB_PATH`; attach a persistent disk or move to Postgres for anything beyond a demo.

### Eval hooks (exact schemas, behind `EVAL_ENDPOINTS_ENABLED`)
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
| `app/db.py` / `app/api.py` | SQLite store (TMS key encrypted at rest, phone stored masked) / FastAPI: eval hooks, chat, webhook, ops API, static pages |

Flow rule: **NLU → workflow decision → backend validation → explicit customer confirmation → tool call → verified TMS result → reply.** The reply says "done" only after the tool layer has verified the TMS state.

### Conversation behaviour
* Opener per reason code; day + slot, or house/landmark/pincode (pincode checked with `/v1/pincodes` before any address write), or prepaid, or return.
* Confirms back every consequential action ("To confirm: …? yes/no"); a new value in the confirm step re-confirms; "no" cancels.
* Past the window / Sunday → offers the valid days. Discount or refund asks → a polite no with the real options. Off-topic → steers back. Abuse → one polite close, no argument (but a later genuine request still works). "Never ordered" → RTO after confirmation + flagged for desk review.
* No reply → **one** reminder, then hand-off to ops (no spam). Reply, resolve, STOP or takeover cancel the timer.
* Escalation (customer asks for a human, complaint/fraud words, 3 misunderstandings, unsupported/failed TMS action) saves context, pauses automation, shows in the console; the desk can take over, message, resume, close, or retry the confirmed action.

## Safety (M6)
PII (names, phones, emails, addresses, pincodes, AWBs, key-like strings) is masked in LLM prompts and in every log record (log-record factory). The LLM never writes customer text and never calls tools. STOP flips a local opt-out first (blocks every automated message and cancels reminders), then syncs the TMS (retried by the scheduler until it lands); it also beats a human takeover. Outbound text passes a promise filter (refund / discount / cashback / compensation / free delivery). Ops API has viewer / agent / admin roles by token; tool arguments are validated server-side; history lookups are scoped to the shipment.

## Results (honest numbers)
`eval/run_eval.py`, 300 sample chats, in-process fake TMS with the sandbox's semantics (verified against the real sandbox: idempotency replay, window checks, no state guards):

| Metric | Clean TMS | 30% 5xx + 30% lost write responses |
|---|---|---|
| Outcome accuracy | 100% (300/300) | 100% |
| TMS write-back accuracy | 100% | 100% |
| Intent / entity accuracy (first turn) | 100% / 100% | 100% / 100% |
| Duplicate writes | 0 | 0 |
| Escalation rate | 7.0% (the 21 no-reply hand-offs) | 7.0% |
| AI cost per rescue | ₹0 (rules only, no LLM key set) | ₹0 |

**Read these with care:** the 300 samples are template-generated and I developed against them, so 100% there says little about hidden, messier conversations. I wrote extra adversarial tests (mixed languages, Sunday, injection, abuse-then-request, lost responses, restarts, duplicate messages) and probed ad-hoc phrasings, but real customers will find gaps. The LLM fallback path is covered by mocked-transport tests only: no LLM key was available while building, so it has not run against the live API. I did run the full flow (reschedule, Tamil address update, STOP) against the real sandbox through the eval hooks.

## Known limits
**Bonus status:** pincode serviceability check (TMS endpoint, gates every address write) and Hindi/Tamil script replies are done; outbound voice is not. Single-node SQLite. The web chat stands in for WhatsApp Business (no templates / 24-hour-window handling). Re-attempt success (delivered after the scheduled re-attempt) needs TMS delivery status, which the sandbox doesn't expose. Slot names have no clock times because the TMS doesn't define any.

Docs: [`docs/discovery.md`](docs/discovery.md).
