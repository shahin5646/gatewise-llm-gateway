# Gatewise Load Tests & Concurrency Checks

Scripts here reproduce [docs/load-test-report.md](../docs/load-test-report.md) against the **mock provider** using only the test database (`gateway_test`, derived via `derive_test_database_url`).

## Prerequisites

- PostgreSQL, Redis, and Docker (`grafana/k6`) running locally (`docker compose up -d postgres redis`)
- `backend/.env` configured (or `DATABASE_URL` and `REDIS_URL` set in the environment)
- Dependencies installed in `backend/.venv` (`cd backend && uv sync`)
- `loadtests/sitecustomize.py` is kept on `PYTHONPATH` by the 4-worker runners (`run_k6_bench.py --workers 4`, `test_budget_race_4w.py`) so spawned Windows `uvicorn` workers use `WindowsSelectorEventLoopPolicy` (required by `psycopg` async).

## Commands

Run from `backend/`:

```bash
# 1. 1-worker k6 benchmark (10 VUs, 60s, 3 runs) — 1 team and 5 teams
uv run python ../loadtests/run_k6_bench.py --workers 1 --teams 1 --vus 10 --duration 60s --runs 3
uv run python ../loadtests/run_k6_bench.py --workers 1 --teams 5 --vus 10 --duration 60s --runs 3

# 2. 4-worker k6 benchmark (10 VUs, 60s, 3 runs) — 1 team and 5 teams
uv run python ../loadtests/run_k6_bench.py --workers 4 --teams 1 --vus 10 --duration 60s --runs 3
uv run python ../loadtests/run_k6_bench.py --workers 4 --teams 5 --vus 10 --duration 60s --runs 3

# 3. Per-step and DB lock profiling under 10-VU single-team load
uv run python ../loadtests/profile_load.py --vus 10 --duration 60s

# 4. 4-worker live 50-request parallel budget race test
uv run python ../loadtests/test_budget_race_4w.py

# 5. Redis stop/restart recovery test without restarting uvicorn
uv run python ../loadtests/test_redis_restart.py
```
