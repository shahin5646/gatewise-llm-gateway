# Architecture

`rules.md` says what must be true. This file says how. Rule IDs are in brackets.

## 1. Parts

| Part | Job | Stage |
|---|---|---|
| Gateway (FastAPI) | Runs every step below | 1 |
| PostgreSQL | Teams, apps, key hashes, budgets, prices, request log | 1 |
| Redis | Rate limits, running request IDs | 1 |
| Mock provider | Fake replies and failures for tests | 1 |
| Qdrant and local hash vectors (`embed_text_local`) | Opt-in normalized cache | 2 |
| Injection checker | Rules first; any model-based check is TBD | 2 |
| Grafana | Dashboard | 3 |

## 2. API

`POST /v1/chat/completions`, shaped like the OpenAI API (ACC-05). `GET /health` (FAIL-06). Admin endpoints under `/admin` need an admin credential, never an app key (ACC-11).

Extra request headers: `X-Request-ID` (ACC-09) and `X-Cache-Safe: true` (CAC-01, default off).

`model` is `auto` or a named model (RTE-08). `stream: true` returns SSE events checked by a rolling safety buffer (or full buffering when `response_format` JSON or `enforce_approved_numbers` is active) (FAIL-05).

| Status | Code | Meaning |
|---|---|---|
| 400 | `unsupported_content` | Image, file or tool call |
| 400 | `secret_detected` | Card number, or labelled PIN, OTP or password |
| 400 | `model_not_allowed` | Named model not on the team's list |
| 400 | `invalid_request` | Malformed JSON or failed request validation |
| 401 | `invalid_key` | Missing, unknown or revoked key |
| 402 | `budget_exceeded` | Team budget cannot cover the reservation |
| 403 | `injection_blocked` | Clear attack |
| 404 | `not_found` | Unknown route |
| 405 | `method_not_allowed` | HTTP method not allowed for this route |
| 409 | `already_processed` | Same request ID is running or has succeeded |
| 413 | `request_too_large` | Over the size limit |
| 429 | `rate_limited` | With `Retry-After` |
| 500 | `internal_error` | Unexpected server error |
| 502 | `bad_reply` | Reply failed a check |
| 502 | `unapproved_figure` | Reply contained a figure outside `approved_numbers` |
| 503 | `providers_unavailable` | Every allowed provider failed |
| 503 | `check_unavailable` | A required safety check or store is down |

Errors carry a code and a request ID, never prompts or keys (FAIL-03).

## 3. Request order

The order is ORD-01 in `rules.md`. Every exit after the reservation settles the cost and writes a log row.

## 4. Masking

Run over every text field, including system prompts and history (PII-01).

1. Normalise a copy for matching: Bangla digits to Latin. Keep a position map so the original text is what gets replaced.
2. Reject secrets first (PII-04). Card numbers need a length and checksum (Luhn) match.
3. Mask email, then labelled account, then 12-digit Rocket, then mobile, then NID.
4. Replace with a placeholder carrying a random per-request tag, such as `<<PHONE_k3f9_1>>` (PII-06).
5. Keep the mapping in a local variable for that request only (PII-05).

**Known traps**

- `8801XXXXXXXXX` is 13 digits, the same length as one NID form. Match mobile numbers first.
- A 10-digit amount or transaction ID looks like an NID. Use nearby words (`NID`, `জাতীয় পরিচয়পত্র`, `TK`, `৳`, `TrxID`) and test both directions (PII-02, PII-03). The policy for a bare 10-digit number with no context is TBD.
- Names, addresses, unlabelled account numbers (outside phone, 12-digit Rocket, or 13/17-digit NID patterns), TINs, and bare 10-digit NIDs without context are not masked (PII-10).

## 5. Budget

A reservation is one atomic update in PostgreSQL: it succeeds only if `spent + reserved + estimate <= limit` (FAIL-04). The estimate uses the most expensive allowed model, the maximum output length and all permitted attempts (ACC-07, ACC-08). Settlement replaces it with the billed cost. A job releases reservations left behind by a crash.

Each log row stores the provider price and the BDT exchange rate used (LOG-05):
- `USD_TO_BDT_RATE` comes from the environment with no default. Reference value used in CI and load/eval runs: `124.96` (Bangladesh Bank reference rate, 21 December 2026, rounded).
- Tests use their own fixed fake rate.
- `mock-model` test price: USD 1.00 input and USD 2.00 output per 1M tokens (invented test values, not a real provider price).
- A team budget in BDT is required, with no default.
- Money uses `Decimal`/`NUMERIC` with enough decimal places for costs below one paisa.

## 6. Cache (stage 2)

Used only when all are true: the app marked the request safe (CAC-01) and nothing was masked (CAC-03).

**Must match exactly:** team, app, system prompt, history, requested model, settings (CAC-02, CAC-04), plus the numbers, dates and negations found in the message (CAC-05).

**Then by similarity:** the last user message using `embed_text_local` hash vectors against threshold `0.95` (`CACHE_SIMILARITY_THRESHOLD`) (CAC-06).

Store only replies that passed the checks, with an expiry (CAC-07). If Qdrant fails, continue without the cache (FAIL-02).

## 7. Routing and failover (stage 2)

For `auto`: `route_model` chooses `strong_model` when `injection_verdict != "clean"`, `require_json` is true, `len(messages) > 2`, total message characters exceed `240`, or EN/BN/Banglish complexity terms match (`_COMPLEX_SIGNAL_RE`); otherwise it uses `cheap_model` (RTE-05).

On failure or timeout: the next provider on the team's allowed list, within the retry cap (RTE-01, RTE-03, RTE-04). Every attempt is logged (LOG-03). Embedding and checker calls follow the same controls (RTE-02).

## 8. Injection (stage 2)

Check user input and document text (INJ-01). Start with written patterns in English, Bangla and Banglish. Block clear matches (`403 injection_blocked`); flag and log uncertain ones (`injection_flagged` in app logs and `injection_status="flagged"` in `request_logs`) without logging prompt text (INJ-04, PII-07).

**Known limits (INJ-02):**
- Written patterns are one layer only and will miss novel paraphrases, multi-turn gradual steering, encoded/obfuscated payloads (such as base64), and domain-specific social engineering.
- Uncertain matches are flagged rather than blocked to avoid false positives on normal queries, so flagged requests still reach the model.
- Apps must treat every reply as untrusted and never let model output trigger payments or account changes by itself (INJ-03, REP-03).

## 9. Data

| Table | Holds |
|---|---|
| `teams` | name, allowed providers, allowed models, budget limit |
| `apps` | team, name, allowed domains, approved-number settings |
| `api_keys` | app, hash, revoked time |
| `budget_periods` | team, period, spent, reserved |
| `budget_reservations` | team, period, request ID, reserved amount, status |
| `request_logs` | team, app, model, tokens, latency, cost, prices, rate used, cache status, injection status, status code, reject reason |
| `provider_attempts` | request, provider, model, attempt, outcome, status code, tokens |
| `audit_logs` | admin action, target, non-secret detail |
| `alert_events` | fired alert type and scope key |

No table stores prompt or reply text (LOG-02). The hash-vector cache does store replies; restrict access to it (PII-08).

### Access control, retention and encrypted backups (PII-08, LOG-07)

- **Network & auth (PII-08):** PostgreSQL, Redis, Qdrant and Grafana bind to `127.0.0.1` only. `POSTGRES_PASSWORD`, `REDIS_PASSWORD` and `QDRANT_API_KEY` are required from environment variables.
- **Log retention (LOG-07):** `LOG_RETENTION_DAYS` defaults to `90` and rejects values below `31` so current budget-month rows are never deleted. A background task purges expired `request_logs` (cascading to `provider_attempts`) at startup and every 24 hours in UTC, skipping requests that are still running or have unsettled budget reservations.
- **Encrypted backups (PII-08):** `scripts/backup_postgres.sh` (`BACKUP_RETENTION_DAYS=14`) streams `pg_dump` through `gzip` and `gpg` public-key encryption (keeping the private key off the server) so no unencrypted dump touches disk. Old backups are deleted only after a new backup succeeds. Qdrant is excluded because it holds cache data only.
- **Restore steps (off-server or recovery host with private key):**
  1. Decrypt and decompress to `psql` without writing an unencrypted SQL file to disk:
     `gpg --decrypt backups/gatewise_pg_<timestamp>.sql.gz.gpg | gzip -dc | docker compose exec -T postgres psql -U gateway -d gateway`
  2. Verify row counts in `teams`, `budget_periods`, and `request_logs`.

## 10. Open decisions

| # | Question | Default until decided |
|---|---|---|
| D1 | The first idea listed output checks for toxic or off-topic replies; no rule covers them | Not built |
| D2 | Prompt versioning and A/B tests across models | Not built |
| D3 | Hedged requests (they can double cost) | Not built |
| D4 | Consistent hashing across cache nodes | Not built; one Qdrant node |
| D5 | What to do with a bare 10-digit number | TBD |
| D6 | Which real and local models | `mock`/`mock-backup` plus `groq` (`openai/gpt-oss-20b`) and `openai` HTTP config; Anthropic, Gemini, and local models not built |

## 11. Implemented Features & Verification

| Feature | Implementation | Proving Test / Command |
| --- | --- | --- |
| Access, limits & request-ID dedup | Per-app hashed revocable keys; Redis fixed-window rate limits, size/token caps, request-ID dedup | `test_acc_01_02_db_keys.py`, `test_acc_03_11_admin.py`, `test_acc_06_08_09_limits.py`, `loadtests/test_redis_restart.py` (`mock` / local DB) |
| BDT budgets & atomic reserve/settle | Monthly `Asia/Dhaka` `budget_periods`, pre-call reserve, post-call settle, abandoned-reservation release | `test_acc_07_fail_04_log_06_budget.py`, `test_test_03_isolation_and_concurrency.py`, `loadtests/test_budget_race_4w.py` (`mock`) |
| PII masking & secret rejection | Regex/context masking for mobile numbers, 12-digit Rocket numbers, labelled 8–17 digit account numbers, 10/13/17-digit NIDs, and emails across EN/BN/Banglish; rejects cards, PINs/OTPs/passwords, images, files, tool calls | `test_pii_01_02_masking.py`..`test_pii_07_10_no_raw_logs.py`, `test_test_03_04_multilingual_masking.py`, `scripts/eval_safety.py` |
| Pattern-based prompt-injection check & `untrusted_documents` | Regex/keyword classifier (`clear_attack` blocked `403`, `uncertain` flagged, `not_checked` before step 6) plus `<untrusted_document>` framing for `untrusted_documents`; optional offline ONNX detector in `eval_safety.py` | `test_inj_01_injection_checks.py`, `test_inj_02_04_flagging_and_report.py`, `scripts/eval_safety.py` |
| Output guards (canary, domain allowlist & approved figures) | Per-request system-prompt canary hex leak check, per-app exact `allowed_domains` check, and optional per-app `enforce_approved_numbers` (`502 unapproved_figure`) on live and cached replies | `test_rep_01_03_fail_01_05_reply_checks.py`, `test_rep_02_reply_checks.py`, `evals/attack_eval.py`, `evals/fee_grounding_eval.py` |
| Opt-in Qdrant hash-vector cache | Team/app-isolated Qdrant cache (`X-Cache-Safe: true`) using deterministic 64-dim `blake2b` token/trigram hashing (`embed_text_local`), context hash, and number/date/negation guards | `test_cac_01_02_03_isolation.py`, `test_cac_04_05_exact_guards.py`, `test_cac_06_07_fail_02.py`, `test_cac_08_manual_clear.py` |
| Routing, failover & circuit breakers | `auto` or explicit model routing, bounded retries/failover, Redis circuit breakers; shared OpenAI-compatible HTTP path (`groq` `openai/gpt-oss-20b` + `openai` base URL/auth/usage parsing) | `test_rte_01_04_06_provider_adapter.py`, `test_rte_02_03_failover_and_helpers.py`, `test_rte_05_08_routing.py`, `test_rte_07_circuit_breaker.py`, `evals/routing_eval.py` |
| SSE streaming (`stream=true`) | Rolling-buffer checks for split placeholders, PII, canary, and domains; full-reply buffering for `require_json` and `approved_numbers`; pre-first-byte failover; disconnect-safe settlement | `test_fail_05_streaming.py`, `test_ord_01_chat.py` |
| Logs, alerts & Grafana provisioning | Metadata-only `request_logs` / `provider_attempts`, 90-day UTC purge, alert evaluation, audit log, `gateway_grafana` / `gateway_dashboard_ro` read-only roles, Grafana JSON/YAML provisioning | `test_log_01_to_05_request_logs.py`, `test_pii_08_log_07_retention_access.py`, `test_acc_10_12_log_08_dashboard.py`, `test_log_09_10_alerts_audit.py` |
| GPG-encrypted PostgreSQL backups | `scripts/backup_postgres.sh` (restore via `gpg`/`psql` above) | `scripts/test_backup.sh`, `scripts/test_backup_fail.sh` |
