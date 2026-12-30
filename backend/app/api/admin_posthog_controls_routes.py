"""Admin-only PostHog surveys and experiments controls (issue #2167).

Every admin route is gated by ``require_admin_actor``. The proxy accepts only
allowlisted list/detail/aggregate-response/lifecycle operations; it never
accepts a URL, project id, raw SQL/HogQL or API key from the client. When the
server-only PostHog personal key/project/host is missing or invalid, upstream
routes fail closed with ``503 not_configured`` and no PostHog request is made.

Survey/experiment mutations require a reason and ``confirm: true`` and write an
append-only audit row. The aggregate survey-response read is also audited; its
response contains only suppressed counts and numeric score buckets, never
distinct ids, person data, free-text answers, URLs or replay secrets.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from pydantic import BaseModel, ConfigDict, Field, StrictInt, StringConstraints
from sqlalchemy.ext.asyncio import AsyncSession

from ..core.logging import get_logger
from ..database.connection import get_db
from ..middleware.auth_middleware import get_current_user_required, require_admin_actor
from ..services import posthog_admin_service as posthog
from ..services import posthog_cdp_service as cdp
from ..services import posthog_embed_service as embeds
from ..services import survey_experiment_events_service as samples
from ..services.admin_audit_service import AdminActor, record_admin_audit

logger = get_logger(__name__)

router = APIRouter(prefix="/analytics", tags=["analytics"])
admin_router = APIRouter(prefix="/admin/posthog", tags=["admin-posthog"])

Reason = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=3, max_length=1000),
]
OpaqueIdentifier = Annotated[
    str,
    StringConstraints(
        min_length=1,
        max_length=128,
        pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$",
    ),
]
ItemId = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True,
        min_length=1,
        max_length=128,
        pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$",
    ),
]
FeatureKey = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=100),
]
PlanFamily = Literal["free", "basic", "pro", "byok", "team"]
SurveyStatus = Literal["draft", "running", "complete"]
ExperimentStatus = Literal[
    "all",
    "draft",
    "running",
    "paused",
    "stopped",
    "complete",
    "exposure_frozen",
    "archived",
]
SurveySurface = Literal[
    "app",
    "dashboard",
    "tracker",
    "settings",
    "templates",
    "billing",
    "pricing",
    "byok",
    "account",
    "admin",
    "other",
]


class SurveyExperimentEventRequest(BaseModel):
    """Strict capture shape: no PII, free text, document or replay fields."""

    model_config = ConfigDict(extra="forbid")

    anonymous_id: OpaqueIdentifier
    item_type: Literal["survey", "experiment"]
    item_id: ItemId
    event: Literal["exposure", "completion", "dismissal"]
    feature_key: FeatureKey | None = None
    surface: SurveySurface | None = None
    score: StrictInt | None = Field(default=None, ge=0, le=10)


class PostHogMutationRequest(BaseModel):
    """Explicit confirmation + reason for a PostHog lifecycle change."""

    model_config = ConfigDict(extra="forbid")

    reason: Reason
    confirm: Literal[True]


def _http(exc: posthog.PostHogAdminError) -> HTTPException:
    detail: dict[str, Any] = {"code": exc.code, "message": exc.message}
    if exc.code == "not_configured":
        detail["status"] = "not_configured"
    return HTTPException(
        status_code=exc.status_code,
        detail=detail,
        headers={"Cache-Control": "no-store"},
    )


async def _release_db(db: AsyncSession) -> None:
    """End any read transaction so no DB connection is held during HTTP I/O."""

    try:
        await db.commit()
    except Exception:
        try:
            await db.rollback()
        except Exception:
            pass


async def _record_admin_audit(
    db: AsyncSession,
    *,
    actor: AdminActor,
    action: str,
    target_type: str,
    target_id: str | None,
    reason: str | None,
    before: dict[str, Any] | None = None,
    after: dict[str, Any] | None = None,
    metadata: dict[str, Any] | None = None,
    request: Request | None = None,
) -> None:
    """Append-only audit write; failures surface as an explicit 503."""

    try:
        await record_admin_audit(
            db,
            actor=actor,
            action=action,
            target_type=target_type,
            target_id=target_id,
            reason=reason,
            before=before,
            after=after,
            metadata=metadata,
            request=request,
            commit=True,
        )
    except Exception as exc:
        logger.error("Admin PostHog audit write failed (%s)", type(exc).__name__)
        try:
            await db.rollback()
        except Exception:
            pass
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={
                "code": "audit_failed",
                "message": "Admin audit write failed; action could not be confirmed.",
            },
        ) from exc


@router.post("/posthog/events", status_code=status.HTTP_202_ACCEPTED)
async def record_posthog_survey_experiment_event(
    payload: SurveyExperimentEventRequest,
    db: AsyncSession = Depends(get_db),
    user_id: str = Depends(get_current_user_required),
) -> dict[str, Any]:
    """Record a consent-covered survey/experiment exposure or completion."""

    try:
        result = await samples.record_event(
            db,
            user_id=user_id,
            anonymous_id=payload.anonymous_id,
            item_type=payload.item_type,
            item_id=payload.item_id,
            event=payload.event,
            feature_key=payload.feature_key,
            surface=payload.surface,
            score=payload.score,
        )
        return {
            **result,
            "item_type": payload.item_type,
            "item_id": payload.item_id,
            "event": payload.event,
        }
    except samples.SurveyExperimentConsentRequired as exc:
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Analytics consent is required",
        ) from exc
    except (samples.SurveyExperimentEventError, ValueError) as exc:
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=str(exc),
        ) from exc


@admin_router.get("/status")
async def get_admin_posthog_status(
    _: AdminActor = Depends(require_admin_actor),
) -> dict[str, Any]:
    """Return safe configured-state metadata; the personal key is never sent."""

    return posthog.admin_status()


@admin_router.get("/embeds")
async def get_admin_posthog_embeds(
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_db),
    actor: AdminActor = Depends(require_admin_actor),
) -> dict[str, Any]:
    """Return native dashboard projections for the server-only allowlist."""

    response.headers["Cache-Control"] = "no-store"
    await _release_db(db)
    try:
        result = await embeds.list_embeddable_dashboards()
    except posthog.PostHogAdminError as exc:
        outcome = (
            "not_configured"
            if isinstance(exc, posthog.PostHogNotConfigured)
            else "failed"
        )
        await _record_admin_audit(
            db,
            actor=actor,
            action="admin.posthog.embeds.read",
            target_type="posthog_embeds",
            target_id=None,
            reason=None,
            metadata={"outcome": outcome, "code": exc.code},
            request=request,
        )
        raise _http(exc) from None
    await _record_admin_audit(
        db,
        actor=actor,
        action="admin.posthog.embeds.read",
        target_type="posthog_embeds",
        target_id=None,
        reason=None,
        metadata={
            "outcome": "ok",
            "dashboard_count": result.get("dashboard_count"),
            "native_only": True,
            "public_sharing_used": False,
        },
        request=request,
    )
    return result


@admin_router.get("/cdp/status")
async def get_admin_posthog_cdp_status(
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_db),
    actor: AdminActor = Depends(require_admin_actor),
) -> dict[str, Any]:
    """Return safe CDP config, destination projection and outbox status."""

    from datetime import datetime, timezone

    response.headers["Cache-Control"] = "no-store"
    await _release_db(db)
    try:
        upstream = await cdp.fetch_destination_status()
    except posthog.PostHogAdminError as exc:
        await _record_admin_audit(
            db,
            actor=actor,
            action="admin.posthog.cdp.status",
            target_type="posthog_cdp",
            target_id=None,
            reason=None,
            metadata={"outcome": "failed", "code": exc.code},
            request=request,
        )
        raise _http(exc) from None
    except Exception as exc:  # noqa: BLE001 - safe fixed error boundary
        logger.warning("PostHog CDP status failed (%s)", type(exc).__name__)
        await _record_admin_audit(
            db,
            actor=actor,
            action="admin.posthog.cdp.status",
            target_type="posthog_cdp",
            target_id=None,
            reason=None,
            metadata={"outcome": "failed", "code": "internal_error"},
            request=request,
        )
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail={
                "code": "upstream_error",
                "message": "PostHog CDP status failed.",
            },
        ) from None
    try:
        queue = await cdp.queue_status(db)
    finally:
        await _release_db(db)
    config = cdp.cdp_config_status()
    result = {
        **config,
        **upstream,
        "lifecycle_events": [
            {"event": event, "properties": sorted(props)}
            for event, props in cdp.CDP_LIFECYCLE_EVENTS.items()
        ],
        "queue": queue,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "read_only": False,
        "destination_setup": "operator_only",
        "destination_control": "approved_disable",
        "secrets_exposed": False,
    }
    outcome = "ok" if upstream.get("destinations_status") == "ok" else "degraded"
    await _record_admin_audit(
        db,
        actor=actor,
        action="admin.posthog.cdp.status",
        target_type="posthog_cdp",
        target_id=None,
        reason=None,
        metadata={
            "outcome": outcome,
            "config_status": config.get("status"),
            "destinations_status": upstream.get("destinations_status"),
            "destinations_count": len(upstream.get("destinations") or []),
            "queue_pending": queue.get("pending"),
            "queue_failed": queue.get("failed"),
        },
        request=request,
    )
    return result


@admin_router.post("/cdp/destinations/{destination_id}/disable")
async def disable_admin_posthog_cdp_destination(
    destination_id: str,
    payload: PostHogMutationRequest,
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_db),
    actor: AdminActor = Depends(require_admin_actor),
) -> dict[str, Any]:
    """Disable one operator-approved PostHog CDP destination; audited."""

    response.headers["Cache-Control"] = "no-store"
    await _release_db(db)
    action = "admin.posthog.cdp.destination.disable"
    target_id = cdp.canonical_destination_id(destination_id)
    try:
        result = await cdp.disable_approved_destination(
            destination_id,
            reason=payload.reason,
            confirm=payload.confirm,
        )
    except posthog.PostHogAdminError as exc:
        await _record_admin_audit(
            db,
            actor=actor,
            action=action,
            target_type="posthog_cdp_destination",
            target_id=target_id,
            reason=payload.reason,
            metadata={"outcome": "failed", "code": exc.code, "changed": None},
            request=request,
        )
        raise _http(exc) from None
    except Exception as exc:  # noqa: BLE001 - safe fixed error boundary
        logger.warning("PostHog CDP destination disable failed (%s)", type(exc).__name__)
        await _record_admin_audit(
            db,
            actor=actor,
            action=action,
            target_type="posthog_cdp_destination",
            target_id=target_id,
            reason=payload.reason,
            metadata={"outcome": "failed", "code": "upstream_error", "changed": None},
            request=request,
        )
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail={
                "code": "upstream_error",
                "message": "PostHog CDP destination disable failed.",
            },
            headers={"Cache-Control": "no-store"},
        ) from None

    changed = bool(result.get("changed"))
    before_enabled = True if changed else False
    await _record_admin_audit(
        db,
        actor=actor,
        action=action,
        target_type="posthog_cdp_destination",
        target_id=result["id"],
        reason=payload.reason,
        before={"enabled": before_enabled},
        after={"enabled": False},
        metadata={
            "outcome": "ok",
            "code": "disabled" if changed else "already_disabled",
            "changed": changed,
            "before_enabled": before_enabled,
            "after_enabled": False,
        },
        request=request,
    )
    return result


@admin_router.get("/samples")
async def get_admin_posthog_samples(
    days: int = Query(default=30, ge=1, le=samples.MAX_REPORT_DAYS),
    item_type: Literal["survey", "experiment"] | None = Query(default=None),
    item_id: ItemId | None = Query(default=None),
    db: AsyncSession = Depends(get_db),
    _: AdminActor = Depends(require_admin_actor),
) -> dict[str, Any]:
    """Return first-party aggregate exposure/completion samples with suppression."""

    try:
        return await samples.sample_report(
            db, days=days, item_type=item_type, item_id=item_id
        )
    except samples.SurveyExperimentEventError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)
        ) from exc


@admin_router.get("/surveys")
async def list_admin_posthog_surveys(
    limit: int = Query(
        default=posthog.DEFAULT_LIST_LIMIT, ge=1, le=posthog.MAX_LIST_LIMIT
    ),
    offset: int = Query(default=0, ge=0, le=posthog.MAX_OFFSET),
    survey_status: SurveyStatus | None = Query(default=None, alias="status"),
    search: str | None = Query(default=None, max_length=100),
    plan: PlanFamily | None = Query(default=None),
    feature: FeatureKey | None = Query(default=None),
    db: AsyncSession = Depends(get_db),
    _: AdminActor = Depends(require_admin_actor),
) -> dict[str, Any]:
    """List configured PostHog surveys with safe projected fields and targeting."""

    await _release_db(db)
    try:
        return await posthog.list_surveys(
            limit=limit,
            offset=offset,
            status=survey_status,
            search=search,
            plan=plan,
            feature=feature,
        )
    except posthog.PostHogAdminError as exc:
        raise _http(exc) from None


@admin_router.get("/surveys/{survey_id}")
async def get_admin_posthog_survey(
    survey_id: str,
    db: AsyncSession = Depends(get_db),
    _: AdminActor = Depends(require_admin_actor),
) -> dict[str, Any]:
    """Return one configured PostHog survey projected onto safe fields."""

    await _release_db(db)
    try:
        return await posthog.get_survey(survey_id)
    except posthog.PostHogAdminError as exc:
        raise _http(exc) from None


@admin_router.get("/surveys/{survey_id}/responses")
async def get_admin_posthog_survey_responses(
    survey_id: str,
    request: Request,
    limit: int = Query(
        default=posthog.RESPONSE_PAGE_SIZE,
        ge=posthog.RESPONSE_PAGE_SIZE,
        le=posthog.RESPONSE_PAGE_SIZE,
    ),
    offset: int = Query(default=0, ge=0, le=0),
    db: AsyncSession = Depends(get_db),
    actor: AdminActor = Depends(require_admin_actor),
) -> dict[str, Any]:
    """Return an audited, aggregate-only first page of survey responses."""

    await _release_db(db)
    try:
        result = await posthog.survey_responses_summary(
            survey_id, limit=limit, offset=offset
        )
    except posthog.PostHogAdminError as exc:
        await _record_admin_audit(
            db,
            actor=actor,
            action="admin.posthog.survey.responses.read",
            target_type="posthog_survey",
            target_id=str(survey_id)[:128],
            reason=None,
            metadata={"outcome": "failed", "code": exc.code},
            request=request,
        )
        raise _http(exc) from None
    await _record_admin_audit(
        db,
        actor=actor,
        action="admin.posthog.survey.responses.read",
        target_type="posthog_survey",
        target_id=result["survey_id"],
        reason=None,
        metadata={
            "outcome": "ok",
            "mode": result["mode"],
            "returned": result.get("returned"),
            "respondents_suppressed": result.get("respondents_suppressed"),
            "page_suppressed": result.get("page_suppressed"),
            "text_answers_withheld": result.get("text_answers_withheld"),
        },
        request=request,
    )
    return result


async def _record_admin_audit_mutation(
    *,
    db: AsyncSession,
    actor: AdminActor,
    request: Request,
    action: str,
    target_type: str,
    target_id: str,
    reason: str,
    operation: Any,
) -> dict[str, Any]:
    await _release_db(db)
    try:
        result = await operation()
    except posthog.PostHogAdminError as exc:
        await _record_admin_audit(
            db,
            actor=actor,
            action=action,
            target_type=target_type,
            target_id=target_id,
            reason=reason,
            metadata={"outcome": "failed", "code": exc.code},
            request=request,
        )
        raise _http(exc) from None
    item = result.get("item") if isinstance(result.get("item"), dict) else {}
    await _record_admin_audit(
        db,
        actor=actor,
        action=action,
        target_type=target_type,
        target_id=target_id,
        reason=reason,
        after={
            "action": result.get("action"),
            "status": item.get("status"),
            "end_date": item.get("end_date"),
        },
        metadata={
            "outcome": "ok",
            "item_id": target_id,
            "action": result.get("action"),
        },
        request=request,
    )
    return result


@admin_router.post("/surveys/{survey_id}/pause")
async def pause_admin_posthog_survey(
    survey_id: str,
    payload: PostHogMutationRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    actor: AdminActor = Depends(require_admin_actor),
) -> dict[str, Any]:
    """Pause a survey through PostHog's idempotent stop lifecycle endpoint."""

    return await _record_admin_audit_mutation(
        db=db,
        actor=actor,
        request=request,
        action="admin.posthog.survey.pause",
        target_type="posthog_survey",
        target_id=str(survey_id)[:128],
        reason=payload.reason,
        operation=lambda: posthog.pause_survey(
            survey_id, reason=payload.reason, confirm=payload.confirm
        ),
    )


@admin_router.post("/surveys/{survey_id}/stop")
async def stop_admin_posthog_survey(
    survey_id: str,
    payload: PostHogMutationRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    actor: AdminActor = Depends(require_admin_actor),
) -> dict[str, Any]:
    """Stop a survey through PostHog's stop endpoint; audited."""

    return await _record_admin_audit_mutation(
        db=db,
        actor=actor,
        request=request,
        action="admin.posthog.survey.stop",
        target_type="posthog_survey",
        target_id=str(survey_id)[:128],
        reason=payload.reason,
        operation=lambda: posthog.stop_survey(
            survey_id, reason=payload.reason, confirm=payload.confirm
        ),
    )


@admin_router.get("/experiments")
async def list_admin_posthog_experiments(
    limit: int = Query(
        default=posthog.DEFAULT_LIST_LIMIT, ge=1, le=posthog.MAX_LIST_LIMIT
    ),
    offset: int = Query(default=0, ge=0, le=posthog.MAX_OFFSET),
    experiment_status: ExperimentStatus | None = Query(default=None, alias="status"),
    search: str | None = Query(default=None, max_length=100),
    plan: PlanFamily | None = Query(default=None),
    feature: FeatureKey | None = Query(default=None),
    db: AsyncSession = Depends(get_db),
    _: AdminActor = Depends(require_admin_actor),
) -> dict[str, Any]:
    """List configured PostHog experiments with safe projected fields."""

    await _release_db(db)
    try:
        return await posthog.list_experiments(
            limit=limit,
            offset=offset,
            status=experiment_status,
            search=search,
            plan=plan,
            feature=feature,
        )
    except posthog.PostHogAdminError as exc:
        raise _http(exc) from None


@admin_router.get("/experiments/{experiment_id}")
async def get_admin_posthog_experiment(
    experiment_id: str,
    db: AsyncSession = Depends(get_db),
    _: AdminActor = Depends(require_admin_actor),
) -> dict[str, Any]:
    """Return one configured PostHog experiment projected onto safe fields."""

    await _release_db(db)
    try:
        return await posthog.get_experiment(experiment_id)
    except posthog.PostHogAdminError as exc:
        raise _http(exc) from None


@admin_router.post("/experiments/{experiment_id}/pause")
async def pause_admin_posthog_experiment(
    experiment_id: str,
    payload: PostHogMutationRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    actor: AdminActor = Depends(require_admin_actor),
) -> dict[str, Any]:
    """Pause an experiment through PostHog's pause endpoint; audited."""

    return await _record_admin_audit_mutation(
        db=db,
        actor=actor,
        request=request,
        action="admin.posthog.experiment.pause",
        target_type="posthog_experiment",
        target_id=str(experiment_id)[:128],
        reason=payload.reason,
        operation=lambda: posthog.pause_experiment(
            experiment_id, reason=payload.reason, confirm=payload.confirm
        ),
    )


@admin_router.post("/experiments/{experiment_id}/stop")
async def stop_admin_posthog_experiment(
    experiment_id: str,
    payload: PostHogMutationRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    actor: AdminActor = Depends(require_admin_actor),
) -> dict[str, Any]:
    """End an experiment through PostHog's end endpoint; audited."""

    return await _record_admin_audit_mutation(
        db=db,
        actor=actor,
        request=request,
        action="admin.posthog.experiment.stop",
        target_type="posthog_experiment",
        target_id=str(experiment_id)[:128],
        reason=payload.reason,
        operation=lambda: posthog.stop_experiment(
            experiment_id, reason=payload.reason, confirm=payload.confirm
        ),
    )
