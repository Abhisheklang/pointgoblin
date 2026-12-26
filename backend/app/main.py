"""Application entry point."""

import asyncio
import logging
import math
import re
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import Response as StarletteResponse

from app.config import get_settings
from app.database import SessionLocal, database_healthy, init_db
from app.errors import AppError
from app.events import bus
from app.rate_limit import limiter
from app.routes import auth, rooms
from app.ws import router as ws_router

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
logger = logging.getLogger(__name__)
settings = get_settings()


class _ScrubQuerySecrets(logging.Filter):
    """Redact ticket and token query values from access logs (H7).

    Tickets are single use and short lived, but they still do not belong
    in log storage, and a stray token parameter from an old client must
    never be recorded either.
    """

    _pattern = re.compile(r"([?&](?:ticket|token)=)[^&\s\"']+")

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple):
            record.args = tuple(
                self._pattern.sub(r"\1redacted", arg) if isinstance(arg, str) else arg
                for arg in record.args
            )
        if isinstance(record.msg, str):
            record.msg = self._pattern.sub(r"\1redacted", record.msg)
        return True


for _logger_name in ("uvicorn.access", "uvicorn.error"):
    logging.getLogger(_logger_name).addFilter(_ScrubQuerySecrets())


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    init_db()
    try:
        from app import repositories

        db = SessionLocal()
        try:
            repositories.prune_revocations(db)
        finally:
            db.close()
    except Exception:
        logger.warning("Revocation prune failed", exc_info=True)
    logger.info("%s API is ready", settings.app_name)
    yield


def _json_safe(value: Any) -> Any:
    """Replace non-finite floats with their text form, recursively.

    Python's JSON parser accepts Infinity, NaN and overflowing literals
    such as 1e999. When one lands in a field that fails validation, the
    422 detail embeds the value, and rendering that detail raises
    ValueError (out of range float values are not JSON compliant), which
    turned a malformed payload into an unhandled 500 (PG-A3). Rendering
    the value as text keeps the response a plain 422.
    """
    if isinstance(value, float) and not math.isfinite(value):
        return str(value)
    if isinstance(value, dict):
        return {key: _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    return value


# Baseline security headers for every HTTP response (PG-A5). The API
# serves JSON only, so frame denial costs nothing; the websocket upgrade
# is not an HTTP response and is untouched by this middleware.
SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Content-Security-Policy": "frame-ancestors 'none'",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
}


def _error_response(status_code: int, code: str, message: str, **extra: Any) -> JSONResponse:
    """One error shape for every failure, headers included (M10).

    The unhandled exception handler runs outside the middleware stack, so
    headers are set here as well as in SecurityHeadersMiddleware.
    """
    content: dict[str, Any] = {"error": {"code": code, "message": message}}
    content.update(extra)
    response = JSONResponse(status_code=status_code, content=content)
    for name, value in SECURITY_HEADERS.items():
        response.headers.setdefault(name, value)
    return response


async def app_error_handler(request: Request, exc: AppError) -> JSONResponse:
    return _error_response(exc.status_code, exc.code, exc.message)


async def validation_error_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
    # Strip the submitted input and context from every error (M10): the
    # default detail echoes the rejected password back in the 422 body,
    # where clients and proxies may log it.
    detail = []
    for error in exc.errors():
        detail.append(
            {
                "type": error.get("type"),
                "loc": list(error.get("loc", ())),
                "msg": error.get("msg"),
            }
        )
    detail = _json_safe(jsonable_encoder(detail))
    return _error_response(
        422,
        "validation_error",
        "Check the highlighted fields and try again.",
        detail=detail,
    )


async def http_error_handler(request: Request, exc: StarletteHTTPException) -> JSONResponse:
    code = {404: "not_found", 405: "method_not_allowed"}.get(exc.status_code, "http_error")
    message = (
        "The requested resource was not found"
        if exc.status_code == 404
        else "That request could not be completed"
    )
    return _error_response(exc.status_code, code, message)


async def unhandled_error_handler(request: Request, exc: Exception) -> JSONResponse:
    logger.exception("Unhandled error on %s %s", request.method, request.url.path)
    return _error_response(500, "internal_error", "Something went wrong. Please try again.")


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next) -> StarletteResponse:
        response = await call_next(request)
        for name, value in SECURITY_HEADERS.items():
            response.headers.setdefault(name, value)
        # HSTS only over TLS, or when the operator turns it on for a TLS
        # terminating proxy that does not forward the scheme (M12).
        forwarded_proto = request.headers.get("x-forwarded-proto", "")
        if settings.enable_hsts or request.url.scheme == "https" or forwarded_proto == "https":
            response.headers.setdefault(
                "Strict-Transport-Security", "max-age=31536000; includeSubDomains"
            )
        return response


def _too_large_response() -> StarletteResponse:
    return _error_response(413, "payload_too_large", "That request body is too large.")


class BodySizeLimitMiddleware:
    """Refuse oversized or slow trickle HTTP bodies before parsing.

    Pure ASGI middleware. A declared Content-Length over the cap is
    refused without reading the body at all. Otherwise the body is
    streamed and counted as it arrives, and the request is refused the
    moment it passes the cap, so at most the cap plus one chunk is ever
    held in memory. The whole read has a deadline, so a slow trickle
    body cannot hold a connection indefinitely (M12). Bodies within the
    cap are replayed to the app unchanged. Websocket scopes pass through
    untouched (the socket has its own message size limit).
    """

    def __init__(self, app: Any, max_bytes: int, read_timeout: float = 30.0) -> None:
        self.app = app
        self.max_bytes = max_bytes
        self.read_timeout = read_timeout

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope["headers"]}
        declared = headers.get("content-length")
        if declared is not None:
            try:
                if int(declared) > self.max_bytes:
                    await _too_large_response()(scope, receive, send)
                    return
            except ValueError:
                pass
        body = b""
        more_body = True
        pending: list[Any] = []
        deadline = time.monotonic() + self.read_timeout
        while more_body:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                await _error_response(
                    408, "request_timeout", "That request took too long to arrive."
                )(scope, receive, send)
                return
            try:
                message = await asyncio.wait_for(receive(), timeout=remaining)
            except TimeoutError:
                await _error_response(
                    408, "request_timeout", "That request took too long to arrive."
                )(scope, receive, send)
                return
            if message["type"] != "http.request":
                # A disconnect or other message: stop reading the body and
                # hand the app this message first, then the rest of the
                # stream as it arrives.
                pending.append(message)
                break
            body += message.get("body", b"")
            if len(body) > self.max_bytes:
                await _too_large_response()(scope, receive, send)
                return
            more_body = message.get("more_body", False)
        delivered = False

        async def replay_receive() -> Any:
            nonlocal delivered
            if pending:
                return pending.pop(0)
            if not delivered:
                delivered = True
                return {"type": "http.request", "body": body, "more_body": False}
            return await receive()

        await self.app(scope, replay_receive, send)


# The interactive docs and the OpenAPI schema are development aids.
# Outside dev mode they would hand the full endpoint inventory and every
# schema to unauthenticated callers, so they are not mounted at all
# (SEC7/PG-S1).
if settings.environment == "dev":
    docs_url: str | None = "/docs"
    redoc_url: str | None = "/redoc"
    openapi_url: str | None = "/openapi.json"
else:
    docs_url = redoc_url = openapi_url = None

app = FastAPI(
    title="PointGoblin API",
    version="1.1.0",
    lifespan=lifespan,
    docs_url=docs_url,
    redoc_url=redoc_url,
    openapi_url=openapi_url,
)
app.add_exception_handler(AppError, app_error_handler)
app.add_exception_handler(RequestValidationError, validation_error_handler)
app.add_exception_handler(StarletteHTTPException, http_error_handler)
app.add_exception_handler(Exception, unhandled_error_handler)
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type"],
)
# Body size cap (PG-S2), added before the security headers middleware so
# it runs inside it and its 413 responses still carry the headers.
app.add_middleware(
    BodySizeLimitMiddleware,
    max_bytes=settings.max_request_body_bytes,
    read_timeout=settings.body_read_timeout_seconds,
)
# Added last so it runs outermost and also covers CORS preflight and
# error responses.
app.add_middleware(SecurityHeadersMiddleware)
app.include_router(auth.router, prefix="/api")
app.include_router(rooms.router, prefix="/api")
app.include_router(ws_router)


@app.get("/health")
async def health() -> JSONResponse:
    """Real health: database, event bus and limiter degradation (M12)."""
    db_ok = await asyncio.to_thread(database_healthy)
    bus_ok = await bus.healthy()
    degraded = bool(getattr(bus, "degraded", False) or limiter.degraded or not bus_ok)
    status = "ok" if db_ok and not degraded else "degraded" if db_ok else "down"
    return JSONResponse(
        status_code=200 if db_ok else 503,
        content={
            "status": status,
            "database": "ok" if db_ok else "down",
            "event_bus": getattr(bus, "backend", "memory"),
            "degraded": degraded,
        },
    )
