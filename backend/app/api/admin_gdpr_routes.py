"""Admin legal-review queue for GDPR deletion requests.

Review and execution are deliberately separate: approving a deletion does not
run it, and execution requires an approved review plus no active legal hold.
Every mutation writes an append-only admin audit row with actor, target user,
request id and request context. Legal holds and case exports are counsel-only
(``/legal/*`` with ``require_legal_actor``); the old admin hold routes were
removed, so admin callers receive 404 there and 403 on counsel routes.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, StringConstraints
from sqlalchemy.ext.asyncio import AsyncSession

from ..database.connection import get_db
from ..middleware.auth_middleware import require_admin_actor
from ..services import gdpr_service
from ..services.admin_approval_service import ApprovalError
from ..services.admin_audit_service import AdminActor

router = APIRouter(prefix="/admin/gdpr", tags=["admin", "gdpr"])

ReviewNote = Annotated[str, StringConstraints(strip_whitespace=True, min_length=3, max_length=2000)]
ExecuteNote = Annotated[str, StringConstraints(strip_whitespace=True, max_length=2000)]


class ReviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    decision: Literal["approved", "rejected"]
    note: ReviewNote


class ExecuteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    note: ExecuteNote | None = None


def _http_error(exc: gdpr_service.GdprError) -> HTTPException:
    detail: dict[str, Any] = {"code": exc.code, "message": exc.message}
    if isinstance(exc, gdpr_service.GdprLegalHoldBlocked):
        detail["request"] = exc.request_payload
    return HTTPException(status_code=exc.status_code, detail=detail)


def _workflow_error(exc: Exception) -> HTTPException:
    if isinstance(exc, ApprovalError):
        detail: dict[str, Any] = {"code": exc.code, "message": str(exc)}
        if exc.details:
            detail.update(exc.details)
        return HTTPException(status_code=exc.status_code, detail=detail)
    if isinstance(exc, gdpr_service.GdprError):
        return _http_error(exc)
    raise exc


@router.get("/requests")
async def list_gdpr_requests(
    status: str | None = Query(default=None, max_length=24),
    request_type: Literal["export", "deletion"] | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    db: AsyncSession = Depends(get_db),
    _: AdminActor = Depends(require_admin_actor),
) -> dict[str, Any]:
    return await gdpr_service.list_admin_requests(
        db,
        status=status,
        request_type=request_type,
        limit=limit,
        offset=offset,
    )


@router.post("/requests/{request_id}/review")
async def review_gdpr_request(
    request_id: UUID,
    body: ReviewRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    actor: AdminActor = Depends(require_admin_actor),
) -> dict[str, Any]:
    try:
        return await gdpr_service.review_request(
            db,
            request_id=str(request_id),
            decision=body.decision,
            note=body.note,
            actor=actor,
            request=request,
        )
    except (gdpr_service.GdprError, ApprovalError) as exc:
        raise _workflow_error(exc) from None


@router.post("/requests/{request_id}/execute")
async def execute_gdpr_deletion(
    request_id: UUID,
    request: Request,
    body: ExecuteRequest | None = None,
    db: AsyncSession = Depends(get_db),
    actor: AdminActor = Depends(require_admin_actor),
) -> dict[str, Any]:
    try:
        return await gdpr_service.execute_deletion(
            db,
            request_id=str(request_id),
            actor=actor,
            note=body.note if body else None,
            request=request,
        )
    except (gdpr_service.GdprError, ApprovalError) as exc:
        raise _workflow_error(exc) from None
