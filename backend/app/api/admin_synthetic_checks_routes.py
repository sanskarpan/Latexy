"""Admin read-only synthetic production check status (issue #2120)."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from ..database.connection import get_db
from ..middleware.auth_middleware import require_admin_actor
from ..services.admin_audit_service import AdminActor
from ..services.synthetic_check_service import build_synthetic_checks_status

router = APIRouter()


@router.get("/admin/synthetic-checks")
async def get_admin_synthetic_checks(
    db: AsyncSession = Depends(get_db),
    _actor: AdminActor = Depends(require_admin_actor),
) -> dict[str, Any]:
    """Return catalog-merged latest check status and bounded history."""
    return await build_synthetic_checks_status(db)
