"""Developer API key management routes (Feature 21)."""

from __future__ import annotations

from typing import List, Optional

from fastapi import Depends, HTTPException, Response, status
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..core.config import get_developer_api_daily_limit
from ..database.connection import get_db
from ..database.models import DeveloperAPIKey, User
from ..middleware.auth_middleware import get_current_user_required
from ..middleware.capability_router import CapabilityRouter as APIRouter
from ..middleware.entitlements import require_feature
from ..services.developer_key_service import (
    USAGE_HISTORY_CACHE_SECONDS,
    developer_key_service,
    rate_limit_headers,
)
from ..services.entitlement_service import entitlement_service

router = APIRouter(prefix="/developer", tags=["developer"])

VALID_SCOPES = {"compile", "optimize", "ats", "export"}


def _normalize_name(value: str) -> str:
    name = value.strip()
    if not name:
        raise ValueError("Key name must contain at least one visible character")
    return name


class DeveloperKeyResponse(BaseModel):
    id: str
    name: str
    key_prefix: str
    last_used_at: Optional[str] = None
    request_count: int
    is_active: bool
    scopes: List[str]
    created_at: str


class DeveloperKeyCreateRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=100)
    scopes: Optional[List[str]] = None

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str) -> str:
        return _normalize_name(value)

    @field_validator("scopes")
    @classmethod
    def validate_scopes(cls, value: Optional[List[str]]) -> Optional[List[str]]:
        # Omitted means "use the documented default"; an explicitly empty list
        # must never silently grant every scope.
        if value is None:
            return None
        cleaned = list(dict.fromkeys(scope.strip() for scope in value if scope.strip()))
        if not cleaned:
            raise ValueError(f"At least one scope is required; choose from {sorted(VALID_SCOPES)}")
        invalid = sorted(set(cleaned) - VALID_SCOPES)
        if invalid:
            raise ValueError(f"Invalid scopes: {invalid}. Choose from {sorted(VALID_SCOPES)}")
        return cleaned


class DeveloperKeyCreateResponse(DeveloperKeyResponse):
    full_key: str


class DeveloperKeyRenameRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=100)

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str) -> str:
        return _normalize_name(value)


class DeveloperUsagePoint(BaseModel):
    date: str
    count: int


class DeveloperUsageResponse(BaseModel):
    plan_id: str
    daily_limit: int
    history: List[DeveloperUsagePoint]


def _key_to_response(key: DeveloperAPIKey) -> DeveloperKeyResponse:
    return DeveloperKeyResponse(
        id=key.id,
        name=key.name,
        key_prefix=key.key_prefix,
        last_used_at=key.last_used_at.isoformat() if key.last_used_at else None,
        request_count=int(key.request_count or 0),
        is_active=bool(key.is_active),
        scopes=list(key.scopes or []),
        created_at=key.created_at.isoformat(),
    )


async def _get_user_plan(db: AsyncSession, user_id: str) -> str:
    result = await db.execute(select(User.subscription_plan).where(User.id == user_id))
    stored_plan = result.scalar_one_or_none()
    return await entitlement_service.resolve_effective_plan_id(user_id, stored_plan)


async def _usage_headers(db: AsyncSession, user_id: str) -> dict[str, str]:
    """Return the current developer daily-budget headers for a user."""
    plan_id = await _get_user_plan(db, user_id)
    snapshot = await developer_key_service.get_usage_snapshot(user_id, plan_id)
    return rate_limit_headers(snapshot["limit"], snapshot["count"])


@router.get("/keys", response_model=List[DeveloperKeyResponse])
async def list_developer_keys(
    response: Response,
    user_id: str = Depends(get_current_user_required),
    db: AsyncSession = Depends(get_db),
):
    headers = await _usage_headers(db, user_id)
    response.headers.update(headers)
    result = await db.execute(
        select(DeveloperAPIKey)
        .where(DeveloperAPIKey.user_id == user_id)
        .order_by(DeveloperAPIKey.created_at.desc())
    )
    return [_key_to_response(key) for key in result.scalars().all()]


@router.get("/usage", response_model=DeveloperUsageResponse)
async def get_developer_usage(
    response: Response,
    user_id: str = Depends(get_current_user_required),
    db: AsyncSession = Depends(get_db),
):
    plan_id = await _get_user_plan(db, user_id)
    limit = get_developer_api_daily_limit(plan_id)
    history = await developer_key_service.get_usage_history(
        user_id,
        ttl_seconds=USAGE_HISTORY_CACHE_SECONDS,
    )
    used_today = history[-1]["count"] if history else 0
    response.headers.update(rate_limit_headers(limit, used_today))
    return DeveloperUsageResponse(
        plan_id=plan_id,
        daily_limit=limit,
        history=[DeveloperUsagePoint(**point) for point in history],
    )


@router.post(
    "/keys",
    response_model=DeveloperKeyCreateResponse,
    status_code=201,
    dependencies=[Depends(require_feature("developer_api"))],
)
async def create_developer_key(
    body: DeveloperKeyCreateRequest,
    response: Response,
    user_id: str = Depends(get_current_user_required),
    db: AsyncSession = Depends(get_db),
):
    # NOTE: developer API access is intentionally available on all plans (free
    # included) with per-plan daily limits (get_developer_api_daily_limit). The
    # plan config's apiAccess flag is a UI hint, not a hard backend gate; making
    # it a gate here would break the tested free-tier developer API. Restricting
    # the API to paid plans is a product decision, not a bug fix.
    count_result = await db.execute(
        select(func.count())
        .select_from(DeveloperAPIKey)
        .where(
            DeveloperAPIKey.user_id == user_id,
            DeveloperAPIKey.is_active.is_(True),
        )
    )
    if int(count_result.scalar_one() or 0) >= developer_key_service.MAX_KEYS_PER_USER:
        raise HTTPException(status_code=400, detail="Maximum of 5 active developer API keys reached")

    scopes = body.scopes if body.scopes is not None else list(developer_key_service.DEFAULT_SCOPES)
    if not scopes or any(scope not in VALID_SCOPES for scope in scopes):
        raise HTTPException(status_code=422, detail=f"Scopes must be drawn from {sorted(VALID_SCOPES)}")

    full_key, key_hash, key_prefix = developer_key_service.generate_api_key()
    key = DeveloperAPIKey(
        user_id=user_id,
        key_hash=key_hash,
        key_prefix=key_prefix,
        name=body.name,
        scopes=scopes,
    )
    db.add(key)
    await db.commit()
    await db.refresh(key)

    headers = await _usage_headers(db, user_id)
    response.headers.update(headers)
    payload = _key_to_response(key).model_dump()
    return DeveloperKeyCreateResponse(**payload, full_key=full_key)


@router.patch("/keys/{key_id}", response_model=DeveloperKeyResponse)
async def rename_developer_key(
    key_id: str,
    body: DeveloperKeyRenameRequest,
    response: Response,
    user_id: str = Depends(get_current_user_required),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(
        select(DeveloperAPIKey).where(
            DeveloperAPIKey.id == key_id,
            DeveloperAPIKey.user_id == user_id,
        )
    )
    key = result.scalar_one_or_none()
    if not key:
        raise HTTPException(status_code=404, detail="Developer API key not found")

    key.name = body.name
    await db.commit()
    await db.refresh(key)
    headers = await _usage_headers(db, user_id)
    response.headers.update(headers)
    return _key_to_response(key)


@router.delete("/keys/{key_id}", status_code=status.HTTP_204_NO_CONTENT)
async def revoke_developer_key(
    key_id: str,
    user_id: str = Depends(get_current_user_required),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(
        select(DeveloperAPIKey).where(
            DeveloperAPIKey.id == key_id,
            DeveloperAPIKey.user_id == user_id,
        )
    )
    key = result.scalar_one_or_none()
    if not key:
        raise HTTPException(status_code=404, detail="Developer API key not found")

    key.is_active = False
    await db.commit()
    headers = await _usage_headers(db, user_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT, headers=headers)
