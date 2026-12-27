# Architecture: Dellivery NDR Rescue

One FastAPI process: web app, webhook receiver, eval hooks, ops console and a scheduler thread. State is in SQLite or PostgreSQL.

## Diagram
```mermaid
flowchart LR
  TMS[(TMS sandbox)]
  CUST([Customer])
  OPS([Ops desk])

  subgraph app[FastAPI service]
    IN[Ingest: webhook + poller<br/>dedupe, retry, safety hold]
    API[Eval hooks and web chat]
    CON[Ops console API]
    ENG[Agent engine<br/>state machine, confirm before write,<br/>reminders, escalation]
    NLU[Rule NLU]
    TOOLS[ToolBox<br/>allowlist, validation,<br/>idempotency, verification]
    CLI[TMS client<br/>rate limit, retries]
    CH[Channel]
    VOICE[Voice caller]
  end

  LLM[LLM, optional<br/>masked text only]
  WA[WhatsApp Cloud API, optional]
  TW[Twilio, optional]
  DB[(SQLite / PostgreSQL)]

  TMS -- NDR events --> IN --> ENG
  CUST <--> API <--> ENG
  OPS <--> CON <--> ENG
  ENG --> NLU -. unsure .-> LLM
  ENG --> TOOLS --> CLI <--> TMS
  TOOLS --> CH -. if configured .-> WA -.-> CUST
  ENG --> VOICE -. if configured .-> TW -.-> CUST
  ENG <--> DB
  IN <--> DB
  TOOLS <--> DB
```

**One turn:** message → STOP check → language and intent → workflow decision → validation → ask the customer to confirm → on an explicit yes, a tool call → read the TMS back → reply. The reply says "done" only after verification.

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

## Five technical differentiators
1. **A write is proven, not assumed.** The intent to write is stored first, the shipment is read before (skip if already done; refuse if delivered, returned, opted out or changed elsewhere), the same Idempotency-Key is reused on retry, and the result is verified or read back. "Done" is said only after that. (`app/tools.py`, `app/tms.py`)
2. **Consent is a gate in code.** Only an explicit yes to the exact pending action executes it; a changed date or address voids it. The optional LLM cannot add a yes, has no tools, gets no shipment data and is not sent messages that may hold an address. (`app/engine.py`, `app/llm.py`)
3. **STOP is written before anything else,** without waiting for the conversation lock, for the shipment and a keyed hash of the phone, and every outgoing insert re-checks it. (`app/db.py`)
4. **One NDR, one conversation,** whether it arrives by webhook, poll or console: identity is taken from the TMS record, with a unique index and a database lease. (`app/identity.py`, `app/ingest.py`)
5. **A wiped database cannot start contacting people.** Webhook, poll and bulk ingest stay held until an admin arms them. (`app/safety.py`)

## Evaluation endpoint security boundary
`POST /api/eval/conversations` and `POST /api/eval/conversations/{id}/messages` have **no authentication**, because the graders call them. They exist only when `EVAL_ENDPOINTS_ENABLED` is true.

**What limits a caller**
* Starting a chat needs a TMS key; the server's own `TMS_API_KEY` is never used here. The TMS host is fixed by configuration.
* The message endpoint needs a 128-bit random conversation id.
* Chats started here are never sent over WhatsApp or voice.
* Per-IP (1200/min) and per-conversation (120/min) limits, held in memory.

**What does not** (investigated 27 Dec 2026 on a local copy with a fake TMS)
* **The conversation id is the only credential, for any conversation.** The message endpoints are not limited to eval chats, and every console user can see ids, so a read-only viewer token can act as the customer and cause a TMS write.
* **Anyone with any TMS key can create stored conversations** that show up in the console and its metrics. Nothing expires or deletes them.
* **Slow TMS calls block the whole service.** Requests are handled in a shared thread pool: with 45 slow eval requests in flight, `/health` waited until they finished.
* Customer text sent here can reach the paid or quota-limited LLM; there is no spend cap.

So the public deployment is suitable for grading and demos with sandbox data, **not for real customer data**. Before wider use: put the eval hooks behind a shared secret or turn them off, restrict the public message endpoints to their own channel, cap slow work, add a daily LLM limit and a retention job.

## Data lifecycle
| Data | Stored as | Sent to | Removed |
|---|---|---|---|
| TMS API key | encrypted with a key from `SECRET_KEY` | TMS | never |
| Phone | masked and keyed hash for display and opt-out; encrypted only for numbers allowed on a phone channel; never in plain text | WhatsApp, Twilio if configured | never |
| First name, city, item, brand | plain text | WhatsApp templates, voice script | never |
| Name, address on file and address given in chat | plain text in the conversation row | TMS (on update); geocoder if enabled | never |
| Message text | plain text | LLM only when rules are unsure, masked | never |
| Timeline, tool runs, escalations | labels and write records | log lines (no message text) | never |
| Opt-outs | hashed keys | TMS opt-out call | never |

**There is no retention period, delete endpoint or purge job.** Data goes away only when the database does: on Render's free plan that is every restart, redeploy or idle spin-down, which also erases opt-outs.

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
Only the main columns are shown; the schema is in [`app/db.py`](app/db.py). Relations are by id, not enforced foreign keys.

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
PostgreSQL on a paid plan, a real WhatsApp number and approved templates, customer phrases from real transcripts, and an independent test set.
