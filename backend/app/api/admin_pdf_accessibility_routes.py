"""Admin-only PDF accessibility and tagging status analytics (issue #2149)."""

from __future__ import annotations

from datetime import date
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from ..database.connection import get_db
from ..middleware.auth_middleware import require_admin_actor
from ..services.admin_audit_service import AdminActor
from ..services.admin_pdf_accessibility_service import pdf_accessibility_snapshot

router = APIRouter(prefix="/admin/analytics", tags=["admin-analytics"])

_PLAN_PATTERN = r"^[a-z0-9][a-z0-9_-]{0,49}$"


@router.get("/pdf-accessibility")
async def get_admin_pdf_accessibility(
    days: int = Query(30, ge=1, le=366),
    start_date: date | None = Query(default=None),
    end_date: date | None = Query(default=None),
    template_id: str | None = Query(default=None, max_length=64),
    plan: str | None = Query(default=None, max_length=50, pattern=_PLAN_PATTERN),
    include_internal: bool = Query(False),
    db: AsyncSession = Depends(get_db),
    _: AdminActor = Depends(require_admin_actor),
) -> dict[str, Any]:
    """Return aggregate tagging/accessibility status by template and plan.

    Read-only and aggregate-only: no PDF bytes, document content, user ids or
    per-document rows are returned. Groups below five compilations are hidden.
    """

    try:
        return await pdf_accessibility_snapshot(
            db,
            days=days,
            start_date=start_date,
            end_date=end_date,
            template_id=template_id,
            plan=plan,
            include_internal=include_internal,
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)
        ) from exc
