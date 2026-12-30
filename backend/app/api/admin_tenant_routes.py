"""Admin-only cross-tenant overview and opt-in aggregate benchmark routes.

Both endpoints require a platform admin actor (never support). The overview is
bounded and paginated; the benchmark is read-only and opt-in only. Neither
returns tenant-identifying fields from the benchmark aggregate.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from ..database.connection import get_db
from ..middleware.auth_middleware import require_admin_actor
from ..services.admin_audit_service import AdminActor
from ..services.tenant_benchmark_service import (
    DEFAULT_OVERVIEW_LIMIT,
    MAX_OVERVIEW_LIMIT,
    build_admin_tenant_benchmark,
    build_admin_tenant_overview,
)

router = APIRouter(prefix="/admin/tenants", tags=["admin-tenants"])


@router.get("/overview")
async def get_admin_tenants_overview(
    limit: int = Query(DEFAULT_OVERVIEW_LIMIT, ge=1, le=MAX_OVERVIEW_LIMIT),
    offset: int = Query(0, ge=0),
    db: AsyncSession = Depends(get_db),
    _actor: AdminActor = Depends(require_admin_actor),
) -> dict[str, Any]:
    """Return bounded, set-based aggregate tenant overview telemetry."""
    return await build_admin_tenant_overview(db, limit=limit, offset=offset)


@router.get("/benchmark")
async def get_admin_tenants_benchmark(
    db: AsyncSession = Depends(get_db),
    _actor: AdminActor = Depends(require_admin_actor),
) -> dict[str, Any]:
    """Return opt-in-only aggregate benchmark metrics with cohort suppression."""
    return await build_admin_tenant_benchmark(db)
