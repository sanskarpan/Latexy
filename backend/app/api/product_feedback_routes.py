"""Product feedback intake, admin triage inbox and CSV export (issue #2160).

The customer route is authenticated and rate-limited. Admin read endpoints are
gated by ``require_admin_or_support`` (support is read-only); triage mutations
and CSV export require ``require_admin_actor``. Validation, sanitization,
consent verification, tenant resolution, optimistic concurrency and audit live
in :mod:`app.services.product_feedback_service`.
"""

from __future__ import annotations

from datetime import date
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ..database.connection import get_db
from ..middleware.auth_middleware import (
    get_current_user_required,
    require_admin_actor,
    require_admin_or_support,
)
from ..middleware.rate_limiting import client_ip_id
from ..services import product_feedback_service as service
from ..services.admin_audit_service import AdminActor

router = APIRouter(tags=["feedback"])
admin_router = APIRouter(prefix="/admin/feedback", tags=["admin-feedback"])

FeedbackCategory = Literal[
    "bug", "feature_request", "ux", "performance", "billing", "other"
]
FeedbackStatus = Literal[
    "new", "triaged", "in_progress", "resolved", "closed", "duplicate"
]
Reason = Annotated[str, StringConstraints(strip_whitespace=True, min_length=3, max_length=1000)]


class FeedbackCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    category: FeedbackCategory
    message: str = Field(min_length=1, max_length=20_000)
    route: str | None = Field(default=None, max_length=512)
    analytics_session_id: str | None = Field(default=None, max_length=256)
    consent_anonymous_id: str | None = Field(default=None, max_length=256)
    consent_session_id: str | None = Field(default=None, max_length=256)


class FeedbackUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_version: int = Field(ge=1)
    status: FeedbackStatus | None = None
    assignee_user_id: str | None = None
    tags: list[str] | None = None
    reason: Reason
    confirm: bool = False


def _http(exc: Exception) -> HTTPException:
    if isinstance(exc, service.FeedbackVersionConflict):
        return HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    if isinstance(exc, service.FeedbackPermissionError):
        return HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))
    if isinstance(exc, service.FeedbackError):
        return HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)
        )
    if isinstance(exc, KeyError):
        detail = str(exc.args[0]) if exc.args else "Feedback not found"
        return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=detail)
    return HTTPException(
        status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
        detail="The feedback request could not be validated",
    )


async def _run(db: AsyncSession, awaitable: Any) -> Any:
    try:
        return await awaitable
    except (
        service.FeedbackError,
        service.FeedbackVersionConflict,
        service.FeedbackPermissionError,
        KeyError,
    ) as exc:
        await db.rollback()
        raise _http(exc) from None
    except IntegrityError:
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="The feedback update conflicted with an existing change",
        ) from None


def _tenant_filter(tenant_id: UUID | None, tenant: UUID | None) -> UUID | None:
    if tenant_id is not None and tenant is not None and tenant_id != tenant:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="tenant and tenant_id must match when both are provided",
        )
    return tenant_id or tenant


@router.post("/feedback", status_code=status.HTTP_201_CREATED)
async def create_feedback(
    body: FeedbackCreateRequest,
    request: Request,
    user_id: str = Depends(get_current_user_required),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    if not await service.allow_feedback_intake(user_id, client_ip_id(request)):
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many feedback submissions; please try again later.",
            headers={"Retry-After": "60"},
        )
    try:
        return await service.submit_feedback(
            db,
            user_id=user_id,
            category=body.category,
            message=body.message,
            route=body.route,
            analytics_session_id=body.analytics_session_id,
            consent_anonymous_id=body.consent_anonymous_id,
            consent_session_id=body.consent_session_id,
        )
    except service.FeedbackError as exc:
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=str(exc),
        ) from None


@admin_router.get("")
async def list_admin_feedback(
    status_filter: str | None = Query(default=None, alias="status", max_length=32),
    assignee: str | None = Query(default=None, max_length=64),
    tag: str | None = Query(default=None, max_length=64),
    category: str | None = Query(default=None, max_length=32),
    tenant_id: UUID | None = Query(default=None),
    tenant: UUID | None = Query(default=None),
    start_date: date | None = Query(default=None),
    end_date: date | None = Query(default=None),
    search: str | None = Query(default=None, max_length=200),
    limit: int = Query(default=service.DEFAULT_PAGE_SIZE, ge=1, le=service.MAX_PAGE_SIZE),
    offset: int = Query(default=0, ge=0),
    db: AsyncSession = Depends(get_db),
    actor: AdminActor = Depends(require_admin_or_support),
) -> dict[str, Any]:
    tenant_ref = _tenant_filter(tenant_id, tenant)
    return await _run(
        db,
        service.list_feedback(
            db,
            actor=actor,
            status=status_filter,
            assignee=assignee,
            tag=tag,
            category=category,
            tenant_id=tenant_ref,
            start_date=start_date,
            end_date=end_date,
            search=search,
            limit=limit,
            offset=offset,
        ),
    )


@admin_router.get("/export.csv")
async def export_admin_feedback_csv(
    request: Request,
    status_filter: str | None = Query(default=None, alias="status", max_length=32),
    assignee: str | None = Query(default=None, max_length=64),
    tag: str | None = Query(default=None, max_length=64),
    category: str | None = Query(default=None, max_length=32),
    tenant_id: UUID | None = Query(default=None),
    tenant: UUID | None = Query(default=None),
    start_date: date | None = Query(default=None),
    end_date: date | None = Query(default=None),
    search: str | None = Query(default=None, max_length=200),
    db: AsyncSession = Depends(get_db),
    actor: AdminActor = Depends(require_admin_actor),
) -> Response:
    tenant_ref = _tenant_filter(tenant_id, tenant)
    if not await service.allow_feedback_export(actor.user_id):
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many feedback export requests; retry shortly.",
            headers={"Retry-After": "60"},
        )
    result = await _run(
        db,
        service.export_feedback_csv(
            db,
            actor=actor,
            status=status_filter,
            assignee=assignee,
            tag=tag,
            category=category,
            tenant_id=tenant_ref,
            start_date=start_date,
            end_date=end_date,
            search=search,
            request=request,
        ),
    )
    return Response(
        content=result["content"],
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{result["filename"]}"',
            "Cache-Control": "private, no-store",
            "Pragma": "no-cache",
            "X-Content-Type-Options": "nosniff",
            "X-Export-Row-Count": str(result["row_count"]),
            "X-Export-Truncated": "true" if result["truncated"] else "false",
        },
    )


@admin_router.get("/{feedback_id}")
async def get_admin_feedback(
    feedback_id: UUID,
    db: AsyncSession = Depends(get_db),
    actor: AdminActor = Depends(require_admin_or_support),
) -> dict[str, Any]:
    return await _run(
        db, service.get_feedback(db, feedback_id=str(feedback_id), actor=actor)
    )


@admin_router.patch("/{feedback_id}")
async def update_admin_feedback(
    feedback_id: UUID,
    body: FeedbackUpdateRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    actor: AdminActor = Depends(require_admin_actor),
) -> dict[str, Any]:
    changes = body.model_dump(exclude_unset=True)
    return await _run(
        db,
        service.update_feedback(
            db,
            actor=actor,
            feedback_id=str(feedback_id),
            expected_version=body.expected_version,
            changes=changes,
            reason=body.reason,
            request=request,
        ),
    )
