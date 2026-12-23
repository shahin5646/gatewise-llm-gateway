"""Profile per-step, DB pool wait, and budget row timings under k6 load."""

import argparse
import asyncio
import functools
import os
import secrets
import statistics
import subprocess
import sys
import threading
import time
import uuid
from collections import defaultdict
from pathlib import Path

import httpx
import psycopg
import uvicorn
from sqlalchemy import event

LOADTESTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = LOADTESTS_DIR.parent
BACKEND_DIR = REPO_ROOT / "backend"
sys.path.insert(0, str(BACKEND_DIR / "src"))

from app.config import (  # noqa: E402
    Settings,
    assert_test_database_url,
    derive_test_database_url,
    normalize_database_url,
)


def _pct(vals: list[float], p: float) -> float:
    if not vals:
        return 0.0
    s = sorted(vals)
    idx = min(len(s) - 1, max(0, int(len(s) * p)))
    return s[idx]


def main() -> None:
    parser = argparse.ArgumentParser(description="Profile pipeline steps under k6 load.")
    parser.add_argument("--vus", type=int, default=10)
    parser.add_argument("--duration", default="60s")
    parser.add_argument("--rate-limit", type=int, default=100000)
    parser.add_argument("--usd-to-bdt", default="124.96")
    args = parser.parse_args()

    base_settings = Settings(_env_file=BACKEND_DIR / ".env")
    test_db_url = normalize_database_url(
        assert_test_database_url(derive_test_database_url(base_settings.database_url))
    )
    admin_token = secrets.token_urlsafe(24)

    os.environ["DATABASE_URL"] = test_db_url.replace("@localhost:", "@127.0.0.1:")
    os.environ["REDIS_URL"] = base_settings.redis_url.replace("@localhost:", "@127.0.0.1:")
    os.environ["ADMIN_TOKEN"] = admin_token
    os.environ["USD_TO_BDT_RATE"] = args.usd_to_bdt
    os.environ["RATE_LIMIT_PER_MINUTE"] = str(args.rate_limit)

    from app import pipeline  # noqa: E402
    from app.main import create_app  # noqa: E402

    timings_ms: dict[str, list[float]] = defaultdict(list)

    def wrap_async(name: str, fn):
        @functools.wraps(fn)
        async def _wrapped(*wargs, **wkwargs):
            t0 = time.perf_counter()
            try:
                return await fn(*wargs, **wkwargs)
            finally:
                timings_ms[name].append((time.perf_counter() - t0) * 1000.0)

        return _wrapped

    def wrap_sync(name: str, fn):
        @functools.wraps(fn)
        def _wrapped(*wargs, **wkwargs):
            t0 = time.perf_counter()
            try:
                return fn(*wargs, **wkwargs)
            finally:
                timings_ms[name].append((time.perf_counter() - t0) * 1000.0)

        return _wrapped

    pipeline.authenticate_app_key = wrap_async("step_auth", pipeline.authenticate_app_key)
    pipeline.acquire_request_id = wrap_async("step_redis_req_id", pipeline.acquire_request_id)
    pipeline.enforce_rate_limit = wrap_async(
        "step_redis_rate_limit", pipeline.enforce_rate_limit
    )
    pipeline.mask_messages = wrap_sync("step_masking", pipeline.mask_messages)
    pipeline.check_injection = wrap_sync("step_injection", pipeline.check_injection)
    pipeline.reserve_budget = wrap_async("step_budget_reserve", pipeline.reserve_budget)
    pipeline.call_provider = wrap_async("step_provider", pipeline.call_provider)
    pipeline.validate_reply = wrap_sync("step_reply_check", pipeline.validate_reply)
    pipeline.restore_placeholders = wrap_sync("step_restore", pipeline.restore_placeholders)
    pipeline.record_request_log = wrap_async("step_log_insert", pipeline.record_request_log)
    pipeline.settle_reservation = wrap_async(
        "step_budget_settle", pipeline.settle_reservation
    )
    pipeline.mark_request_succeeded = wrap_async(
        "step_redis_mark_done", pipeline.mark_request_succeeded
    )

    app = create_app(Settings())

    def attach_db_listeners(sync_engine) -> None:
        pool = sync_engine.pool
        orig_connect = pool.connect

        def timed_connect(*cargs, **ckwargs):
            t0 = time.perf_counter()
            try:
                return orig_connect(*cargs, **ckwargs)
            finally:
                timings_ms["db_conn_wait"].append((time.perf_counter() - t0) * 1000.0)

        pool.connect = timed_connect

        @event.listens_for(sync_engine, "before_cursor_execute")
        def _before_exec(conn, cursor, statement, parameters, context, executemany):
            context._gw_t0 = time.perf_counter()

        @event.listens_for(sync_engine, "after_cursor_execute")
        def _after_exec(conn, cursor, statement, parameters, context, executemany):
            dt = (
                time.perf_counter() - getattr(context, "_gw_t0", time.perf_counter())
            ) * 1000.0
            s = statement.lstrip().upper()
            if "UPDATE BUDGET_PERIODS" in s:
                timings_ms["sql_budget_row_update"].append(dt)

    cfg = uvicorn.Config(app, host="0.0.0.0", port=8000, log_level="warning")
    server = uvicorn.Server(cfg)
    loop_kwargs = (
        {"loop_factory": asyncio.SelectorEventLoop} if sys.platform == "win32" else {}
    )
    threading.Thread(
        target=lambda: asyncio.run(server.serve(), **loop_kwargs), daemon=True
    ).start()

    team_id: str | None = None
    try:
        for _ in range(30):
            try:
                if httpx.get("http://127.0.0.1:8000/health", timeout=1).status_code == 200:
                    break
            except Exception:
                time.sleep(0.5)
        else:
            raise RuntimeError("uvicorn did not start in time")

        attach_db_listeners(app.state.db_engine.sync_engine)

        headers = {"Authorization": f"Bearer {admin_token}"}
        team_id = httpx.post(
            "http://127.0.0.1:8000/admin/teams",
            json={
                "name": f"k6-prof-{uuid.uuid4().hex[:6]}",
                "budget_limit_bdt": "100000.000000",
                "allowed_providers": ["mock"],
                "allowed_models": ["mock-model"],
            },
            headers=headers,
            timeout=5,
        ).json()["id"]
        app_id = httpx.post(
            "http://127.0.0.1:8000/admin/apps",
            json={"team_id": team_id, "name": "k6-prof-app"},
            headers=headers,
            timeout=5,
        ).json()["id"]
        raw_key = httpx.post(
            "http://127.0.0.1:8000/admin/keys",
            json={"app_id": app_id},
            headers=headers,
            timeout=5,
        ).json()["api_key"]

        timings_ms.clear()
        k6_proc = subprocess.run(
            [
                "docker",
                "run",
                "--rm",
                "--add-host=host.docker.internal:host-gateway",
                "-e",
                "BASE_URL=http://host.docker.internal:8000",
                "-e",
                f"GATEWISE_API_KEYS={raw_key}",
                "-v",
                f"{LOADTESTS_DIR}:/loadtests:ro",
                "grafana/k6",
                "run",
                "--vus",
                str(args.vus),
                "--duration",
                args.duration,
                "--summary-trend-stats=min,avg,med,p(90),p(95),p(99),max",
                "/loadtests/k6_mock.js",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        print(f"=== K6 PROFILED RUN (VUs={args.vus}, duration={args.duration}) ===")
        for line in k6_proc.stdout.splitlines():
            if any(
                k in line
                for k in (
                    "http_req_duration",
                    "http_req_failed",
                    "http_reqs",
                    "checks_succeeded",
                    "p(95)",
                )
            ):
                print(line)

        print("\n=== PER-STEP & DB/LOCK TIMINGS (ms) ===")
        for key in sorted(timings_ms.keys()):
            vals = timings_ms[key]
            print(
                f"{key:24s} count={len(vals):5d} avg={statistics.mean(vals):6.2f} "
                f"p50={_pct(vals, 0.50):6.2f} p95={_pct(vals, 0.95):6.2f} "
                f"p99={_pct(vals, 0.99):6.2f} max={max(vals):6.2f}"
            )
    finally:
        server.should_exit = True
        time.sleep(1)
        if team_id is not None:
            sync_url = test_db_url.replace("postgresql+psycopg://", "postgresql://")
            with psycopg.connect(sync_url) as conn:
                conn.execute("DELETE FROM request_logs WHERE team_id = %s", (team_id,))
                conn.execute("DELETE FROM teams WHERE id = %s", (team_id,))
                conn.commit()


if __name__ == "__main__":
    main()
