# Architecture: Dellivery NDR Rescue

One FastAPI process: web app, webhook receiver, eval hooks, ops console and a scheduler thread. State is in SQLite or PostgreSQL.

## Diagram
```mermaid
flowchart LR
  TMS[(TMS sandbox)]
  CUST([Customer])
  OPS([Ops desk])
  GRADER([Graders])

  subgraph app[FastAPI service]
    HOOK[Webhook + poller<br/>dedupe, retry]
    GUARD{Safety guard<br/>armed?}
    EVAL[Eval hooks<br/>no auth, eval chats only]
    CHAT[Web chat]
    CON[Ops console API]
    ENG[Agent engine<br/>state machine, reminders]
    NLU[Language + intent rules]
    ADDR[Address checks<br/>completeness, landmark, pincode, city]
    CASE[Casework<br/>escalation, priority, next action]
    STATS[Analytics<br/>funnel, language, money]
    TOOLS[ToolBox<br/>allowlist, validation,<br/>idempotency, verification]
    CLI[TMS client<br/>rate limit, retries]
    OUT[Outbox<br/>send state, receipts]
    VOICE[Voice caller]
    TRACE[Trace log<br/>one line per event]
  end

  DB[(SQLite / PostgreSQL)]
  LLM[LLM, optional, masked text]
  GEO[Geocoder, optional]
  WA[WhatsApp, optional]
  TW[Twilio, optional]

  TMS -- NDR notice --> HOOK --> GUARD -- yes --> ENG
  GRADER --> EVAL --> ENG
  CUST <--> CHAT <--> ENG
  OPS <--> CON <--> ENG
  ENG --> NLU -. unsure .-> LLM
  ENG --> ADDR -. if enabled .-> GEO
  ADDR --> TOOLS
  ENG --> CASE --> CON
  DB --> STATS --> CON
  ENG --> TOOLS --> CLI
  CLI <-- canonical NDR, shipment, pincode, writes --> TMS
  TOOLS --> OUT -.-> WA -.-> CUST
  WA -. delivery receipts .-> OUT
  ENG --> VOICE -.-> TW -.-> CUST
  ENG <--> DB
  ENG --> TRACE
```

A webhook only says that something happened. Before contacting anyone the service reads the NDR and shipment from the TMS, and takes the NDR's identity from that record.

**One turn:** message → STOP check → language and intent → workflow → validation → confirmation → tool call → TMS read-back → reply.

**Four different events, never merged**

| Event | Meaning | Recorded as |
|---|---|---|
| Customer confirmed | explicit yes to the pending action | `customer_confirmed` |
| Action executing | write stored, then sent to the TMS | `EXECUTING_ACTION`, `tool_runs` |
| TMS verified | the shipment shows the new state | `VERIFYING_ACTION`, `tms_write_verified` |
| Delivered | the TMS later reports `DELIVERED` | `delivered_at`; only this counts as rescued |

## State machine
The states are those in `app/db.py`; transitions are in `app/engine.py` and `app/tools.py`.

```mermaid
stateDiagram-v2
  [*] --> INITIALIZED
  INITIALIZED --> CONTACTED : shipment is in NDR
  INITIALIZED --> OPTED_OUT : opted out in TMS or suppression list
  INITIALIZED --> CLOSED : shipment not in NDR
  INITIALIZED --> ESCALATED : reason code has no workflow
  CONTACTED --> AWAITING_RESPONSE : opener sent
  AWAITING_RESPONSE --> COLLECTING_INFORMATION : customer replies
  COLLECTING_INFORMATION --> VALIDATING : new pincode
  VALIDATING --> COLLECTING_INFORMATION : checked, or rejected
  COLLECTING_INFORMATION --> AWAITING_CONFIRMATION : action proposed
  AWAITING_CONFIRMATION --> COLLECTING_INFORMATION : no, or a change
  AWAITING_CONFIRMATION --> EXECUTING_ACTION : explicit yes
  EXECUTING_ACTION --> VERIFYING_ACTION : TMS state verified
  EXECUTING_ACTION --> COLLECTING_INFORMATION : date or pincode rejected
  EXECUTING_ACTION --> ESCALATED : write failed or unknown
  VERIFYING_ACTION --> RESOLVED : slot, address or prepaid
  VERIFYING_ACTION --> REFUSED : return confirmed
  RESOLVED --> COLLECTING_INFORMATION : new actionable request
  CLOSED --> COLLECTING_INFORMATION : new actionable request
  REFUSED --> ESCALATED : request after return
  ESCALATED --> AWAITING_RESPONSE : desk resumes (or the earlier state)
  ESCALATED --> CLOSED : desk closes
```

Transitions that apply from many states, left out of the diagram:
* **STOP → `OPTED_OUT`** from any state. The `opted_out` flag, not the state, is what blocks sending.
* **→ `ESCALATED`** on a blocking escalation (human asked for, complaint, fraud words, three misunderstandings, TMS unavailable, no reply after the reminder, interrupted write) or a desk takeover (any conversation not opted out).
* **→ `CLOSED`** on abuse, a newer NDR superseding an open case, or a desk close.
* While `ESCALATED` or owned by a person, customer messages are stored and nothing is automated.

Terminal states are `RESOLVED`, `REFUSED`, `OPTED_OUT` and `CLOSED` (a new actionable message can reopen `RESOLVED` and `CLOSED`).

## Five technical differentiators
**1. Address validation** (`app/address.py`, `app/geocode.py`)
```mermaid
flowchart LR
  A[Customer's text] --> B{House line and<br/>landmark complete?}
  B -- no --> ASK[Ask for the missing part]
  B -- yes --> C{TMS says pincode<br/>is serviceable?}
  C -- no --> ASK
  C -- unknown --> DESK[Desk verifies]
  C -- yes --> D[City hint if pincode and city disagree]
  D --> E[Customer confirms] --> F[Write and verify]
```

**2. Escalation with a case file** (`app/casework.py`, `app/opsview.py`). The desk sees why it was escalated, what was tried, context, the next action and a trace id. The urgent queue ranks unknown or failed writes, fraud concerns, human requests, outside TMS changes and complaints; third-or-later attempts and high COD value are flagged.

**3. Per-language analytics** (`app/opsview.py`). Contacted, responded, resolved and escalated by detected language; percentages are hidden below 10 conversations. It does not measure whether detection was right.

**4. WhatsApp readiness** (`app/whatsapp.py`). Signed webhook, 24-hour window and template rules, and an outbox: `queued → sending → accepted → sent → delivered → read`, or `retry` (429, no connection), `failed`, `unknown` (never resent), `blocked_no_template`, `cancelled`. Tested against a mock only.

**5. Financial impact** (`app/opsview.py`). Recovery actions confirmed by the TMS, deliveries confirmed, estimated RTOs avoided and estimated savings (freight cost is an assumption, default ₹175 per brand setting), and AI cost when token prices are configured. Cost per rescue stays blank without delivery evidence, which the sandbox does not give.

**Underneath all five:** writes are stored first, checked, sent with one Idempotency-Key and verified; consent is enforced in code; STOP is written before anything else; one NDR gets one conversation.

## Startup safety guard: what it covers
It is **not** a global off switch. It stops a new or wiped database from contacting people on its own.

| Held until an admin arms | Not held |
|---|---|
| Webhook and polled NDRs, bulk ingest | Eval hooks |
| Reminders for those chats | Starting one chat from the console, and its reminders or call |
| | Replies in an existing chat, including confirmed TMS writes |

The second column runs because a person or grader asked for it. Each still checks the TMS opt-out flag before contact and before writing. Phone-level opt-outs live only in the database, so after a wipe the same customer on another shipment can be contacted.

## Evaluation endpoint security boundary
`POST /api/eval/conversations` and `POST /api/eval/conversations/{id}/messages` have **no authentication** and no evaluation token, because the graders call them with a fixed request shape. `EVAL_ENDPOINTS_ENABLED=false` removes them; turn it off when grading is over.

**Limits**
* The caller supplies a TMS key; the server's own key is never used here, and the TMS host is fixed.
* The AWB may contain only letters, digits, `_` and `-`.
* The message endpoint serves only conversations these hooks created (and needs their 128-bit id).
* Never sends WhatsApp or voice.
* At most 24 eval requests run at once (then 503); 1200 requests a minute per IP and 120 per conversation, in memory.
* `/health` does not wait for worker threads.

**Still open**
* Anyone with a TMS key can create stored conversations that appear in the console and metrics.
* The web chat link (`/api/chat/{id}`) of a console or webhook chat is also a bearer credential. Every console user sees ids, so a read-only viewer can act as that customer.
* No LLM spend cap and no abuse alerting.
* The body size limit reads `Content-Length`; a chunked body is only bounded by field lengths unless a proxy adds the header.

Suitable for grading with sandbox data, **not for real customer data**.

## Data: classification, retention and recovery
| Data | At rest | Leaves the service to |
|---|---|---|
| TMS API key | encrypted | TMS |
| Phone | masked + keyed hash; encrypted for numbers allowed on a phone channel | WhatsApp, Twilio if configured |
| Name, city, item, brand | plain text | WhatsApp templates, voice script |
| Address (on file, given in chat, pending) | **plain text** (`shipment_ctx`, `entities`, `pending`) | TMS; geocoder if enabled |
| Message text | **plain text** | LLM only when unsure, masked |
| Timeline, tool runs, escalations | labels and write records without the address | log lines, no message text |
| Opt-outs | hashed keys | TMS opt-out call |

Only the TMS key and phone numbers are encrypted; **the database as a whole is not.** The console API shows messages and addresses to signed-in operators and leaves out keys, phone ciphertext and hashes.

**Retention:** nothing is deleted automatically and there is no delete endpoint. Proposed for a pilot, not implemented: purge message text and addresses 90 days after a case closes, keep opt-out hashes.

**What a restart on Render Free loses** (also redeploy and idle spin-down). Docker brings the app back, not the data.

| Lost | Consequence |
|---|---|
| Conversations and messages | history gone; old chat links return 404 |
| Opt-outs | TMS flag still honoured per shipment; phone-level STOP forgotten |
| Pending and unknown TMS operations | not resumed; check the TMS by hand |
| Ingestion history | polling can see old NDRs again, held until armed |
| Metrics | restart from zero; offline eval reports are repository files, not service data |

PostgreSQL or a persistent disk is required to keep any of it; this app makes no backups.

## Observability and evaluation
Every timeline event is also one JSON log line with a trace id, without message text or addresses. Offline evaluation (`eval/`) runs against an in-process fake TMS; the HTTP eval hooks are a separate thing, used by graders against the sandbox.

## Data model
```mermaid
erDiagram
  conversations ||--o{ messages : has
  conversations ||--o{ timeline : logs
  conversations ||--o{ tool_runs : writes
  conversations ||--o{ escalations : raises
  conversations ||--o{ llm_usage : costs
  messages ||--o| outbox : "sent by WhatsApp"
  ingest_events }o--o| conversations : starts

  conversations {
    text id PK "128-bit random"
    text awb
    text ndr_key "unique per tenant"
    text state
    text language
    text pending "action awaiting a yes"
    text key_enc "TMS key, encrypted"
    text phone_masked
    text shipment_ctx "address on file, plain text"
    text phone_enc "only for allowlisted numbers"
    text customer_hash "keyed hash for opt-out"
    int opted_out
    text human_owner
  }
  messages {
    int id PK
    text conv_id FK
    text role
    text text
    text client_msg_id "unique: redelivery is ignored"
  }
  timeline {
    int id PK
    text conv_id FK
    text kind
    text detail
  }
  tool_runs {
    int id PK
    text conv_id FK
    text action_key "unique per conversation"
    text idem_key "sent to the TMS"
    text status
    int attempts
  }
  escalations {
    int id PK
    text conv_id FK
    text reason
    int blocking
    text status
  }
  ingest_events {
    text event_id PK
    text awb
    text status "received, processing, processed, failed, dead"
    int attempts
  }
  outbox {
    int message_id PK
    text status
    text provider_id
  }
  llm_usage {
    int id PK
    text conv_id FK
    real cost_inr
  }
  suppressions {
    text skey PK "shipment or hashed phone"
  }
  locks {
    text name PK "cross-process lease"
    text expires_at
  }
  meta {
    text k PK "database age, automation armed"
    text v
  }
```
Only the main columns are shown; the schema is in [`app/db.py`](app/db.py). Relations are by id without foreign keys: the app never deletes conversations, and adding constraints to existing SQLite tables means rebuilding them. `GET /api/ops/status` reports `orphaned_rows`, so damage from manual edits is visible.

## Trade-offs
| Decision | Why | What it costs |
|---|---|---|
| Rule workflow, LLM only when rules are unsure | Auditable, cheap, a model can never book or refund anything | Unfamiliar wording is missed: 17 of 24 scenarios on one unseen set |
| Explicit yes before every write | A wrong reschedule costs more than one extra turn | A bare "ok" is asked again |
| Persist, check, write, read back | The TMS loses responses and has no conditional writes | More calls against a 30 per minute limit; a narrow race with outside changes remains |
| Never repeat a send or call with an unknown outcome | WhatsApp and Twilio calls give no idempotency guarantee here | Some messages may be missed; the case goes to the desk |
| SQLite by default, PostgreSQL by setting | Nothing to run for a pilot | On a free host, data and opt-outs are lost on restart |
| Automation held on a fresh database | Stops a wiped instance from re-contacting people | An admin has to arm webhook and poll contact after each reset |
| One process with a scheduler thread | Simple to deploy | No reminders while a free instance sleeps; rate limits are per process |
| Eval hooks without authentication | Required by the graders | See the security boundary above |
| Web chat instead of real WhatsApp | No business verification or template approval needed | The real channels are unproven |

## With more time
Signed customer chat links, a retention job, an LLM spend limit. PostgreSQL on a paid plan, a real WhatsApp number and approved templates, customer phrases from real transcripts, and an independent test set.
