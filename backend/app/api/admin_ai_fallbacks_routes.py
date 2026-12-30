"""Admin-only AI routing/fallback telemetry report.

Aggregate-only fallback rate and routing dimensions from ``llm_call_attempts``.
The handler is protected by the same admin actor guard as every other
analytics endpoint; no per-user or content fields are returned.
"""

from __future__ import annotations

from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession

from ..database.connection import get_db
from ..middleware.auth_middleware import require_admin_actor
from ..services.admin_ai_fallbacks_service import ai_fallbacks_snapshot
from ..services.admin_audit_service import AdminActor

router = APIRouter()


@router.get("/admin/analytics/ai-fallbacks")
async def get_admin_ai_fallbacks(
    days: int = Query(30, ge=1, le=365),
    plan: Optional[str] = Query(None, max_length=50),
    feature: Optional[str] = Query(None, max_length=120),
    provider: Optional[str] = Query(None, max_length=64),
    model: Optional[str] = Query(None, max_length=160),
    db: AsyncSession = Depends(get_db),
    _: AdminActor = Depends(require_admin_actor),
) -> dict[str, Any]:
    """Return aggregate model-routing/fallback rates and dimensions."""
    try:
        return await ai_fallbacks_snapshot(
            db,
            days=days,
            plan=plan,
            feature=feature,
            provider=provider,
            model=model,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
