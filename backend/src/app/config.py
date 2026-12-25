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
    openai_base_url: str = "https://api.openai.com/v1"
    openai_input_token_overhead: int = 0
    groq_api_key: str = ""
    groq_base_url: str = "https://api.groq.com/openai/v1"
    groq_max_output_tokens: int = 500
    groq_input_token_overhead: int = 200
    # Price per 1M tokens; see https://console.groq.com/docs/model/openai/gpt-oss-20b.
    groq_input_usd_per_1m: Decimal = Decimal("0.17")
    groq_output_usd_per_1m: Decimal = Decimal("0.36")
    anthropic_api_key: str = ""
    gemini_api_key: str = ""
    local_model_url: str = ""
    # ACC-06, ACC-08: configurable limits and Redis store.
    redis_url: str = "redis://localhost:6379/0"
    # RTE-05, RTE-08: cheap/strong routing models.
    cheap_model: str = "mock-model"
    strong_model: str = "mock-strong"
    # CAC-01..07, PII-08: Qdrant semantic cache store.
    qdrant_url: str = "http://localhost:6333"
    qdrant_api_key: str = ""
    cache_similarity_threshold: float = 0.95
    cache_ttl_seconds: int = 86400
    max_request_bytes: int = 65536
    max_output_tokens: int = 1024
    rate_limit_per_minute: int = 60
    # RTE-04, RTE-07: configurable timeout, retry cap, and circuit breaker.
    provider_timeout_seconds: float = 30.0
    provider_total_timeout_seconds: float = 45.0
    max_retries: int = 1
    circuit_breaker_failure_threshold: int = 3
    circuit_breaker_cooldown_seconds: int = 30
    # LOG-07: retain logs for at least 31 days (default 90).
    log_retention_days: int = 90
    # LOG-09: configurable alert thresholds.
    budget_alert_percent: int = 80
    error_rate_alert_percent: int = 5
    provider_failure_alert_count: int = 5
    # LOG-05: USD_TO_BDT_RATE comes from environment with no default.
    usd_to_bdt_rate: Decimal | None = None

    @field_validator(
        "max_request_bytes",
        "max_output_tokens",
        "groq_max_output_tokens",
        "groq_input_token_overhead",
        "openai_input_token_overhead",
        "rate_limit_per_minute",
        "max_retries",
        "circuit_breaker_failure_threshold",
        "circuit_breaker_cooldown_seconds",
        "log_retention_days",
        "cache_ttl_seconds",
        "budget_alert_percent",
        "error_rate_alert_percent",
        "provider_failure_alert_count",
        mode="before",
    )
    @classmethod
    def _default_empty_int(cls, value: object, info: ValidationInfo) -> object:
        if value == "" or value is None:
            defaults = {
                "max_request_bytes": 65536,
                "max_output_tokens": 1024,
                "groq_max_output_tokens": 500,
                "groq_input_token_overhead": 200,
                "openai_input_token_overhead": 0,
                "rate_limit_per_minute": 60,
                "max_retries": 1,
                "circuit_breaker_failure_threshold": 3,
                "circuit_breaker_cooldown_seconds": 30,
                "log_retention_days": 90,
                "cache_ttl_seconds": 86400,
                "budget_alert_percent": 80,
                "error_rate_alert_percent": 5,
                "provider_failure_alert_count": 5,
            }
            return defaults[str(info.field_name)]
        return value

    @field_validator("cache_similarity_threshold", mode="before")
    @classmethod
    def _default_empty_similarity(cls, value: object) -> object:
        if value == "" or value is None:
            return 0.95
        return value

    @field_validator("cache_similarity_threshold")
    @classmethod
    def _validate_cache_similarity_threshold(cls, value: float) -> float:
        if not 0.0 < value <= 1.0:
            raise ValueError("CACHE_SIMILARITY_THRESHOLD must be in (0, 1]")
        return value

    @field_validator("cache_ttl_seconds")
    @classmethod
    def _validate_cache_ttl_seconds(cls, value: int) -> int:
        if value < 1:
            raise ValueError("CACHE_TTL_SECONDS must be at least 1")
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

    @field_validator("cheap_model", "strong_model", mode="before")
    @classmethod
    def _default_empty_routing_model(
        cls, value: object, info: ValidationInfo
    ) -> object:
        if value == "" or value is None:
            return "mock-model" if info.field_name == "cheap_model" else "mock-strong"
        return value

    @field_validator("qdrant_url", mode="before")
    @classmethod
    def _default_empty_qdrant_url(cls, value: object) -> object:
        if value == "" or value is None:
            return "http://localhost:6333"
        return value

    @field_validator("groq_max_output_tokens")
    @classmethod
    def _validate_groq_max_output_tokens(cls, value: int) -> int:
        if value < 1:
            raise ValueError("GROQ_MAX_OUTPUT_TOKENS must be at least 1")
        return value

    @field_validator("groq_input_token_overhead", "openai_input_token_overhead")
    @classmethod
    def _validate_input_token_overhead(cls, value: int) -> int:
        if value < 0:
            raise ValueError("Provider input token overhead must be at least 0")
        return value

    @field_validator("groq_base_url", mode="before")
    @classmethod
    def _default_empty_groq_base_url(cls, value: object) -> object:
        if value == "" or value is None:
            return "https://api.groq.com/openai/v1"
        return value

    @field_validator("openai_base_url", mode="before")
    @classmethod
    def _default_empty_openai_base_url(cls, value: object) -> object:
        if value == "" or value is None:
            return "https://api.openai.com/v1"
        return value

    @field_validator("groq_input_usd_per_1m", mode="before")
    @classmethod
    def _default_empty_groq_input_price(cls, value: object) -> object:
        if value == "" or value is None:
            return Decimal("0.17")
        return value

    @field_validator("groq_output_usd_per_1m", mode="before")
    @classmethod
    def _default_empty_groq_output_price(cls, value: object) -> object:
        if value == "" or value is None:
            return Decimal("0.36")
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
