"""Admin-only academic CV and publication adoption funnel report."""

from __future__ import annotations

from datetime import date
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession

from ..database.connection import get_db
from ..middleware.auth_middleware import require_admin_actor
from ..services.admin_academic_funnel_service import admin_academic_funnel_service
from ..services.admin_audit_service import AdminActor

router = APIRouter()


@router.get("/admin/analytics/academic-funnel")
async def get_admin_academic_funnel(
    days: int = Query(30, ge=1, le=365),
    start_date: Optional[date] = Query(None),
    end_date: Optional[date] = Query(None),
    plan: Optional[str] = Query(None, max_length=300),
    cohort: Optional[str] = Query(None, max_length=300),
    include_internal: bool = Query(False),
    db: AsyncSession = Depends(get_db),
    _: AdminActor = Depends(require_admin_actor),
) -> dict[str, Any]:
    """Aggregate academic CV creates, detection, conversions and ORCID funnel.

    Returns distinct-user and event counts for academic CV creates, detection
    hits, industry conversions (including forced conversions), ORCID imports,
    failed ORCID fetches, publication inserts and post-conversion outcomes,
    with template-category/template breakdowns. Only aggregate counts leave the
    endpoint; ORCID iDs, publication titles/authors and document content are
    never read or returned. Cohorts below five users are suppressed.
    """
    try:
        return await admin_academic_funnel_service.academic_funnel(
            db,
            days=days,
            start_date=start_date,
            end_date=end_date,
            plan=plan,
            cohort=cohort,
            include_internal=include_internal,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
