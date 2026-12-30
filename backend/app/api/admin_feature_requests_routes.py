"""Admin feature request moderation, merge and soft-delete routes."""

from __future__ import annotations

from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ..database.connection import get_db
from ..middleware.auth_middleware import require_admin_actor
from ..services import feature_requests_service as service
from ..services.admin_audit_service import AdminActor

router = APIRouter(tags=["admin-feature-requests"])

FeatureRequestStatus = Literal[
    "open",
    "under_review",
    "planned",
    "in_progress",
    "completed",
    "declined",
    "duplicate",
]
FeatureRequestVisibility = Literal["public", "tenant"]
AdminSort = Literal["new", "top", "updated", "status"]
Reason = Annotated[str, StringConstraints(strip_whitespace=True, min_length=3, max_length=1000)]


class FeatureRequestUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_version: int = Field(ge=1)
    status: FeatureRequestStatus | None = None
    title: str | None = Field(default=None, max_length=160)
    body: str | None = Field(default=None, max_length=4000)
    visibility: FeatureRequestVisibility | None = None
    tenant_id: UUID | None = None
    reason: Reason
    confirm: bool | None = None


class FeatureRequestMergeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    target_request_id: UUID
    expected_version: int = Field(ge=1)
    reason: Reason
    confirm: Literal[True]


class FeatureRequestDeleteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_version: int | None = Field(default=None, ge=1)
    version: int | None = Field(default=None, ge=1)
    reason: Reason
    confirm: bool | None = None


def _http(exc: Exception) -> HTTPException:
    if isinstance(exc, service.FeatureRequestVersionConflict):
        return HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    if isinstance(exc, service.FeatureRequestConflict):
        return HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    if isinstance(exc, service.FeatureRequestForbidden):
        return HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))
    if isinstance(exc, (service.FeatureRequestNotFound, KeyError)):
        detail = str(exc.args[0]) if isinstance(exc, KeyError) and exc.args else str(exc)
        return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=detail)
    if isinstance(exc, service.FeatureRequestsError):
        return HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)
        )
    return HTTPException(
        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
        detail="The feature request action could not be validated",
    )


async def _run(db: AsyncSession, awaitable: Any) -> Any:
    try:
        return await awaitable
    except (
        service.FeatureRequestsError,
        service.FeatureRequestNotFound,
        service.FeatureRequestForbidden,
        service.FeatureRequestConflict,
        service.FeatureRequestVersionConflict,
        KeyError,
    ) as exc:
        await db.rollback()
        raise _http(exc) from None
    except IntegrityError:
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="That feature request conflicts with an existing row",
        ) from None
    except DBAPIError as exc:
        await db.rollback()
        orig = getattr(exc, "orig", None)
        code = getattr(orig, "sqlstate", None) or getattr(orig, "pgcode", None)
        if code in ("40P01", "40001"):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Feature request changed concurrently; please retry",
            ) from None
        raise


@router.get("/admin/feature-requests")
async def list_admin_feature_requests(
    status_filter: FeatureRequestStatus | None = Query(default=None, alias="status"),
    visibility: FeatureRequestVisibility | None = Query(default=None),
    tenant_id: UUID | None = Query(default=None),
    author_user_id: UUID | None = Query(default=None),
    tenant: str | None = Query(default=None),
    author: str | None = Query(default=None),
    search: str | None = Query(default=None),
    sort: AdminSort = Query(default="new"),
    include_deleted: bool = Query(default=False),
    limit: int = Query(default=service.DEFAULT_PAGE_SIZE, ge=1, le=service.MAX_PAGE_SIZE),
    offset: int = Query(default=0, ge=0),
    db: AsyncSession = Depends(get_db),
    actor: AdminActor = Depends(require_admin_actor),
) -> dict[str, Any]:
    return await _run(
        db,
        service.list_admin_feature_requests(
            db,
            actor=actor,
            status=status_filter,
            visibility=visibility,
            tenant_id=str(tenant_id) if tenant_id else tenant,
            author_user_id=str(author_user_id) if author_user_id else author,
            search=search,
            sort=sort,
            include_deleted=include_deleted,
            limit=limit,
            offset=offset,
        ),
    )


@router.get("/admin/feature-requests/merge-targets")
async def list_admin_feature_request_merge_targets(
    source_request_id: UUID = Query(...),
    search: str | None = Query(default=None),
    limit: int = Query(default=100, ge=1, le=service.MAX_PAGE_SIZE),
    db: AsyncSession = Depends(get_db),
    actor: AdminActor = Depends(require_admin_actor),
) -> dict[str, Any]:
    return await _run(
        db,
        service.list_merge_targets(
            db,
            actor=actor,
            source_request_id=str(source_request_id),
            search=search,
            limit=limit,
        ),
    )


@router.patch("/admin/feature-requests/{request_id}")
async def update_admin_feature_request(
    request_id: UUID,
    body: FeatureRequestUpdateRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    actor: AdminActor = Depends(require_admin_actor),
) -> dict[str, Any]:
    changes = body.model_dump(exclude_unset=True)
    return await _run(
        db,
        service.update_feature_request(
            db,
            actor=actor,
            request_id=str(request_id),
            expected_version=body.expected_version,
            changes=changes,
            reason=body.reason,
            request=request,
        ),
    )


@router.post("/admin/feature-requests/{request_id}/merge")
async def merge_admin_feature_request(
    request_id: UUID,
    body: FeatureRequestMergeRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    actor: AdminActor = Depends(require_admin_actor),
) -> dict[str, Any]:
    return await _run(
        db,
        service.merge_feature_requests(
            db,
            actor=actor,
            source_request_id=str(request_id),
            target_request_id=str(body.target_request_id),
            expected_version=body.expected_version,
            reason=body.reason,
            confirm=body.confirm,
            request=request,
        ),
    )


@router.delete("/admin/feature-requests/{request_id}")
async def delete_admin_feature_request(
    request: Request,
    request_id: UUID,
    body: FeatureRequestDeleteRequest | None = Body(default=None),
    version: int | None = Query(default=None, ge=1),
    confirm: bool | None = Query(default=None),
    reason: str | None = Query(default=None),
    db: AsyncSession = Depends(get_db),
    actor: AdminActor = Depends(require_admin_actor),
) -> dict[str, Any]:
    if body is not None:
        expected_version = body.expected_version if body.expected_version is not None else body.version
        delete_reason = body.reason
        delete_confirm = body.confirm
    else:
        expected_version = version
        delete_reason = reason
        delete_confirm = confirm
    if expected_version is None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="expected_version is required",
        )
    if delete_reason is None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="reason is required",
        )
    return await _run(
        db,
        service.delete_feature_request(
            db,
            actor=actor,
            request_id=str(request_id),
            expected_version=expected_version,
            reason=delete_reason,
            confirm=delete_confirm,
            request=request,
        ),
    )
