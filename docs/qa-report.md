# QA and release-readiness report: Dellivery NDR Rescue

> Historical: this report describes the version below. Later changes and their current results are in the [README](../README.md#results-honest-numbers).

Date: 23 Dec 2026. Version tested: commit `836d7c8`, plus `0cd3079` (Render free-plan blueprint).
Deployed instance: https://dellivery-ndr-rescue-3.onrender.com (Render free plan).

Every test below is labelled by what it actually touched, so a mocked result is never read as a live one:

* **Fake**: the in-process fake TMS or a mocked transport. No network.
* **Live Groq**: the real Groq API.
* **Live TMS**: the real sandbox TMS, using a throwaway tenant key.
* **Container**: a real Docker image, run locally.
* **Deployed**: the Render instance above.

No customer data, API keys, tokens or conversation ids appear in this report.

## 1. What the system does

A deterministic workflow agent contacts customers of failed cash-on-delivery shipments (NDRs) on a web chat in English, Hinglish, Hindi and Tamil. It fixes the problem (new delivery slot, corrected address checked against the pincode service, switch to prepaid, or a confirmed return-to-origin). It writes the result to the TMS exactly once, and only after an explicit customer confirmation. An optional LLM only classifies messages the rules cannot read. It sees masked text, has no tools, and its output is validated. It can never trigger a write or promise a refund.

## 2. Results

| # | Verification | Layer | Result |
|---|---|---|---|
| 1 | Full unit and integration suite (`pytest -q`) | Fake | **159 passed** |
| 2 | Same suite inside a Python 3.12 container (the production Python) | Container | **159 passed** |
| 3 | Deterministic evaluation, 300 conversations (`eval/run_eval.py`) | Fake | Outcome 100%, TMS write-back 100%, intent 100%, entity 100%, **0 double writes**, 7.0% escalated to a human |
| 4 | Same evaluation with 30% injected TMS 500s and 30% lost write responses | Fake | Outcome 100%, write-back 100%, **0 double writes** (1,849 TMS requests) |
| 5 | TMS client behaviour (`tests/test_tms_client.py`): 5xx backoff, 429 with `Retry-After`, pagination, idempotency-key reuse, ambiguous writes, 4xx not retried, rate limiter | Fake | 7 passed |
| 6 | Groq connectivity: model list and one chat completion; an invalid key is rejected | Live Groq | Passed (200, short reply, bad key gives 401) |
| 7 | App to Groq harness (`eval/live_llm_eval.py`): 32 scripted cases, 4 safety invariants, 7 simulated provider faults | Live Groq (fake TMS) | **32 of 32 passed, 0 invariant failures, 7 of 7 faults handled.** The LLM was consulted in 6 cases |
| 8 | Real app, real Groq, real sandbox TMS, driven over HTTP | Live Groq and live TMS | Passed: the LLM classified a message the rules could not read, and a real TMS write followed |
| 9 | Webhook authentication (`tests/test_webhook_auth.py`) | Fake | 10 passed |
| 10 | Event reliability (`tests/test_events.py`): retries with backoff, duplicates, concurrent delivery, missing credentials, stale locks, crash mid-start, bounded retries then dead, manual retry | Fake | 12 passed |
| 11 | Persistence and migration (`tests/test_persistence.py`) | Fake | 4 passed |
| 12 | Docker build with no cache on Python 3.12.16; installed packages identical to `requirements.lock`; `pip check` clean | Container | Passed |
| 13 | Production container on a fresh root-owned volume: PID 1 runs as an unprivileged user, data files owned by it, `/health` OK, webhook 401 without the secret and accepted with it, ops 401 without a token, event survives a restart, a duplicate delivery adds nothing, no secrets in logs | Container | Passed |
| 14 | Unsafe or missing configuration refuses to start, without echoing values | Container and local | Passed |
| 15 | Secret and PII scan of all tracked files and all commits | Static | Clean (details in section 4) |
| 16 | Smoke test of the deployed instance: `/health` 200; webhook, ops metrics, conversations and events each 401 without credentials; security headers present; invalid conversation id 404 | Deployed | Passed |
| 17 | One real rescue conversation on the deployed instance against the sandbox TMS | Deployed and live TMS | Passed: see section 3 |

## 3. Real conversation on the deployed instance

A shipment with reason `CUSTOMER_NOT_REACHABLE` was started through the eval endpoint, then three customer messages were sent:

1. "ok but not before lunch please": the agent asked which day, offering afternoon slots.
2. "kal subah": the agent switched to Hinglish and asked for confirmation of Thursday 24 Dec morning.
3. "haan": the agent confirmed the delivery was scheduled.

Afterwards the sandbox TMS showed `REATTEMPT_SCHEDULED` for 2026-12-24, morning, and the reply was returned only after that write completed.

## 4. Security and privacy checks

* No API key, token, `.env`, database file or pilot-pack file is tracked or in any commit. The three key-shaped strings found are fake placeholders in tests.
* 2,202 distinct customer name, phone and address values from the pilot data were compared with the tracked files. The only overlaps are generic shop landmarks used in code and tests, which are not personal data.
* All commits use a no-reply email address.
* Production fails closed: a weak or missing `SECRET_KEY`, missing ops token, short webhook secret or non-https LLM URL stops startup.
* Public surface with no credentials: `/health`, the two evaluation endpoints, the customer chat endpoints (the conversation id is the credential), and static pages. Everything under `/api/ops/*` and the TMS webhook returns 401.
* Phone numbers, addresses, keys and conversation ids are masked before any text reaches the LLM or the logs. Address text is not stored in tool-run records or the timeline.
* The agent never promises refunds or discounts. A customer who says STOP is not messaged again.

## 5. Defects found

None during the QA runs, so no application code changed for them. Issues found while preparing the deployment, all outside the application logic:

| Finding | Action |
|---|---|
| The previous deployment's ops API answered with no login | The service was suspended, and the new deployment returns 401 |
| The first deploy attempts failed because the Render service lacked `SECRET_KEY` and `OPS_ADMIN_TOKEN` | The service now has them, and startup is fixed. The failure itself showed the fail-closed check working |
| Render's free plan has no persistent disk, so the paid-plan blueprint could not be used as written | Blueprint switched to the free plan, with its limits documented |
| The Groq key had been pasted into a chat | It was rotated and kept only in Render's environment |

## 6. Known limits and what was not verified

* **Free plan.** State lives on an ephemeral disk and is erased by every restart, redeploy and idle spin-down (about 15 minutes). Opt-outs and conversations are lost, so this deployment is for evaluation and demos, not real customers. Production needs a paid plan with a disk.
* **Real TMS webhook.** Webhook authentication and event handling were tested only with simulated deliveries. A real TMS sending the `X-Webhook-Secret` header has not been seen.
* **Real TMS faults.** 500s, rate limits and lost responses were injected by the fake TMS, not provoked on the real sandbox.
* **LLM accuracy.** The harness showed the LLM path is safe and working. Most hard cases were resolved by the rules, so this does not measure LLM accuracy on difficult language.
* **Delivered status.** The sandbox TMS does not expose a DELIVERED status, so "rescued" shipments are counted only when that status appears.
* **Scale.** No load, multi-instance or multi-process testing. The design is single instance on SQLite.
* **Free-tier LLM.** Groq free-tier limits and model availability change. Re-run `eval/live_llm_eval.py` after any key or model change.

## 7. Reproducing the results

```bash
.venv/bin/python -m pytest -q                              # 159 tests, no network
.venv/bin/python eval/run_eval.py --pack pilot_pack        # 300 conversations, fake TMS
.venv/bin/python eval/live_llm_eval.py                     # needs an LLM key in .env
docker build -t dellivery-ndr-rescue .                     # Python 3.12 image
```

Under the production container, run the tests with `-e APP_ENV=development`, because the image defaults to production.
