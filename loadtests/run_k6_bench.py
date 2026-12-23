"""Reproduce k6 load-test runs against the mock provider using the test DB."""

import argparse
import os
import secrets
import subprocess
import sys
import time
import uuid
from pathlib import Path

import httpx
import psycopg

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


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run Gatewise k6 mock benchmark.")
    parser.add_argument("--workers", type=int, default=1)
    parser.add_argument("--teams", type=int, default=1)
    parser.add_argument("--vus", type=int, default=10)
    parser.add_argument("--duration", default="60s")
    parser.add_argument("--runs", type=int, default=3)
    parser.add_argument("--rate-limit", type=int, default=100000)
    parser.add_argument("--usd-to-bdt", default="124.96")
    return parser.parse_args()


def main() -> None:
    args = _parse_args()
    settings = Settings(_env_file=BACKEND_DIR / ".env")
    test_db_url = normalize_database_url(
        assert_test_database_url(derive_test_database_url(settings.database_url))
    )
    admin_token = secrets.token_urlsafe(24)

    env = os.environ.copy()
    env["DATABASE_URL"] = test_db_url.replace("@localhost:", "@127.0.0.1:")
    env["REDIS_URL"] = settings.redis_url.replace("@localhost:", "@127.0.0.1:")
    env["ADMIN_TOKEN"] = admin_token
    env["USD_TO_BDT_RATE"] = args.usd_to_bdt
    env["RATE_LIMIT_PER_MINUTE"] = str(args.rate_limit)
    env["PYTHONPATH"] = f"{LOADTESTS_DIR}{os.pathsep}{BACKEND_DIR / 'src'}"

    if args.workers == 1:
        cmd = [
            sys.executable,
            "-c",
            (
                "import asyncio, sys, uvicorn; "
                "cfg = uvicorn.Config('app.main:app', host='0.0.0.0', port=8000, log_level='warning'); "
                "kw = {'loop_factory': asyncio.SelectorEventLoop} if sys.platform == 'win32' else {}; "
                "asyncio.run(uvicorn.Server(cfg).serve(), **kw)"
            ),
        ]
    else:
        cmd = [
            sys.executable,
            "-m",
            "uvicorn",
            "app.main:app",
            "--host",
            "0.0.0.0",
            "--port",
            "8000",
            "--workers",
            str(args.workers),
            "--log-level",
            "warning",
        ]

    proc = subprocess.Popen(
        cmd,
        cwd=BACKEND_DIR,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )

    team_ids: list[str] = []
    raw_keys: list[str] = []
    try:
        for _ in range(40):
            try:
                if httpx.get("http://127.0.0.1:8000/health", timeout=1).status_code == 200:
                    break
            except Exception:
                time.sleep(0.5)
        else:
            raise RuntimeError("uvicorn did not start in time")

        headers = {"Authorization": f"Bearer {admin_token}"}
        for idx in range(args.teams):
            team_resp = httpx.post(
                "http://127.0.0.1:8000/admin/teams",
                json={
                    "name": f"k6-bench-{idx}-{uuid.uuid4().hex[:6]}",
                    "budget_limit_bdt": "100000.000000",
                    "allowed_providers": ["mock"],
                    "allowed_models": ["mock-model"],
                },
                headers=headers,
                timeout=5,
            )
            if team_resp.status_code >= 400:
                raise RuntimeError(f"POST /admin/teams failed: {team_resp.status_code} {team_resp.text}")
            tid = team_resp.json()["id"]
            team_ids.append(tid)
            app_id = httpx.post(
                "http://127.0.0.1:8000/admin/apps",
                json={"team_id": tid, "name": f"k6-app-{idx}"},
                headers=headers,
                timeout=5,
            ).json()["id"]
            raw_key = httpx.post(
                "http://127.0.0.1:8000/admin/keys",
                json={"app_id": app_id},
                headers=headers,
                timeout=5,
            ).json()["api_key"]
            raw_keys.append(raw_key)

        for run_idx in range(1, args.runs + 1):
            print(
                f"=== {args.workers}-WORKER {args.teams}-TEAM(S) "
                f"VUs={args.vus} {args.duration} RUN {run_idx} ==="
            )
            k6_proc = subprocess.run(
                [
                    "docker",
                    "run",
                    "--rm",
                    "--add-host=host.docker.internal:host-gateway",
                    "-e",
                    "BASE_URL=http://host.docker.internal:8000",
                    "-e",
                    f"GATEWISE_API_KEYS={','.join(raw_keys)}",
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
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        if team_ids:
            sync_url = test_db_url.replace("postgresql+psycopg://", "postgresql://")
            with psycopg.connect(sync_url) as conn:
                for tid in team_ids:
                    conn.execute("DELETE FROM request_logs WHERE team_id = %s", (tid,))
                    conn.execute("DELETE FROM teams WHERE id = %s", (tid,))
                conn.commit()


if __name__ == "__main__":
    main()
