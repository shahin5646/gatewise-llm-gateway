"""Tests for health check, versioned prefix, request IDs, and safe errors."""

import logging
import socket
import threading
import time
import uuid

import httpx
import pytest
import uvicorn
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import BaseModel

from app.main import create_app


class _SamplePayload(BaseModel):
    count: int


def _make_test_app() -> FastAPI:
    """Create the app with test-only routes for validation and crash checks."""
    test_app = create_app()

    @test_app.post("/v1/_test/validate")
    async def _validate(payload: _SamplePayload) -> dict[str, int]:
        return {"count": payload.count}

    @test_app.get("/v1/_test/crash")
    async def _crash() -> None:
        raise RuntimeError("leaked-input-01300000001")

    return test_app


def test_fail_06_health_returns_ok() -> None:
    client = TestClient(create_app())
    response = client.get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
    uuid.UUID(response.headers["X-Request-ID"])


def test_acc_05_valid_uuid_request_id_is_preserved() -> None:
    client = TestClient(create_app())
    incoming_id = "11111111-2222-4333-8444-555555555555"
    response = client.get("/health", headers={"X-Request-ID": incoming_id})

    assert response.status_code == 200
    assert response.headers["X-Request-ID"] == incoming_id


def test_fail_03_invalid_request_id_is_replaced() -> None:
    client = TestClient(create_app())
    bad_header = "01300000001-not-a-uuid"
    response = client.get("/v1/unknown", headers={"X-Request-ID": bad_header})

    assert response.status_code == 404
    body = response.json()
    assert body["code"] == "not_found"
    assert body["request_id"] != bad_header
    uuid.UUID(body["request_id"])
    assert response.headers["X-Request-ID"] == body["request_id"]


def test_acc_05_unknown_route_returns_not_found() -> None:
    client = TestClient(create_app())
    response = client.get("/v1/does-not-exist")

    assert response.status_code == 404
    body = response.json()
    assert set(body) == {"code", "request_id"}
    assert body["code"] == "not_found"
    assert response.headers["X-Request-ID"] == body["request_id"]


def test_acc_05_method_not_allowed_returns_safe_error() -> None:
    client = TestClient(create_app())
    response = client.post("/health")

    assert response.status_code == 405
    body = response.json()
    assert set(body) == {"code", "request_id"}
    assert body["code"] == "method_not_allowed"
    assert response.headers["X-Request-ID"] == body["request_id"]


def test_fail_03_validation_error_does_not_echo_input() -> None:
    client = TestClient(_make_test_app())
    sensitive_input = "not-an-int-01300000001"
    response = client.post("/v1/_test/validate", json={"count": sensitive_input})

    assert response.status_code == 400
    body = response.json()
    assert set(body) == {"code", "request_id"}
    assert body["code"] == "invalid_request"
    assert response.headers["X-Request-ID"] == body["request_id"]
    assert sensitive_input not in response.text


def test_pii_07_unhandled_error_hides_message_in_response_and_logs(
    caplog: pytest.LogCaptureFixture,
) -> None:
    client = TestClient(_make_test_app(), raise_server_exceptions=False)
    with caplog.at_level(logging.INFO):
        response = client.get("/v1/_test/crash")

    assert response.status_code == 500
    body = response.json()
    assert set(body) == {"code", "request_id"}
    assert body["code"] == "internal_error"
    assert response.headers["X-Request-ID"] == body["request_id"]
    assert "leaked-input-01300000001" not in response.text
    assert "RuntimeError" not in response.text

    log_output = caplog.text
    assert body["request_id"] in log_output
    assert "RuntimeError" in log_output
    assert "leaked-input-01300000001" not in log_output
    assert "Traceback" not in log_output


def test_pii_07_unhandled_error_under_uvicorn_returns_500_without_leaking(
    caplog: pytest.LogCaptureFixture,
) -> None:
    test_app = _make_test_app()
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]

    config = uvicorn.Config(test_app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        for _ in range(50):
            if server.started:
                break
            time.sleep(0.05)
        assert server.started
        with caplog.at_level(logging.INFO):
            response = httpx.get(f"http://127.0.0.1:{port}/v1/_test/crash", timeout=2.0)
    finally:
        server.should_exit = True
        thread.join(timeout=3.0)

    assert response.status_code == 500
    body = response.json()
    assert set(body) == {"code", "request_id"}
    assert body["code"] == "internal_error"
    assert response.headers["X-Request-ID"] == body["request_id"]
    assert "leaked-input-01300000001" not in caplog.text
    assert "Traceback" not in caplog.text


def test_pii_07_escaping_exception_does_not_propagate_out_of_app(
    caplog: pytest.LogCaptureFixture,
) -> None:
    test_app = create_app()

    @test_app.middleware("http")
    async def _broken_inner_middleware(request, call_next):  # type: ignore[no-untyped-def]
        raise RuntimeError("SECRET-MARKER-01300000001")

    client = TestClient(test_app, raise_server_exceptions=True)
    with caplog.at_level(logging.INFO):
        response = client.get("/health")

    assert response.status_code == 500
    body = response.json()
    assert set(body) == {"code", "request_id"}
    assert body["code"] == "internal_error"
    assert response.headers["X-Request-ID"] == body["request_id"]
    assert "SECRET-MARKER" not in response.text
    assert body["request_id"] in caplog.text
    assert "RuntimeError" in caplog.text
    assert "SECRET-MARKER" not in caplog.text
    assert "Traceback" not in caplog.text


def test_pii_07_access_log_strips_query_string(
    caplog: pytest.LogCaptureFixture,
) -> None:
    create_app()
    access_logger = logging.getLogger("uvicorn.access")
    with caplog.at_level(logging.INFO, logger="uvicorn.access"):
        access_logger.info(
            '%s - "%s %s HTTP/%s" %d',
            "127.0.0.1:12345",
            "GET",
            "/health?x=SECRET-MARKER-01300000001",
            "1.1",
            200,
        )

    assert "GET" in caplog.text
    assert "/health" in caplog.text
    assert "200" in caplog.text
    assert "SECRET-MARKER" not in caplog.text
