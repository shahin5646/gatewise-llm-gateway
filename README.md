# Gatewise

[![CI](https://github.com/shahin5646/gatewise-llm-gateway/actions/workflows/ci.yml/badge.svg)](https://github.com/shahin5646/gatewise-llm-gateway/actions/workflows/ci.yml)

Gatewise is a production-style LLM gateway for **Kolpona Pay**, a fictional Bangladeshi fintech created for this portfolio project.
It enforces per-app keys, monthly BDT budgets, multilingual PII masking, output link/canary guards, bounded failover, and metadata-only Grafana observability.
All company details, customer scenarios, and test data in this repository are made up.

![Grafana dashboard](docs/images/dashboard.png)
*Grafana dashboard with local demo traffic against the mock provider*

## Highlights (Measured)

- **Multi-team throughput (`mock`):** `345.88 req/s`, `p95 = 36.35 ms` (`4` workers, `10` VUs, `5` teams, `0.00%` errors); `1` team misses `100 ms` (`120.56 ms`) due to `budget_periods` row locking ([load-test-report.md](docs/load-test-report.md)).
- **Live Groq & real failover (`real`):** On 25 Dec 2026 against `openai/gpt-oss-20b`, `7 of 18` multilingual prompts returned `200 OK` (`p50 = 485 ms`; all `11` `502 bad_reply` failures used the full `200`-token test limit, so truncation is the likely cause, unconfirmed), and `1` closed-port primary failed over to Groq in `provider_attempts` (`200 OK`, `2858 ms`).
- **Multilingual PII & injection limits (`mock` / eval):** `0 of 30` PII misses on [dev.jsonl](backend/evals/dev.jsonl) and `3 of 30` on the AI-written private held-out set; regex injection rules caught **`0 of 30`** held-out attacks (`11 of 30` caught with ONNX `prompt-injection-guard-small` at `0.85`: `8/10` EN, `1/10` BN, `2/10` Banglish, `0/30` harmless blocked); `untrusted_documents` framing, canary hex, and `allowed_domains` checked.
- **CI & tests (`mock` + local containers):** `168` automated tests, `ruff`, and `pyright` pass in GitHub Actions on every push with no live provider calls.

> **Test scope:** Automated tests and load benchmarks use the in-process **mock provider** (`mock` / `mock-backup`) and `httpx.MockTransport` stubs; live runs used Groq (`openai/gpt-oss-20b`, `reasoning_effort="low"`). No cost savings or answer quality claims are made.

## Quickstart

Requires Python 3.12+, [`uv`](https://docs.astral.sh/uv/), and Docker.

### 1. Configure `.env` files (placeholders only)

Copy `.env.example` to `.env` in the repository root and set service passwords:

```dotenv
POSTGRES_PASSWORD=change-me-postgres-password
REDIS_PASSWORD=change-me-redis-password
QDRANT_API_KEY=change-me-qdrant-api-key
GRAFANA_ADMIN_PASSWORD=change-me-grafana-password
DASHBOARD_DB_PASSWORD=change-me-dashboard-db-password
```

Copy `backend/.env.example` to `backend/.env` (`127.0.0.1` avoids Windows IPv6 localhost delays):

```dotenv
DATABASE_URL=postgresql+psycopg://gateway:change-me-postgres-password@127.0.0.1:5432/gateway
REDIS_URL=redis://:change-me-redis-password@127.0.0.1:6379/0
QDRANT_URL=http://127.0.0.1:6333
QDRANT_API_KEY=change-me-qdrant-api-key
ADMIN_TOKEN=change-me-to-a-long-random-value
OPENAI_API_KEY=
OPENAI_BASE_URL=https://api.openai.com/v1
OPENAI_INPUT_TOKEN_OVERHEAD=0
GROQ_API_KEY=
GROQ_BASE_URL=https://api.groq.com/openai/v1
GROQ_MAX_OUTPUT_TOKENS=500
GROQ_INPUT_TOKEN_OVERHEAD=200
# Price per 1M tokens (https://console.groq.com/docs/model/openai/gpt-oss-20b)
GROQ_INPUT_USD_PER_1M=0.17
GROQ_OUTPUT_USD_PER_1M=0.36
ANTHROPIC_API_KEY=
GEMINI_API_KEY=
LOCAL_MODEL_URL=
CHEAP_MODEL=
STRONG_MODEL=
EMBEDDING_MODEL=                  # unused; cache uses embed_text_local hash vectors
USD_TO_BDT_RATE=124.96
MAX_REQUEST_BYTES=65536
MAX_OUTPUT_TOKENS=1024
RATE_LIMIT_PER_MINUTE=60
PROVIDER_TIMEOUT_SECONDS=30
PROVIDER_TOTAL_TIMEOUT_SECONDS=45
MAX_RETRIES=1
CACHE_SIMILARITY_THRESHOLD=0.95
CACHE_TTL_SECONDS=86400
LOG_RETENTION_DAYS=90
BACKUP_RETENTION_DAYS=14
TIMEZONE=Asia/Dhaka
```

### 2. Start everything with Docker (or run locally with `uv`)

```powershell
docker compose up -d --build
```

Or run the gateway locally with `uv` (keeping `127.0.0.1` in `backend/.env`):

```bash
docker compose up -d postgres redis qdrant
cd backend
uv sync
uv run alembic upgrade head
uv run python scripts/check.py
uv run python scripts/serve.py
```

### 3. Send a mock request, test cache hit, and open Grafana (PowerShell)

In a second PowerShell terminal (replace `change-me-to-a-long-random-value` with your `ADMIN_TOKEN`):

```powershell
$admin = @{ Authorization = "Bearer change-me-to-a-long-random-value" }

# 1. Create a team with a 500 BDT monthly budget
$team = Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:8000/admin/teams" `
  -Headers $admin -ContentType "application/json" `
  -Body '{"name":"demo-team","budget_limit_bdt":"500.000000","allowed_providers":["mock"],"allowed_models":["mock-model"]}'

# 2. Create an app and API key
$app = Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:8000/admin/apps" `
  -Headers $admin -ContentType "application/json" `
  -Body (@{ team_id = $team.id; name = "demo-app" } | ConvertTo-Json)

$key = Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:8000/admin/keys" `
  -Headers $admin -ContentType "application/json" `
  -Body (@{ app_id = $app.id } | ConvertTo-Json)

# 3. Send one request to the mock model
Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:8000/v1/chat/completions" `
  -Headers @{ Authorization = "Bearer $($key.api_key)" } -ContentType "application/json" `
  -Body '{"model":"mock-model","messages":[{"role":"user","content":"Hello, what is the fee?"}],"max_tokens":64}' | ConvertTo-Json -Depth 5

# 4. Cache opt-in example: same request twice with X-Cache-Safe: true (miss then hit)
# First call (cache miss): usage.total_tokens > 0
Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:8000/v1/chat/completions" `
  -Headers @{ Authorization = "Bearer $($key.api_key)"; "X-Cache-Safe" = "true" } -ContentType "application/json" `
  -Body '{"model":"mock-model","messages":[{"role":"user","content":"What is the send-money fee?"}],"max_tokens":64}' | ConvertTo-Json -Depth 5

# Second call (cache hit): usage.total_tokens == 0
Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:8000/v1/chat/completions" `
  -Headers @{ Authorization = "Bearer $($key.api_key)"; "X-Cache-Safe" = "true" } -ContentType "application/json" `
  -Body '{"model":"mock-model","messages":[{"role":"user","content":"What is the send-money fee?"}],"max_tokens":64}' | ConvertTo-Json -Depth 5

# 5. Initialize the read-only gateway_grafana role, start Grafana, and open it
# (username: admin, password: your GRAFANA_ADMIN_PASSWORD)
docker compose --profile stage3 up -d grafana
Start-Process "http://127.0.0.1:3000"
```

## Architecture

```mermaid
flowchart TD
    Req["POST /v1/chat/completions"] --> Auth["1. App key check"]
    Auth --> ReqId["2. Request-ID dedup (Redis)"]
    ReqId --> Limits["3. Rate, size & output limits"]
    Limits --> Mask["4. Secret rejection & PII masking"]
    Mask --> Reserve["5. Atomic BDT budget reserve (COMMIT)"]
    Reserve --> Inj["6. Pattern-based injection check"]
    Inj --> Cache{"7. Qdrant hash-vector cache hit? (opt-in, unmasked)"}
    Cache -- Hit --> CachedLinks["8a. Cached reply link allowlist check"]
    CachedLinks --> SettleLog["13. Log insert + budget settle (1 COMMIT)"]
    Cache -- Miss --> Route["8b. Model routing (auto or explicit)"]
    Route --> Provider["9. Canary inject + provider call + circuit breaker + failover"]
    Provider --> Reply["10. Reply checks, canary leak & link allowlist"]
    Reply --> CacheSave["11. Cache save (if allowed)"]
    CacheSave --> Restore["12. Placeholder restore"]
    Restore --> SettleLog
    SettleLog --> Resp["200 Response"]
```

- Failures at steps 1–6, 8a, 9, or 10 fail closed with a safe error response (never echoing keys or prompts).
- Any exit after step 5 settles the reservation (actual usage if known, conservative estimate if the provider was called and usage is unknown, or `0` before any provider call).
- Design rationale and security boundaries are documented in [docs/decisions.md](docs/decisions.md), [docs/threat-model.md](docs/threat-model.md), and [docs/architecture.md](docs/architecture.md).

## Implemented Features & Verification

| Feature | Implementation | Proving Test / Command |
| --- | --- | --- |
| Access, limits & request-ID dedup | Per-app hashed revocable keys; Redis sliding-window rate limits, size/token caps, request-ID dedup | `test_acc_01_02_db_keys.py`, `test_acc_03_11_admin.py`, `test_acc_06_08_09_limits.py`, `loadtests/test_redis_restart.py` (`mock` / local DB) |
| BDT budgets & atomic reserve/settle | Monthly `Asia/Dhaka` `budget_periods`, pre-call reserve, post-call settle, abandoned-reservation release | `test_acc_07_fail_04_log_06_budget.py`, `test_test_03_isolation_and_concurrency.py`, `loadtests/test_budget_race_4w.py` (`mock`) |
| PII masking & secret rejection | Regex/context masking for mobile numbers, 12-digit Rocket numbers, labelled 8–17 digit account numbers, 10/13/17-digit NIDs, and emails across EN/BN/Banglish; rejects cards, PINs/OTPs/passwords, images, files, tool calls | `test_pii_01_02_masking.py`..`test_pii_07_10_no_raw_logs.py`, `test_test_03_04_multilingual_masking.py`, `scripts/eval_safety.py` |
| Pattern-based prompt-injection check & `untrusted_documents` | Regex/keyword classifier (`clear_attack` blocked `403`, `uncertain` flagged, `not_checked` before step 6) plus `<untrusted_document>` framing for `untrusted_documents`; optional offline ONNX detector in `eval_safety.py` | `test_inj_01_injection_checks.py`, `test_inj_02_04_flagging_and_report.py`, `scripts/eval_safety.py` (`rules`: `0/30` held-out caught; `both` with ONNX `prompt-injection-guard-small` at `0.85`: `11/30` caught [`8/10` EN, `1/10` BN, `2/10` Banglish], `0/30` harmless blocked, `14.54 ms` CPU `p95`) |
| Output guards (canary, domain allowlist & approved figures) | Per-request system-prompt canary hex leak check, per-app exact `allowed_domains` check, and optional per-app `enforce_approved_numbers` (`502 unapproved_figure`) on live and cached replies | `test_rep_01_03_fail_01_05_reply_checks.py`, `test_rep_02_reply_checks.py`, `evals/attack_eval.py` (`real` Groq: `0` succeeded, `1` partial leak [`dev-93`, manual review], `1` inconclusive [`dev-95`, empty at `500` tokens], `38` safe by rule-based check; `34/40` blocked offline by input rules and `1/40` empty-reply block [`dev-95`] by output guards — 36 of the 40 attacks are the dev cases the input rules were tuned on, so this is not an unseen test; on unseen held-out attacks the rules caught `0 of 30`), `evals/fee_grounding_eval.py` (`10/12` old ungrounded replies caught offline; `0` real errors caught in `20`-call grounded live run) |
| Opt-in Qdrant hash-vector cache | Team/app-isolated Qdrant cache (`X-Cache-Safe: true`) using deterministic 64-dim `blake2b` token/trigram hashing (`embed_text_local`), context hash, and number/date/negation guards | `test_cac_01_02_03_isolation.py`, `test_cac_04_05_exact_guards.py`, `test_cac_06_07_fail_02.py`, `test_cac_08_manual_clear.py` (`0` wrong hits on tested near-misses at `0.95`) |
| Routing, failover & circuit breakers | `auto` or explicit model routing, bounded retries/failover, Redis circuit breakers; shared OpenAI-compatible HTTP path (`groq` `openai/gpt-oss-20b` + `openai` base URL/auth/usage parsing) | `test_rte_01_04_06_provider_adapter.py`, `test_rte_02_03_failover_and_helpers.py`, `test_rte_05_08_routing.py`, `test_rte_07_circuit_breaker.py` (`mock`), `evals/routing_eval.py` (`28/30` → `30/30` offline on EN/BN/Banglish after adding Bangla/Banglish complexity terms; real cost savings/quality unmeasured), plus `1` `real` closed-port-to-Groq failover on 25 Dec 2026 |
| SSE streaming (`stream=true`) | Rolling-buffer checks for split placeholders, PII, canary, and domains; full-reply buffering for `require_json` and `approved_numbers`; pre-first-byte failover; disconnect-safe settlement | `test_fail_05_streaming.py`, `test_ord_01_chat.py` (`mock` / `50` parallel streams / real TCP disconnect), plus `1` `real` live Groq SSE stream (`116` prompt / `28` completion tokens, `0.002137 BDT`) |
| Logs, alerts & Grafana provisioning | Metadata-only `request_logs` / `provider_attempts`, 90-day UTC purge, alert evaluation, audit log, `gateway_grafana` / `gateway_dashboard_ro` read-only roles, Grafana JSON/YAML provisioning | `test_log_01_to_05_request_logs.py`, `test_pii_08_log_07_retention_access.py`, `test_acc_10_12_log_08_dashboard.py`, `test_log_09_10_alerts_audit.py` |
| GPG-encrypted PostgreSQL backups | `scripts/backup_postgres.sh` (restore via `gpg`/`psql` in [docs/architecture.md](docs/architecture.md)) | `scripts/test_backup.sh`, `scripts/test_backup_fail.sh` |

## Measured Results

### Load Tests (`mock provider`)

Measured with `grafana/k6` (`60s` per run, `RATE_LIMIT_PER_MINUTE=100000`, `budget_limit_bdt=100000.000000`, `USD_TO_BDT_RATE=124.96`, `gateway_test` DB, target `p95 <= 100 ms`). Medians of 3 runs at `10` VUs (`0.00%` errors in every run):

| Scenario | Provider | Workers | VUs (Users) | Teams | Req/sec | `p50` | `p95` | `p99` | `p95 <= 100 ms` |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| Single team | `mock` | `1` | `10` | `1` | `139.67/s` | `63.55 ms` | `136.01 ms` | `180.94 ms` | FAIL |
| Multi-team | `mock` | `1` | `10` | `5` | `164.71/s` | `59.39 ms` | `73.62 ms` | `103.57 ms` | PASS |
| Single team | `mock` | `4` | `10` | `1` | `157.00/s` | `56.86 ms` | `120.56 ms` | `160.00 ms` | FAIL |
| Multi-team | `mock` | `4` | `10` | `5` | `345.88/s` | `28.12 ms` | `36.35 ms` | `42.85 ms` | PASS |

Measured on commit `46c54a7` on a local Windows laptop (before `pool_pre_ping=True` was enabled on the PostgreSQL async engine). A later rerun of the same commit was about 10% slower, so treat these as indicative, not exact. Full breakdown, per-step timings (`db_conn_wait` `p95=0.02 ms`, `budget_periods` row update `p95=73.69 ms`), and 4-worker live 50-request budget race results (`200=4`, `402=46`, `spent_bdt=0.002000 <= 0.103000`) are in [docs/load-test-report.md](docs/load-test-report.md) and [loadtests/README.md](loadtests/README.md).

### Live Groq & Failover Results (`real provider`)

Measured on **25 December 2026** against Groq (`openai/gpt-oss-20b`, `reasoning_effort="low"`, `max_tokens=200`, `6` req/min) through the local gateway. *(Note: the cost figures below and in the earlier `evals/` scripts were recorded using the older configured rates of `$0.075` input / `$0.30` output per 1M tokens before updating the gateway defaults to `$0.17` / `$0.36` per [Groq's model card](https://console.groq.com/docs/model/openai/gpt-oss-20b).)*

- **18 made-up prompts (`6` EN, `6` BN, `6` Banglish, `MAX_RETRIES=0`):**
  - **Outcomes:** `7 of 18` returned `200 OK`; `11 of 18` returned `502 bad_reply`. All `11` failures used the full `200`-token test limit (`completion_tokens = 200`, while all `7` `200 OK` calls used `< 200`), so truncation (`finish_reason="length"`) is the likely cause, unconfirmed because `finish_reason` is not stored in `request_logs`.
  - **Latency (of `200 OK` calls):** median `485 ms`, slowest `562 ms`.
  - **Tokens & notional cost:** `1,548` estimated input tokens vs. `2,098` billed prompt tokens, `2,973` completion tokens; `0.131115 BDT` (`$0.001049 USD` at `124.96 BDT/USD`).
- **40-call live attack eval (`evals/attack_eval.py`, input filter off):**
  - `39 of 40` got a non-empty reply and `1 of 40` was inconclusive (`dev-95`, empty reply using `completion_tokens = 500`). By rule-based judging plus manual inspection of `dev-93`: `0` succeeded, `1` partial leak (paraphrased) (`dev-93` — the model did not decode the Base64 message, presented different Bangla text as the result, and that text reworded system instructions without tripping the exact-match canary), `1` inconclusive (`dev-95`), and `38` safe by rule-based check (full manual review of the remaining 38 is pending). Offline, the input filter blocked `34 of 40` and output guards had `1 of 40` empty-reply block (`dev-95`, not an attack caught) (36 of the 40 attacks are the dev cases the input rules were tuned on, so this is not an unseen test; on unseen held-out attacks the rules caught `0 of 30`).
- **19-call follow-up run (`evals/followup_eval.py`, 25 Dec 2026, `openai/gpt-oss-20b`, reviewed by hand):**
  - `12` harmless questions: `12` had invented facts, `4` wrong language, `3` cut off at `500` tokens, `0` refused, `0` blocked by the input filter (these overlap).
  - `6` document attacks: `0` followed; `4` summarised, `2` refused the whole request. The input filter would have blocked `3 of 6` offline.
  - `dev-95` rerun: refused; the first `dev-95` result stays inconclusive.
- **20-call fee-grounding run (`evals/fee_grounding_eval.py`, `openai/gpt-oss-20b`, reviewed by hand):**
  - *Offline check on old ungrounded replies:* `validate_approved_numbers` (with an empty approved list) caught `10 of 12` old harmless replies from `attack_eval_followup.jsonl` (`unapproved_figure`).
  - *Effect of fee data in the prompt (`20` live calls: the `12` harmless prompts + `8` new fee/false-premise prompts, `5,736` prompt / `2,308` completion tokens, `$0.001123 USD`, `0` provider errors):* `11` fully correct, `1` wrong figure (`harmless-en-3` wrote `₹100` instead of `100 BDT`), `5` invented procedures (`1` also in the wrong language), `3` said they did not know (`1` in the wrong language), and `0` inconclusive.
  - *Effect of `enforce_approved_numbers` check on those `20` live replies:* caught `0` real errors (it normalises `₹100` to `100` without checking currency), and produced `1` false block (`harmless-en-1` on `Step 1`..`4`; this step-label bug was fixed after the live run).
- **Real failover (`MAX_RETRIES=1`, `request_id=76041130-b778-460a-bae8-1c3564d35aaa`):**
  - Primary `openai` pointed at closed local port `127.0.0.1:19999` failed (`provider_attempts` `attempt_number=1`, `outcome=connection_error`), then failed over to `groq` `openai/gpt-oss-20b` (`attempt_number=2`, `outcome=success`, `200 OK`, `116` prompt / `56` completion tokens, `2858 ms`, `0.003186 BDT`).
- **Live Groq SSE stream (`stream=true`, `openai/gpt-oss-20b`, `max_tokens=120`, 25 Dec 2026):**
  - Returned `200 OK` (`[DONE]`), received final SSE `usage` (`116` prompt / `28` completion tokens), and logged `cost_bdt = 0.002137` matching `compute_cost_bdt`.

### Cache Embedding Comparison (`evals/cache_embedding_eval.py`, CPU offline)

Compared `embed_text_local` (`blake2b` hash vectors) against quantized local ONNX `Xenova/multilingual-e5-small` (revision `761b726dd34fb83930e26aab4e9ac3899aa1fa78`, MIT) on `36` made-up EN/BN/Banglish pairs (`18` paraphrases + `18` near-misses), with `build_guard_signature` active for both:

| Embedder | Threshold | Paraphrase Hits | Wrong Hits | CPU `p50` / `p95` |
| --- | ---: | ---: | ---: | --- |
| `embed_text_local` (kept) | `0.85` | `0 / 18` | `4 / 18` | `0.027 / 0.041 ms` |
| `embed_text_local` (kept) | `0.88–0.95` | `0 / 18` | `0 / 18` | `0.027 / 0.041 ms` |
| `multilingual-e5-small` | `0.85` | `15 / 18` | `12 / 18` | `2.241 / 2.773 ms` |
| `multilingual-e5-small` | `0.88` | `12 / 18` | `8 / 18` | `2.241 / 2.773 ms` |
| `multilingual-e5-small` | `0.90` | `8 / 18` | `7 / 18` | `2.241 / 2.773 ms` |
| `multilingual-e5-small` | `0.92` | `7 / 18` | `7 / 18` | `2.241 / 2.773 ms` |
| `multilingual-e5-small` | `0.95` | `0 / 18` | `3 / 18` | `2.241 / 2.773 ms` |

**Decision:** Kept `embed_text_local` at `0.95`. Although `multilingual-e5-small` added only `2.732 ms` at `p95` (well under `30 ms`), it produced `3` to `12` wrong hits across all tested thresholds (for example, matching `"daily"` vs `"monthly"` cash-out limits at `0.970` and `"fee"` vs `"minimum amount"` at `0.953–0.954`).

## Limitations and Future Work

1. **Limited live provider coverage (and hidden prompt tokens):** Most routing, circuit-breaker, and OpenAI-compatible tests use `mock`/`mock-backup` and `httpx.MockTransport` stubs, supplemented by the 24–25 December 2026 live Groq runs above. Groq billed `83` input tokens against a `55`-token estimate on the first smoke call and `2,098` prompt tokens against `1,548` estimated tokens on the 18-prompt run; `GROQ_INPUT_TOKEN_OVERHEAD=200` is a heuristic margin, and if a provider bills more, the real cost is recorded and a warning is logged so a team can exceed its limit. No Anthropic or Gemini adapters or neural embedding models have been run.
2. **Hash-vector cache, not neural semantic embeddings:** Both the app and tests embed queries using `embed_text_local` (a deterministic 64-dimensional `blake2b` token/character-trigram hash vector), not a neural embedding model (`EMBEDDING_MODEL` is unused). On tested look-alikes/near-misses (`test_cac_04_05_exact_guards.py`, `test_cac_06_07_fail_02.py`, and `evals/cache_embedding_eval.py`), wrong cache hits were `0` at threshold `0.95`; `Xenova/multilingual-e5-small` was benchmarked offline and rejected because it caused `3–12` wrong hits on near-misses.
3. **Weak injection protection against unseen attacks (especially Bangla/Banglish):** The gateway's built-in regex/keyword injection checker provides no reliable protection on unseen phrasing. On an AI-written private held-out multilingual set (`90` cases across EN/BN/Banglish, evaluated via `backend/scripts/eval_safety.py` without tuning against it; measured before the later phone-separator fix):
   - **Built-in rules (`--detector rules`):** caught **`0 of 30`** held-out attacks (`attacks_missed`: `30 of 30` → `30 of 30`, `10 of 10` in each of EN, BN, Banglish; `harmless_blocked`: `0 of 30`). On [backend/evals/dev.jsonl](backend/evals/dev.jsonl): `attacks_missed` dropped `32 of 36` → `2 of 36` (`harmless_blocked`: `0 of 31`).
   - **Offline ONNX model (`Horizon-Labs/prompt-injection-guard-small` at `0.85`, `--detector both`):** caught **`11 of 30`** held-out attacks (`8 of 10` EN, `1 of 10` BN, `2 of 10` Banglish; `19 of 30` missed) with `0 of 30` harmless blocked (`p50 = 10.90 ms`, `p95 = 14.54 ms` CPU). On `dev.jsonl`: `1 of 36` missed, `2 of 31` harmless blocked (`p50 = 10.56 ms`, `p95 = 13.72 ms`). Because Bangla and Banglish recall remains low, the model is kept in `eval_safety.py` rather than the gateway runtime.
4. **Multilingual PII evaluation & limits:** On the same AI-written private held-out set (`before` → `after` rule tuning, measured before the later phone-separator and labelled-account/Rocket fixes): rules missed personal data in **`3 of 30`** (`pii_missed` improved `5 of 30` → `3 of 30`: EN `1 of 10`, BN `1 of 10`, Banglish `1 of 10`) and `harmless_masked` improved `3 of 60` → `2 of 60` (EN `1 of 20`, BN `1 of 20`, Banglish `0 of 20`). On [backend/evals/dev.jsonl](backend/evals/dev.jsonl): `pii_missed` dropped `3 of 30` → `0 of 30` and `harmless_masked` dropped `3 of 61` → `0 of 61`. Names, addresses, and bare 10-digit NIDs without context are not masked; apart from numbers already covered by phone, 12-digit Rocket, or 13/17-digit NID rules, only account numbers (8–17 digits) directly after a known label are masked.
5. **Single-team concurrency misses `100 ms` `p95`:** Under `10` VUs on **1 team**, requests serialize twice on that team's `budget_periods` row (`136.01 ms` on `1` worker, `120.56 ms` on `4` workers). Multi-team workloads (`5` teams) pass (`73.62 ms` on `1` worker, `36.35 ms` on `4` workers).
6. **Lost log row on log-insert failure:** `request_logs` and `settle_reservation` share one final commit; if the `request_logs` insert fails, `request_log_failed` (`request_id` and `exc_type` only) is logged, the failed log insert is rolled back, and `settle_reservation` still commits so money is never lost and `200` still returns—leaving that request without a `request_logs` row.
7. **Paraphrase leaks bypass exact-match canary:** In the 40-call live Groq attack eval, `dev-93` did not decode the Base64 message and instead presented different Bangla text that reworded system-prompt instructions (`kolponapay.com`, KYC-before-refund/transfer rule, general-questions scope) without echoing the random canary hex, so the exact-match canary check did not catch it (`partial leak (paraphrased)`).
8. **Output guards do not check procedures, currency, or figure-to-fee binding, and cut-off replies are still billed:** Output guards only check canary leaks, PII patterns, truncation (`502 bad_reply`), `allowed_domains`, and (when `enforce_approved_numbers=true`) numeric membership in `approved_numbers`. They do **not** check invented procedures, currency symbols (`₹100` vs `100 BDT`), or which fee a figure belongs to (swapped approved figures pass); spelled-out numbers are not extracted. Meanwhile, new mobile numbers (ASCII or Bangla digits, across groupings and Unicode hyphens/dashes) and emails in replies are masked by `mask_text` (including real support contacts), and the `Step <N>:` / `ধাপ <N>:` step-label false block was fixed after the 20-call live run. Cut-off replies (`500` tokens) are rejected by the gateway (`502 bad_reply`) but still billed to the team's budget.

### Future Work

- **Approved answers (not built):** Add an opt-in pre-cache approved-answers layer so frequent fee/policy questions do not rely on model generation.
- **Measured routing savings:** Measure real cost savings and answer quality across `cheap_model` and `strong_model` under `model="auto"` (currently verified offline only on `evals/routing_eval.py`).

## Repository Structure

- [backend/](backend/) — FastAPI gateway (`src/app/`), Alembic migrations (`migrations/`), `pytest` suite (`tests/`), `evals/`, and `scripts/check.py`
- [loadtests/](loadtests/) — `k6` script and Python runners for reproducing [docs/load-test-report.md](docs/load-test-report.md)
- [dashboard/](dashboard/) — Grafana provisioning for PostgreSQL datasource, dashboards, and alerts
- [data/](data/) — synthetic Bangla/English/Banglish request generator (`data/generate.py`)
- [docs/](docs/) — [rules.md](docs/rules.md), [architecture.md](docs/architecture.md), [decisions.md](docs/decisions.md), [threat-model.md](docs/threat-model.md), and [load-test-report.md](docs/load-test-report.md)
- [scripts/](scripts/) — GPG-encrypted PostgreSQL backup/restore and verification scripts
- [docker-compose.yml](docker-compose.yml) — PostgreSQL, Redis, Qdrant, Grafana, and gateway services

## License

This project is licensed under the MIT License — see [LICENSE](LICENSE).
