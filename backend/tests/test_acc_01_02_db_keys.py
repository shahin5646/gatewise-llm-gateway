"""Tests for teams, apps, hashed revocable keys, and Alembic migrations."""

import logging
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from psycopg import sql
from sqlalchemy import create_engine, inspect, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.auth.keys import KEY_PREFIX, generate_api_key, hash_api_key
from app.config import (
    assert_test_database_url,
    derive_test_database_url,
    get_settings,
)
from app.db.models import ApiKey, App, Team

BACKEND_DIR = Path(__file__).resolve().parents[1]


def _alembic_config(test_db_url: str) -> Config:
    assert_test_database_url(test_db_url)
    cfg = Config(str(BACKEND_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(BACKEND_DIR / "migrations"))
    cfg.set_main_option("sqlalchemy.url", test_db_url)
    return cfg


def _ensure_test_database() -> str:
    """Create the *_test database if missing; refuse any non-*_test database."""
    test_url = assert_test_database_url(
        derive_test_database_url(get_settings().database_url)
    )
    parts = urlsplit(test_url)
    test_db_name = parts.path.lstrip("/")
    admin_url = urlunsplit(
        ("postgresql", parts.netloc, "/postgres", parts.query, parts.fragment)
    )

    try:
        with psycopg.connect(admin_url, autocommit=True) as conn:
            row = conn.execute(
                "SELECT 1 FROM pg_database WHERE datname = %s",
                (test_db_name,),
            ).fetchone()
            if row is None:
                conn.execute(
                    sql.SQL("CREATE DATABASE {}").format(sql.Identifier(test_db_name))
                )
    except Exception as exc:
        # Never expose database URL or password in test failure output.
        raise RuntimeError(
            f"Could not connect to PostgreSQL ({type(exc).__name__})"
        ) from None
    return test_url


def test_acc_02_generate_and_hash_api_key() -> None:
    raw_one, hash_one = generate_api_key()
    raw_two, hash_two = generate_api_key()

    assert raw_one.startswith(KEY_PREFIX)
    assert len(hash_one) == 64
    assert hash_one == hash_api_key(raw_one)
    assert hash_one != raw_one
    assert raw_one != raw_two
    assert hash_one != hash_two


def test_acc_02_non_test_database_refused() -> None:
    fake_url = "postgresql+psycopg://gateway:secretpass@localhost:5432/gateway"
    with pytest.raises(RuntimeError) as exc_info:
        assert_test_database_url(fake_url)

    message = str(exc_info.value)
    assert "non-_test" in message
    assert "secretpass" not in message
    assert "gateway:secretpass" not in message


@pytest.mark.integration
def test_acc_01_02_migration_up_and_down_on_empty_db() -> None:
    test_url = _ensure_test_database()
    cfg = _alembic_config(test_url)
    command.downgrade(cfg, "base")

    engine = create_engine(test_url)
    try:
        assert set(inspect(engine).get_table_names()) <= {"alembic_version"}

        command.upgrade(cfg, "head")
        inspector = inspect(engine)
        tables = set(inspector.get_table_names())
        assert {
            "teams",
            "apps",
            "api_keys",
            "budget_periods",
            "budget_reservations",
        } <= tables

        api_key_cols = {col["name"] for col in inspector.get_columns("api_keys")}
        assert {"id", "app_id", "key_hash", "created_at", "revoked_at"} <= api_key_cols

        app_uqs = {uq["name"] for uq in inspector.get_unique_constraints("apps")}
        assert "uq_apps_team_name" in app_uqs

        command.downgrade(cfg, "base")
        assert set(inspect(engine).get_table_names()) <= {"alembic_version"}

        command.upgrade(cfg, "head")
    finally:
        engine.dispose()


@pytest.mark.integration
def test_acc_01_02_app_uniqueness_and_key_revocation(
    caplog: pytest.LogCaptureFixture,
) -> None:
    test_url = _ensure_test_database()
    cfg = _alembic_config(test_url)
    command.upgrade(cfg, "head")

    engine = create_engine(test_url)
    raw_key, key_hash = generate_api_key()
    try:
        with caplog.at_level(logging.INFO):
            with Session(engine) as session:
                team_a = Team(
                    name="support-test",
                    budget_limit_bdt=Decimal("1000"),
                    allowed_providers=["mock"],
                    allowed_models=["mock-model"],
                )
                team_b = Team(
                    name="ops-test",
                    budget_limit_bdt=Decimal("1000"),
                    allowed_providers=["mock"],
                    allowed_models=["mock-model"],
                )
                session.add_all([team_a, team_b])
                session.flush()

                app_a = App(team_id=team_a.id, name="triage")
                app_b = App(team_id=team_b.id, name="triage")
                session.add_all([app_a, app_b])
                session.flush()

                api_key = ApiKey(app_id=app_a.id, key_hash=key_hash)
                session.add(api_key)
                session.commit()

                # Duplicate app name within the same team must fail.
                session.add(App(team_id=team_a.id, name="triage"))
                with pytest.raises(IntegrityError):
                    session.commit()
                session.rollback()

                stored = session.scalar(
                    select(ApiKey).where(ApiKey.key_hash == hash_api_key(raw_key))
                )
                assert stored is not None
                assert stored.key_hash != raw_key
                assert stored.revoked_at is None

                stored.revoked_at = datetime.now(UTC)
                session.commit()
                session.refresh(stored)
                assert stored.revoked_at is not None

                # Clean up test rows in the *_test database.
                session.delete(team_a)
                session.delete(team_b)
                session.commit()
    finally:
        engine.dispose()

    assert raw_key not in caplog.text
