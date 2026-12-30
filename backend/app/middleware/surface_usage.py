"""Authenticated aggregate usage middleware for non-web product surfaces (#2083).

Only requests with an authenticated account (``request.state.user_id`` set by
the session/JWT or developer-API-key auth dependencies) are recorded. Surface
attribution is intentionally narrow:

* ``/api/v1`` and its descendants => ``public_api``
* otherwise an exact allowlisted ``X-Latexy-Client`` value
  (``tui`` or ``browser_extension``) selects that surface
* everything else is skipped

The row is written from a bounded, fail-open background task on a fresh DB
session. Failures never change the response the caller receives. The persisted
row contains no key material, body, IP address, user agent, device id or raw
route parameter — only the canonical route template (with a sanitized fallback)
and aggregate counters.
"""

from __future__ import annotations

import asyncio
import re
from datetime import datetime, timezone
from typing import Any, Optional
from uuid import uuid4

from fastapi import Request
from sqlalchemy import text
from starlette.background import BackgroundTask
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import Response
from starlette.types import ASGIApp

from ..core.logging import get_logger
from ..core.surface_context import (
    CLIENT_HEADER,
    CLIENT_SURFACE_ALLOWLIST,
    SURFACE_PUBLIC_API,
    bind_surface_usage_context,
    reset_surface_usage_context,
)

logger = get_logger(__name__)

SURFACE_USAGE_WRITE_TIMEOUT_SECONDS = 2.0
MAX_ROUTE_LENGTH = 128
_UUID_SEGMENT = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
_OPAQUE_SEGMENT = re.compile(r"^(?=.*\d)[A-Za-z0-9_-]{16,}$")

_UPSERT_SURFACE_USAGE = text(
    """
    INSERT INTO surface_usage_daily
        (id, day, surface, route, status_class, user_id, requests,
         quota_units, metered_requests, last_request_at)
    VALUES
        (:id, :day, :surface, :route, :status_class, :user_id, 1,
         :quota_units, :metered_requests, :last_request_at)
    ON CONFLICT (day, surface, route, status_class, user_id)
    DO UPDATE SET
        requests = surface_usage_daily.requests + 1,
        quota_units = surface_usage_daily.quota_units + EXCLUDED.quota_units,
        metered_requests = surface_usage_daily.metered_requests + EXCLUDED.metered_requests,
        last_request_at = GREATEST(
            surface_usage_daily.last_request_at,
            EXCLUDED.last_request_at
        )
    """
)


def resolve_surface(request: Request) -> Optional[str]:
    """Return the allowlisted surface for this request, else ``None``."""
    path = request.url.path or ""
    if path == "/api/v1" or path.startswith("/api/v1/"):
        return SURFACE_PUBLIC_API
    client = (request.headers.get(CLIENT_HEADER) or "").strip().lower()
    return CLIENT_SURFACE_ALLOWLIST.get(client)


def canonical_route_path(request: Request) -> str:
    """Return the matched route template, or a bounded sanitized fallback."""
    route = request.scope.get("route")
    route_path = getattr(route, "path", None)
    if isinstance(route_path, str) and route_path.strip():
        candidate = route_path.strip()
    else:
        candidate = (request.url.path or "/").split("?", 1)[0].split("#", 1)[0]
    segments: list[str] = []
    for segment in candidate.split("/"):
        if not segment:
            segments.append(segment)
        elif _UUID_SEGMENT.fullmatch(segment) or _OPAQUE_SEGMENT.fullmatch(segment):
            segments.append(":id")
        else:
            segments.append(segment)
    sanitized = "/".join(segments) or "/"
    if not sanitized.startswith("/"):
        sanitized = f"/{sanitized}"
    return sanitized[:MAX_ROUTE_LENGTH] or "/"


def status_class_for(status_code: int) -> str:
    """Map an HTTP status code onto the bounded status_class enum."""
    if 200 <= status_code <= 299:
        return "2xx"
    if 300 <= status_code <= 399:
        return "3xx"
    if 400 <= status_code <= 499:
        return "4xx"
    return "5xx"


async def _write_surface_usage(
    payload: dict[str, Any],
    *,
    timeout_seconds: float = SURFACE_USAGE_WRITE_TIMEOUT_SECONDS,
) -> None:
    """Persist one aggregate upsert on a fresh session with a bounded timeout."""
    try:
        from ..database.connection import get_async_db_session

        async def _write() -> None:
            async with get_async_db_session() as db:
                await db.execute(_UPSERT_SURFACE_USAGE, payload)
                await db.commit()

        await asyncio.wait_for(_write(), timeout=max(0.05, timeout_seconds))
    except Exception as exc:  # noqa: BLE001 - analytics must never break responses
        logger.warning(
            "surface_usage_write_failed",
            extra={"error_type": type(exc).__name__},
        )


def _chained_background(
    existing: Optional[BackgroundTask],
    payload: dict[str, Any],
    *,
    timeout_seconds: float,
) -> BackgroundTask:
    async def _run() -> None:
        if existing is not None:
            try:
                await existing()
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "surface_usage_existing_background_failed",
                    extra={"error_type": type(exc).__name__},
                )
        await _write_surface_usage(payload, timeout_seconds=timeout_seconds)

    return BackgroundTask(_run)


class SurfaceUsageMiddleware(BaseHTTPMiddleware):
    """Record aggregate authenticated usage for API/extension/TUI surfaces."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        write_timeout_seconds: float = SURFACE_USAGE_WRITE_TIMEOUT_SECONDS,
    ) -> None:
        super().__init__(app)
        self.write_timeout_seconds = write_timeout_seconds

    async def dispatch(self, request: Request, call_next) -> Response:
        surface = resolve_surface(request)
        if surface is None:
            return await call_next(request)

        token, context = bind_surface_usage_context(surface)
        requested_at = datetime.now(timezone.utc)
        try:
            response = await call_next(request)
        except Exception:
            reset_surface_usage_context(token)
            raise

        user_id = getattr(request.state, "user_id", None)
        if not isinstance(user_id, str) or not user_id:
            reset_surface_usage_context(token)
            return response

        payload = {
            "id": str(uuid4()),
            "day": requested_at.date(),
            "surface": surface,
            "route": canonical_route_path(request),
            "status_class": status_class_for(response.status_code),
            "user_id": user_id,
            "quota_units": int(context.quota_units),
            "metered_requests": int(context.metered_requests),
            "last_request_at": requested_at,
        }
        reset_surface_usage_context(token)

        existing = response.background
        if existing is not None and not isinstance(existing, BackgroundTask):
            # Starlette allows any awaitable/callable background; normalize via
            # a small wrapper task so the chain semantics stay explicit.
            async def _existing_call() -> None:
                await existing()

            existing_task: Optional[BackgroundTask] = BackgroundTask(_existing_call)
        else:
            existing_task = existing
        response.background = _chained_background(
            existing_task,
            payload,
            timeout_seconds=self.write_timeout_seconds,
        )
        return response


__all__ = [
    "MAX_ROUTE_LENGTH",
    "SURFACE_USAGE_WRITE_TIMEOUT_SECONDS",
    "SurfaceUsageMiddleware",
    "canonical_route_path",
    "resolve_surface",
    "status_class_for",
]
