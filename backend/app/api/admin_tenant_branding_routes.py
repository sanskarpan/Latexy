"""Admin-only tenant branding completion aggregate (issue #2154).

Read-only and aggregate-only. Requires a platform administrator actor.
Plan groups and overall totals below the five-tenant floor are suppressed, and
no tenant-identifying field or branding value is ever returned.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from ..database.connection import get_db
from ..middleware.auth_middleware import require_admin_actor
from ..services.admin_audit_service import AdminActor
from ..services.tenant_branding_service import tenant_branding_service

router = APIRouter(prefix="/admin/tenants", tags=["admin-tenants"])


@router.get("/branding")
async def get_admin_tenant_branding(
    include_internal: bool = Query(False),
    db: AsyncSession = Depends(get_db),
    _: AdminActor = Depends(require_admin_actor),
) -> dict[str, Any]:
    """Aggregate branding completion by field and plan across active tenants."""

    return await tenant_branding_service.adoption_report(
        db, include_internal=include_internal
    )
