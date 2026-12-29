"""Localization usage and error coverage capture and admin reporting (issue #2150).

The capture route is intentionally unauthenticated so anonymous visitors on
public pages can report a UI language switch or a missing translation, but it
requires a current first-party analytics grant for the opaque browser id in the
payload. Authentication is optional: when a signed-in session is present it is
resolved only to derive the internal/test event flag from
``users.is_test_account`` and is never stored on the localization row. The
request model forbids unknown fields, and the service validates every field
against closed enums/allowlists, so a client cannot smuggle translated text,
interpolation values, a name, an email, document text, IP address, user agent,
or free-form metadata into the stored JSONB.

The admin route is read-only, aggregate-only, and admin-only. It returns no
account id, anonymous id, event id, translated text, IP address, user agent, or
free-form metadata. Counts of 1-4 and small locale cohorts are suppressed.
"""

from __future__ import annotations

from datetime import date
from typing import Any, Literal

from fastapi import Depends, HTTPException, Query, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from ..database.connection import get_db
from ..middleware.auth_middleware import (
    get_current_user_optional,
    require_admin_actor,
)
from ..middleware.capability_router import CapabilityRouter as APIRouter
from ..services.admin_audit_service import AdminActor
from ..services.localization_analytics_service import (
    ConsentRequiredError,
    localization_analytics_service,
)

router = APIRouter(prefix="/analytics", tags=["analytics"])
admin_router = APIRouter(prefix="/admin/analytics", tags=["admin-analytics"])

UiLocale = Literal["en", "hi", "mr", "te", "pa", "bn"]
LocalizationAction = Literal["locale_switch", "missing_key", "fallback_en"]
LocalizationReason = Literal[
    "user_selected",
    "missing_override",
    "unknown_key",
    "unknown",
]


class LocalizationEventRequest(BaseModel):
    """Exactly the client fields this event family accepts."""

    model_config = ConfigDict(extra="forbid")

    action: LocalizationAction
    ui_locale: UiLocale
    message_key: str | None = Field(default=None, min_length=1, max_length=64)
    reason: LocalizationReason | None = None
    from_locale: UiLocale | None = None
    event_id: str | None = Field(
        default=None,
        min_length=1,
        max_length=128,
        pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$",
    )
    anonymous_id: str = Field(
        min_length=1,
        max_length=128,
        pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$",
    )


@router.post("/i18n/events", status_code=status.HTTP_202_ACCEPTED)
async def ingest_localization_event(
    payload: LocalizationEventRequest,
    db: AsyncSession = Depends(get_db),
    user_id: str | None = Depends(get_current_user_optional),
) -> dict[str, Any]:
    """Record one privacy-safe localization usage or error event."""

    try:
        return await localization_analytics_service.record_event(
            db,
            action=payload.action,
            ui_locale=payload.ui_locale,
            message_key=payload.message_key,
            reason=payload.reason,
            from_locale=payload.from_locale,
            event_id=payload.event_id,
            anonymous_id=payload.anonymous_id,
            user_id=user_id,
        )
    except ConsentRequiredError as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Analytics consent is required",
        ) from exc
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=str(exc),
        ) from exc


@admin_router.get("/localization")
async def get_admin_localization_analytics(
    days: int = Query(30, ge=1, le=366),
    start_date: date | None = Query(default=None),
    end_date: date | None = Query(default=None),
    include_internal: bool = Query(False),
    db: AsyncSession = Depends(get_db),
    _: AdminActor = Depends(require_admin_actor),
) -> dict[str, Any]:
    """Active locales, switch rates, missing/fallback errors and coverage gaps."""

    try:
        return await localization_analytics_service.snapshot(
            db,
            days=days,
            start_date=start_date,
            end_date=end_date,
            include_internal=include_internal,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
