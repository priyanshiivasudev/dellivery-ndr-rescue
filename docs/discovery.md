# Discovery note: Dellivery NDR Rescue pilot

**Author:** FDE, week 0 · **Sources:** client brief, kick-off call, TMS sandbox docs, 2,000 sample NDR events, 300 sample chats.

## 1. Users
| User | Need | How the agent serves them |
|---|---|---|
| **Customer** (COD buyer; Hinglish/Hindi/Tamil/English; some abusive, some wrongly delivered-to) | A delivery that works, with no phone-tag, no spam | Chat in their language within minutes; one question at a time; STOP honoured instantly |
| **NDR desk agent** (Fatima's team, 40 people today) | See every case, jump in where the bot is stuck | Live console: filters, full transcript, timeline, takeover / resume / close |
| **Ops head** (Ritu) | Fewer RTOs, an explainable ₹ cost per rescue | Metrics: contacted, agreed, recovery action verified, rescued (delivered) %, time to resolve, AI cost per rescue |
| **TMS team** (Karan) | No double-booked couriers, no hammering a fragile API | Rate-limited, idempotent, reconciled writes; authenticated webhook and polling share one durable, retried, de-duplicated event queue |
| **Brand** | No unauthorised promises | Per-brand tone / allowed actions / languages; no refunds, discounts or free delivery, ever |

## 2. Today's process
NDR arrives → desk agent opens a spreadsheet → calls the customer (reach rate ≈ 35%, usually after the courier has already marked the parcel for return) → types the outcome into the TMS. Failures: unreachable (38% of the sample feed), address (23%), future-date requests (14%), refused / not ordered (13%), COD cash not ready (12%). Each RTO costs the brand ₹150–200.

## 3. Success metrics
| Metric | Baseline | 4-week target | How measured |
|---|---|---|---|
| RTO rate, pilot brands | 31% | **< 24%** | TMS final status per AWB, pilot vs matched hold-out brands |
| Re-attempt success | n/a | **> 70%** | delivered on the scheduled re-attempt ÷ re-attempts scheduled by the agent (needs TMS delivery status) |
| Median time to resolve | days (35% reach) | **< 2 h** | `resolved_at − contacted_at` (console) |
| Time to first contact | hours | **< 30 min** | failed-attempt timestamp → opener sent |
| Rescued % | – | track | delivered ÷ contacted, only with TMS delivery evidence; "recovery action verified" (re-attempt booked, address fixed, prepaid) is reported separately and is not a rescue |
| AI cost per rescue | – | **< ₹10** | LLM spend ÷ rescues (rules-first design keeps this near ₹0; LLM only for unclear messages) |
| Guardrails | – | 0 | double reschedules, messages after STOP, promise language, PII in logs |

## 4. Scope
**In (week 1 build):** NDR intake (poll + webhook), web-chat channel, 5 reason-specific flows (unreachable, future-date, address, COD-not-ready → prepaid, refused / not ordered → RTO), English / Hinglish / Hindi / Tamil (script and Roman), confirm-before-write, TMS write-back with verification, one reminder then hand-off to the desk, STOP opt-out, human takeover, ops console + metrics, eval harness on the 300 chats.

**Out (non-scope):** real WhatsApp Business API onboarding (templates / 24-hour window; the web chat has the same interface), outbound voice, payment collection (the TMS owns the link), refunds / discounts / negotiation, courier-side routing, multi-courier logic, customer identity verification beyond the AWB, analytics warehouse.

**Trade-offs made:** (a) deterministic workflow engine with an LLM only for unclear messages, instead of a free-running agent: auditable, ~₹0 per chat, cannot be talked into a refund; (b) always ask for explicit confirmation before a write, costing one extra turn but eliminating wrong reschedules; (c) SQLite on one persistent disk for the pilot: single node, zero ops, to be swapped for Postgres before multi-instance scale; (d) "never ordered" is RTO after confirmation (per the kick-off call) and is also flagged for desk review, since fraud and "brother ordered it" are indistinguishable by chat.

## 5. Risks and mitigations
| Risk | Mitigation |
|---|---|
| **Double re-attempt** (couriers penalised) | Idempotency-Key on every write, reused on retry; read the shipment before and after; skip if already in the desired state; never resend a write of unknown outcome without reconciling |
| TMS flaky (500s, 30 req/min) | Backoff, `Retry-After`, per-key sliding-window limiter, pagination; failed writes escalate to the desk with the confirmed action stored for one-click retry |
| TMS has no state guards (we saw a re-attempt succeed after RTO) | The agent enforces them: never reschedule an RTO or delivered shipment, never overwrite a change made outside the chat; date window and Sunday rule checked locally first |
| Legal: PII to third-party AI | Names, phones, addresses, pincodes, AWBs masked before any LLM call and in all logs; the LLM gets no tools and no shipment data |
| STOP | Local opt-out written first (shipment and customer phone), TMS opt-out retried until it lands; one acknowledgement, then nothing |
| Unfamiliar wording (holdout: 14/24 scenarios) | Never act without an explicit yes; re-ask, then hand to the desk; grow the phrase set from real transcripts |
| Brand promises | Fixed templates with no promise language, plus an outbound filter that blocks refund / discount / compensation wording |
| Mis-understood customers, abuse, fraud | Confidence-based clarification, 3-strike escalation, polite close on abuse, complaint / human request → desk |
| Wrong language | Detection per message, sticky, switchable; brand language whitelist |
| Channel reality (WhatsApp templates, opt-in) | Out of scope for the pilot, flagged as the first integration task |

## 6. What I would measure in week 1 of a real rollout
Time to first contact; reply rate by language and reason; confirmation-turn drop-off (where customers abandon); share of chats that escalate and why; **TMS write verification failures and any duplicate writes (must be 0)**; opt-out rate (a spike means the opener is wrong); scheduled re-attempt → delivered, by slot; wrong-slot or wrong-address complaints from couriers; LLM fallback rate and cost per rescue; NDRs with an unsupported or missing reason code (routed to humans, never guessed); events that went dead.
