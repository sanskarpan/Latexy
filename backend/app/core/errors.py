"""Consistent API error envelope and global exception handlers.

Every error response has the shape:
    {"error": {"code": str, "message": str, "request_id": str|null, "details": ...}}

Internal exceptions never leak stack traces or raw messages to the client; the
traceback is logged server-side with the request_id for correlation.
"""

from __future__ import annotations

import math
from typing import Any

from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from .config import settings
from .logging import get_logger
from .observability import get_log_context

logger = get_logger(__name__)


def _request_id(request: Request) -> str | None:
    rid = getattr(request.state, "request_id", None)
    if rid:
        return rid
    return get_log_context().get("request_id")


def _cors_headers(request: Request) -> dict[str, str]:
    """CORS headers for the catch-all 500 response only.

    CORSMiddleware is the outermost *user* middleware, so it already re-attaches
    CORS headers to HTTPException/validation responses and to middleware
    short-circuits (429/413/504). The one gap is the unhandled-exception (500)
    handler: Starlette runs it in ServerErrorMiddleware, which sits OUTSIDE the
    user middleware stack — so its response never passes back through CORS.
    Without this, a genuine 500 reaches the browser as an opaque
    "blocked by CORS policy" instead of the real error. Applied ONLY to the 500
    handler to avoid emitting a duplicate ACAO on responses CORS already covers.
    """
    origin = request.headers.get("origin")
    if not origin:
        return {}
    try:
        allowed = settings.effective_cors_origins()
    except Exception:
        allowed = settings.CORS_ORIGINS or []
    if origin in allowed or "*" in allowed:
        return {
            "access-control-allow-origin": origin,
            "access-control-allow-credentials": "true",
            "vary": "Origin",
        }
    return {}


def error_body(code: str, message: str, request_id: str | None, details: Any = None, *, detail_compat: Any = None) -> dict:
    """Build the error envelope.

    A top-level ``detail`` key is preserved for backwards compatibility with the
    original FastAPI contract (existing clients read ``detail``); the structured
    ``error`` object is the forward-looking shape.
    """
    body: dict[str, Any] = {"error": {"code": code, "message": message, "request_id": request_id}}
    if details is not None:
        body["error"]["details"] = details
    if detail_compat is not None:
        body["detail"] = detail_compat
    return body


def _json_safe(value: Any) -> Any:
    """Make validation details safe for malformed Unicode and nonfinite numbers.

    Raw inputs and validator context are excluded by the validation handler.
    Remaining diagnostic strings may still contain lone UTF-16 surrogates;
    replace those invalid code points so encoding does not turn a 422 into a
    500. Defensive normalization of nonfinite diagnostic numbers preserves the
    same response guarantee without changing finite values.
    """
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, str):
        return value.encode("utf-8", errors="replace").decode("utf-8")
    if isinstance(value, list):
        return [_json_safe(item) for item in value]
    if isinstance(value, tuple):
        return [_json_safe(item) for item in value]
    if isinstance(value, dict):
        return {_json_safe(key): _json_safe(item) for key, item in value.items()}
    return value


async def _validation_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
    # Normalize the remaining diagnostics with FastAPI's response encoder.
    # Keep actionable field/type/message diagnostics, but omit raw request
    # inputs and validator context so rejected credentials or document content
    # are not echoed to the caller.
    errors = [
        {key: value for key, value in error.items() if key not in {"input", "ctx"}}
        for error in exc.errors()
    ]
    details = _json_safe(jsonable_encoder(errors))
    return JSONResponse(
        status_code=422,
        content=error_body(
            "validation_error", "Request validation failed.", _request_id(request),
            details=details, detail_compat=details,
        ),
    )


def _rate_limit_headers(headers: dict[str, str]) -> dict[str, str]:
    """Ensure every 429 carries Retry-After plus proactive rate metadata."""
    retry_after = headers.get("Retry-After", "60")
    headers.setdefault("Retry-After", retry_after)
    headers.setdefault("X-RateLimit-Remaining", "0")
    headers.setdefault("X-RateLimit-Reset", retry_after)
    headers.setdefault("X-RateLimit-Window", retry_after)
    return headers


async def _http_handler(request: Request, exc: StarletteHTTPException) -> JSONResponse:
    # HTTPException.detail is developer-authored (safe to surface). Preserve any
    # headers (e.g. WWW-Authenticate, Retry-After) the raising code attached.
    detail = exc.detail if isinstance(exc.detail, (str, list, dict)) else str(exc.detail)
    headers = dict(getattr(exc, "headers", None) or {})
    is_rate_limited = exc.status_code == 429
    if is_rate_limited:
        _rate_limit_headers(headers)

    # If the raiser already built an error envelope via error_body() — e.g.
    # require_feature() raising {"error": {"code": "feature_disabled", ...}} —
    # pass it through as the top-level envelope instead of double-wrapping it
    # under a generic "http_error". This preserves the specific error code the
    # client (and frontend gating) keys on.
    if isinstance(detail, dict) and isinstance(detail.get("error"), dict):
        body = dict(detail)
        inner = dict(body["error"])
        if not inner.get("request_id"):
            inner["request_id"] = _request_id(request)
        body["error"] = inner
        return JSONResponse(
            status_code=exc.status_code,
            content=body,
            headers=headers or None,
        )

    message = detail if isinstance(detail, str) else "Request failed."
    return JSONResponse(
        status_code=exc.status_code,
        content=error_body(
            "rate_limited" if is_rate_limited else "http_error",
            message,
            _request_id(request),
            detail_compat=detail,
        ),
        headers=headers or None,
    )


async def _unhandled_handler(request: Request, exc: Exception) -> JSONResponse:
    rid = _request_id(request)
    # Log the full exception server-side; return a generic message to the client.
    logger.error(
        "unhandled_exception",
        exc_info=exc,
        extra={"path": request.url.path, "method": request.method, "request_id": rid},
    )
    # Aggregate-only error capture: route template and exception class only.
    # The scheduler is a no-op in tests and swallows database failures so a
    # telemetry outage can never mask the real 500 response.
    try:
        from ..services.error_tracking_service import schedule_backend_capture

        route = getattr(request.scope.get("route"), "path", None) or request.url.path
        schedule_backend_capture(route, exc)
    except Exception:
        pass
    return JSONResponse(
        status_code=500,
        content=error_body("internal_error", "An internal error occurred.", rid, detail_compat="Internal Server Error"),
        headers=_cors_headers(request) or None,
    )


def register_exception_handlers(app: FastAPI) -> None:
    """Register the global exception handlers on the FastAPI app."""
    app.add_exception_handler(RequestValidationError, _validation_handler)
    app.add_exception_handler(StarletteHTTPException, _http_handler)
    app.add_exception_handler(Exception, _unhandled_handler)
