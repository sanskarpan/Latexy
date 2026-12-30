"""Admin aggregate usage for public API, browser extension and TUI surfaces (#2083)."""

from __future__ import annotations

from typing import Any, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession

from ..database.connection import get_db
from ..middleware.auth_middleware import require_admin_actor
from ..services.admin_audit_service import AdminActor
from ..services.surface_usage_service import surface_usage_service

router = APIRouter()


@router.get("/admin/analytics/surface-usage")
async def get_admin_surface_usage(
    days: int = Query(30, ge=1, le=365),
    surface: Optional[Literal["public_api", "browser_extension", "tui"]] = Query(None),
    plan: Optional[str] = Query(None, max_length=300),
    include_internal: bool = Query(False),
    db: AsyncSession = Depends(get_db),
    _: AdminActor = Depends(require_admin_actor),
) -> dict[str, Any]:
    """Aggregate surface usage, active accounts/clients and API reconciliation."""
    try:
        return await surface_usage_service.admin_snapshot(
            db,
            days=days,
            surface=surface,
            plan=plan,
            include_internal=include_internal,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
