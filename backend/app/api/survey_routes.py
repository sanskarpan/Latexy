"""First-party in-app NPS/CSAT survey routes (issue #2159).

User routes are authenticated and the response write is consent-gated and rate
limited per user/IP. Admin definition mutations require an admin actor, a
reason, optimistic version and an append-only audit row in the same transaction.
The admin analytics route is aggregate-only and suppressed below five responses.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, ConfigDict, Field, StrictInt, StringConstraints
from sqlalchemy.ext.asyncio import AsyncSession

from ..database.connection import get_db
from ..middleware.auth_middleware import get_current_user_required, require_admin_actor
from ..services import survey_service
from ..services.admin_audit_service import AdminActor

router = APIRouter(prefix="/surveys", tags=["surveys"])
admin_router = APIRouter(tags=["admin-surveys"])

SurveyKey = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True,
        min_length=2,
        max_length=64,
        pattern=r"^[a-z][a-z0-9_-]{1,63}$",
    ),
]
SurveyName = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)
]
SurveyPromptText = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)
]
Reason = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=3, max_length=1000)
]
OpaqueIdentifier = Annotated[
    str,
    StringConstraints(
        min_length=1,
        max_length=128,
        pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$",
    ),
]
PlanFamily = Literal["free", "basic", "pro", "byok", "team"]
TriggerEvent = Literal[
    "page_view",
    "dashboard_view",
    "compile_completed",
    "optimization_completed",
    "export_completed",
    "session_start",
    "manual",
]
SurveySurface = Literal[
    "app",
    "dashboard",
    "tracker",
    "settings",
    "templates",
    "billing",
    "byok",
    "account",
    "admin",
]


class SurveyResponseRequest(BaseModel):
    """Only allowlisted response fields; no free-text comment field exists."""

    model_config = ConfigDict(extra="forbid")

    survey_key: str | None = Field(default=None, min_length=2, max_length=64)
    score: StrictInt = Field(ge=0, le=10)
    trigger_event: TriggerEvent | None = None
    surface: SurveySurface | None = None
    consent_anonymous_id: OpaqueIdentifier | None = None
    consent_session_id: OpaqueIdentifier | None = None


class SurveyDismissRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    snooze_days: StrictInt | None = Field(default=None, ge=1, le=365)


class SurveyCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    key: SurveyKey
    name: SurveyName
    prompt: SurveyPromptText
    kind: Literal["nps", "csat"]
    status: Literal["draft", "active", "paused"] = "draft"
    target_plan_families: list[PlanFamily] = Field(default_factory=list, max_length=10)
    target_feature_keys: list[str] = Field(default_factory=list, max_length=20)
    trigger_event: TriggerEvent = "page_view"
    surface: SurveySurface = "dashboard"
    cooldown_days: int = Field(default=30, ge=0, le=365)
    display_cap: int = Field(default=1, ge=1, le=20)
    reason: Reason


class SurveyUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_version: StrictInt = Field(ge=1)
    reason: Reason
    key: SurveyKey | None = None
    name: SurveyName | None = None
    prompt: SurveyPromptText | None = None
    kind: Literal["nps", "csat"] | None = None
    status: Literal["draft", "active", "paused", "archived"] | None = None
    target_plan_families: list[PlanFamily] | None = Field(default=None, max_length=10)
    target_feature_keys: list[str] | None = Field(default=None, max_length=20)
    trigger_event: TriggerEvent | None = None
    surface: SurveySurface | None = None
    cooldown_days: int | None = Field(default=None, ge=0, le=365)
    display_cap: int | None = Field(default=None, ge=1, le=20)


class SurveyArchiveRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_version: StrictInt = Field(ge=1)
    reason: Reason


def _http(exc: Exception) -> HTTPException:
    if isinstance(exc, survey_service.SurveyError):
        return HTTPException(status_code=exc.status_code, detail=exc.message)
    if isinstance(exc, KeyError):
        detail = str(exc.args[0]) if exc.args else "Survey not found"
        return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=detail)
    return HTTPException(
        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
        detail="The survey request could not be validated",
    )


async def _run(db: AsyncSession, awaitable: Any) -> Any:
    try:
        return await awaitable
    except survey_service.SurveyError as exc:
        await db.rollback()
        raise _http(exc) from None


@router.get("/eligible")
async def get_eligible_surveys(
    surface: SurveySurface | None = Query(default=None),
    trigger_event: TriggerEvent | None = Query(default=None),
    db: AsyncSession = Depends(get_db),
    user_id: str = Depends(get_current_user_required),
) -> dict[str, Any]:
    """Return active surveys matching plan/feature, surface and trigger targets."""

    return await _run(
        db,
        survey_service.eligible_surveys(
            db,
            user_id=user_id,
            surface=surface,
            trigger_event=trigger_event,
        ),
    )


@router.post("/{survey_id}/responses", status_code=status.HTTP_201_CREATED)
async def submit_survey_response(
    survey_id: UUID,
    payload: SurveyResponseRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    user_id: str = Depends(get_current_user_required),
) -> dict[str, Any]:
    """Record one consent-verified score for the authenticated respondent."""

    try:
        await survey_service.enforce_rate_limit("response", request, user_id)
        return await survey_service.record_response(
            db,
            survey_id=str(survey_id),
            user_id=user_id,
            score=payload.score,
            survey_key=payload.survey_key,
            trigger_event=payload.trigger_event,
            surface=payload.surface,
            consent_anonymous_id=payload.consent_anonymous_id,
            consent_session_id=payload.consent_session_id,
        )
    except survey_service.SurveyError as exc:
        await db.rollback()
        raise _http(exc) from None


@router.post("/{survey_id}/dismiss")
async def dismiss_survey(
    survey_id: UUID,
    request: Request,
    payload: SurveyDismissRequest | None = None,
    db: AsyncSession = Depends(get_db),
    user_id: str = Depends(get_current_user_required),
) -> dict[str, Any]:
    """Dismiss or snooze one survey without blocking the rest of the app."""

    try:
        await survey_service.enforce_rate_limit("dismiss", request, user_id)
        return await survey_service.record_dismissal(
            db,
            survey_id=str(survey_id),
            user_id=user_id,
            snooze_days=payload.snooze_days if payload is not None else None,
        )
    except survey_service.SurveyError as exc:
        await db.rollback()
        raise _http(exc) from None


@admin_router.get("/admin/surveys")
async def list_admin_surveys(
    status_filter: str | None = Query(default=None, alias="status"),
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    db: AsyncSession = Depends(get_db),
    _: AdminActor = Depends(require_admin_actor),
) -> dict[str, Any]:
    try:
        return await survey_service.list_definitions(
            db, status=status_filter, limit=limit, offset=offset
        )
    except survey_service.SurveyError as exc:
        raise _http(exc) from None


@admin_router.post("/admin/surveys", status_code=status.HTTP_201_CREATED)
async def create_admin_survey(
    payload: SurveyCreateRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    actor: AdminActor = Depends(require_admin_actor),
) -> dict[str, Any]:
    try:
        return await survey_service.create_definition(
            db,
            actor=actor,
            key=payload.key,
            name=payload.name,
            prompt=payload.prompt,
            kind=payload.kind,
            status=payload.status,
            target_plan_families=payload.target_plan_families,
            target_feature_keys=payload.target_feature_keys,
            trigger_event=payload.trigger_event,
            surface=payload.surface,
            cooldown_days=payload.cooldown_days,
            display_cap=payload.display_cap,
            reason=payload.reason,
            request=request,
        )
    except survey_service.SurveyError as exc:
        await db.rollback()
        raise _http(exc) from None


@admin_router.patch("/admin/surveys/{survey_id}")
async def update_admin_survey(
    survey_id: UUID,
    payload: SurveyUpdateRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    actor: AdminActor = Depends(require_admin_actor),
) -> dict[str, Any]:
    changes = payload.model_dump(
        exclude_unset=True, exclude={"expected_version", "reason"}
    )
    try:
        return await survey_service.update_definition(
            db,
            actor=actor,
            survey_id=str(survey_id),
            expected_version=payload.expected_version,
            reason=payload.reason,
            changes=changes,
            request=request,
        )
    except survey_service.SurveyError as exc:
        await db.rollback()
        raise _http(exc) from None


@admin_router.post("/admin/surveys/{survey_id}/archive")
async def archive_admin_survey(
    survey_id: UUID,
    payload: SurveyArchiveRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    actor: AdminActor = Depends(require_admin_actor),
) -> dict[str, Any]:
    try:
        return await survey_service.archive_definition(
            db,
            actor=actor,
            survey_id=str(survey_id),
            expected_version=payload.expected_version,
            reason=payload.reason,
            request=request,
        )
    except survey_service.SurveyError as exc:
        await db.rollback()
        raise _http(exc) from None


@admin_router.get("/admin/analytics/surveys")
async def get_admin_survey_analytics(
    days: int = Query(default=30, ge=1, le=365),
    survey_id: str | None = Query(default=None),
    kind: Literal["nps", "csat"] | None = Query(default=None),
    plan_family: str | None = Query(default=None),
    feature_key: str | None = Query(default=None),
    db: AsyncSession = Depends(get_db),
    _: AdminActor = Depends(require_admin_actor),
) -> dict[str, Any]:
    """Aggregate-only NPS/CSAT summary with five-response suppression."""

    try:
        return await survey_service.admin_summary(
            db,
            days=days,
            survey_id=survey_id,
            kind=kind,
            plan_family=plan_family,
            feature_key=feature_key,
        )
    except survey_service.SurveyError as exc:
        raise _http(exc) from None
