"""Admin-only rate-limit operations dashboard and advisory review workflow.

Read-only telemetry: aggregated 429 rates by allowlisted route/bucket, hashed
and truncated top client ids, BYOK operation limits and bounded recent request
ids. Review decisions are advisory only, audited, and never mutate rate-limit
counters, limiter configuration or allowlists. Raw IP addresses, tokens and user
agents are neither stored nor returned.
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)
from sqlalchemy.ext.asyncio import AsyncSession

from ..database.connection import get_db
from ..middleware.auth_middleware import require_admin_actor
from ..services import rate_limit_metrics_service
from ..services.admin_audit_service import AdminActor
from ..services.rate_limit_metrics_service import (
    ALLOWED_ROUTE_BUCKETS,
    RateLimitReviewError,
    validate_review_reason_text,
)

router = APIRouter()

ClientHash = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=12, max_length=12, pattern=r"^[0-9a-f]{12}$"),
]
ReviewReason = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=3, max_length=500),
]


class RateLimitReviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    client_hash: ClientHash
    route_bucket: str = Field(min_length=1, max_length=64)
    window: Literal["minute", "hour"]
    bucket_start: datetime
    decision: Literal["false_positive", "expected"]
    reason: ReviewReason
    confirm: bool

    @field_validator("route_bucket")
    @classmethod
    def _validate_route_bucket(cls, value: str) -> str:
        if value not in ALLOWED_ROUTE_BUCKETS:
            raise ValueError("route_bucket must be an allowlisted route/bucket label")
        return value

    @field_validator("confirm")
    @classmethod
    def _require_confirm(cls, value: bool) -> bool:
        if value is not True:
            raise ValueError("confirm=true is required for a review decision")
        return value

    @field_validator("reason")
    @classmethod
    def _validate_reason(cls, value: str) -> str:
        return validate_review_reason_text(value)

    @model_validator(mode="after")
    def _validate_bucket_alignment(self) -> "RateLimitReviewRequest":
        rate_limit_metrics_service._validate_bucket_start(
            self.window, self.bucket_start
        )
        return self


@router.get("/admin/operations/rate-limits")
async def get_admin_rate_limits(
    window: Literal["minute", "hour"] = Query(default="minute"),
    _: AdminActor = Depends(require_admin_actor),
) -> dict[str, Any]:
    """Return aggregated rate-limit metrics for the current window bucket."""
    return await rate_limit_metrics_service.get_dashboard(window)


@router.get("/admin/operations/rate-limits/reviews")
async def list_admin_rate_limit_reviews(
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    db: AsyncSession = Depends(get_db),
    _: AdminActor = Depends(require_admin_actor),
) -> dict[str, Any]:
    """List recent audited advisory review decisions without raw identifiers."""
    return await rate_limit_metrics_service.list_reviews(
        db, limit=limit, offset=offset
    )


@router.post("/admin/operations/rate-limits/reviews")
async def create_admin_rate_limit_review(
    body: RateLimitReviewRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    actor: AdminActor = Depends(require_admin_actor),
) -> dict[str, Any]:
    """Record an advisory review decision in the append-only audit log."""
    try:
        return await rate_limit_metrics_service.create_review(
            db,
            client_hash=body.client_hash,
            route_bucket=body.route_bucket,
            window=body.window,
            bucket_start=body.bucket_start,
            decision=body.decision,
            reason=body.reason,
            confirm=body.confirm,
            actor=actor,
            request=request,
        )
    except RateLimitReviewError as exc:
        await db.rollback()
        raise HTTPException(
            status_code=422,
            detail={"code": "rate_limit_review_invalid", "message": str(exc)},
        ) from None
