# Load Test Report (`TEST-07`)

**Status:** `measured, p95 target not met` (known single-team concurrency limit)

The `p95 <= 100 ms` target is kept unchanged. Multi-team concurrency (`5` teams at `10` VUs) passes `p95 <= 100 ms` on both `1` worker (`73.62 ms`) and `4` workers (`36.35 ms`). Single-team `10`-VU concurrency still misses `100 ms` (`136.01 ms` on `1` worker, `120.56 ms` on `4` workers) because every request serializes twice on that single team's `budget_periods` row; this is recorded as a known limit and tuning stops here without changing the budget design.

## Test Environment & Settings

- **Hardware:** 12th Gen Intel(R) Core(TM) i7-12700 (12 cores / 20 logical processors), 15.78 GB RAM (Windows host, Docker Desktop for PostgreSQL 17 and Redis 7.4.2 on `127.0.0.1`)
- **Gateway process:** `uvicorn` (`SelectorEventLoop`, mock provider), `1` worker or `4` workers as labelled in each table (measured before `pool_pre_ping=True` was enabled on the PostgreSQL async engine)
- **Settings for k6 runs:** `RATE_LIMIT_PER_MINUTE=100000`, `budget_limit_bdt=100000.000000`, `USD_TO_BDT_RATE=124.96`, `gateway_test` DB
- **Tool:** `grafana/k6` (`k6 v2.4.0`), `60s` per run against `POST /v1/chat/completions`

## 1. Optimization Progression (`1` Worker, `60s` each)

| Phase | VUs | Teams | Workers | Requests | Req/sec | `p50` | `p95` | `p99` | Errors | `p95 <= 100 ms` |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| Baseline (per-req Redis + httpx) | `1` | `1` | `1` | `1851` | `30.84/s` | `31.44 ms` | `36.47 ms` | `45.16 ms` | `0.00%` | PASS |
| Baseline (per-req Redis + httpx) | `5` | `1` | `1` | `1966` | `32.71/s` | `150.94 ms` | `195.09 ms` | `235.59 ms` | `0.00%` | FAIL |
| Baseline (per-req Redis + httpx) | `10` | `1` | `1` | `2106` | `35.04/s` | `295.22 ms` | `413.55 ms` | `468.73 ms` | `0.00%` | FAIL |
| + Shared Redis & skipped/shared httpx | `1` | `1` | `1` | `3164` | `52.73/s` | `17.93 ms` | `23.60 ms` | `29.65 ms` | `0.00%` | PASS |
| + Shared Redis & skipped/shared httpx | `5` | `1` | `1` | `7824` | `130.34/s` | `37.52 ms` | `47.17 ms` | `55.49 ms` | `0.00%` | PASS |
| + Shared Redis & skipped/shared httpx | `10` | `1` | `1` | `7686` | `128.01/s` | `70.92 ms` | `140.35 ms` | `182.46 ms` | `0.00%` | FAIL |
| + Shared Redis & skipped/shared httpx | `10` | `5` | `1` | `9360` | `155.89/s` | `62.24 ms` | `78.24 ms` | `107.18 ms` | `0.00%` | PASS |

## 2. Merged Settle + Request-Log Commit (`3` Runs Each, `10` VUs, `60s`)

Change tested: insert `request_logs` + `provider_attempts` first, then update `budget_reservations` + `budget_periods` in **one** final `COMMIT` (reservation `COMMIT` stays before the provider call). Kept because it improved both `1`-team and `5`-team medians.

### `1` Worker vs `4` Workers (Medians of `3` Runs by `p95`)

| Scenario | Workers | Median Run | Requests | Req/sec | `p50` | `p95` | `p99` | Errors | `p95 <= 100 ms` |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `10` VUs, `1` team | `1` | Run 3 of 3 | `8386` | `139.67/s` | `63.55 ms` | `136.01 ms` | `180.94 ms` | `0.00%` | FAIL |
| `10` VUs, `5` teams | `1` | Run 2 of 3 | `9887` | `164.71/s` | `59.39 ms` | `73.62 ms` | `103.57 ms` | `0.00%` | PASS |
| `10` VUs, `1` team | `4` | Run 1 of 3 | `9427` | `157.00/s` | `56.86 ms` | `120.56 ms` | `160.00 ms` | `0.00%` | FAIL |
| `10` VUs, `5` teams | `4` | Run 1 of 3 | `20760` | `345.88/s` | `28.12 ms` | `36.35 ms` | `42.85 ms` | `0.00%` | PASS |

All individual `3x` runs (`0.00%` errors across all runs):
- **`1` worker, `1` team:** Run 1 `140.89/s p95=133.67 ms`, Run 2 `140.01/s p95=136.52 ms`, Run 3 `139.67/s p95=136.01 ms`
- **`1` worker, `5` teams:** Run 1 `165.63/s p95=72.65 ms`, Run 2 `164.71/s p95=73.62 ms`, Run 3 `164.42/s p95=73.95 ms`
- **`4` workers, `1` team:** Run 1 `157.00/s p95=120.56 ms`, Run 2 `161.11/s p95=118.00 ms`, Run 3 `159.44/s p95=120.71 ms`
- **`4` workers, `5` teams:** Run 1 `345.88/s p95=36.35 ms`, Run 2 `344.25/s p95=37.20 ms`, Run 3 `356.73/s p95=32.49 ms`

## 3. Per-Step & DB Lock Timings Under `10`-VU Single-Team Load (`1` Worker, `60s`)

Run stats: `7765` requests (`129.33/s`), `p50=68.41 ms`, `p95=147.36 ms`, `p99=192.74 ms`, `0.00%` errors (instrumented).

| Metric | Count | Avg (ms) | `p50` (ms) | `p95` (ms) | `p99` (ms) |
| --- | --- | --- | --- | --- | --- |
| `db_conn_wait` (pool checkout) | `15531` | `0.03` | `0.01` | `0.02` | `0.04` |
| `sql_budget_row_update` (`budget_periods`) | `15530` | `24.29` | `16.07` | `73.69` | `113.59` |
| `step_budget_reserve` | `7765` | `35.03` | `27.21` | `85.56` | `122.69` |
| `step_budget_settle` | `7765` | `26.48` | `18.10` | `77.13` | `117.95` |
| `step_log_insert` | `7765` | `3.56` | `3.30` | `5.48` | `7.27` |
| `step_auth` | `7765` | `2.81` | `2.59` | `4.44` | `5.87` |
| `step_provider` | `7765` | `1.82` | `1.70` | `3.06` | `3.96` |
| `step_redis_req_id` | `7765` | `1.02` | `0.89` | `2.07` | `2.90` |
| `step_redis_mark_done` | `7765` | `1.02` | `0.90` | `1.98` | `2.83` |
| `step_redis_rate_limit` | `7765` | `0.81` | `0.64` | `1.77` | `2.57` |
| `step_injection` | `7765` | `0.03` | `0.02` | `0.04` | `0.06` |
| `step_masking` | `7765` | `0.02` | `0.02` | `0.03` | `0.06` |
| `step_reply_check` | `7765` | `0.02` | `0.02` | `0.04` | `0.07` |
| `step_restore` | `7765` | `0.00` | `0.00` | `0.00` | `0.00` |

## 4. Safety Verification Under Load / Failure

1. **Redis stop/restart recovery (`1` worker, `RATE_LIMIT_PER_MINUTE=60`):** `200` before stop -> `503 check_unavailable` while stopped -> `200` after Redis restart without restarting `uvicorn`.
2. **4-worker live 50-request budget race (`4` workers, `USD_TO_BDT_RATE=100.00`, `MAX_OUTPUT_TOKENS=100`, default `MAX_RETRIES=1`, `RATE_LIMIT_PER_MINUTE=200`, `budget_limit_bdt=0.103000`):** `4` returned `200`, `46` returned `402`, `0` other errors; `spent_bdt=0.002000 <= 0.103000`, `reserved_bdt=0.000000`.
3. **Log insert failure test (`test_acc_07_log_insert_failure_never_loses_money`):** If `record_request_log` raises, the transaction rolls back the failed log insert and `settle_reservation` still commits the billed cost (`reserved_bdt=0`, `spent_bdt > 0`).

## 5. Bottleneck Explanation (Measured)

- **DB connection pool is not the bottleneck:** `db_conn_wait` averaged `0.03 ms` (`p95=0.02 ms`) across `15,531` checkouts.
- **What is slow on `1` team at `10` VUs:** `sql_budget_row_update` on the single `budget_periods` row (`15,530` updates = `2` per request) averaged `24.29 ms` (`p95=73.69 ms`), making `step_budget_reserve` (`avg=35.03 ms, p95=85.56 ms`) and `step_budget_settle` (`avg=26.48 ms, p95=77.13 ms`) account for ~80% of request latency. Every other step combined averages `< 12 ms`.
- **Known limit:** Because PostgreSQL serializes `UPDATE budget_periods` on a single team's row across all concurrent requests for that team (and adding `4` workers only shifts `p95` from `136.01 ms` to `120.56 ms` on `1` team while scaling `5` teams to `345.88 req/s` with `p95=36.35 ms`), single-team `10`-VU `p95` (`120.56 ms`) is recorded as a known limit of the current atomic `budget_periods` row-lock design.
