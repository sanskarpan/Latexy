"""Candidate-facing application-outcome and priority-signal routes."""

from __future__ import annotations

from datetime import datetime
from typing import Optional

from fastapi import Depends, HTTPException, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from ..database.connection import get_db
from ..middleware.auth_middleware import get_current_user_required
from ..middleware.capability_router import CapabilityRouter as APIRouter
from ..services import application_outcome_service as outcomes
from ..services import legal_service
from ..services.feature_flag_service import feature_flag_service
from ..utils.uuid_guard import ensure_uuid
from .tracker_routes import _serialize as serialize_application

router = APIRouter(prefix="/tracker", tags=["tracker-outcomes"])


class CandidateOutcomeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    event: str
    reason_code: Optional[str] = Field(None, max_length=32)
    note: Optional[str] = Field(None, max_length=500)
    occurred_at: Optional[datetime] = None
    update_tracker_status: bool = True


class CandidateSignalUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    priority: Optional[bool] = None
    visible_to_employer: Optional[bool] = None


async def _flags(db: AsyncSession) -> dict[str, bool]:
    return {
        "candidate_outcomes": await feature_flag_service.get_flag("tracker_candidate_outcomes", db),
        "candidate_signal": await feature_flag_service.get_flag("tracker_candidate_signal", db),
        "employer_outcomes": await feature_flag_service.get_flag("tracker_employer_outcomes", db),
    }


async def _require_enabled(db: AsyncSession, *flag_keys: str, detail: str = "Outcome signals are unavailable") -> None:
    enabled = False
    for key in flag_keys:
        if await feature_flag_service.get_flag(key, db):
            enabled = True
            break
    if not enabled:
        raise HTTPException(status_code=404, detail=detail)


@router.get("/outcomes/capabilities")
async def get_tracker_outcome_capabilities(
    user_id: str = Depends(get_current_user_required),
    db: AsyncSession = Depends(get_db),
):
    """Return admin-controlled availability flags without breaking tracker reads."""
    return await _flags(db)


@router.get("/applications/{app_id}/outcomes")
async def get_application_outcomes(
    app_id: str,
    user_id: str = Depends(get_current_user_required),
    db: AsyncSession = Depends(get_db),
):
    ensure_uuid(app_id, "Application not found")
    await _require_enabled(db, "tracker_candidate_outcomes", "tracker_employer_outcomes")
    try:
        return await outcomes.get_application_outcome_view(
            db, user_id=user_id, application_id=app_id
        )
    except outcomes.OutcomeNotFound:
        raise HTTPException(status_code=404, detail="Application not found")
    except outcomes.OutcomeValidationError as exc:
        raise HTTPException(status_code=422, detail=exc.message)


@router.post("/applications/{app_id}/outcomes", status_code=status.HTTP_201_CREATED)
async def record_candidate_outcome(
    app_id: str,
    body: CandidateOutcomeRequest,
    user_id: str = Depends(get_current_user_required),
    db: AsyncSession = Depends(get_db),
):
    ensure_uuid(app_id, "Application not found")
    await _require_enabled(db, "tracker_candidate_outcomes")
    try:
        event, app = await outcomes.record_candidate_outcome(
            db,
            user_id=user_id,
            application_id=app_id,
            event=body.event,
            reason_code=body.reason_code,
            note=body.note,
            occurred_at=body.occurred_at,
            update_tracker_status=body.update_tracker_status,
        )
    except outcomes.OutcomeNotFound:
        raise HTTPException(status_code=404, detail="Application not found")
    except outcomes.OutcomeValidationError as exc:
        raise HTTPException(status_code=422, detail=exc.message)
    await db.commit()
    await db.refresh(event)
    await db.refresh(app)
    return {"event": outcomes.serialize_event(event), "application": serialize_application(app)}


@router.delete(
    "/applications/{app_id}/outcomes/{event_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def delete_candidate_outcome(
    app_id: str,
    event_id: str,
    user_id: str = Depends(get_current_user_required),
    db: AsyncSession = Depends(get_db),
):
    ensure_uuid(app_id, "Application not found")
    ensure_uuid(event_id, "Outcome event not found")
    await _require_enabled(db, "tracker_candidate_outcomes")
    await legal_service.assert_user_not_held(db, user_id)
    try:
        await outcomes.delete_candidate_outcome(
            db, user_id=user_id, application_id=app_id, event_id=event_id
        )
    except outcomes.OutcomeNotFound as exc:
        raise HTTPException(status_code=404, detail=exc.message)
    await db.commit()


@router.put("/applications/{app_id}/candidate-signal")
async def update_candidate_signal(
    app_id: str,
    body: CandidateSignalUpdateRequest,
    user_id: str = Depends(get_current_user_required),
    db: AsyncSession = Depends(get_db),
):
    ensure_uuid(app_id, "Application not found")
    await _require_enabled(db, "tracker_candidate_signal", detail="Candidate signal is unavailable")
    try:
        signal = await outcomes.update_candidate_signal(
            db,
            user_id=user_id,
            application_id=app_id,
            priority=body.priority,
            visible_to_employer=body.visible_to_employer,
        )
    except outcomes.OutcomeNotFound:
        raise HTTPException(status_code=404, detail="Application not found")
    except outcomes.OutcomeValidationError as exc:
        raise HTTPException(status_code=422, detail=exc.message)
    await db.commit()
    return {"application_id": app_id, **signal}
