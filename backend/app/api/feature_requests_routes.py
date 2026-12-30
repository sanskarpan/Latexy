"""Public and authenticated feature request board HTTP surface."""

from __future__ import annotations

from typing import Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ..database.connection import get_db
from ..middleware.auth_middleware import (
    get_current_user_optional,
    get_current_user_required,
)
from ..services import feature_requests_service as service
from ..services import request_rate_limit as rate_limit_service

router = APIRouter(tags=["feature-requests"])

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
PublicSort = Literal["top", "new"]

CREATE_USER_LIMIT = 60
CREATE_IP_LIMIT = 600
CREATE_WINDOW_SECONDS = 3600
VOTE_USER_LIMIT = 120
VOTE_IP_LIMIT = 1200
VOTE_WINDOW_SECONDS = 60


async def allow_fixed_window_rate_limit(*args, **kwargs):
    """Route-level indirection keeps the shared helper reusable and testable."""
    return await rate_limit_service.allow_fixed_window_rate_limit(*args, **kwargs)


class FeatureRequestCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=5, max_length=160)
    body: str = Field(min_length=20, max_length=4000)
    visibility: FeatureRequestVisibility = "public"
    tenant_id: UUID | None = None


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
        detail="The feature request could not be validated",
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


def _rate_limited(bucket: str, window_seconds: int) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_429_TOO_MANY_REQUESTS,
        detail="Too many feature request actions; please try again later",
        headers={"Retry-After": str(window_seconds)},
    )


@router.get("/feature-requests")
async def list_feature_requests(
    status_filter: FeatureRequestStatus | None = Query(default=None, alias="status"),
    sort: PublicSort = Query(default="top"),
    limit: int = Query(default=service.DEFAULT_PAGE_SIZE, ge=1, le=service.MAX_PAGE_SIZE),
    offset: int = Query(default=0, ge=0),
    viewer_user_id: str | None = Depends(get_current_user_optional),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    return await _run(
        db,
        service.list_public_feature_requests(
            db,
            viewer_user_id=viewer_user_id,
            status=status_filter,
            sort=sort,
            limit=limit,
            offset=offset,
        ),
    )


@router.get("/feature-requests/tenant")
async def list_tenant_feature_requests(
    status_filter: FeatureRequestStatus | None = Query(default=None, alias="status"),
    sort: PublicSort = Query(default="top"),
    limit: int = Query(default=service.DEFAULT_PAGE_SIZE, ge=1, le=service.MAX_PAGE_SIZE),
    offset: int = Query(default=0, ge=0),
    user_id: str = Depends(get_current_user_required),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    return await _run(
        db,
        service.list_tenant_feature_requests(
            db,
            viewer_user_id=user_id,
            status=status_filter,
            sort=sort,
            limit=limit,
            offset=offset,
        ),
    )


@router.get("/feature-requests/{request_id}")
async def get_feature_request(
    request_id: UUID,
    viewer_user_id: str | None = Depends(get_current_user_optional),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    return await _run(
        db,
        service.get_public_feature_request(
            db, request_id=str(request_id), viewer_user_id=viewer_user_id
        ),
    )


@router.post("/feature-requests", status_code=status.HTTP_201_CREATED)
async def create_feature_request(
    body: FeatureRequestCreateRequest,
    request: Request,
    user_id: str = Depends(get_current_user_required),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    if not await allow_fixed_window_rate_limit(
        request,
        bucket="feature-request-create",
        user_id=user_id,
        user_limit=CREATE_USER_LIMIT,
        ip_limit=CREATE_IP_LIMIT,
        window_seconds=CREATE_WINDOW_SECONDS,
    ):
        raise _rate_limited("feature-request-create", CREATE_WINDOW_SECONDS)
    return await _run(
        db,
        service.create_feature_request(
            db,
            user_id=user_id,
            title=body.title,
            body=body.body,
            visibility=body.visibility,
            tenant_id=str(body.tenant_id) if body.tenant_id else None,
        ),
    )


@router.post("/feature-requests/{request_id}/vote")
async def vote_feature_request(
    request_id: UUID,
    request: Request,
    user_id: str = Depends(get_current_user_required),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    if not await allow_fixed_window_rate_limit(
        request,
        bucket="feature-request-vote",
        user_id=user_id,
        user_limit=VOTE_USER_LIMIT,
        ip_limit=VOTE_IP_LIMIT,
        window_seconds=VOTE_WINDOW_SECONDS,
    ):
        raise _rate_limited("feature-request-vote", VOTE_WINDOW_SECONDS)
    return await _run(
        db,
        service.vote_on_feature_request(
            db, request_id=str(request_id), user_id=user_id
        ),
    )
