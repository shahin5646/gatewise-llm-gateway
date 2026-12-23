"""Application settings loaded from the environment."""

from decimal import Decimal
from functools import lru_cache
from urllib.parse import urlsplit, urlunsplit

from pydantic import ValidationInfo, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Runtime configuration for the gateway."""

    app_name: str = "Gatewise"
    database_url: str = ""
    admin_token: str = ""
    # ACC-03: provider keys come from environment variables, never hardcoded.
    openai_api_key: str = ""
    anthropic_api_key: str = ""
    gemini_api_key: str = ""
    local_model_url: str = ""
    # ACC-06, ACC-08: configurable limits and Redis store.
    redis_url: str = "redis://localhost:6379/0"
    max_request_bytes: int = 65536
    max_output_tokens: int = 1024
    rate_limit_per_minute: int = 60
    # RTE-04: configurable timeout and retry cap.
    provider_timeout_seconds: float = 30.0
    max_retries: int = 1
    # LOG-07: retain logs for at least 31 days (default 90).
    log_retention_days: int = 90
    # LOG-05: USD_TO_BDT_RATE comes from environment with no default.
    usd_to_bdt_rate: Decimal | None = None

    @field_validator(
        "max_request_bytes",
        "max_output_tokens",
        "rate_limit_per_minute",
        "max_retries",
        "log_retention_days",
        mode="before",
    )
    @classmethod
    def _default_empty_int(cls, value: object, info: ValidationInfo) -> object:
        if value == "" or value is None:
            defaults = {
                "max_request_bytes": 65536,
                "max_output_tokens": 1024,
                "rate_limit_per_minute": 60,
                "max_retries": 1,
                "log_retention_days": 90,
            }
            return defaults[str(info.field_name)]
        return value

    @field_validator("log_retention_days")
    @classmethod
    def _validate_log_retention_days(cls, value: int) -> int:
        if value < 31:
            raise ValueError("LOG_RETENTION_DAYS must be at least 31")
        return value

    @field_validator("provider_timeout_seconds", mode="before")
    @classmethod
    def _default_empty_timeout(cls, value: object) -> object:
        if value == "" or value is None:
            return 30.0
        return value

    @field_validator("redis_url", mode="before")
    @classmethod
    def _default_empty_redis_url(cls, value: object) -> object:
        if value == "" or value is None:
            return "redis://localhost:6379/0"
        return value

    @field_validator("usd_to_bdt_rate", mode="before")
    @classmethod
    def _empty_rate_to_none(cls, value: object) -> object:
        if value == "":
            return None
        return value

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )


def normalize_database_url(raw_url: str) -> str:
    """Normalize a PostgreSQL URL to use the psycopg driver without exposing it."""
    if not raw_url:
        raise RuntimeError("DATABASE_URL is not configured")
    if raw_url.startswith("postgresql://"):
        return "postgresql+psycopg://" + raw_url.removeprefix("postgresql://")
    return raw_url


def derive_test_database_url(raw_url: str) -> str:
    """Derive a *_test database URL and refuse non-test database names."""
    normalized = normalize_database_url(raw_url)
    parts = urlsplit(normalized)
    db_name = parts.path.lstrip("/")
    if not db_name:
        raise RuntimeError("DATABASE_URL has no database name")
    test_db_name = db_name if db_name.endswith("_test") else f"{db_name}_test"
    return urlunsplit(
        (parts.scheme, parts.netloc, f"/{test_db_name}", parts.query, parts.fragment)
    )


def assert_test_database_url(url: str) -> str:
    """Refuse to run test migrations or deletes against any non-*_test database."""
    parts = urlsplit(url)
    db_name = parts.path.lstrip("/")
    if not db_name.endswith("_test"):
        raise RuntimeError("Refusing to run test operations on non-_test database")
    return url


@lru_cache
def get_settings() -> Settings:
    """Return cached application settings."""
    return Settings()
