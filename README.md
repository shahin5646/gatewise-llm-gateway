# Gatewise

[![CI](https://github.com/shahin5646/gatewise-llm-gateway/actions/workflows/ci.yml/badge.svg)](https://github.com/shahin5646/gatewise-llm-gateway/actions/workflows/ci.yml)

A FastAPI LLM gateway that sits between internal apps and AI providers to mask personal data, enforce monthly BDT budgets, route across providers, and log metadata-only usage.

Python 3.12 · FastAPI · PostgreSQL · Redis · Qdrant · Grafana · Docker · k6

[Demo video](https://drive.google.com/file/d/14uyK8uNOcPTZZa0mz-9fxDQ1-_buDkgf/view?usp=sharing) — Built for **Kolpona Pay**, a fictional Bangladeshi fintech; all customer scenarios, keys, and test data are made up.

## What It Solves

Teams calling LLM providers directly can accidentally send customer mobile numbers, NIDs, and emails to external APIs. Without one central gateway, teams have no enforced monthly BDT spending caps and a single provider outage breaks features. Gatewise routes every request through one OpenAI-compatible endpoint that applies the same privacy, budget, failover, and logging rules.

## Highlights

- **PII masking across EN/BN/Banglish:** `0 of 30` PII misses on the development set ([dev.jsonl](backend/evals/dev.jsonl)) and `3 of 30` on an AI-written, private held-out set ([eval-results.md](docs/eval-results.md)).
- **Atomic BDT budgets (`mock`):** `4`-worker race test under a `0.103000 BDT` cap returned `4` `200`s and `46` `402`s with `spent_bdt = 0.002000` ([service.py](backend/src/app/budget/service.py), [test_budget_race_4w.py](loadtests/test_budget_race_4w.py)).
- **Fail-closed outages & open cache:** PostgreSQL outages in auth/budget return `503 check_unavailable` ([test_fail_03_safe_errors.py](backend/tests/test_fail_03_safe_errors.py)), Redis stop/restart returns `503` then recovers to `200` ([test_redis_restart.py](loadtests/test_redis_restart.py)), and if the cache fails, the request goes to the provider.
- **Failover, circuit breakers & SSE checks:** Pre-first-byte failover, Redis circuit breakers, and rolling-buffer stream checks pass with mock providers ([test_rte_07_circuit_breaker.py](backend/tests/test_rte_07_circuit_breaker.py), [test_fail_05_streaming.py](backend/tests/test_fail_05_streaming.py)).
- **Multi-team throughput (`gateway only, mock provider, local laptop`):** `345.88 req/s` (`p95 = 36.35 ms`) across `5` teams / `4` workers, while `1` team misses `100 ms` at `120.56 ms` ([load-test-report.md](docs/load-test-report.md)).
- **CI suite (`mock` + local containers):** `173` automated tests, `ruff`, and `pyright` pass in GitHub Actions with no live provider calls ([ci.yml](.github/workflows/ci.yml)).

![Grafana dashboard](docs/images/dashboard.png)
*Grafana dashboard with local demo traffic against the mock provider*

## Request Flow

```mermaid
flowchart TD
    Req["POST /v1/chat/completions"] --> Auth["1. App key check"]
    Auth --> ReqId["2. Request-ID dedup (Redis)"]
    ReqId --> Limits["3. Rate, size & output limits"]
    Limits --> Mask["4. Secret reject & PII mask"]
    Mask --> Reserve["5. Atomic BDT budget reserve"]
    Reserve --> Inj["6. Pattern injection check"]
    Inj --> Cache{"7. Qdrant hash cache hit?"}
    Cache -- Hit --> CachedLinks["8a. Cached reply domain & figure checks"]
    CachedLinks --> SettleLog["13. Log + settle (1 COMMIT)"]
    Cache -- Miss --> Route["8b. Route (auto or explicit)"]
    Route --> Provider["9. Canary + provider + failover"]
    Provider --> Reply["10. Reply checks (canary, domain, figure)"]
    Reply --> CacheSave["11. Cache save (if allowed)"]
    CacheSave --> Restore["12. Restore PII placeholders"]
    Restore --> SettleLog
    SettleLog --> Resp["200 Response"]
```

*Failures at steps 1–6, 8a, 8b, 9, or 10 fail closed without echoing keys or prompts. Any exit after step 5 settles the budget reservation (`0` before any provider call, actual usage if known, or conservative estimate on unknown-usage failures).*

## Key Engineering Decisions

| Choice | Reason | Trade-off |
| --- | --- | --- |
| Reserve budget before provider call ([DR-1](docs/decisions.md)) | Prevent concurrent requests from overspending monthly caps | Single-team `10`-VU load serializes on `budget_periods` (`120.56 ms` `p95`) |
| Fail closed on stores/checks, open on cache ([DR-2](docs/decisions.md)) | Refuse requests rather than skip a required check | Redis or PostgreSQL outage blocks gateway traffic with `503` |
| Conservative billing on unknown-usage errors ([DR-3](docs/decisions.md)) | Avoid silent budget leaks on timeouts or `500`–`504` | May over-charge up to the reservation if an upstream `5xx` did not bill |
| Qdrant `blake2b` hash vectors at `0.95` ([DR-4](docs/decisions.md)) | Zero wrong hits on tested near-misses; no embedding cost | Matched `0` of `18` paraphrases; `0` wrong matches on `18` near-misses |
| Per-request hex canary + `allowed_domains` ([DR-5](docs/decisions.md)) | Second line of defense when input rules miss attacks | Reworded system-prompt leaks can get past the exact-match canary |

## Measured Results

| Check | Scope & Conditions | Result | Reference |
| --- | --- | --- | --- |
| `mock` load (`4` workers, `5` teams) | `k6`, `10` VUs, commit `46c54a7` (before `pool_pre_ping=True`) | `345.88 req/s`, `p95 = 36.35 ms`, `0.00%` errors | [load-test-report.md](docs/load-test-report.md) |
| `mock` load (`4` workers, `1` team) | `k6`, `10` VUs, commit `46c54a7` (before `pool_pre_ping=True`) | `157.00 req/s`, `p95 = 120.56 ms` (misses `100 ms`) | [load-test-report.md](docs/load-test-report.md) |
| `real` Groq (`openai/gpt-oss-20b`) | 25 Dec 2026, `18` prompts, `max_tokens=200`, `MAX_RETRIES=0` | `7/18` `200 OK` (`p50 = 485 ms`); `11/18` `502 bad_reply` (truncation at `200` tokens is the likely, unconfirmed cause) | [eval-results.md](docs/eval-results.md) |
| `real` Groq failover & SSE | 25 Dec 2026, closed primary `127.0.0.1:19999` -> Groq | `1` failover `200 OK` (`2858 ms`); `1` SSE stream `200 OK` (`0.002137 BDT`) | [eval-results.md](docs/eval-results.md) |
| `offline` injection rules vs. ONNX | Held-out `30` attacks (`eval_safety.py`) | Regex rules: **`0/30`** caught; ONNX (`0.85`): **`11/30`** (`0/30` harmless blocked) | [eval-results.md](docs/eval-results.md) |
| `offline` cache embedders | `36` pairs (`18` paraphrases, `18` near-misses) | `embed_text_local` (`0.95`): `0/18` paraphrases, `0/18` wrong hits | [eval-results.md](docs/eval-results.md) |

## Quick Start

Requires Python 3.12+, [`uv`](https://docs.astral.sh/uv/), and Docker.

1. Copy `.env.example` to `.env` and `backend/.env.example` to `backend/.env`:
   - Replace every `change-me-*` placeholder (`POSTGRES_PASSWORD`, `REDIS_PASSWORD`, `QDRANT_API_KEY`, `ADMIN_TOKEN`, plus `GRAFANA_ADMIN_PASSWORD` and `DASHBOARD_DB_PASSWORD` in `.env` for Grafana).
   - Keep `POSTGRES_PASSWORD`, `REDIS_PASSWORD`, and `QDRANT_API_KEY` matching between `.env` and `backend/.env`, and keep `127.0.0.1` in `backend/.env`.
   - Set `USD_TO_BDT_RATE` in `backend/.env` (for example `124.96`; verify the exchange rate before real use).
2. Start the stack, wait for `/health`, and send a `mock-model` request using your own `ADMIN_TOKEN` (PowerShell):

```powershell
docker compose up -d --build
while ($true) { try { if ((Invoke-WebRequest -Uri "http://127.0.0.1:8000/health" -UseBasicParsing).StatusCode -eq 200) { break } } catch {}; Start-Sleep 2 }

$admin = @{ Authorization = "Bearer <your-ADMIN_TOKEN>" }
$team = Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:8000/admin/teams" `
  -Headers $admin -ContentType "application/json" `
  -Body '{"name":"demo-team","budget_limit_bdt":"500.000000","allowed_providers":["mock"],"allowed_models":["mock-model"]}'
$app = Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:8000/admin/apps" `
  -Headers $admin -ContentType "application/json" `
  -Body (@{ team_id = $team.id; name = "demo-app" } | ConvertTo-Json)
$key = Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:8000/admin/keys" `
  -Headers $admin -ContentType "application/json" `
  -Body (@{ app_id = $app.id } | ConvertTo-Json)

Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:8000/v1/chat/completions" `
  -Headers @{ Authorization = "Bearer $($key.api_key)" } -ContentType "application/json" `
  -Body '{"model":"mock-model","messages":[{"role":"user","content":"Hello, what is the fee?"}],"max_tokens":64}' | ConvertTo-Json -Depth 5
```

Example `200` response (observed against the local `mock-model` stack):

```json
{
  "id": "chatcmpl-45bcb5b2-e80b-418e-b225-34127e4132cc",
  "object": "chat.completion",
  "model": "mock-model",
  "choices": [{ "index": 0, "message": { "role": "assistant", "content": "mock-reply: ok" }, "finish_reason": "stop" }],
  "usage": { "prompt_tokens": 19, "completion_tokens": 2, "total_tokens": 21 }
}
```

3. Start Grafana (`admin` / your `GRAFANA_ADMIN_PASSWORD`, using `DASHBOARD_DB_PASSWORD` from `.env`):

```powershell
docker compose --profile stage3 up -d grafana
```

Open `http://127.0.0.1:3000` (see [dashboard-setup.md](docs/guides/dashboard-setup.md)).

4. Run the full test suite locally (with PostgreSQL, Redis, and Qdrant running on `127.0.0.1`):

```powershell
cd backend
uv sync
uv run python scripts/check.py
```

## Limitations and Future Work

- **PII masking limits:** Names, addresses, and unlabelled account numbers or bare 10-digit NIDs without context are not masked (`0 of 30` PII misses on `dev.jsonl`, `3 of 30` on the private held-out set).
- **Weak injection detection:** Built-in regex rules caught `0 of 30` unseen held-out attacks (`11 of 30` with the offline ONNX model kept out of runtime due to low Bangla/Banglish recall). Paraphrased system-prompt leaks can also bypass the exact-match canary.
- **No fact-checking of replies:** Output guards check canary leaks, PII, truncation, `allowed_domains`, and optional `approved_numbers`, but do not verify procedures, currency symbols (`₹100` vs `100 BDT`), or figure-to-fee binding. Cut-off replies (`502 bad_reply`) are still billed.
- **Only Groq tested live:** Anthropic, Gemini, and local model adapters are not built; real routing savings across `cheap_model` and `strong_model` are unmeasured (`auto` routing is verified offline only).
- **Single-team `p95 > 100 ms`:** `10` concurrent users on one team serialize twice on `budget_periods` (`120.56 ms` on `4` workers).
- **Lost log row on insert failure:** If `request_logs` insert fails on a `200` reply, the log row is rolled back and lost while `settle_reservation` still commits.
- **No RLS on `provider_attempts`:** `gateway_dashboard_ro` has `SELECT` on `provider_attempts` without row-level security (safe while Grafana uses `app.team_id = 'all'`, not isolated per team).
- **Approved answers (future work):** Pre-cache approved answers for frequent fee/policy questions are not built yet.

## Repository Map & Docs

- [backend/](backend/) — FastAPI gateway (`src/app/`), Alembic migrations, `pytest` suite (`173` tests), and `evals/`
- [loadtests/](loadtests/) — `k6` script and Python concurrency/outage runners
- [dashboard/](dashboard/) — Grafana provisioning for PostgreSQL datasource, panels, and alerts
- [scripts/](scripts/) — GPG-encrypted PostgreSQL backup/restore and test scripts
- [docs/architecture.md](docs/architecture.md) — API error codes, request order, masking, logging, and feature-to-test matrix
- [docs/decisions.md](docs/decisions.md) — Architecture decision records (DR-1 to DR-5)
- [docs/threat-model.md](docs/threat-model.md) — Threat model and trust boundaries
- [docs/load-test-report.md](docs/load-test-report.md) — Full `k6` and 4-worker race results
- [docs/eval-results.md](docs/eval-results.md) — Live Groq, injection/PII, cache embedding, and routing evals
- [docs/rules.md](docs/rules.md) — Rule IDs and security/budget invariants
- [docs/guides/](docs/guides/backend-setup.md) — Setup guides ([backend](docs/guides/backend-setup.md), [services](docs/guides/services-setup.md), [dashboard](docs/guides/dashboard-setup.md))

Licensed under [MIT](LICENSE).
