# Discovery note: Dellivery NDR Rescue pilot

**Author:** FDE, week 0, scope updated after the build · **Sources:** client brief, kick-off call, TMS sandbox docs, 2,000 sample NDR events, 300 sample chats.

## 1. Users
| User | Need | What they get |
|---|---|---|
| **Customer** (COD buyer, four languages) | A delivery that works, no phone-tag, no spam | Chat in their language, one question at a time, STOP honoured |
| **NDR desk** (Fatima's team, 40 people) | Jump in where the bot is stuck | Queues, transcript, timeline, takeover / close |
| **Ops head** (Ritu) | Fewer RTOs, a ₹ cost per rescue | Contacted, recovery verified, rescued %, time to resolve, AI cost |
| **TMS team** (Karan) | No double bookings, no hammering | Rate-limited, idempotent, reconciled writes |
| **Brand** | No unauthorised promises | Per-brand tone, actions, languages; no refunds or discounts |

## 2. Today's process
NDR arrives → desk agent opens a spreadsheet → calls the customer (reach rate ≈ 35%, usually after the courier has already marked the parcel for return) → types the outcome into the TMS. Failures: unreachable (38% of the sample feed), address (23%), future-date requests (14%), refused / not ordered (13%), COD cash not ready (12%). Each RTO costs the brand ₹150–200.

## 3. Success metrics
| Metric | Baseline | 4-week target | How measured |
|---|---|---|---|
| RTO rate, pilot brands | 31% | **< 24%** | TMS final status per AWB, pilot vs matched hold-out brands |
| Re-attempt success | n/a | **> 70%** | delivered on the scheduled re-attempt ÷ re-attempts scheduled by the agent (needs TMS delivery status) |
| Median time to resolve | days (35% reach) | **< 2 h** | `resolved_at − contacted_at` (console) |
| Time to first contact | hours | **< 30 min** | failed-attempt timestamp → opener sent |
| Rescued % | – | track | delivered ÷ contacted, only on TMS delivery evidence; a booked re-attempt or fixed address is not a rescue |
| AI cost per rescue | – | **< ₹10** | LLM spend ÷ rescues. Expected to be small (LLM only for unclear messages); **not yet measured**: no confirmed deliveries |
| Guardrails | – | 0 | double reschedules, messages after STOP, promise language, PII in logs |

## 4. Scope
**In:** NDR intake (poll + webhook), web chat standing in for WhatsApp, 5 reason flows (unreachable, future date, address, COD not ready → prepaid, refused / not ordered → RTO), English / Hinglish / Hindi / Tamil, confirm before write, verified TMS write-back, one reminder then the desk, STOP, takeover, console and metrics, per-brand config, eval on the 300 chats.

**Built but switched off (never run against the real provider):** WhatsApp Cloud API sender and webhook; one Twilio call to a silent customer; a geocoder double-check of pincode against city. Switching on needs accounts, approved templates, customer opt-in, a TRAI/DND check for calls, and a privacy decision for full-address geocoding (it sends the address to a third party). Only allowlisted numbers can be contacted.

**Out:** payment collection (the TMS owns the link), refunds / discounts / negotiation, courier-side routing, multi-courier logic, identity checks beyond the AWB, analytics warehouse.

**Trade-offs:** (a) a deterministic workflow with an LLM only for unclear messages, not a free-running agent: auditable, cheap, cannot be talked into a refund; (b) explicit confirmation before every write: one extra turn, far less risk of a wrong reschedule; (c) SQLite by default, PostgreSQL by configuration. The free demo host has no persistent disk, so after a restart automation stays held until a human arms it; a real pilot needs a durable database; (d) "never ordered" is RTO after confirmation (per the kick-off call) and flagged for desk review, since chat cannot tell fraud from "my brother ordered it".

## 5. Risks and mitigations
| Risk | Mitigation |
|---|---|
| **Double re-attempt** (couriers penalised) | Idempotency-Key reused on retry; read before and after; never resend an unknown write without reconciling |
| TMS flaky (500s, 30 req/min) | Backoff, `Retry-After`, per-key limiter; failed writes go to the desk with one-click retry |
| TMS lets a re-attempt succeed after RTO | The agent refuses: no change to RTO, delivered or externally changed shipments |
| PII to third-party AI | Masked before any LLM call and in logs; the LLM gets no tools or shipment data |
| STOP | Local opt-out first (shipment and phone), TMS retried until it lands; one acknowledgement |
| Unfamiliar wording | Never act without an explicit yes; rules score 100% on the 300 chats they were tuned on, 17/24 on one unseen set |
| Brand promises | Fixed templates plus an outbound filter for refund / discount wording |
| Abuse, fraud, confusion | Polite close on abuse; three unclear replies, complaints and fraud worries go to the desk |
| WhatsApp templates and opt-in | Sender enforces the 24-hour window and approved templates; not yet proven against Meta |

## 6. What I would measure in week 1 of a real rollout
Time to first contact; reply rate by language and reason; confirmation-turn drop-off (where customers abandon); share of chats that escalate and why; **TMS write verification failures and any duplicate writes (must be 0)**; opt-out rate (a spike means the opener is wrong); scheduled re-attempt → delivered, by slot; wrong-slot or wrong-address complaints from couriers; LLM fallback rate and cost per rescue; NDRs with an unsupported or missing reason code (routed to humans, never guessed); events that went dead.
