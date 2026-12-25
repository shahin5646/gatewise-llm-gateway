"""Tests for rejecting cards, PINs, OTPs, passwords, images, files, and tools."""

import logging
import uuid
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from psycopg import sql
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app.config import (
    Settings,
    assert_test_database_url,
    derive_test_database_url,
    get_settings,
)
from app.db.models import Team
from app.errors import GatewayError
from app.main import create_app
from app.masking import contains_secret, reject_secrets

BACKEND_DIR = Path(__file__).resolve().parents[1]


def _ensure_test_db() -> str:
    test_url = assert_test_database_url(
        derive_test_database_url(get_settings().database_url)
    )
    parts = urlsplit(test_url)
    test_db_name = parts.path.lstrip("/")
    admin_url = urlunsplit(
        ("postgresql", parts.netloc, "/postgres", parts.query, parts.fragment)
    )
    with psycopg.connect(admin_url, autocommit=True) as conn:
        row = conn.execute(
            "SELECT 1 FROM pg_database WHERE datname = %s",
            (test_db_name,),
        ).fetchone()
        if row is None:
            conn.execute(
                sql.SQL("CREATE DATABASE {}").format(sql.Identifier(test_db_name))
            )
    cfg = Config(str(BACKEND_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(BACKEND_DIR / "migrations"))
    cfg.set_main_option("sqlalchemy.url", test_url)
    command.upgrade(cfg, "head")
    return test_url


def test_pii_04_card_numbers_and_labelled_secrets_detected() -> None:
    secret_samples = [
        "Card 4111 1111 1111 1111 was charged twice.",
        "Card 4111-1111-1111-1111",
        "Card 4111\u20111111\u20111111\u20111111",
        "Card 4111\u20131111\u20131111\u20131111",
        "Card 4111\u22121111\u22121111\u22121111",
        "কার্ড ৪১১১ ১১১১ ১১১১ ১১১১",
        "কার্ড ৪১১১\u2011১১১১\u2011১১১১\u2011১১১১",
        "কার্ড ৪১১১\u2013১১১১\u2013১১১১\u2013১১১১",
        "কার্ড ৪১১১\u2212১১১১\u2212১১১১\u2212১১১১",
        "My OTP is 000000, check why it fails.",
        "আমার পিন 0000, লগইন হচ্ছে না।",
        "password: mySecret99",
        "Amar otp holo 9876",
        "PIN is 4321",
    ]
    for sample in secret_samples:
        assert contains_secret(sample), f"missed secret: {sample}"
        msg = {"role": "user", "content": sample}
        with pytest.raises(GatewayError) as exc_info:
            reject_secrets([msg])
        assert exc_info.value.status_code == 400
        assert exc_info.value.code == "secret_detected"
        assert msg["content"] == sample


def test_pii_04_non_luhn_nids_and_benign_text_not_rejected() -> None:
    safe_samples = [
        "NID: 0000000000007",
        "NID: 1990\u20111234\u201156789",
        "জাতীয় পরিচয়পত্র ০০০০০০০০০০০০০০০০৮",
        "TrxID 1234\u20115678\u201190123",
        "Refund of ৳1500000000000 is pending.",
        "Amount 50000\u201360000 BDT.",
        "I forgot my password, how do I reset it?",
    ]
    for sample in safe_samples:
        assert not contains_secret(sample), f"false secret: {sample}"
        reject_secrets([{"role": "user", "content": sample}])


@pytest.mark.integration
def test_pii_04_09_chat_rejects_secrets_images_files_and_tools(
    caplog: pytest.LogCaptureFixture,
) -> None:
    test_url = _ensure_test_db()
    admin_token = "test-admin-secret-value"
    client = TestClient(
        create_app(
            Settings(
                database_url=test_url,
                admin_token=admin_token,
                usd_to_bdt_rate=Decimal("100"),
            )
        )
    )
    admin_headers = {"Authorization": f"Bearer {admin_token}"}
    team_name = f"reject-team-{uuid.uuid4().hex[:8]}"

    team_id = client.post(
        "/admin/teams",
        json={
            "name": team_name,
            "budget_limit_bdt": "1000",
            "allowed_providers": ["mock"],
            "allowed_models": ["mock-model"],
        },
        headers=admin_headers,
    ).json()["id"]
    app_id = client.post(
        "/admin/apps",
        json={"team_id": team_id, "name": "reject-app"},
        headers=admin_headers,
    ).json()["id"]
    raw_key = client.post(
        "/admin/keys", json={"app_id": app_id}, headers=admin_headers
    ).json()["api_key"]
    auth_headers = {"Authorization": f"Bearer {raw_key}"}

    secret_payloads = [
        ("Card 4111 1111 1111 1111 charged", "4111 1111 1111 1111"),
        ("My PIN is 0000", "0000"),
        ("OTP: 000000", "000000"),
        ("password: fakePass99", "fakePass99"),
    ]
    with caplog.at_level(logging.INFO):
        for text, marker in secret_payloads:
            resp = client.post(
                "/v1/chat/completions",
                json={"model": "auto", "messages": [{"role": "user", "content": text}]},
                headers=auth_headers,
            )
            assert resp.status_code == 400
            assert resp.json()["code"] == "secret_detected"
            assert marker not in resp.text
            assert marker not in caplog.text

        unsupported_payloads: list[dict[str, object]] = [
            {
                "model": "auto",
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "image_url",
                                "image_url": {"url": "https://x/a.png"},
                            }
                        ],
                    }
                ],
            },
            {
                "model": "auto",
                "messages": [
                    {
                        "role": "user",
                        "content": [{"type": "file", "file": {"file_id": "f1"}}],
                    }
                ],
            },
            {
                "model": "auto",
                "messages": [{"role": "user", "content": "hi"}],
                "tools": [{"type": "function", "function": {"name": "pay"}}],
            },
            {
                "model": "auto",
                "messages": [
                    {
                        "role": "assistant",
                        "content": "calling",
                        "tool_calls": [{"id": "t1"}],
                    }
                ],
            },
        ]
        for payload in unsupported_payloads:
            resp = client.post(
                "/v1/chat/completions", json=payload, headers=auth_headers
            )
            assert resp.status_code == 400
            assert resp.json()["code"] == "unsupported_content"

    engine = create_engine(test_url)
    try:
        with Session(engine) as session:
            team = session.scalar(select(Team).where(Team.id == uuid.UUID(team_id)))
            if team is not None:
                session.delete(team)
                session.commit()
    finally:
        engine.dispose()
