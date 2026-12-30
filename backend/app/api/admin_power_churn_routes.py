"""Admin power-user vs churned-user cohort comparison (#2086)."""

from __future__ import annotations

from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession

from ..database.connection import get_db
from ..middleware.auth_middleware import require_admin_actor
from ..services.admin_audit_service import AdminActor
from ..services.admin_power_churn_service import admin_power_churn_service

router = APIRouter()


@router.get("/admin/analytics/power-churn")
async def get_admin_power_churn(
    days: int = Query(30, ge=1, le=365),
    plan: Optional[str] = Query(None, max_length=300),
    include_internal: bool = Query(False),
    db: AsyncSession = Depends(get_db),
    _: AdminActor = Depends(require_admin_actor),
) -> dict[str, Any]:
    """Compare ``power_churn_v1`` power and churned cohorts over a metric window."""
    try:
        return await admin_power_churn_service.snapshot(
            db,
            days=days,
            plan=plan,
            include_internal=include_internal,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
