"""Secure API key generation, hashing, and lookup (ACC-01, ACC-02)."""

import hashlib
import secrets
from typing import NamedTuple

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import ApiKey, App, Team
from app.errors import GatewayError

KEY_PREFIX = "gw_"


class AuthenticatedApp(NamedTuple):
    """Resolved team, app, and active key for an authenticated request."""

    team: Team
    app: App
    api_key: ApiKey


def hash_api_key(raw_key: str) -> str:
    """Return the SHA-256 hex digest of an API key (ACC-02)."""
    return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()


def generate_api_key() -> tuple[str, str]:
    """Generate a random API key and its SHA-256 hash without logging either."""
    raw_key = f"{KEY_PREFIX}{secrets.token_urlsafe(32)}"
    return raw_key, hash_api_key(raw_key)


async def authenticate_app_key(
    auth_header: str,
    session: AsyncSession,
) -> AuthenticatedApp:
    """Validate Bearer app key against hashed, non-revoked DB keys (ACC-01, ACC-02)."""
    scheme, _, raw_key = auth_header.partition(" ")
    if scheme.lower() != "bearer" or not raw_key:
        raise GatewayError(status_code=401, code="invalid_key")

    key_hash = hash_api_key(raw_key)
    stmt = (
        select(Team, App, ApiKey)
        .join(App, App.team_id == Team.id)
        .join(ApiKey, ApiKey.app_id == App.id)
        .where(ApiKey.key_hash == key_hash)
    )
    row = (await session.execute(stmt)).first()
    if row is None:
        raise GatewayError(status_code=401, code="invalid_key")

    team, app_record, api_key = row
    if api_key.revoked_at is not None:
        raise GatewayError(status_code=401, code="invalid_key")

    return AuthenticatedApp(team=team, app=app_record, api_key=api_key)
