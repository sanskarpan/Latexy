"""Connected employer/ATS outcome ingestion and admin integration management."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Annotated, Any, Optional

from fastapi import Depends, HTTPException, Request, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..core.logging import get_logger
from ..core.redis import get_redis_client
from ..database.connection import get_db
from ..database.models import EmployerIntegration
from ..middleware.auth_middleware import require_admin, require_admin_actor
from ..middleware.capability_router import CapabilityRouter as APIRouter
from ..services import application_outcome_service as outcomes
from ..services.admin_audit_service import AdminActor, record_admin_audit
from ..services.feature_flag_service import feature_flag_service
from ..utils.uuid_guard import ensure_uuid

router = APIRouter(tags=["employer-outcomes"])
logger = get_logger(__name__)

Reason = Annotated[str, StringConstraints(strip_whitespace=True, min_length=3, max_length=1000)]
EMPLOYER_RATE_LIMIT_PER_MINUTE = 60
_RATE_LIMIT_WINDOW_SECONDS = 120


class EmployerOutcomeEventInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    event_id: str = Field(..., min_length=1, max_length=128)
    type: str
    occurred_at: datetime
    reason_code: Optional[str] = Field(None, max_length=32)


class EmployerOutcomeBatchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    job_id: str | int
    external_application_id: Optional[str] = Field(None, max_length=128)
    applicant_email: Optional[str] = None
    events: list[EmployerOutcomeEventInput] = Field(..., min_length=1, max_length=50)


class EmployerIntegrationCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(..., min_length=1, max_length=120)
    provider: str
    company_token: str = Field(..., min_length=1, max_length=64)
    reason: Reason


class EmployerIntegrationRevokeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: Reason


def _unauthorized() -> HTTPException:
    return HTTPException(
        status_code=401,
        detail="Invalid employer credentials",
        headers={"WWW-Authenticate": "Bearer"},
    )


async def _authenticate(request: Request, db: AsyncSession) -> EmployerIntegration:
    header = request.headers.get("authorization") or ""
    parts = header.split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        raise _unauthorized()
    integration = await outcomes.authenticate_employer_integration(db, parts[1])
    if integration is None:
        raise _unauthorized()
    return integration


async def _enforce_rate_limit(integration_id: str) -> None:
    """Per-integration fixed-window Redis limiter; fail closed if unavailable."""
    minute_bucket = int(datetime.now(timezone.utc).timestamp() // 60)
    key = f"latexy:employer_outcomes:rate:{integration_id}:{minute_bucket}"
    try:
        redis = await get_redis_client()
        count = int(await redis.incr(key))
        if count == 1:
            await redis.expire(key, _RATE_LIMIT_WINDOW_SECONDS)
    except Exception as exc:
        logger.warning(
            "employer_outcome_rate_limit_unavailable",
            extra={"error_type": type(exc).__name__},
        )
        raise HTTPException(status_code=503, detail="Employer outcome ingestion is temporarily unavailable")
    if count > EMPLOYER_RATE_LIMIT_PER_MINUTE:
        raise HTTPException(status_code=429, detail="Employer outcome rate limit exceeded")


@router.post("/employer/v1/outcomes", status_code=status.HTTP_202_ACCEPTED)
async def ingest_employer_outcomes(
    body: EmployerOutcomeBatchRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    integration = await _authenticate(request, db)
    if not await feature_flag_service.get_flag("tracker_employer_outcomes", db):
        raise HTTPException(status_code=403, detail="Employer outcome ingestion is disabled")
    await _enforce_rate_limit(str(integration.id))

    external_id = (body.external_application_id or "").strip() or None
    raw_email = (body.applicant_email or "").strip() or None
    if bool(external_id) == bool(raw_email):
        raise HTTPException(
            status_code=422,
            detail="Provide exactly one of external_application_id or applicant_email",
        )
    email_hash: Optional[str] = None
    if raw_email is not None:
        # Hash immediately; raw applicant email is never persisted or logged.
        try:
            email_hash = outcomes.hash_applicant_email(raw_email)
        except outcomes.OutcomeValidationError as exc:
            raise HTTPException(status_code=422, detail=exc.message)
        finally:
            raw_email = None

    try:
        await outcomes.ingest_employer_events(
            db,
            integration=integration,
            job_id=body.job_id,
            events=[event.model_dump() for event in body.events],
            external_application_id=external_id,
            applicant_email_hash=email_hash,
        )
        await outcomes.touch_employer_integration(db, integration)
    except outcomes.OutcomeValidationError as exc:
        await db.rollback()
        raise HTTPException(status_code=422, detail=exc.message)
    await db.commit()
    # Uniform accepted receipt shape regardless of correlation, duplicates or
    # whether any candidate row matched.
    return JSONResponse(
        status_code=status.HTTP_202_ACCEPTED,
        content={"status": "accepted", "received": len(body.events)},
    )


async def _list_integrations(db: AsyncSession) -> list[dict[str, Any]]:
    rows = (
        await db.execute(
            select(EmployerIntegration).order_by(EmployerIntegration.created_at.desc())
        )
    ).scalars().all()
    return [outcomes.serialize_integration(row) for row in rows]


@router.post("/admin/employer-integrations", status_code=status.HTTP_201_CREATED)
async def create_employer_integration(
    body: EmployerIntegrationCreateRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    actor: AdminActor = Depends(require_admin_actor),
):
    try:
        integration, raw_key = await outcomes.create_employer_integration(
            db,
            name=body.name,
            provider=body.provider,
            company_token=body.company_token,
            created_by=actor.user_id,
        )
    except outcomes.OutcomeValidationError as exc:
        raise HTTPException(status_code=422, detail=exc.message)
    metadata = outcomes.serialize_integration(integration)
    try:
        await record_admin_audit(
            db,
            actor=actor,
            action="employer_integration.create",
            target_type="employer_integration",
            target_id=metadata["id"],
            reason=body.reason,
            after={
                "name": metadata["name"],
                "provider": metadata["provider"],
                "company": metadata["company_token"],
                "key_prefix": metadata["key_prefix"],
                "is_active": metadata["is_active"],
            },
            request=request,
        )
        await db.commit()
    except Exception:
        await db.rollback()
        raise HTTPException(status_code=500, detail="The change could not be audited, so it was not applied")
    # The raw bearer key is returned exactly once and is never logged/audited.
    return {**metadata, "api_key": raw_key}


@router.get("/admin/employer-integrations")
async def list_employer_integrations(
    db: AsyncSession = Depends(get_db),
    _: str = Depends(require_admin),
):
    return await _list_integrations(db)


@router.post("/admin/employer-integrations/{integration_id}/revoke")
async def revoke_employer_integration(
    integration_id: str,
    body: EmployerIntegrationRevokeRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    actor: AdminActor = Depends(require_admin_actor),
):
    ensure_uuid(integration_id, "Employer integration not found")
    existing = (
        await db.execute(
            select(EmployerIntegration).where(EmployerIntegration.id == integration_id)
        )
    ).scalar_one_or_none()
    if existing is None:
        raise HTTPException(status_code=404, detail="Employer integration not found")
    before_active = bool(existing.is_active)
    integration = await outcomes.revoke_employer_integration(db, integration_id)
    if integration is None:
        raise HTTPException(status_code=404, detail="Employer integration not found")
    metadata = outcomes.serialize_integration(integration)
    try:
        await record_admin_audit(
            db,
            actor=actor,
            action="employer_integration.revoke",
            target_type="employer_integration",
            target_id=integration_id,
            reason=body.reason,
            before={"is_active": before_active},
            after={"is_active": False},
            request=request,
        )
        await db.commit()
    except Exception:
        await db.rollback()
        raise HTTPException(status_code=500, detail="The change could not be audited, so it was not applied")
    return metadata
