"""Verify 50-request parallel budget race against 4 live uvicorn workers (test DB)."""

import asyncio
import os
import secrets
import subprocess
import sys
import time
import uuid
from decimal import Decimal
from pathlib import Path

import httpx
import psycopg

LOADTESTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = LOADTESTS_DIR.parent
BACKEND_DIR = REPO_ROOT / "backend"
sys.path.insert(0, str(BACKEND_DIR / "src"))

from app.budget import compute_cost_bdt, estimate_input_tokens  # noqa: E402
from app.config import (  # noqa: E402
    Settings,
    assert_test_database_url,
    derive_test_database_url,
    normalize_database_url,
)


def main() -> None:
    settings = Settings(_env_file=BACKEND_DIR / ".env")
    test_db_url = normalize_database_url(
        assert_test_database_url(derive_test_database_url(settings.database_url))
    )
    admin_token = secrets.token_urlsafe(24)

    fake_rate = Decimal("100.00")
    est_input = estimate_input_tokens([{"role": "user", "content": "hi"}])
    estimate_per_req = compute_cost_bdt(est_input, 100, fake_rate)
    budget_limit = estimate_per_req * 5

    env = os.environ.copy()
    env["DATABASE_URL"] = test_db_url.replace("@localhost:", "@127.0.0.1:")
    env["REDIS_URL"] = settings.redis_url.replace("@localhost:", "@127.0.0.1:")
    env["ADMIN_TOKEN"] = admin_token
    env["USD_TO_BDT_RATE"] = str(fake_rate)
    env["MAX_OUTPUT_TOKENS"] = "100"
    env["RATE_LIMIT_PER_MINUTE"] = "200"
    env["PYTHONPATH"] = f"{LOADTESTS_DIR}{os.pathsep}{BACKEND_DIR / 'src'}"

    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "app.main:app",
            "--host",
            "127.0.0.1",
            "--port",
            "8000",
            "--workers",
            "4",
            "--log-level",
            "warning",
        ],
        cwd=BACKEND_DIR,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )

    team_id: str | None = None
    try:
        for _ in range(40):
            try:
                if httpx.get("http://127.0.0.1:8000/health", timeout=1).status_code == 200:
                    break
            except Exception:
                time.sleep(0.5)
        else:
            raise RuntimeError("4-worker uvicorn did not start in time")

        admin_headers = {"Authorization": f"Bearer {admin_token}"}
        team_id = httpx.post(
            "http://127.0.0.1:8000/admin/teams",
            json={
                "name": f"race-4w-{uuid.uuid4().hex[:8]}",
                "budget_limit_bdt": str(budget_limit),
                "allowed_providers": ["mock"],
                "allowed_models": ["mock-model"],
            },
            headers=admin_headers,
            timeout=5,
        ).json()["id"]
        app_id = httpx.post(
            "http://127.0.0.1:8000/admin/apps",
            json={"team_id": team_id, "name": "race-4w-app"},
            headers=admin_headers,
            timeout=5,
        ).json()["id"]
        raw_key = httpx.post(
            "http://127.0.0.1:8000/admin/keys",
            json={"app_id": app_id},
            headers=admin_headers,
            timeout=5,
        ).json()["api_key"]

        async def send_50() -> list[int]:
            limits = httpx.Limits(max_connections=100, max_keepalive_connections=100)
            async with httpx.AsyncClient(
                base_url="http://127.0.0.1:8000", timeout=30, limits=limits
            ) as client:
                tasks = [
                    client.post(
                        "/v1/chat/completions",
                        json={
                            "model": "auto",
                            "messages": [{"role": "user", "content": "hi"}],
                            "max_tokens": 100,
                        },
                        headers={
                            "Authorization": f"Bearer {raw_key}",
                            "X-Request-ID": str(uuid.uuid4()),
                        },
                    )
                    for _ in range(50)
                ]
                resps = await asyncio.gather(*tasks)
                return [r.status_code for r in resps]

        loop_kwargs = (
            {"loop_factory": asyncio.SelectorEventLoop} if sys.platform == "win32" else {}
        )
        statuses = asyncio.run(send_50(), **loop_kwargs)
        count_200 = statuses.count(200)
        count_402 = statuses.count(402)
        print(
            f"4-worker 50-request parallel result: 200={count_200}, "
            f"402={count_402}, other={50 - count_200 - count_402}"
        )
        assert count_200 >= 1
        assert count_402 > 0
        assert count_200 + count_402 == 50

        sync_url = test_db_url.replace("postgresql+psycopg://", "postgresql://")
        with psycopg.connect(sync_url) as conn:
            row = conn.execute(
                "SELECT spent_bdt, reserved_bdt FROM budget_periods WHERE team_id = %s",
                (team_id,),
            ).fetchone()
            assert row is not None
            spent_bdt, reserved_bdt = row
            print(
                f"DB budget_periods: spent_bdt={spent_bdt}, "
                f"reserved_bdt={reserved_bdt}, limit={budget_limit}"
            )
            assert reserved_bdt == Decimal("0")
            assert spent_bdt <= budget_limit
        print("PASS: 4-worker live 50-request budget race never exceeded limit")
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        if team_id is not None:
            sync_url = test_db_url.replace("postgresql+psycopg://", "postgresql://")
            with psycopg.connect(sync_url) as conn:
                conn.execute("DELETE FROM request_logs WHERE team_id = %s", (team_id,))
                conn.execute("DELETE FROM teams WHERE id = %s", (team_id,))
                conn.commit()


if __name__ == "__main__":
    main()
