"""Admin-only changelog adoption report (issue #2161)."""

from __future__ import annotations

from datetime import date
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession

from ..database.connection import get_db
from ..middleware.auth_middleware import require_admin_actor
from ..services.admin_audit_service import AdminActor
from ..services.admin_changelog_service import admin_changelog_service

router = APIRouter()


@router.get("/admin/analytics/changelog")
async def get_admin_changelog_adoption(
    days: int = Query(30, ge=1, le=365),
    start_date: Optional[date] = Query(None),
    end_date: Optional[date] = Query(None),
    include_internal: bool = Query(False),
    db: AsyncSession = Depends(get_db),
    _: AdminActor = Depends(require_admin_actor),
) -> dict[str, Any]:
    """Aggregate per-entry changelog views, unique visitors and click-through."""
    try:
        return await admin_changelog_service.changelog_adoption(
            db,
            days=days,
            start_date=start_date,
            end_date=end_date,
            include_internal=include_internal,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
