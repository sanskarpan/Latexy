"""Admin-only campaign cost ledger and aggregate ROI reporting (issue #2070).

All routes require an admin actor. Cost entries carry only campaign/source,
period, minor-unit spend, currency, and bounded notes; no customer identifiers
or payment credentials are accepted or returned. Every mutation and import
writes an ``admin_audit_log`` record with before/after state.
"""

from __future__ import annotations

from datetime import date
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, ConfigDict, Field, StrictInt, StringConstraints
from sqlalchemy.ext.asyncio import AsyncSession

from ..core.logging import get_logger
from ..database.connection import get_db
from ..middleware.auth_middleware import require_admin_actor
from ..services import campaign_cost_service as service
from ..services.admin_audit_service import AdminActor

logger = get_logger(__name__)

router = APIRouter(prefix="/admin/analytics", tags=["admin-analytics"])

Reason = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=3, max_length=500)
]


class CampaignCostPayload(BaseModel):
    """Strict allowlisted cost fields; unknown or PII fields are rejected."""

    model_config = ConfigDict(extra="forbid")

    campaign: str = Field(min_length=1, max_length=64)
    source: str | None = Field(default=None, max_length=64)
    period_start: date
    period_end: date
    spend_minor: StrictInt = Field(gt=0, le=service.MAX_SPEND_MINOR)
    currency: str = Field(default="INR", min_length=3, max_length=3)
    notes: str | None = Field(default=None, max_length=service.MAX_NOTES_LENGTH)


class CampaignCostCreateRequest(CampaignCostPayload):
    reason: str | None = Field(default=None, max_length=500)


class CampaignCostUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    campaign: str | None = Field(default=None, min_length=1, max_length=64)
    source: str | None = Field(default=None, max_length=64)
    period_start: date | None = None
    period_end: date | None = None
    spend_minor: StrictInt | None = Field(
        default=None, gt=0, le=service.MAX_SPEND_MINOR
    )
    currency: str | None = Field(default=None, min_length=3, max_length=3)
    notes: str | None = Field(default=None, max_length=service.MAX_NOTES_LENGTH)
    reason: Reason


class CampaignCostImportRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    rows: list[CampaignCostPayload] = Field(
        min_length=1, max_length=service.MAX_IMPORT_ROWS
    )
    reason: str | None = Field(default=None, max_length=500)


def _error(exc: Exception) -> HTTPException:
    if isinstance(exc, service.CampaignCostConflict):
        return HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail=str(exc)
        )
    if isinstance(exc, KeyError):
        detail = str(exc.args[0]) if exc.args else "Campaign cost not found"
        return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=detail)
    if isinstance(exc, ValueError):
        return HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)
        )
    logger.exception("Unexpected campaign cost operation error")
    return HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail="Campaign cost operation could not be completed",
    )


@router.get("/campaign-costs")
async def list_admin_campaign_costs(
    campaign: str | None = Query(default=None, max_length=64),
    currency: str | None = Query(default=None, min_length=3, max_length=3),
    start_date: date | None = Query(default=None),
    end_date: date | None = Query(default=None),
    limit: int = Query(100, ge=1, le=service.MAX_LIST_LIMIT),
    offset: int = Query(0, ge=0),
    db: AsyncSession = Depends(get_db),
    _: AdminActor = Depends(require_admin_actor),
) -> dict[str, Any]:
    """List manually entered or imported cost entries for correction."""

    try:
        return await service.list_entries(
            db,
            campaign=campaign,
            currency=currency,
            start_date=start_date,
            end_date=end_date,
            limit=limit,
            offset=offset,
        )
    except Exception as exc:
        raise _error(exc) from exc


@router.post("/campaign-costs", status_code=status.HTTP_201_CREATED)
async def create_admin_campaign_cost(
    body: CampaignCostCreateRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    actor: AdminActor = Depends(require_admin_actor),
) -> dict[str, Any]:
    """Create one audited paid-media cost entry."""

    payload = body.model_dump(exclude={"reason"})
    try:
        return await service.create_entry(
            db,
            actor=actor,
            request=request,
            payload=payload,
            reason=body.reason,
        )
    except Exception as exc:
        raise _error(exc) from exc


@router.post("/campaign-costs/import", status_code=status.HTTP_201_CREATED)
async def import_admin_campaign_costs(
    body: CampaignCostImportRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    actor: AdminActor = Depends(require_admin_actor),
) -> dict[str, Any]:
    """Atomically import a bounded batch of cost rows with audit records."""

    try:
        return await service.import_entries(
            db,
            actor=actor,
            request=request,
            rows=[row.model_dump() for row in body.rows],
            reason=body.reason,
        )
    except Exception as exc:
        raise _error(exc) from exc


@router.patch("/campaign-costs/{cost_id}")
async def update_admin_campaign_cost(
    cost_id: str,
    body: CampaignCostUpdateRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    actor: AdminActor = Depends(require_admin_actor),
) -> dict[str, Any]:
    """Correct a cost entry; requires a reason and writes before/after audit."""

    updates = body.model_dump(exclude_unset=True, exclude={"reason"})
    try:
        return await service.update_entry(
            db,
            actor=actor,
            request=request,
            entry_id=cost_id,
            updates=updates,
            reason=body.reason,
        )
    except Exception as exc:
        raise _error(exc) from exc


@router.delete("/campaign-costs/{cost_id}")
async def delete_admin_campaign_cost(
    cost_id: str,
    request: Request,
    reason: str = Query(..., min_length=3, max_length=500),
    db: AsyncSession = Depends(get_db),
    actor: AdminActor = Depends(require_admin_actor),
) -> dict[str, Any]:
    """Delete a cost entry with a required reason and audit snapshot."""

    try:
        return await service.delete_entry(
            db,
            actor=actor,
            request=request,
            entry_id=cost_id,
            reason=reason,
        )
    except Exception as exc:
        raise _error(exc) from exc


@router.get("/campaign-roi")
async def get_admin_campaign_roi(
    days: int = Query(30, ge=1, le=366),
    start_date: date | None = Query(default=None),
    end_date: date | None = Query(default=None),
    currency: str | None = Query(default=None, min_length=3, max_length=3),
    include_internal: bool = Query(False),
    db: AsyncSession = Depends(get_db),
    _: AdminActor = Depends(require_admin_actor),
) -> dict[str, Any]:
    """Aggregate spend, attributed signups, paid conversions, revenue and ROI."""

    try:
        return await service.report(
            db,
            days=days,
            start_date=start_date,
            end_date=end_date,
            currency=currency,
            include_internal=include_internal,
        )
    except Exception as exc:
        raise _error(exc) from exc
