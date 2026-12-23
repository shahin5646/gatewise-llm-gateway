"""Error models, request ID handling, and safe exception handlers."""

import logging
import uuid

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from starlette.exceptions import HTTPException as StarletteHTTPException


class ErrorResponse(BaseModel):
    """Standard error payload with no input or internal details (FAIL-03)."""

    code: str
    request_id: str


class GatewayError(Exception):
    """Base error for explicit gateway rejections."""

    def __init__(
        self,
        status_code: int,
        code: str,
        headers: dict[str, str] | None = None,
    ) -> None:
        self.status_code = status_code
        self.code = code
        self.headers = headers
        super().__init__(code)


def parse_or_new_request_id(raw_value: str | None) -> str:
    """Accept a valid UUID header or generate a new one to avoid echoing junk."""
    if raw_value is not None:
        try:
            return str(uuid.UUID(raw_value.strip()))
        except ValueError:
            pass
    return str(uuid.uuid4())


def get_request_id(request: Request) -> str:
    """Return the request ID stored on request.state or derive one safely."""
    existing = getattr(request.state, "request_id", None)
    if isinstance(existing, str):
        return existing
    request_id = parse_or_new_request_id(request.headers.get("X-Request-ID"))
    request.state.request_id = request_id
    return request_id


def error_response(
    status_code: int,
    code: str,
    request_id: str,
    extra_headers: dict[str, str] | None = None,
) -> JSONResponse:
    """Build a JSON error response with matching request_id body and header."""
    payload = ErrorResponse(code=code, request_id=request_id).model_dump()
    headers = {"X-Request-ID": request_id}
    if extra_headers:
        headers.update(extra_headers)
    return JSONResponse(
        status_code=status_code,
        content=payload,
        headers=headers,
    )


def register_exception_handlers(app: FastAPI) -> None:
    """Register exception handlers that never echo input, secrets, or traces."""

    @app.exception_handler(GatewayError)
    async def handle_gateway_error(request: Request, exc: GatewayError) -> JSONResponse:
        return error_response(
            exc.status_code,
            exc.code,
            get_request_id(request),
            extra_headers=exc.headers,
        )

    @app.exception_handler(RequestValidationError)
    async def handle_validation_error(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        # FAIL-03, PII-07: FastAPI's default 422 echoes submitted values.
        return error_response(400, "invalid_request", get_request_id(request))

    @app.exception_handler(StarletteHTTPException)
    async def handle_http_exception(
        request: Request, exc: StarletteHTTPException
    ) -> JSONResponse:
        code_by_status = {
            404: "not_found",
            405: "method_not_allowed",
        }
        code = code_by_status.get(exc.status_code, "http_error")
        return error_response(exc.status_code, code, get_request_id(request))

    @app.exception_handler(Exception)
    async def handle_unexpected_error(request: Request, exc: Exception) -> JSONResponse:
        # Logging happens once in GatewayApp.__call__ after Starlette re-raises.
        return error_response(500, "internal_error", get_request_id(request))


class StripQueryStringFilter(logging.Filter):
    """Strip query strings from uvicorn access log records (PII-07)."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple) and len(record.args) >= 3:
            path = record.args[2]
            if isinstance(path, str) and "?" in path:
                clean_path = path.split("?", 1)[0]
                record.args = (*record.args[:2], clean_path, *record.args[3:])
        return True


def configure_access_log_filter() -> None:
    """Attach StripQueryStringFilter once to uvicorn's access logger."""
    access_logger = logging.getLogger("uvicorn.access")
    if not any(isinstance(f, StripQueryStringFilter) for f in access_logger.filters):
        access_logger.addFilter(StripQueryStringFilter())
