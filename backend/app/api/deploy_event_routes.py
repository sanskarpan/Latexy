"""Signed internal deploy-event ingestion hook (issue #2062).

The deploy workflow calls ``POST /internal/deploy-events`` only after a
successful production release has passed serving identity, health, and catalog
verification. The endpoint fails closed when ``DEPLOY_EVENT_INGEST_SECRET`` is
unset, verifies a timestamped HMAC over the raw body before parsing, rejects
replays outside the configured window, and persists one idempotent marker.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from ..core.config import settings
from ..core.logging import get_logger
from ..database.connection import get_db
from ..services.deployment_event_service import (
    DEPLOY_EVENT_SIGNATURE_HEADER,
    DEPLOY_EVENT_TIMESTAMP_HEADER,
    DeployEventIngestRequest,
    DeploymentEventValidationError,
    append_deployment_event,
    serialize_deployment_event,
    validation_error_details,
    verify_deploy_event_signature,
)

router = APIRouter(tags=["internal"])
logger = get_logger(__name__)


@router.post("/internal/deploy-events")
async def ingest_deploy_event(
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Verify and append one signed production deployment marker."""
    secret = settings.DEPLOY_EVENT_INGEST_SECRET
    if not secret:
        # Fail closed: an unconfigured endpoint must never accept unsigned data.
        logger.error("Deploy event ingest secret is not configured")
        raise HTTPException(status_code=503, detail="Deploy event ingestion is not configured")

    raw_body = await request.body()
    timestamp = request.headers.get(DEPLOY_EVENT_TIMESTAMP_HEADER)
    signature = request.headers.get(DEPLOY_EVENT_SIGNATURE_HEADER)
    if not verify_deploy_event_signature(
        raw_body,
        timestamp=timestamp,
        signature=signature,
        secret=secret,
    ):
        logger.warning("Deploy event hook rejected: invalid or replayed signature")
        raise HTTPException(status_code=401, detail="Invalid deploy event signature")

    try:
        body = DeployEventIngestRequest.model_validate_json(raw_body)
    except ValidationError as exc:
        raise HTTPException(
            status_code=422,
            detail=validation_error_details(exc),
        ) from None

    try:
        row, created = await append_deployment_event(
            db,
            commit_sha=body.commit_sha,
            environment=body.environment,
            deployed_at=body.deployed_at,
            release_label=body.release_label,
            source="deploy_hook",
            idempotency_key=body.idempotency_key,
        )
        event = serialize_deployment_event(row)
        await db.commit()
    except DeploymentEventValidationError as exc:
        await db.rollback()
        raise HTTPException(status_code=422, detail=str(exc)) from None
    except Exception as exc:
        await db.rollback()
        logger.error("Deploy event ingestion failed (%s)", type(exc).__name__)
        raise HTTPException(
            status_code=503,
            detail="Deploy event ingestion unavailable",
        ) from None

    return {
        "status": "recorded" if created else "unchanged",
        "created": created,
        "event": event,
    }
