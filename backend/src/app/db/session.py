"""Async SQLAlchemy engine and session dependency."""

from collections.abc import AsyncGenerator

from fastapi import Request
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.config import Settings, normalize_database_url


def build_async_engine(database_url: str) -> AsyncEngine:
    """Create an async SQLAlchemy engine for the normalized database URL."""
    return create_async_engine(
        normalize_database_url(database_url),
        pool_size=10,
        max_overflow=40,
        pool_pre_ping=True,
    )


async def get_db_session(request: Request) -> AsyncGenerator[AsyncSession, None]:
    """Yield an async database session bound to the app's engine."""
    session_factory: async_sessionmaker[AsyncSession] | None = getattr(
        request.app.state, "session_factory", None
    )
    if session_factory is None:
        settings: Settings = request.app.state.settings
        engine = build_async_engine(settings.database_url)
        session_factory = async_sessionmaker(engine, expire_on_commit=False)
        request.app.state.db_engine = engine
        request.app.state.session_factory = session_factory

    async with session_factory() as session:
        yield session
