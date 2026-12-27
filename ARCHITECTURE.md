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

**Conversation states:** `INITIALIZED → CONTACTED → AWAITING_RESPONSE ⇄ COLLECTING_INFORMATION → AWAITING_CONFIRMATION →` executing → `RESOLVED` / `REFUSED` / `CLOSED`, or `ESCALATED` to the desk from any point.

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
| Eval hooks without authentication | Required by the graders | Anyone with the URL can call them, using their own TMS key |
| Web chat instead of real WhatsApp | No business verification or template approval needed | The real channels are unproven |

## With more time
PostgreSQL on a paid plan, a real WhatsApp number and approved templates, customer phrases from real transcripts, and an independent test set.
