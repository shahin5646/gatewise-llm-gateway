"""Admin authentication dependency (ACC-11)."""

import hmac
from typing import Annotated

from fastapi import Depends, Request

from app.config import Settings
from app.errors import GatewayError


def get_app_settings(request: Request) -> Settings:
    """Read runtime settings attached to the FastAPI app state."""
    settings: Settings = request.app.state.settings
    return settings


def require_admin(
    request: Request,
    settings: Annotated[Settings, Depends(get_app_settings)],
) -> None:
    """Require a valid ADMIN_TOKEN bearer credential; reject app keys (ACC-11)."""
    if not settings.admin_token:
        raise GatewayError(status_code=401, code="invalid_key")

    auth_header = request.headers.get("Authorization", "")
    scheme, _, token = auth_header.partition(" ")
    if scheme.lower() != "bearer" or not token:
        raise GatewayError(status_code=401, code="invalid_key")

    if not hmac.compare_digest(token, settings.admin_token):
        raise GatewayError(status_code=401, code="invalid_key")
