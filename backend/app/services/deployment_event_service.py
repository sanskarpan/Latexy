"""Append-only production deployment markers for admin charts.

Deployment markers are recorded from two authenticated, explicit sources:

* ``deploy_hook`` -- the signed ``/internal/deploy-events`` endpoint called by
  ``deploy-modal.yml`` only after a released production deployment has passed
  identity, serving-revision, health, and catalog verification.
* ``admin_manual`` -- an audited admin endpoint used for manual backfills or
  incident recording.

Writes are idempotent on ``idempotency_key``: ``INSERT ... ON CONFLICT DO
NOTHING`` followed by a read of the existing row. There is no update or delete
path in the service, and migration 0116 adds a database trigger rejecting both
at the storage layer. No secrets, URLs, tokens, or inferred traffic signals are
stored; callers must explicitly supply the deployment identity and UTC time.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Annotated, Any
from uuid import uuid4

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    StringConstraints,
    ValidationError,
    field_validator,
)
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from ..core.config import settings
from ..database.models import DeploymentEvent

ALLOWED_ENVIRONMENTS: frozenset[str] = frozenset({"production"})
ALLOWED_SOURCES: frozenset[str] = frozenset({"admin_manual", "deploy_hook"})

MAX_RELEASE_LABEL_LENGTH = 120
MAX_IDEMPOTENCY_KEY_LENGTH = 160
MIN_RANGE_DAYS = 1
MAX_RANGE_DAYS = 365
DEFAULT_RANGE_DAYS = 30

DEPLOY_EVENT_TIMESTAMP_HEADER = "x-latexy-deploy-timestamp"
DEPLOY_EVENT_SIGNATURE_HEADER = "x-latexy-deploy-signature"

_COMMIT_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_TIMESTAMP_RE = re.compile(r"^[0-9]{1,12}$")

Reason = Annotated[str, StringConstraints(strip_whitespace=True, min_length=3, max_length=1000)]


class DeploymentEventValidationError(ValueError):
    """Raised when a deployment event violates the bounded input contract."""


def _validate_commit_sha(value: str) -> str:
    cleaned = str(value).strip()
    if not _COMMIT_SHA_RE.fullmatch(cleaned):
        raise DeploymentEventValidationError(
            "commit_sha must be 40 lowercase hexadecimal characters"
        )
    return cleaned


def _validate_environment(value: str) -> str:
    cleaned = str(value).strip().lower()
    if cleaned not in ALLOWED_ENVIRONMENTS:
        allowed = ", ".join(sorted(ALLOWED_ENVIRONMENTS))
        raise DeploymentEventValidationError(f"environment must be one of: {allowed}")
    return cleaned


def _validate_release_label(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = str(value).strip()
    if not cleaned:
        raise DeploymentEventValidationError("release_label must not be blank when provided")
    if len(cleaned) > MAX_RELEASE_LABEL_LENGTH:
        raise DeploymentEventValidationError(
            f"release_label must be at most {MAX_RELEASE_LABEL_LENGTH} characters"
        )
    return cleaned


def _validate_idempotency_key(value: str) -> str:
    cleaned = str(value).strip()
    if not cleaned:
        raise DeploymentEventValidationError("idempotency_key must not be blank")
    if len(cleaned) > MAX_IDEMPOTENCY_KEY_LENGTH:
        raise DeploymentEventValidationError(
            f"idempotency_key must be at most {MAX_IDEMPOTENCY_KEY_LENGTH} characters"
        )
    if any(ord(char) < 32 or ord(char) == 127 for char in cleaned):
        raise DeploymentEventValidationError(
            "idempotency_key must not contain control characters"
        )
    return cleaned


def _validate_deployed_at(value: datetime) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise DeploymentEventValidationError("deployed_at must include a UTC offset")
    return value.astimezone(timezone.utc)


class _DeploymentEventPayload(BaseModel):
    """Shared request contract for hook and admin writes."""

    model_config = ConfigDict(extra="forbid")

    commit_sha: str
    environment: str
    deployed_at: AwareDatetime
    release_label: str | None = None
    idempotency_key: str | None = None

    @field_validator("commit_sha")
    @classmethod
    def _commit_sha(cls, value: str) -> str:
        return _validate_commit_sha(value)

    @field_validator("environment")
    @classmethod
    def _environment(cls, value: str) -> str:
        return _validate_environment(value)

    @field_validator("release_label")
    @classmethod
    def _release_label(cls, value: str | None) -> str | None:
        return _validate_release_label(value)

    @field_validator("idempotency_key")
    @classmethod
    def _idempotency_key(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _validate_idempotency_key(value)

    @field_validator("deployed_at")
    @classmethod
    def _deployed_at(cls, value: datetime) -> datetime:
        return _validate_deployed_at(value)


class AdminDeploymentEventCreateRequest(_DeploymentEventPayload):
    """Audited admin write: requires an operator reason."""

    reason: Reason


class DeployEventIngestRequest(_DeploymentEventPayload):
    """Signed hook payload: idempotency key is required and source is fixed."""

    idempotency_key: str


def utc_iso(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def serialize_deployment_event(row: DeploymentEvent) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "commit_sha": row.commit_sha,
        "environment": row.environment,
        "deployed_at": utc_iso(row.deployed_at),
        "release_label": row.release_label,
        "source": row.source,
        "idempotency_key": row.idempotency_key,
        "recorded_at": utc_iso(row.recorded_at),
    }


def validation_error_details(exc: ValidationError) -> list[dict[str, Any]]:
    """Return Pydantic errors without echoing input values or URLs."""
    details: list[dict[str, Any]] = []
    for error in exc.errors():
        details.append(
            {
                "loc": list(error.get("loc", ())),
                "msg": error.get("msg", "Invalid value"),
                "type": error.get("type", "value_error"),
            }
        )
    return details


async def append_deployment_event(
    db: AsyncSession,
    *,
    commit_sha: str,
    environment: str,
    deployed_at: datetime,
    release_label: str | None,
    source: str,
    idempotency_key: str,
) -> tuple[DeploymentEvent, bool]:
    """Append one marker idempotently and return ``(row, created)``.

    The caller owns the transaction so an admin audit row and this insert can
    commit atomically. Duplicate idempotency keys return the existing row
    without modifying it.
    """
    normalized_commit = _validate_commit_sha(commit_sha)
    normalized_environment = _validate_environment(environment)
    normalized_deployed_at = _validate_deployed_at(deployed_at)
    normalized_label = _validate_release_label(release_label)
    normalized_key = _validate_idempotency_key(idempotency_key)
    normalized_source = str(source).strip()
    if normalized_source not in ALLOWED_SOURCES:
        allowed = ", ".join(sorted(ALLOWED_SOURCES))
        raise DeploymentEventValidationError(f"source must be one of: {allowed}")

    insert_stmt = (
        pg_insert(DeploymentEvent)
        .values(
            id=str(uuid4()),
            commit_sha=normalized_commit,
            environment=normalized_environment,
            deployed_at=normalized_deployed_at,
            release_label=normalized_label,
            source=normalized_source,
            idempotency_key=normalized_key,
        )
        .on_conflict_do_nothing(index_elements=["idempotency_key"])
        .returning(DeploymentEvent.id)
    )
    inserted_id = await db.scalar(insert_stmt)
    created = inserted_id is not None
    row = await db.scalar(
        select(DeploymentEvent)
        .where(DeploymentEvent.idempotency_key == normalized_key)
        .execution_options(populate_existing=True)
    )
    if row is None:  # pragma: no cover - defensive: insert or prior row must exist
        raise RuntimeError("deployment event row was not visible after insert")
    return row, created


async def list_deployment_events(
    db: AsyncSession,
    *,
    days: int = DEFAULT_RANGE_DAYS,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Return release markers in the UTC window plus explicit empty state."""
    if isinstance(days, bool) or not isinstance(days, int) or not MIN_RANGE_DAYS <= days <= MAX_RANGE_DAYS:
        raise DeploymentEventValidationError(
            f"days must be an integer between {MIN_RANGE_DAYS} and {MAX_RANGE_DAYS}"
        )
    end = now if now is not None else datetime.now(timezone.utc)
    if end.tzinfo is None or end.utcoffset() is None:
        raise DeploymentEventValidationError("now must include a UTC offset")
    end = end.astimezone(timezone.utc)
    start = end - timedelta(days=days)

    result = await db.execute(
        select(DeploymentEvent)
        .where(
            DeploymentEvent.environment == "production",
            DeploymentEvent.deployed_at >= start,
            DeploymentEvent.deployed_at <= end,
        )
        .order_by(
            DeploymentEvent.deployed_at.asc(),
            DeploymentEvent.recorded_at.asc(),
            DeploymentEvent.id.asc(),
        )
    )
    events = [serialize_deployment_event(row) for row in result.scalars().all()]
    empty = not events
    return {
        "days": days,
        "window": {
            "start": utc_iso(start),
            "end": utc_iso(end),
            "timezone": "UTC",
        },
        "events": events,
        "count": len(events),
        "empty": empty,
        "empty_state": (
            {
                "code": "no_deployment_events",
                "message": (
                    "No production deployment events were recorded in this window. "
                    "Markers come only from recorded release events, never from traffic inference."
                ),
            }
            if empty
            else None
        ),
        "read_only": True,
        "generated_at": utc_iso(end),
    }


def sign_deploy_event_payload(secret: str, timestamp: str | int, payload: bytes) -> str:
    """Compute the hex HMAC-SHA256 signature over ``timestamp.body`` bytes."""
    message = str(timestamp).encode("utf-8") + b"." + payload
    return hmac.new(secret.encode("utf-8"), message, hashlib.sha256).hexdigest()


def verify_deploy_event_signature(
    payload: bytes,
    *,
    timestamp: str | None,
    signature: str | None,
    secret: str | None = None,
    now: float | None = None,
    tolerance_seconds: int | None = None,
) -> bool:
    """Validate timestamp, replay window, and constant-time HMAC signature."""
    active_secret = settings.DEPLOY_EVENT_INGEST_SECRET if secret is None else secret
    if not active_secret or not timestamp or not signature:
        return False
    timestamp_text = timestamp.strip()
    signature_text = signature.strip().lower()
    if signature_text.startswith("sha256="):
        signature_text = signature_text[len("sha256="):]
    # Reject non-hex/non-ASCII header values before hmac.compare_digest,
    # which raises TypeError when given non-ASCII str inputs.
    if len(signature_text) != 64 or any(
        char not in "0123456789abcdef" for char in signature_text
    ):
        return False
    if not timestamp_text.isascii() or not _TIMESTAMP_RE.fullmatch(timestamp_text):
        return False
    signed_at = int(timestamp_text)
    tolerance = (
        settings.DEPLOY_EVENT_SIGNATURE_TOLERANCE_SECONDS
        if tolerance_seconds is None
        else tolerance_seconds
    )
    current_time = time.time() if now is None else now
    if abs(current_time - signed_at) > tolerance:
        return False
    expected = sign_deploy_event_payload(active_secret, timestamp_text, payload)
    return hmac.compare_digest(expected, signature_text)
