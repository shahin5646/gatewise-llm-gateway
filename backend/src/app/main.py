"""FastAPI application entry point."""

import asyncio
import logging
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from typing import Annotated

import httpx
from fastapi import APIRouter, Depends, FastAPI, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from starlette.datastructures import Headers, MutableHeaders
from starlette.types import Message, Receive, Scope, Send

from app.admin import admin_router
from app.budget import sweep_abandoned_reservations
from app.config import Settings, get_settings
from app.db.session import build_async_engine, get_db_session
from app.errors import (
    configure_access_log_filter,
    error_response,
    get_request_id,
    parse_or_new_request_id,
    register_exception_handlers,
)
from app.limits import get_redis_client
from app.pipeline import (
    ChatCompletionRequest,
    ChatCompletionResponse,
    run_chat_pipeline,
    run_chat_stream_pipeline,
)
from app.request_log import run_log_retention_purge

API_V1_PREFIX = "/v1"
ABANDONED_SWEEP_INTERVAL_SECONDS = 60
LOG_RETENTION_INTERVAL_SECONDS = 86400
logger = logging.getLogger(__name__)


async def _abandoned_sweep_loop(
    session_factory: async_sessionmaker[AsyncSession],
    settings: Settings,
) -> None:
    """Periodically release abandoned budget reservations (ACC-07)."""
    while True:
        await asyncio.sleep(ABANDONED_SWEEP_INTERVAL_SECONDS)
        try:
            await sweep_abandoned_reservations(session_factory, settings)
        except Exception as exc:
            logger.warning(
                "abandoned_sweep_failed exc_type=%s",
                type(exc).__name__,
            )


async def _log_retention_loop(
    session_factory: async_sessionmaker[AsyncSession],
    settings: Settings,
) -> None:
    """Purge expired logs at startup and every 24 hours in UTC (LOG-07)."""
    while True:
        try:
            await run_log_retention_purge(session_factory, settings)
        except Exception as exc:
            logger.warning(
                "log_retention_purge_failed exc_type=%s",
                type(exc).__name__,
            )
        await asyncio.sleep(LOG_RETENTION_INTERVAL_SECONDS)


@asynccontextmanager
async def _app_lifespan(application: FastAPI) -> AsyncIterator[None]:
    """Start shared clients and automatic background tasks."""
    active_settings: Settings = application.state.settings
    application.state.redis_client = get_redis_client(active_settings.redis_url)
    application.state.http_client = httpx.AsyncClient(
        timeout=active_settings.provider_timeout_seconds,
        verify=True,
    )
    sweep_task: asyncio.Task[None] | None = None
    retention_task: asyncio.Task[None] | None = None
    if active_settings.database_url:
        if getattr(application.state, "session_factory", None) is None:
            engine = build_async_engine(active_settings.database_url)
            application.state.db_engine = engine
            application.state.session_factory = async_sessionmaker(
                engine, expire_on_commit=False
            )
        sweep_task = asyncio.create_task(
            _abandoned_sweep_loop(application.state.session_factory, active_settings)
        )
        retention_task = asyncio.create_task(
            _log_retention_loop(application.state.session_factory, active_settings)
        )
    try:
        yield
    finally:
        for task in (sweep_task, retention_task):
            if task is not None:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
        await application.state.redis_client.aclose()
        await application.state.http_client.aclose()
        db_engine = getattr(application.state, "db_engine", None)
        if db_engine is not None:
            await db_engine.dispose()
            application.state.db_engine = None
            application.state.session_factory = None


class HealthResponse(BaseModel):
    """Health check response body (FAIL-06)."""

    status: str = "ok"


class GatewayApp(FastAPI):
    """FastAPI app that enforces X-Request-ID and catches escaping errors."""

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await super().__call__(scope, receive, send)
            return

        headers = Headers(scope=scope)
        request_id = parse_or_new_request_id(headers.get("X-Request-ID"))
        scope.setdefault("state", {})["request_id"] = request_id
        response_started = False

        async def send_with_request_id(message: Message) -> None:
            nonlocal response_started
            if message["type"] == "http.response.start":
                response_started = True
                mutable_headers = MutableHeaders(scope=message)
                mutable_headers["X-Request-ID"] = request_id
            await send(message)

        try:
            await super().__call__(scope, receive, send_with_request_id)
        except Exception as exc:
            # PII-07: never let exceptions or their messages reach the ASGI server.
            logger.error(
                "unhandled_error request_id=%s exc_type=%s",
                request_id,
                type(exc).__name__,
            )
            if not response_started:
                response = error_response(500, "internal_error", request_id)
                await response(scope, receive, send)


v1_router = APIRouter(prefix=API_V1_PREFIX)


@v1_router.post("/chat/completions", response_model=None)
async def chat_completions(
    request: Request,
    payload: ChatCompletionRequest,
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> ChatCompletionResponse | StreamingResponse:
    """OpenAI-compatible chat completions endpoint (ACC-05, ORD-01, FAIL-05)."""
    raw_body = await request.body()
    cache_safe = request.headers.get("X-Cache-Safe", "").strip().lower() == "true"
    if payload.stream:
        session_factory = getattr(request.app.state, "session_factory", None)
        if session_factory is None and request.app.state.settings.database_url:
            engine = build_async_engine(request.app.state.settings.database_url)
            request.app.state.db_engine = engine
            session_factory = async_sessionmaker(engine, expire_on_commit=False)
            request.app.state.session_factory = session_factory
        assert session_factory is not None
        return await run_chat_stream_pipeline(
            auth_header=request.headers.get("Authorization", ""),
            payload=payload,
            request_id=get_request_id(request),
            body_bytes=len(raw_body),
            settings=request.app.state.settings,
            session=session,
            session_factory=session_factory,
            cache_safe=cache_safe,
            redis_client=getattr(request.app.state, "redis_client", None),
            http_client=getattr(request.app.state, "http_client", None),
        )
    return await run_chat_pipeline(
        auth_header=request.headers.get("Authorization", ""),
        payload=payload,
        request_id=get_request_id(request),
        body_bytes=len(raw_body),
        settings=request.app.state.settings,
        session=session,
        cache_safe=cache_safe,
        redis_client=getattr(request.app.state, "redis_client", None),
        http_client=getattr(request.app.state, "http_client", None),
    )


def create_app(settings: Settings | None = None) -> FastAPI:
    """Create and configure the FastAPI application."""
    if sys.platform == "win32" and not isinstance(
        asyncio.get_event_loop_policy(), asyncio.WindowsSelectorEventLoopPolicy
    ):
        # psycopg async cannot run on ProactorEventLoop on Windows.
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

    configure_access_log_filter()
    active_settings = settings or get_settings()
    application = GatewayApp(title=active_settings.app_name, lifespan=_app_lifespan)
    application.state.settings = active_settings

    @application.get("/health", response_model=HealthResponse)
    async def health() -> HealthResponse:
        return HealthResponse(status="ok")

    application.include_router(v1_router)
    application.include_router(admin_router)
    register_exception_handlers(application)
    return application


app = create_app()
