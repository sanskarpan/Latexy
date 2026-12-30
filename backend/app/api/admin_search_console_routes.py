"""Admin-only read-only Google Search Console SEO/content analytics (#2068).

The route is gated by ``require_admin_actor`` and exposes a fixed 7/30/90-day
finalized web report. Credentials and the configured property live only in
server settings; the browser never supplies a property, query, token or URL.
Disabled configuration returns an explicit HTTP 200 ``not_configured`` payload
without making any outbound request. Invalid or partial configuration fails
closed with a safe 503 error and makes no outbound request.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from ..core.config import settings
from ..core.logging import get_logger
from ..database.connection import get_db
from ..middleware.auth_middleware import require_admin_actor
from ..services import search_console_service as search_console
from ..services.admin_audit_service import AdminActor

logger = get_logger(__name__)

router = APIRouter(prefix="/admin/analytics", tags=["admin-search-console"])

ALLOWED_DAYS = (7, 30, 90)


async def _release_db(db: AsyncSession) -> None:
    """End any read transaction before outbound HTTP so no connection is held."""

    try:
        await db.commit()
    except Exception:
        try:
            await db.rollback()
        except Exception:
            pass


def _invalid_configuration_error() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail={
            "code": "invalid_configuration",
            "status": "invalid",
            "message": search_console.SearchConsoleInvalidConfiguration.default_message,
        },
    )


def _safe_error(exc: search_console.SearchConsoleError) -> HTTPException:
    detail: dict[str, Any] = {"code": exc.code, "message": exc.message}
    if isinstance(exc, search_console.SearchConsoleInvalidConfiguration):
        detail["status"] = "invalid"
    return HTTPException(status_code=exc.status_code, detail=detail)


@router.get("/search-console")
async def get_admin_search_console(
    response: Response,
    days: int = Query(default=30),
    db: AsyncSession = Depends(get_db),
    _: AdminActor = Depends(require_admin_actor),
) -> dict[str, Any]:
    """Return finalized Google Search Console web performance or safe status."""

    response.headers["Cache-Control"] = "no-store"
    if days not in ALLOWED_DAYS:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={
                "code": "invalid_days",
                "message": "days must be one of 7, 30, or 90.",
            },
        )

    state = settings.google_search_console_configuration()
    if state["status"] == "disabled":
        return search_console.not_configured_report(days)
    if state["status"] != "configured":
        raise _invalid_configuration_error()

    await _release_db(db)
    try:
        return await search_console.get_search_console_report(days)
    except search_console.SearchConsoleNotConfigured:
        return search_console.not_configured_report(days)
    except search_console.SearchConsoleError as exc:
        logger.warning(
            "Admin Search Console request failed (code=%s, status=%s)",
            exc.code,
            exc.status_code,
        )
        raise _safe_error(exc) from None
