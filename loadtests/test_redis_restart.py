"""Verify shared Redis pool returns 503 check_unavailable on stop and recovers."""

import os
import secrets
import socket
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


def main() -> None:
    settings = Settings(_env_file=BACKEND_DIR / ".env")
    test_db_url = normalize_database_url(
        assert_test_database_url(derive_test_database_url(settings.database_url))
    )
    admin_token = secrets.token_urlsafe(24)

    env = os.environ.copy()
    env["DATABASE_URL"] = test_db_url.replace("@localhost:", "@127.0.0.1:")
    env["REDIS_URL"] = settings.redis_url.replace("@localhost:", "@127.0.0.1:")
    env["ADMIN_TOKEN"] = admin_token
    env["USD_TO_BDT_RATE"] = "124.96"
    env["RATE_LIMIT_PER_MINUTE"] = "60"
    env["PYTHONPATH"] = f"{LOADTESTS_DIR}{os.pathsep}{BACKEND_DIR / 'src'}"

    proc = subprocess.Popen(
        [
            sys.executable,
            "-c",
            (
                "import asyncio, sys, uvicorn; "
                "cfg = uvicorn.Config('app.main:app', host='127.0.0.1', port=8000, log_level='warning'); "
                "kw = {'loop_factory': asyncio.SelectorEventLoop} if sys.platform == 'win32' else {}; "
                "asyncio.run(uvicorn.Server(cfg).serve(), **kw)"
            ),
        ],
        cwd=BACKEND_DIR,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )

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

        admin_headers = {"Authorization": f"Bearer {admin_token}"}
        team_id = httpx.post(
            "http://127.0.0.1:8000/admin/teams",
            json={
                "name": f"redis-restart-{uuid.uuid4().hex[:8]}",
                "budget_limit_bdt": "100.000000",
                "allowed_providers": ["mock"],
                "allowed_models": ["mock-model"],
            },
            headers=admin_headers,
            timeout=5,
        ).json()["id"]
        app_id = httpx.post(
            "http://127.0.0.1:8000/admin/apps",
            json={"team_id": team_id, "name": "redis-app"},
            headers=admin_headers,
            timeout=5,
        ).json()["id"]
        api_key = httpx.post(
            "http://127.0.0.1:8000/admin/keys",
            json={"app_id": app_id},
            headers=admin_headers,
            timeout=5,
        ).json()["api_key"]

        def call_chat() -> httpx.Response:
            return httpx.post(
                "http://127.0.0.1:8000/v1/chat/completions",
                json={
                    "model": "auto",
                    "messages": [{"role": "user", "content": "Hello"}],
                    "max_tokens": 32,
                },
                headers={
                    "Authorization": f"Bearer {api_key}",
                    "X-Request-ID": str(uuid.uuid4()),
                },
                timeout=10,
            )

        r1 = call_chat()
        print(f"1. Before stop: status={r1.status_code}")
        assert r1.status_code == 200, r1.text

        subprocess.run(["docker", "compose", "stop", "redis"], cwd=REPO_ROOT, check=True)
        r2 = call_chat()
        print(f"2. While stopped: status={r2.status_code}, code={r2.json().get('code')}")
        assert r2.status_code == 503, r2.text
        assert r2.json()["code"] == "check_unavailable", r2.json()

        subprocess.run(["docker", "compose", "start", "redis"], cwd=REPO_ROOT, check=True)
        for _ in range(30):
            try:
                with socket.create_connection(("127.0.0.1", 6379), timeout=1):
                    break
            except OSError:
                time.sleep(0.5)
        else:
            raise RuntimeError("Redis TCP port did not open in time")
        time.sleep(1.5)

        r3 = call_chat()
        print(f"3. After restart (same uvicorn PID {proc.pid}): status={r3.status_code}")
        assert r3.status_code == 200, r3.text
        print("PASS: Redis stop -> 503 check_unavailable -> restart recovery")
    finally:
        subprocess.run(["docker", "compose", "start", "redis"], cwd=REPO_ROOT, check=False)
        proc.terminate()
        try:
            proc.wait(timeout=5)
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
