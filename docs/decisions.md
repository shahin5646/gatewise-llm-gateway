# Architecture Decision Records

Short decision records for the key safety, billing, and caching trade-offs in Gatewise.

---

## DR-1: Reserve Before Calling, Settle After (`ACC-07`, `FAIL-04`, `LOG-06`)

- **Context:** Concurrent requests from the same team can pass a read-only balance check simultaneously and overspend the monthly BDT budget (`Asia/Dhaka` period).
- **Decision:** Lock the team's `budget_periods` row and commit an estimated reservation (`reserve_budget`) **before** calling any provider, then settle actual usage (`settle_reservation`) in a single final commit alongside `request_logs`.
- **Trade-off:** Under `10` concurrent users on a **single** team (`mock`), two commits per request on the same `budget_periods` row serialize requests (`p95 = 136.01 ms` on `1` worker, `120.56 ms` on `4` workers), missing the `100 ms` target that `5` teams pass (`73.62 ms` / `36.35 ms`). Also, if a provider bills more hidden prompt tokens than the configured overhead (`GROQ_INPUT_TOKEN_OVERHEAD=200`), real cost is recorded and a warning is logged, so a team near its cap can exceed its limit.

## DR-2: Fail Closed on Safety and Store Failures (`FAIL-01`)

- **Context:** If Redis (rate limits/idempotency), PostgreSQL (keys/budgets), PII masking, injection checks, or reply checks fail, passing the request through anyway would leak PII or bypass budgets.
- **Decision:** Reject requests with `503 check_unavailable` when Redis/DB checks cannot run, `400`/`403` when input checks fail, and `502 bad_reply` when output checks fail. Only Qdrant cache failures degrade open (`FAIL-02`: skip cache and call the provider).
- **Trade-off:** A Redis outage blocks all gateway traffic until Redis recovers (`loadtests/test_redis_restart.py`), prioritizing safety and spend control over availability.

## DR-3: Conservative Billing on Unknown-Usage Failover (`RTE-04`)

- **Context:** When a primary provider fails after a TCP connection is established (e.g. read timeout, `500`–`504`, or wall-clock cancellation), the provider may still bill for that attempt, even though Gatewise receives no usage payload.
- **Decision:** Treat connection failures (`ConnectError`, `ConnectTimeout`, `PoolTimeout`) and `400`/`401`/`403`/`404`/`429` as unbilled (`0` cost). Treat post-connect errors and `500`–`504` as possibly billed: if a backup succeeds, charge one attempt's reserved estimate plus the backup's actual cost (capped at the reservation); if all attempts fail and any may have reached a provider, settle the full reservation; if every attempt was provably unbilled, settle `0`.
- **Trade-off:** Prevents silent budget leaks on timeouts or upstream `5xx` errors, at the cost of occasionally over-charging a team up to its reservation when an upstream `5xx` did not actually bill.

## DR-4: Qdrant Deterministic Hash Vectors + Exact Guards (`CAC-01`..`CAC-07`)

- **Context:** A response cache must never return another team's data, must never store raw PII, and must not return a stale/wrong answer for near-miss queries (e.g. changing a number, date, or negation).
- **Decision:** Use Qdrant with team/app payload filtering, opt-in `X-Cache-Safe: true` only on unmasked prompts, deterministic 64-dimensional `blake2b` token/character-trigram hash vectors (`embed_text_local`) at threshold `0.95`, plus exact context-hash and number/date/negation mismatch guards.
- **Trade-off:** Zero external embedding cost and zero added model latency, with `0` wrong hits on tested near-misses (`test_cac_04_05_exact_guards.py`), but no paraphrase/synonym recall compared to neural embeddings (`EMBEDDING_MODEL` is unused).

## DR-5: Output Guards — System Canary & Per-App Domain Allowlist (`REP-03`)

- **Context:** Regex/keyword input filters miss unseen prompt-injection phrasing (`0 of 30` caught on the AI-written held-out set), so output checks are needed as a second line of defense.
- **Decision:** Inject a per-request random hex canary into the system message at provider-call time and reject any reply containing it (even with spaces or dashes inserted). Also enforce a per-app exact-hostname `allowed_domains` list (default `[]`) on both live and cached replies, rejecting any other URL, IPv4/IPv6 address, `user@host` trick, IDN homograph, or bare domain (`502 bad_reply`).
- **Trade-off:** Blocks canary leaks and phishing/exfiltration links even when the input filter misses them, but output checks rejected `11 of 18` replies in the `max_tokens=200` live Groq run (truncation at `200` tokens is the likely, unconfirmed cause; `finish_reason` is not stored in `request_logs`).
