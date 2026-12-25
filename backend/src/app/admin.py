"""Admin-only endpoints for teams, apps, and API keys (ACC-01, ACC-02, ACC-11)."""

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Annotated

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.alerts import AlertItem, evaluate_alerts
from app.auth.admin import require_admin
from app.auth.keys import generate_api_key
from app.budget import (
    release_abandoned_reservations,
    validate_abandoned_max_age_minutes,
)
from app.cache import clear_cache, get_qdrant_client
from app.config import Settings
from app.db.models import ApiKey, App, AuditLog, Team
from app.db.session import get_db_session
from app.errors import GatewayError
from app.providers.adapter import validate_allowed_models, validate_allowed_providers

admin_router = APIRouter(
    prefix="/admin",
    dependencies=[Depends(require_admin)],
)


class CreateTeamRequest(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    budget_limit_bdt: Decimal = Field(gt=Decimal("0"))
    allowed_providers: list[str]
    allowed_models: list[str]


class TeamResponse(BaseModel):
    id: uuid.UUID
    name: str
    budget_limit_bdt: Decimal
    allowed_providers: list[str]
    allowed_models: list[str]
    created_at: datetime


class CreateAppRequest(BaseModel):
    team_id: uuid.UUID
    name: str = Field(min_length=1, max_length=120)
    allowed_domains: list[str] = Field(default_factory=list)
    enforce_approved_numbers: bool = False
    approved_numbers: list[str] = Field(default_factory=list)


class AppResponse(BaseModel):
    id: uuid.UUID
    team_id: uuid.UUID
    name: str
    allowed_domains: list[str]
    enforce_approved_numbers: bool
    approved_numbers: list[str]
    created_at: datetime


class CreateKeyRequest(BaseModel):
    app_id: uuid.UUID


class ApiKeyCreatedResponse(BaseModel):
    id: uuid.UUID
    app_id: uuid.UUID
    api_key: str
    created_at: datetime


class ApiKeyRevokedResponse(BaseModel):
    id: uuid.UUID
    revoked_at: datetime


class ReleaseAbandonedResponse(BaseModel):
    released: int


class ClearCacheResponse(BaseModel):
    cleared: bool = True
    scope: str


class UpdateTeamBudgetRequest(BaseModel):
    budget_limit_bdt: Decimal = Field(gt=Decimal("0"))


DbSession = Annotated[AsyncSession, Depends(get_db_session)]


@admin_router.post("/teams", response_model=TeamResponse, status_code=201)
async def create_team(
    payload: CreateTeamRequest,
    session: DbSession,
) -> TeamResponse:
    """Create a new team."""
    allowed_providers = validate_allowed_providers(payload.allowed_providers)
    allowed_models = validate_allowed_models(payload.allowed_models)
    team = Team(
        name=payload.name,
        budget_limit_bdt=payload.budget_limit_bdt,
        allowed_providers=allowed_providers,
        allowed_models=allowed_models,
    )
    session.add(team)
    try:
        await session.flush()
        session.add(
            AuditLog(
                action="team_created",
                target_type="team",
                target_id=str(team.id),
                detail={"budget_limit_bdt": str(payload.budget_limit_bdt)},
            )
        )
        await session.commit()
    except IntegrityError:
        await session.rollback()
        raise GatewayError(status_code=400, code="invalid_request") from None
    await session.refresh(team)
    return TeamResponse(
        id=team.id,
        name=team.name,
        budget_limit_bdt=team.budget_limit_bdt,
        allowed_providers=team.allowed_providers,
        allowed_models=team.allowed_models,
        created_at=team.created_at,
    )


@admin_router.patch("/teams/{team_id}/budget", response_model=TeamResponse)
async def update_team_budget(
    team_id: uuid.UUID,
    payload: UpdateTeamBudgetRequest,
    session: DbSession,
) -> TeamResponse:
    """Update a team's monthly BDT budget and record an audit log (LOG-10)."""
    team = await session.get(Team, team_id)
    if team is None:
        raise GatewayError(status_code=404, code="not_found")
    old_budget = str(team.budget_limit_bdt)
    team.budget_limit_bdt = payload.budget_limit_bdt
    session.add(
        AuditLog(
            action="team_budget_updated",
            target_type="team",
            target_id=str(team.id),
            detail={
                "old_budget_bdt": old_budget,
                "new_budget_bdt": str(payload.budget_limit_bdt),
            },
        )
    )
    await session.commit()
    await session.refresh(team)
    return TeamResponse(
        id=team.id,
        name=team.name,
        budget_limit_bdt=team.budget_limit_bdt,
        allowed_providers=team.allowed_providers,
        allowed_models=team.allowed_models,
        created_at=team.created_at,
    )


def _validate_allowed_domains(domains: list[str]) -> list[str]:
    """Normalize and validate exact hostnames for per-app link allowlists."""
    cleaned: list[str] = []
    for raw in domains:
        host = raw.strip().rstrip(".").lower()
        if (
            not host
            or "://" in host
            or "/" in host
            or "@" in host
            or ":" in host
            or any(ch.isspace() for ch in host)
            or "." not in host
        ):
            raise GatewayError(status_code=400, code="invalid_request")
        try:
            ascii_host = host.encode("idna").decode("ascii").lower()
        except UnicodeError:
            raise GatewayError(status_code=400, code="invalid_request") from None
        if ascii_host not in cleaned:
            cleaned.append(ascii_host)
    return cleaned


@admin_router.post("/apps", response_model=AppResponse, status_code=201)
async def create_app_record(
    payload: CreateAppRequest,
    session: DbSession,
) -> AppResponse:
    """Create an app under an existing team."""
    team = await session.get(Team, payload.team_id)
    if team is None:
        raise GatewayError(status_code=404, code="not_found")

    allowed_domains = _validate_allowed_domains(payload.allowed_domains)
    approved_numbers = [
        str(n).strip() for n in payload.approved_numbers if str(n).strip()
    ]
    app_record = App(
        team_id=payload.team_id,
        name=payload.name,
        allowed_domains=allowed_domains,
        enforce_approved_numbers=payload.enforce_approved_numbers,
        approved_numbers=approved_numbers,
    )
    session.add(app_record)
    try:
        await session.commit()
    except IntegrityError:
        await session.rollback()
        raise GatewayError(status_code=400, code="invalid_request") from None
    await session.refresh(app_record)
    return AppResponse(
        id=app_record.id,
        team_id=app_record.team_id,
        name=app_record.name,
        allowed_domains=list(app_record.allowed_domains or []),
        enforce_approved_numbers=bool(app_record.enforce_approved_numbers),
        approved_numbers=list(app_record.approved_numbers or []),
        created_at=app_record.created_at,
    )


@admin_router.post("/keys", response_model=ApiKeyCreatedResponse, status_code=201)
async def create_api_key(
    payload: CreateKeyRequest,
    session: DbSession,
) -> ApiKeyCreatedResponse:
    """Issue a new hashed API key; returns the raw key once without logging it."""
    app_record = await session.get(App, payload.app_id)
    if app_record is None:
        raise GatewayError(status_code=404, code="not_found")

    raw_key, key_hash = generate_api_key()
    api_key = ApiKey(app_id=payload.app_id, key_hash=key_hash)
    session.add(api_key)
    await session.flush()
    session.add(
        AuditLog(
            action="key_created",
            target_type="api_key",
            target_id=str(api_key.id),
            detail={"app_id": str(payload.app_id)},
        )
    )
    await session.commit()
    await session.refresh(api_key)
    return ApiKeyCreatedResponse(
        id=api_key.id,
        app_id=api_key.app_id,
        api_key=raw_key,
        created_at=api_key.created_at,
    )


@admin_router.post("/keys/{key_id}/revoke", response_model=ApiKeyRevokedResponse)
async def revoke_api_key(
    key_id: uuid.UUID,
    session: DbSession,
) -> ApiKeyRevokedResponse:
    """Revoke an API key by setting revoked_at."""
    api_key = await session.get(ApiKey, key_id)
    if api_key is None:
        raise GatewayError(status_code=404, code="not_found")

    revoked_at = api_key.revoked_at
    if revoked_at is None:
        revoked_at = datetime.now(UTC)
        api_key.revoked_at = revoked_at
        session.add(
            AuditLog(
                action="key_revoked",
                target_type="api_key",
                target_id=str(api_key.id),
                detail={"app_id": str(api_key.app_id)},
            )
        )
        await session.commit()
        await session.refresh(api_key)
    return ApiKeyRevokedResponse(id=api_key.id, revoked_at=revoked_at)


@admin_router.post(
    "/budgets/release-abandoned", response_model=ReleaseAbandonedResponse
)
async def release_abandoned(
    request: Request,
    session: DbSession,
    max_age_minutes: int = 10,
) -> ReleaseAbandonedResponse:
    """Release stale in-flight budget reservations older than max_age_minutes."""
    settings: Settings = request.app.state.settings
    valid_minutes = validate_abandoned_max_age_minutes(max_age_minutes, settings)
    cutoff = datetime.now(UTC) - timedelta(minutes=valid_minutes)
    released = await release_abandoned_reservations(session, cutoff)
    return ReleaseAbandonedResponse(released=released)


@admin_router.post("/cache/clear", response_model=ClearCacheResponse)
async def clear_semantic_cache(
    request: Request,
    team_id: uuid.UUID | None = None,
    app_id: uuid.UUID | None = None,
) -> ClearCacheResponse:
    """Clear semantic cache entries globally or scoped to a team/app (CAC-08)."""
    settings: Settings = request.app.state.settings
    qdrant_client = get_qdrant_client(settings)
    try:
        await clear_cache(qdrant_client, team_id=team_id, app_id=app_id)
    finally:
        await qdrant_client.close()
    scope = "app" if app_id is not None else ("team" if team_id is not None else "all")
    return ClearCacheResponse(cleared=True, scope=scope)


@admin_router.get("/alerts", response_model=list[AlertItem])
async def get_alerts(
    request: Request,
    session: DbSession,
) -> list[AlertItem]:
    """Evaluate and return active operational alerts (LOG-09)."""
    settings: Settings = request.app.state.settings
    return await evaluate_alerts(session, settings)
