"""Authenticated privacy propagation endpoints (#2172)."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from ..database.connection import get_db
from ..middleware.auth_middleware import get_current_user_required
from ..services import posthog_cdp_service

router = APIRouter(prefix="/account/privacy", tags=["privacy"])


@router.post("/analytics-opt-out", status_code=status.HTTP_202_ACCEPTED)
async def record_analytics_opt_out(
    response: Response,
    user_id: str = Depends(get_current_user_required),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Idempotently enqueue PostHog opt-out propagation for the signed-in user."""

    response.headers["Cache-Control"] = "no-store"
    await posthog_cdp_service.enqueue_opt_out_job(
        db,
        user_id=user_id,
        requested_by="account_self",
        commit=True,
    )
    return {"status": "accepted", "action": "opt_out", "queued": True}
