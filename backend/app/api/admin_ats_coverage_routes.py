"""Admin-only ATS industry keyword coverage report (#2145)."""

from __future__ import annotations

from datetime import date
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession

from ..database.connection import get_db
from ..middleware.auth_middleware import require_admin_actor
from ..services.admin_ats_coverage_service import admin_ats_coverage_service
from ..services.admin_audit_service import AdminActor

router = APIRouter()


async def _load_report(
    *,
    days: int,
    start_date: Optional[date],
    end_date: Optional[date],
    industry: Optional[str],
    profile: Optional[str],
    plan: Optional[str],
    include_internal: bool,
    db: AsyncSession,
) -> dict[str, Any]:
    try:
        return await admin_ats_coverage_service.coverage_report(
            db,
            days=days,
            start_date=start_date,
            end_date=end_date,
            industry=industry,
            profile=profile,
            plan=plan,
            include_internal=include_internal,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.get("/admin/analytics/ats-coverage")
async def get_admin_ats_coverage(
    days: int = Query(30, ge=1, le=365),
    start_date: Optional[date] = Query(None),
    end_date: Optional[date] = Query(None),
    industry: Optional[str] = Query(None, max_length=1000),
    profile: Optional[str] = Query(None, max_length=1000),
    plan: Optional[str] = Query(None, max_length=500),
    include_internal: bool = Query(False),
    db: AsyncSession = Depends(get_db),
    _: AdminActor = Depends(require_admin_actor),
) -> dict[str, Any]:
    """Aggregate ATS industry keyword coverage and score distribution.

    Only aggregate counts, numeric scores and bounded industry/profile keys are
    returned. Job descriptions, keyword names, resume content and user
    identities are never stored in the coverage telemetry or exposed.
    """
    return await _load_report(
        days=days,
        start_date=start_date,
        end_date=end_date,
        industry=industry,
        profile=profile,
        plan=plan,
        include_internal=include_internal,
        db=db,
    )
