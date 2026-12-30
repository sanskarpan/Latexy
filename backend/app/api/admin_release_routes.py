"""Admin release marker read/write endpoints (issue #2062).

``GET /admin/releases`` returns recorded production deployment markers in a
UTC window so admin charts can show release overlays and an explicit empty
state. ``POST /admin/releases`` is an audited manual append path; duplicate
idempotency keys return the existing marker and do not create a second row.
There is deliberately no update or delete route.
"""

from __future__ import annotations

from typing import Any
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from ..core.logging import get_logger
from ..database.connection import get_db
from ..middleware.auth_middleware import require_admin_actor
from ..services.admin_audit_service import AdminActor, record_admin_audit
from ..services.deployment_event_service import (
    DEFAULT_RANGE_DAYS,
    MAX_RANGE_DAYS,
    MIN_RANGE_DAYS,
    AdminDeploymentEventCreateRequest,
    DeploymentEventValidationError,
    append_deployment_event,
    list_deployment_events,
    serialize_deployment_event,
)

router = APIRouter()
logger = get_logger(__name__)


@router.get("/admin/releases")
async def list_admin_releases(
    days: int = Query(default=DEFAULT_RANGE_DAYS, ge=MIN_RANGE_DAYS, le=MAX_RANGE_DAYS),
    db: AsyncSession = Depends(get_db),
    _actor: AdminActor = Depends(require_admin_actor),
) -> dict[str, Any]:
    """Return release markers sorted chronologically with window metadata."""
    try:
        return await list_deployment_events(db, days=days)
    except DeploymentEventValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None


@router.post("/admin/releases", status_code=status.HTTP_201_CREATED)
async def create_admin_release(
    body: AdminDeploymentEventCreateRequest,
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_db),
    actor: AdminActor = Depends(require_admin_actor),
) -> dict[str, Any]:
    """Append a manual release marker and record its audit row atomically."""
    idempotency_key = body.idempotency_key or f"admin:{uuid4().hex}"
    try:
        row, created = await append_deployment_event(
            db,
            commit_sha=body.commit_sha,
            environment=body.environment,
            deployed_at=body.deployed_at,
            release_label=body.release_label,
            source="admin_manual",
            idempotency_key=idempotency_key,
        )
        event = serialize_deployment_event(row)
        if not created:
            # Idempotent retry: return the existing row, no second audit row.
            await db.rollback()
            response.status_code = status.HTTP_200_OK
            return event
        await record_admin_audit(
            db,
            actor=actor,
            action="deployment_event.create",
            target_type="deployment_event",
            target_id=event["id"],
            reason=body.reason,
            after={
                "commit_sha": event["commit_sha"],
                "environment": event["environment"],
                "deployed_at": event["deployed_at"],
                "release_label": event["release_label"],
                "source": event["source"],
                "idempotency_key": event["idempotency_key"],
            },
            request=request,
        )
        await db.commit()
        return event
    except DeploymentEventValidationError as exc:
        await db.rollback()
        raise HTTPException(status_code=422, detail=str(exc)) from None
    except Exception as exc:
        await db.rollback()
        logger.error("Release marker write failed (%s)", type(exc).__name__)
        raise HTTPException(
            status_code=500,
            detail="Release marker could not be recorded",
        ) from None
