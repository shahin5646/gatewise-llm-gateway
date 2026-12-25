---
title: "LLM Gateway: Project Rules"
aliases:
  - LLM Gateway Rules
tags:
  - project/llm-gateway
  - rules
status: draft
updated: 2026-12-23
---

# LLM Gateway: Project Rules

> [!NOTE] About
> Rules for building and running the gateway for a **fictional Bangladeshi fintech**.
> `#stage1` is the working path: keys, limits, masking, one provider and cost log.
> `#stage2` adds caching, routing, failover and injection checks.
> `#stage3` is the industry features.
> Use only made-up data until stage two is done.

## Contents

| Section | IDs | Stage 1 | Stage 2 | Stage 3 |
| --- | --- | :---: | :---: | :---: |
| [Request order](#request-order) | ORD | 2 | 0 | 0 |
| [Access and keys](#access-and-keys) | ACC | 10 | 0 | 2 |
| [Personal data](#personal-data) | PII | 10 | 0 | 0 |
| [Prompt injection](#prompt-injection) | INJ | 0 | 3 | 0 |
| [Caching](#caching) | CAC | 0 | 7 | 1 |
| [Routing and failover](#routing-and-failover) | RTE | 3 | 4 | 1 |
| [Reply checks](#reply-checks) | REP | 3 | 0 | 0 |
| [Failure behaviour](#failure-behaviour) | FAIL | 5 | 1 | 1 |
| [Logging and monitoring](#logging-and-monitoring) | LOG | 7 | 0 | 3 |
| [Testing and release](#testing-and-release) | TEST | 6 | 1 | 1 |
| **Total** |  | **46** | **16** | **9** |

Also: [Values to set](#values-to-set) · [Guidance for app developers](#guidance-for-app-developers) · [Left out for now](#left-out-for-now) · [Before any real use](#before-any-real-use)

---

## Request order

- [ ] **ORD-01** Key, request ID check, limits and format checks, masking, budget reservation, injection check, cache, routing, provider call, reply checks, cache save, restore, cost settlement, log. A step not built yet is skipped, and the rest keep this order. #stage1
  *Why: the wrong order can leak data or overspend.*
- [ ] **ORD-02** If every allowed provider fails, return a documented error, settle any billed cost and log it. #stage1
  *Why: a failure must not leave money reserved or go unrecorded.*

```mermaid
flowchart TD
    A[Key] --> B[Request ID check] --> C[Limits and format] --> D[Masking] --> E[Budget reservation] --> F[Injection check] --> G{Cache hit?}
    G -- Yes --> N[Cost settlement]
    G -- No --> H[Routing] --> I[Provider call] --> J[Reply checks] --> K[Cache save, if allowed] --> L[Restore] --> N
    N --> O[Log]
    A & B & C & D & E & F & I & J -. fails .-> R[Reject with error]
    R --> N
```

---

## Access and keys

- [ ] **ACC-01** Every request needs a valid app key tied to one app and team. #stage1
  *Why: access and cost must be traceable.*
- [ ] **ACC-02** Store keys only as hashes and make them revocable. #stage1
  *Why: the gateway is a high-value target.*
- [ ] **ACC-03** Keep provider keys in environment variables or a secret store, never in code. #stage1
  *Why: code gets copied and shared.*
- [ ] **ACC-04** Use TLS, and take provider addresses only from server configuration. #stage1
  *Why: callers must not intercept traffic or redirect it.*
- [ ] **ACC-05** Publish a versioned API with documented error codes. #stage1
  *Why: client apps need stable behaviour.*
- [ ] **ACC-06** Enforce rate, request size and budget limits before calling a provider. #stage1
  *Why: one app could drain money or capacity.*
- [ ] **ACC-07** Reserve the cost of the most expensive allowed model, covering all permitted attempts. Correct it afterwards and release abandoned reservations. When a backup succeeds after an attempt that may have reached a provider (such as a read timeout), charge that attempt one attempt's reserved estimate plus the backup's actual cost (capped at the reservation); charge nothing for an unsent request (such as a connection failure). If every attempt is provably not billed (never sent, `400`, `401`, `403`, `404`, or `429`), settle `0`. #stage1
  *Why: the model is not chosen yet, and parallel requests can overspend.*
- [ ] **ACC-08** Set a maximum output length on every request. #stage1
  *Why: a budget reservation needs an upper limit.*
- [ ] **ACC-09** Scope request IDs to each app key. Answer a repeat of a running or successful request with “already processed”. A failed one may be retried. #stage1
  *Why: retries can double the cost, but a failure must not block them.*
- [ ] **ACC-10** Protect any dashboard with a login, and display stored text safely. #stage3
  *Why: a prompt could otherwise run as script in a browser.*
- [ ] **ACC-11** Only admins can manage keys, budgets and provider lists, or log in to the dashboard. #stage1
  *Why: app keys must not grant control, and teams must not see each other’s data.*
- [ ] **ACC-12** Add dashboard roles. #stage3
  *Why: teams should see only their own data.*

---

## Personal data

- [ ] **PII-01** Mask mobile numbers, NIDs and emails in every field, including system prompts and history. #stage1
  *Why: data can sit anywhere in a request.*
- [ ] **PII-02** Test `+880`, `8801…`, spaces, dashes, Bangla digits and 10, 13 and 17 digit NIDs. #stage1
  *Why: other formats slip past masking.*
- [ ] **PII-03** Check that amounts and transaction IDs are not masked by mistake. #stage1
  *Why: false matches change the question.*
- [ ] **PII-04** Reject requests containing a card number, or a labelled PIN, OTP or password. #stage1
  *Why: no provider needs them.*
- [ ] **PII-05** Keep the placeholder mapping in memory for one request only. #stage1
  *Why: nothing should outlive its use.*
- [ ] **PII-06** Restore only the gateway’s own placeholders, using a random tag per request. #stage1
  *Why: a user can type `[PHONE_1]`.*
- [ ] **PII-07** Keep raw data out of logs, exception traces, caches and embeddings. #stage1
  *Why: errors often bypass normal masking.*
- [ ] **PII-08** Restrict access to the cache and database, and encrypt backups. #stage1
  *Why: stored replies can hold unmasked names.*
- [ ] **PII-09** Reject images, files and tool calls for now. #stage1
  *Why: text masking does not cover them safely.*
- [ ] **PII-10** Document that names and addresses are not masked, and apart from numbers already covered by phone, 12-digit Rocket, or 13/17-digit NID rules, only account numbers directly after a known label are masked. #stage1
  *Why: nobody should assume unlabelled bank accounts, names, or addresses are protected.*

---

## Prompt injection

- [ ] **INJ-01** Check user input and document text sent inside a request. #stage2
  *Why: instructions can hide in either.*
- [ ] **INJ-02** Treat detection as only one layer. #stage2
  *Why: it will miss attacks.*
- [ ] **INJ-04** Block clear attacks, and flag and log uncertain ones. #stage2
  *Why: every detection needs a defined action.*

---

## Caching

- [ ] **CAC-01** Keep caching off unless the app marks a request as safe to cache. #stage2
  *Why: names and balances are not masked, so another customer could see them.*
- [ ] **CAC-02** Keep each team and app’s cache separate. #stage2
  *Why: apps have different data and instructions.*
- [ ] **CAC-03** Never cache a request that had any masked value. #stage2
  *Why: it is usually personal, and random tags would not match a cached reply.*
- [ ] **CAC-04** Require the same system prompt, history, requested model and settings. #stage2
  *Why: any of these can change the answer.*
- [ ] **CAC-05** Match numbers, dates and negations in Bangla, English and Banglish. #stage2
  *Why: “can” and “can’t” look similar to embeddings.*
- [ ] **CAC-06** Set a strict similarity threshold and test it on look-alike questions. #stage2
  *Why: a loose match returns the wrong answer.*
- [ ] **CAC-07** Expire entries, and never cache blocked, failed or cut-off replies. #stage2
  *Why: stale or bad answers would repeat.*
- [ ] **CAC-08** Allow manual clearing. #stage3
  *Why: fees and policies can change before expiry.*

---

## Routing and failover

- [ ] **RTE-01** Give each team an allowed provider and model list that backups also follow. #stage1
  *Why: failover can send data somewhere unapproved.*
- [ ] **RTE-02** Treat embedding and checker calls like any provider call: allowed list, budget and logging. #stage2
  *Why: they can also send data out and cost money.*
- [ ] **RTE-03** Switch to an approved backup when a provider fails or times out. A named model retries or switches only across providers offering that model (`auto` may switch models). Do not retry the same provider on `401`/`403`/`404` (`401`/`403` count toward the circuit breaker; `404` does not), and never fail over on `400`. On a Groq `429`, fail over to another approved provider if the team allows one, otherwise return `429` without retrying Groq. #stage2
  *Why: one outage should not stop every app.*
- [ ] **RTE-04** Cap retries and timeouts. #stage1
  *Why: every attempt can cost money.*
- [ ] **RTE-05** When routing and unsure, use the strong model. #stage2
  *Why: a cheap wrong answer is not a saving.*
- [ ] **RTE-06** Pin model versions and retest before changing them. #stage1
  *Why: a new version can behave differently.*
- [ ] **RTE-07** Add circuit breakers. #stage3
  *Why: a failing provider should not slow every request.*
- [ ] **RTE-08** An app sends `auto` to let the router choose. A named model is used if allowed and rejected if not. Backups still apply, and the reply states which model answered. #stage2
  *Why: apps and the router must not disagree silently.*

---

## Reply checks

- [ ] **REP-01** Reject empty, cut-off or wrongly formatted replies (when `stream=true`, `require_json` buffers the full reply before releasing, while `finish_reason="length"` emits an SSE error event if triggered mid-stream). #stage1
  *Why: apps should not treat them as complete answers.*
- [ ] **REP-02** Before restoring values, mask new personal data in replies and reject unknown or broken placeholders. #stage1
  *Why: a model can produce data or break a placeholder.*
- [ ] **REP-03** Treat every reply as untrusted text, reject replies leaking the per-request system-prompt canary hex (even with spaces or dashes), and reject replies (including cached replies) containing any link, IP, or bare domain outside the app's exact `allowed_domains` list (default empty). #stage1
  *Why: it can contain false claims, unsafe links or scripts.*

---

## Failure behaviour

- [ ] **FAIL-01** Reject the request if authentication, budget, masking, injection or reply checks fail. #stage1
  *Why: continuing is unsafe.*
- [ ] **FAIL-02** Skip the cache if it fails. #stage2
  *Why: it only saves money.*
- [ ] **FAIL-03** Return errors without keys, prompts or internal details. #stage1
  *Why: errors can help an attacker or expose data.*
- [ ] **FAIL-04** Keep budgets and limits in shared, persistent storage. #stage1
  *Why: restarts or extra servers must not reset them.*
- [ ] **FAIL-05** Support SSE streaming when `stream=true`, with pre-first-byte failover, rolling-buffer safety checks (or full buffering for `require_json` / `enforce_approved_numbers`), disconnect-safe settlement, and no caching of incomplete or failed streams. #stage1
  *Why: streamed text cannot be recalled once sent, so unsafe or unvalidated output must be held or aborted before release.*
- [ ] **FAIL-06** Provide a health check. #stage1
  *Why: failures of the gateway must be noticed quickly.*
- [ ] **FAIL-07** Run more than one instance. #stage3
  *Why: every app depends on the gateway.*

---

## Logging and monitoring

- [ ] **LOG-01** Log team, app, model, tokens, time, cost and cache status for every request. #stage1
  *Why: spending and problems must be traceable.*
- [ ] **LOG-02** Do not log prompt or reply text. #stage1
  *Why: names, addresses, and unlabelled 8–12 or 14–16 digit account numbers are not masked.*
- [ ] **LOG-03** Record every provider attempt, including retries and disconnects. #stage1
  *Why: they may still be billed.*
- [ ] **LOG-04** Log rejected requests with the reason, without their content. #stage1
  *Why: attacks and false blocks must be visible.*
- [ ] **LOG-05** Store the provider price and exchange rate used for each BDT cost. #stage1
  *Why: old reports must not change.*
- [ ] **LOG-06** Reset budgets on a stated period in Dhaka time. #stage1
  *Why: everyone must agree when a month ends.*
- [ ] **LOG-07** Set how long logs and cache entries are kept. #stage1
  *Why: data kept forever is a growing risk.*
- [ ] **LOG-08** Add the full dashboard. #stage3
  *Why: teams need to see usage, speed and cost.*
- [ ] **LOG-09** Add alerts for budgets, errors and provider failures. #stage3
  *Why: problems should be noticed early.*
- [ ] **LOG-10** Add audit logs for key, budget and settings changes. #stage3
  *Why: you need to know who changed what.*

---

## Testing and release

- [ ] **TEST-01** Use only made-up personal data in tests. #stage1
  *Why: test files and logs can leak.*
- [ ] **TEST-02** Run tests on every code change and pin dependency versions. #stage1
  *Why: updates can break or weaken the gateway.*
- [ ] **TEST-03** Test masking, team and app isolation, and budget races. #stage1
  *Why: these failures are easy to miss by hand.*
- [ ] **TEST-08** Test failover, cache isolation, wrong cache hits and injection handling. #stage2
  *Why: these depend on parts built in stage two.*
- [ ] **TEST-04** Keep a fixed test set in Bangla, English and Banglish, and rerun it after changing masking, caching, routing or models. #stage1
  *Why: small changes can break behaviour unnoticed.*
- [ ] **TEST-05** Set pass marks for masking, wrong cache hits, added delay and error rate before testing. #stage1
  *Why: results mean little without targets.*
- [ ] **TEST-06** A stage is done when all its rules pass their tests or checks. #stage1
  *Why: “done” needs proof.*
- [ ] **TEST-07** Run load tests and record the results. #stage3
  *Why: limits and slowdowns appear under traffic.*

---

## Values to set

Set each one before testing it.

| Value | Used by | Setting |
| --- | --- | --- |
| Pass marks: masking, wrong cache hits, added delay, error rate | TEST-05 | Masking misses: 0 on hand-written cases, at most 1% on generated data; Wrongly masked amounts or transaction IDs: at most 1%; Wrong cache hits: 0 on near-miss cases; Added delay: p95 at most 100 ms with the mock provider; Error rate in load test: below 1% |
| Cache similarity threshold | CAC-06 | 0.95 (cosine similarity) |
| Cache expiry | CAC-07 | 86400 seconds (24 hours) |
| Rate and request size limits | ACC-06 | 60 requests/min per app; 65536 bytes max request |
| Maximum output length | ACC-08 | 1024 tokens |
| Retry limit and timeouts | RTE-04 | 1 retry (max 2 attempts), 30s per-attempt timeout, 45s total timeout across attempts |
| Groq (`openai/gpt-oss-20b`) | RTE-03, RTE-06 | Base URL from `GROQ_BASE_URL` (`https://api.groq.com/openai/v1`), `max_completion_tokens` capped at `500`, `reasoning_effort=low`; USD `0.17` input / `0.36` output per 1M tokens ([Groq model card](https://console.groq.com/docs/model/openai/gpt-oss-20b)) |
| Budget period | LOG-06 | calendar month, resets 00:00 on the 1st, Asia/Dhaka |
| Log retention | LOG-07 | 90 days (min 31 days; unsettled requests skipped; automatic UTC purge at startup and every 24h) |
| Backup retention | PII-08 | 14 days (GPG public-key encrypted PostgreSQL dumps; Qdrant excluded) |

---

## Guidance for app developers

> [!note] Not enforced by the gateway
> **INJ-03** Never let model output trigger payments or account changes by itself.
> *Why: a successful injection must not move money.*

---

## Left out for now

> [!note] Not in scope yet
> Masking names and addresses, because reliable detection in Bangla needs separate work.

---

## Before any real use

> [!warning] Complete these first
> - [ ] Check Bangladesh Bank rules and the [Personal Data Protection Act, 2026](https://securiti.ai/bangladesh-personal-data-protection-act-overview/) (company summary; read the official text), including sending data abroad.
>   *Why: a real fintech may have legal limits.*
> - [ ] Check how long each AI provider keeps data and whether it trains on it.
>   *Why: masking does not remove all personal data.*
> - [ ] Write a plan for leaked keys or data: who revokes access and who is told.
>   *Why: deciding during an incident is too slow.*
> - [ ] Get an independent security review.
>   *Why: builders can miss their own gaps.*
