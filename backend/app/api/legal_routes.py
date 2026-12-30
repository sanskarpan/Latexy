"""Counsel-only legal cases, scoped holds and single-use case exports (#2142).

Every endpoint is gated by ``require_legal_actor``: verified Better Auth
session with stored role ``legal`` (no ADMIN_EMAIL fallback, no legacy JWT).
"""

from __future__ import annotations

from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, StringConstraints
from sqlalchemy.ext.asyncio import AsyncSession

from ..database.connection import get_db
from ..middleware.auth_middleware import require_legal_actor
from ..services import legal_service
from ..services.admin_audit_service import AdminActor

router = APIRouter(prefix="/legal", tags=["legal"])

CaseNumber = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)]
CaseTitle = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
Description = Annotated[str, StringConstraints(strip_whitespace=True, max_length=4000)]
Reason = Annotated[str, StringConstraints(strip_whitespace=True, min_length=5, max_length=2000)]


class LegalCaseCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    case_number: CaseNumber
    title: CaseTitle
    description: Description | None = None


class LegalHoldCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    scope_type: Literal["user", "resume", "payment"]
    scope_id: UUID
    reason: Reason


class LegalReasonRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: Reason


@router.get("/cases")
async def list_legal_cases(
    request: Request,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    db: AsyncSession = Depends(get_db),
    actor: AdminActor = Depends(require_legal_actor),
) -> dict[str, Any]:
    return await legal_service.list_cases(
        db,
        actor=actor,
        request=request,
        limit=limit,
        offset=offset,
    )


@router.post("/cases", status_code=201)
async def create_legal_case(
    body: LegalCaseCreateRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    actor: AdminActor = Depends(require_legal_actor),
) -> dict[str, Any]:
    return await legal_service.create_case(
        db,
        case_number=body.case_number,
        title=body.title,
        description=body.description,
        actor=actor,
        request=request,
    )


@router.get("/cases/{case_id}")
async def get_legal_case(
    case_id: UUID,
    request: Request,
    db: AsyncSession = Depends(get_db),
    actor: AdminActor = Depends(require_legal_actor),
) -> dict[str, Any]:
    return await legal_service.get_case(
        db,
        case_id=str(case_id),
        actor=actor,
        request=request,
    )


@router.post("/cases/{case_id}/holds", status_code=201)
async def place_legal_hold(
    case_id: UUID,
    body: LegalHoldCreateRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    actor: AdminActor = Depends(require_legal_actor),
) -> dict[str, Any]:
    return await legal_service.place_hold(
        db,
        case_id=str(case_id),
        scope_type=body.scope_type,
        scope_id=str(body.scope_id),
        reason=body.reason,
        actor=actor,
        request=request,
    )


@router.post("/holds/{hold_id}/release")
async def release_legal_hold(
    hold_id: UUID,
    body: LegalReasonRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    actor: AdminActor = Depends(require_legal_actor),
) -> dict[str, Any]:
    return await legal_service.release_hold(
        db,
        hold_id=str(hold_id),
        reason=body.reason,
        actor=actor,
        request=request,
    )


@router.post("/cases/{case_id}/exports", status_code=201)
async def create_legal_case_export(
    case_id: UUID,
    body: LegalReasonRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    actor: AdminActor = Depends(require_legal_actor),
) -> dict[str, Any]:
    return await legal_service.create_export(
        db,
        case_id=str(case_id),
        reason=body.reason,
        actor=actor,
        request=request,
    )


@router.post("/case-exports/{export_id}/revoke")
async def revoke_legal_case_export(
    export_id: UUID,
    body: LegalReasonRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    actor: AdminActor = Depends(require_legal_actor),
) -> dict[str, Any]:
    return await legal_service.revoke_export(
        db,
        export_id=str(export_id),
        reason=body.reason,
        actor=actor,
        request=request,
    )


@router.get("/case-exports/{export_id}/download")
async def download_legal_case_export(
    export_id: UUID,
    request: Request,
    x_legal_export_token: str | None = Header(
        default=None,
        alias="X-Legal-Export-Token",
        max_length=4096,
    ),
    db: AsyncSession = Depends(get_db),
    actor: AdminActor = Depends(require_legal_actor),
) -> Response:
    # The token is accepted only in a header — never a query parameter or path
    # segment — so proxy/access logs and browser history do not capture it.
    if not x_legal_export_token or not x_legal_export_token.strip():
        raise HTTPException(
            status_code=400,
            detail={
                "code": "missing_export_token",
                "message": "X-Legal-Export-Token header is required",
            },
        )
    filename, body, hashes = await legal_service.download_export(
        db,
        export_id=str(export_id),
        token=x_legal_export_token,
        actor=actor,
        request=request,
    )
    return Response(
        content=body,
        media_type="application/json",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
            "Pragma": "no-cache",
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "default-src 'none'; sandbox",
            **hashes,
        },
    )
