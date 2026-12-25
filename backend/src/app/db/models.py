"""Database models for teams, apps, and hashed revocable API keys."""

import uuid
from datetime import datetime
from decimal import Decimal

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    ForeignKey,
    Integer,
    Numeric,
    String,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class Team(Base):
    """Owning team for apps and keys (ACC-01)."""

    __tablename__ = "teams"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(String(120), unique=True, nullable=False)
    budget_limit_bdt: Mapped[Decimal] = mapped_column(Numeric(16, 6), nullable=False)
    # RTE-01: each team has an explicit allowed provider and model list.
    allowed_providers: Mapped[list[str]] = mapped_column(JSON, nullable=False)
    allowed_models: Mapped[list[str]] = mapped_column(JSON, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class App(Base):
    """Registered application belonging to one team (ACC-01)."""

    __tablename__ = "apps"
    __table_args__ = (UniqueConstraint("team_id", "name", name="uq_apps_team_name"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    team_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("teams.id", ondelete="CASCADE"), nullable=False
    )
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    # REP-03: exact allowed hostnames for links in replies (empty = none allowed).
    allowed_domains: Mapped[list[str]] = mapped_column(
        JSON, nullable=False, default=list
    )
    # REP-03: optional per-app approved figures allowlist for replies.
    enforce_approved_numbers: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False
    )
    approved_numbers: Mapped[list[str]] = mapped_column(
        JSON, nullable=False, default=list
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class ApiKey(Base):
    """Hashed, revocable API key tied to one app (ACC-01, ACC-02)."""

    __tablename__ = "api_keys"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    app_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("apps.id", ondelete="CASCADE"), nullable=False
    )
    key_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    revoked_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class BudgetPeriod(Base):
    """Per-team monthly budget ledger in Asia/Dhaka time (FAIL-04, LOG-06)."""

    __tablename__ = "budget_periods"
    __table_args__ = (
        UniqueConstraint("team_id", "period_key", name="uq_budget_periods_team_period"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    team_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("teams.id", ondelete="CASCADE"), nullable=False
    )
    period_key: Mapped[str] = mapped_column(String(7), nullable=False)
    spent_bdt: Mapped[Decimal] = mapped_column(
        Numeric(16, 6), nullable=False, server_default=text("0")
    )
    reserved_bdt: Mapped[Decimal] = mapped_column(
        Numeric(16, 6), nullable=False, server_default=text("0")
    )


class BudgetReservation(Base):
    """In-flight budget reservation for crash recovery (ACC-07)."""

    __tablename__ = "budget_reservations"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    team_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("teams.id", ondelete="CASCADE"), nullable=False
    )
    period_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("budget_periods.id", ondelete="CASCADE"), nullable=False
    )
    request_id: Mapped[str] = mapped_column(String(64), nullable=False)
    reserved_bdt: Mapped[Decimal] = mapped_column(Numeric(16, 6), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="reserved")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class RequestLog(Base):
    """Per-request audit and cost log without prompt/reply text (LOG-01..LOG-05)."""

    __tablename__ = "request_logs"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    request_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    team_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("teams.id", ondelete="SET NULL"), nullable=True
    )
    app_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("apps.id", ondelete="SET NULL"), nullable=True
    )
    model: Mapped[str | None] = mapped_column(String(120), nullable=True)
    prompt_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    completion_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    latency_ms: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    cost_bdt: Mapped[Decimal] = mapped_column(
        Numeric(16, 6), nullable=False, default=Decimal("0")
    )
    input_usd_per_1m: Mapped[Decimal | None] = mapped_column(
        Numeric(16, 6), nullable=True
    )
    output_usd_per_1m: Mapped[Decimal | None] = mapped_column(
        Numeric(16, 6), nullable=True
    )
    usd_to_bdt_rate: Mapped[Decimal | None] = mapped_column(
        Numeric(16, 6), nullable=True
    )
    cache_status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="miss"
    )
    injection_status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="clean", server_default="clean"
    )
    status_code: Mapped[int] = mapped_column(Integer, nullable=False)
    reject_reason: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class ProviderAttempt(Base):
    """Per-attempt provider outcome and token log (LOG-03)."""

    __tablename__ = "provider_attempts"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    request_log_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("request_logs.id", ondelete="CASCADE"), nullable=False
    )
    request_id: Mapped[str] = mapped_column(String(64), nullable=False)
    provider: Mapped[str] = mapped_column(String(64), nullable=False)
    model: Mapped[str] = mapped_column(String(120), nullable=False)
    attempt_number: Mapped[int] = mapped_column(Integer, nullable=False)
    outcome: Mapped[str] = mapped_column(String(32), nullable=False)
    status_code: Mapped[int | None] = mapped_column(Integer, nullable=True)
    prompt_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    completion_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class AuditLog(Base):
    """Audit trail for key, budget, and settings changes (LOG-10)."""

    __tablename__ = "audit_logs"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    action: Mapped[str] = mapped_column(String(64), nullable=False)
    target_type: Mapped[str] = mapped_column(String(32), nullable=False)
    target_id: Mapped[str] = mapped_column(String(64), nullable=False)
    detail: Mapped[dict[str, str]] = mapped_column(JSON, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class AlertEvent(Base):
    """Fired alert records, including once-per-month budget alerts (LOG-09)."""

    __tablename__ = "alert_events"
    __table_args__ = (
        UniqueConstraint("alert_type", "scope_key", name="uq_alert_events_type_scope"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    alert_type: Mapped[str] = mapped_column(String(64), nullable=False)
    scope_key: Mapped[str] = mapped_column(String(120), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
