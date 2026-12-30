"""Lifecycle-only PostHog CDP exports, privacy actions and a durable outbox (#2172).

PostHog destination setup remains operator-only. Latexy never accepts
destination credentials, URLs or destination configuration from a browser.
This module:

* defines the static ``CDP_LIFECYCLE_EVENTS`` allowlist and sanitizer used by
  every existing billing/signup lifecycle writer;
* enqueues idempotent opt-out and account-deletion propagation jobs in the
  durable ``posthog_propagation_jobs`` outbox (no PII/content stored);
* performs the two allowed PostHog privacy writes with the dedicated
  ``POSTHOG_PRIVACY_API_KEY`` (never the broad admin key and never a fallback);
* projects safe admin status from PostHog hog functions/metrics and the local
  queue without returning destination inputs, URLs, credentials or PII;
* allows admins to disable only operator-approved CDP destination ids through
  the server admin key, verifying the upstream hog function before and after a
  ``PATCH {"enabled": false}`` and leaving destination setup/credentials
  operator-only.
"""

from __future__ import annotations

import hashlib
import math
import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ..core.config import settings
from ..core.logging import get_logger
from ..database.models import PosthogPropagationJob
from . import posthog_admin_service as admin
from .posthog_service import posthog_service

logger = get_logger(__name__)

MAX_APPROVED_DESTINATIONS = 50
MAX_ATTEMPTS = 5
BASE_BACKOFF_SECONDS = 60
MAX_BACKOFF_SECONDS = 3600
PROCESSING_STALE_SECONDS = 900
DEFAULT_BATCH_LIMIT = 25
MAX_BATCH_LIMIT = 100
MAX_DESTINATIONS_RETURNED = 50
MAX_COUNTER_VALUE = 1_000_000_000

_APPROVED_RAW_LIMIT = 64 * 1024
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_EMAIL_RE = re.compile(
    r"\b[A-Z0-9._%+\-]+@[A-Z0-9.\-]+\.[A-Z]{2,}\b", re.IGNORECASE
)
_TOKEN_VALUE_RE = re.compile(
    r"(?i)(?:(?:phc_|phx_|sk-|ghp_|xox[baprs]-)[A-Za-z0-9._~+/=-]{6,}|"
    r"bearer\s+[A-Za-z0-9._~+/=-]{8,})"
)
_SAFE_CODE_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
_SAFE_REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")

# Static allowlist of lifecycle-only CDP events and their exact scalar props.
# Everything else (nested objects, unknown keys, PII-shaped values) is dropped.
CDP_LIFECYCLE_EVENTS: dict[str, dict[str, type]] = {
    "backend_signup": {
        "provider": str,
        "surface": str,
    },
    "backend_checkout_created": {
        "plan_key": str,
        "billing_period": str,
        "surface": str,
        "provider": str,
    },
    "backend_checkout_failed": {
        "plan_key": str,
        "billing_period": str,
        "surface": str,
        "provider": str,
        "failure_code": str,
    },
    "backend_payment_succeeded": {
        "plan_key": str,
        "amount": int,
        "currency": str,
        "provider": str,
        "surface": str,
    },
    "backend_subscription_status_changed": {
        "plan_key": str,
        "status": str,
        "provider": str,
        "surface": str,
    },
    "backend_refund_status_changed": {
        "status": str,
        "amount": int,
        "currency": str,
        "provider": str,
        "surface": str,
    },
    "backend_account_deletion_requested": {},
    "backend_account_deletion_completed": {},
}

CDP_ACTION_DELETION = "deletion"
CDP_ACTION_OPT_OUT = "opt_out"
CDP_ACTIONS = (CDP_ACTION_DELETION, CDP_ACTION_OPT_OUT)


class PostHogCDPError(admin.PostHogAdminError):
    """Base CDP propagation error with a safe fixed code."""

    code = "cdp_error"
    status_code = 502
    default_message = "PostHog CDP propagation failed."


class CDPInvalidSubject(PostHogCDPError):
    code = "invalid_subject"
    status_code = 422
    default_message = "Invalid CDP subject."


class CDPNotConfigured(PostHogCDPError):
    code = "not_configured"
    status_code = 503
    default_message = "PostHog CDP propagation is not configured on this server."


class CDPInvalidDestination(PostHogCDPError):
    code = "invalid_destination"
    status_code = 422
    default_message = "Invalid PostHog CDP destination id."


class CDPUnapprovedDestination(PostHogCDPError):
    code = "destination_not_approved"
    status_code = 422
    default_message = "PostHog CDP destination is not operator-approved."


class CDPUpstreamMismatch(PostHogCDPError):
    code = "destination_mismatch"
    status_code = 502
    default_message = (
        "PostHog CDP destination response did not match the approved destination."
    )


@dataclass(frozen=True)
class CDPConfig:
    enabled: bool
    privacy_key: str
    privacy_key_configured: bool
    project_id: str | None
    api_host: str | None
    approved_destination_ids: tuple[str, ...]
    approved_valid: bool
    config_error: str | None
    missing: tuple[str, ...]

    @property
    def write_configured(self) -> bool:
        return bool(
            self.enabled
            and self.privacy_key
            and self.project_id
            and self.api_host
            and self.approved_valid
        )


def _safe_error_code(exc: BaseException) -> str:
    code = str(getattr(exc, "code", "") or "").strip().lower()
    if code and _SAFE_CODE_RE.fullmatch(code):
        return code
    return "internal_error"


def _bounded_int(value: Any, *, minimum: int = 0, maximum: int = MAX_COUNTER_VALUE) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if minimum <= value <= maximum else None
    if isinstance(value, float) and math.isfinite(value):
        integer = int(value)
        return integer if minimum <= integer <= maximum else None
    if isinstance(value, str) and value.isdigit() and len(value) <= 18:
        integer = int(value)
        return integer if minimum <= integer <= maximum else None
    return None


def _clean_string_value(value: str, *, max_length: int = 120) -> str | None:
    if _CONTROL_RE.search(value):
        return None
    cleaned = " ".join(value.split())
    if not cleaned or len(cleaned) > max_length:
        return None
    if _EMAIL_RE.search(cleaned) or _TOKEN_VALUE_RE.search(cleaned):
        return None
    return cleaned


def sanitize_cdp_lifecycle_properties(
    event: str, properties: Mapping[str, Any] | None
) -> dict[str, Any]:
    """Return only allowlisted scalar props for one lifecycle event."""

    allowed = CDP_LIFECYCLE_EVENTS.get(event)
    if not allowed or not isinstance(properties, Mapping):
        return {}
    safe: dict[str, Any] = {}
    for key, expected_type in allowed.items():
        if key not in properties:
            continue
        value = properties[key]
        if expected_type is str:
            if not isinstance(value, str):
                continue
            cleaned = _clean_string_value(value)
            if cleaned is not None:
                safe[key] = cleaned
        elif expected_type is int:
            bounded = _bounded_int(value)
            if bounded is not None:
                safe[key] = bounded
        elif expected_type is bool:
            if isinstance(value, bool):
                safe[key] = value
    return safe


def emit_cdp_lifecycle_event(
    user_id: Any,
    event: str,
    properties: Mapping[str, Any] | None = None,
) -> bool:
    """Emit one allowlisted lifecycle event through the existing PostHog client.

    Event names, property keys and scalar values are all policy-checked here
    before the shared server-side capture boundary adds service/environment
    metadata. Unknown events are never forwarded.
    """

    if event not in CDP_LIFECYCLE_EVENTS:
        return False
    if not user_id:
        return False
    canonical = str(user_id).strip()
    if not canonical or len(canonical) > 128:
        return False
    safe = sanitize_cdp_lifecycle_properties(event, properties)
    posthog_service.capture(canonical, event, safe)
    return True


# Backwards-friendly alias used by GDPR and payment writers.
capture_cdp_lifecycle_event = emit_cdp_lifecycle_event


def parse_approved_destination_ids(raw: Any) -> tuple[tuple[str, ...], bool, str | None]:
    """Parse a bounded comma-separated list of destination UUIDs."""

    if raw is None:
        return (), True, None
    if not isinstance(raw, str):
        return (), False, "invalid_destination_list"
    text = raw.strip()
    if not text:
        return (), True, None
    if len(text.encode("utf-8")) > _APPROVED_RAW_LIMIT:
        return (), False, "destination_list_too_long"
    if _CONTROL_RE.search(text):
        return (), False, "control_char"
    pieces = [piece.strip() for piece in text.split(",")]
    if any(not piece for piece in pieces):
        return (), False, "invalid_destination_id"
    if len(pieces) > MAX_APPROVED_DESTINATIONS:
        return (), False, "too_many_destinations"
    normalized: list[str] = []
    seen: set[str] = set()
    for piece in pieces:
        try:
            canonical = str(uuid.UUID(piece))
        except (ValueError, AttributeError, TypeError):
            return (), False, "invalid_destination_id"
        if canonical in seen:
            continue
        seen.add(canonical)
        normalized.append(canonical)
    return tuple(normalized), True, None


def cdp_config() -> CDPConfig:
    enabled = bool(getattr(settings, "POSTHOG_CDP_ENABLED", False))
    privacy_key = str(getattr(settings, "POSTHOG_PRIVACY_API_KEY", "") or "").strip()
    target = admin.posthog_wire_target()
    project_id, api_host = target if target is not None else (None, None)
    approved, approved_valid, config_error = parse_approved_destination_ids(
        getattr(settings, "POSTHOG_CDP_APPROVED_DESTINATION_IDS", "")
    )
    missing: list[str] = []
    if not enabled:
        missing.append("POSTHOG_CDP_ENABLED")
    if not privacy_key:
        missing.append("POSTHOG_PRIVACY_API_KEY")
    if target is None:
        missing.extend(["POSTHOG_PROJECT_ID", "POSTHOG_API_HOST"])
    if not approved_valid:
        missing.append("POSTHOG_CDP_APPROVED_DESTINATION_IDS")
    return CDPConfig(
        enabled=enabled,
        privacy_key=privacy_key,
        privacy_key_configured=bool(privacy_key),
        project_id=project_id,
        api_host=api_host,
        approved_destination_ids=approved,
        approved_valid=approved_valid,
        config_error=config_error,
        missing=tuple(dict.fromkeys(missing)),
    )


def cdp_config_status() -> dict[str, Any]:
    cfg = cdp_config()
    if not cfg.enabled:
        status = "disabled"
    elif cfg.write_configured:
        status = "configured"
    else:
        status = "not_configured"
    return {
        "status": status,
        "enabled": cfg.enabled,
        "configured": cfg.write_configured,
        "privacy_api_key_configured": cfg.privacy_key_configured,
        "project_id": cfg.project_id if cfg.project_id else None,
        "api_host": cfg.api_host,
        "approved_destination_ids": list(cfg.approved_destination_ids),
        "approved_destination_count": len(cfg.approved_destination_ids),
        "approved_destinations_valid": cfg.approved_valid,
        "config_error": cfg.config_error,
        "missing": list(cfg.missing),
        "required_env": [
            "POSTHOG_CDP_ENABLED",
            "POSTHOG_PRIVACY_API_KEY",
            "POSTHOG_CDP_APPROVED_DESTINATION_IDS",
        ],
        "privacy_key_repr_hidden": True,
        "broad_admin_key_used_for_writes": False,
    }


def _require_write_config() -> tuple[str, str]:
    cfg = cdp_config()
    if not cfg.enabled:
        raise CDPNotConfigured("PostHog CDP propagation is disabled on this server.")
    if not cfg.privacy_key:
        raise CDPNotConfigured(
            "PostHog CDP writes require the dedicated privacy API key."
        )
    if not cfg.project_id or not cfg.api_host or not cfg.approved_valid:
        raise CDPNotConfigured()
    return cfg.privacy_key, cfg.project_id


def _canonical_uuid(value: Any) -> str:
    if isinstance(value, uuid.UUID):
        return str(value)
    if not isinstance(value, str):
        raise CDPInvalidSubject()
    try:
        return str(uuid.UUID(value.strip()))
    except (ValueError, AttributeError, TypeError):
        raise CDPInvalidSubject() from None


def canonical_destination_id(value: Any) -> str | None:
    """Return the canonical lowercase hyphenated UUID or ``None``.

    Only the exact canonical representation is accepted; uppercase, braces,
    whitespace, missing hyphens and arbitrary strings are rejected fail-closed.
    """

    if not isinstance(value, str) or len(value) != 36:
        return None
    try:
        canonical = str(uuid.UUID(value))
    except (ValueError, AttributeError, TypeError):
        return None
    return canonical if canonical == value else None


def _safe_person_ref(value: Any) -> str | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        text = str(value)
    elif isinstance(value, str):
        text = value.strip()
    else:
        return None
    return text if _SAFE_REF_RE.fullmatch(text) else None


def _safe_id(value: Any) -> str | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        text = str(value)
    elif isinstance(value, str):
        text = value.strip()
    else:
        return None
    return text if _SAFE_ID_RE.fullmatch(text) else None


def _safe_clean_text(value: Any, max_length: int) -> str | None:
    text = admin._clean_text(value, max_length)
    if text is None:
        return None
    text = re.sub(r"(?i)https?://\S+", "[redacted]", text)
    return " ".join(text.split())[:max_length] or None


def _deletion_counts(payload: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "persons_found": _bounded_int(payload.get("persons_found")),
        "persons_deleted": _bounded_int(payload.get("persons_deleted")),
        "persons_queued_for_deletion": _bounded_int(
            payload.get("persons_queued_for_deletion")
        ),
        "events_queued_for_deletion": payload.get("events_queued_for_deletion") is True,
        "recordings_queued_for_deletion": (
            payload.get("recordings_queued_for_deletion") is True
        ),
    }


async def process_opt_out(user_id: Any) -> dict[str, Any]:
    """Set ``cdp_opt_out=true`` on the user's PostHog person.

    A missing person is a successful no-op. Only the dedicated privacy key is
    used; every error is a safe fixed code with no upstream body.
    """

    uid = _canonical_uuid(user_id)
    api_key, project_id = _require_write_config()
    try:
        payload = await admin._posthog_request(
            "GET",
            f"/api/projects/{project_id}/persons/",
            params={"distinct_id": uid, "limit": 5},
            api_key=api_key,
        )
    except admin.PostHogNotFound:
        return {
            "status": "ok",
            "code": "person_not_found",
            "action": CDP_ACTION_OPT_OUT,
            "person_found": False,
            "property_set": False,
        }
    results = payload.get("results")
    if not isinstance(results, list) or not results:
        return {
            "status": "ok",
            "code": "person_not_found",
            "action": CDP_ACTION_OPT_OUT,
            "person_found": False,
            "property_set": False,
        }
    person = next((item for item in results if isinstance(item, Mapping)), None)
    if person is None:
        return {
            "status": "ok",
            "code": "person_not_found",
            "action": CDP_ACTION_OPT_OUT,
            "person_found": False,
            "property_set": False,
        }
    person_ref = _safe_person_ref(person.get("id")) or _safe_person_ref(
        person.get("uuid")
    )
    if not person_ref:
        raise admin.PostHogUpstreamError()
    await admin._posthog_request(
        "POST",
        f"/api/projects/{project_id}/persons/{person_ref}/update_property/",
        json_body={"key": "cdp_opt_out", "value": True},
        api_key=api_key,
    )
    return {
        "status": "ok",
        "code": "ok",
        "action": CDP_ACTION_OPT_OUT,
        "person_found": True,
        "property_set": True,
        "property": "cdp_opt_out",
        "value": True,
    }


async def process_deletion(user_id: Any) -> dict[str, Any]:
    """Queue PostHog person/event/recording deletion with bounded safe counts."""

    uid = _canonical_uuid(user_id)
    api_key, project_id = _require_write_config()
    payload = await admin._posthog_request(
        "POST",
        f"/api/projects/{project_id}/persons/bulk_delete/",
        json_body={
            "distinct_ids": [uid],
            "delete_events": True,
            "delete_recordings": True,
        },
        api_key=api_key,
    )
    counts = _deletion_counts(payload)
    return {
        "status": "accepted",
        "code": "accepted",
        "action": CDP_ACTION_DELETION,
        **counts,
    }


# --------------------------------------------------------------------------- #
#  Durable outbox                                                             #
# --------------------------------------------------------------------------- #


def subject_digest(action: str, user_id: str) -> str:
    if action not in CDP_ACTIONS:
        raise ValueError("Unsupported CDP action")
    uid = _canonical_uuid(user_id)
    return hashlib.sha256(f"latexy.cdp.v1:{action}:{uid}".encode("utf-8")).hexdigest()


async def _enqueue_job(
    db: AsyncSession,
    *,
    action: str,
    user_id: str,
    requested_by: str | None = None,
    commit: bool = False,
) -> PosthogPropagationJob:
    if action not in CDP_ACTIONS:
        raise ValueError("Unsupported CDP action")
    uid = _canonical_uuid(user_id)
    digest = subject_digest(action, uid)
    now = datetime.now(timezone.utc)
    existing = (
        await db.execute(
            select(PosthogPropagationJob).where(
                PosthogPropagationJob.action == action,
                PosthogPropagationJob.subject_digest == digest,
            )
        )
    ).scalar_one_or_none()
    if existing is not None:
        changed = False
        if existing.subject_id is None:
            existing.subject_id = uid
            changed = True
        # A new deletion request may re-drive a previously failed propagation.
        # A fresh opt-out request must also re-drive an earlier completed or
        # failed job (for example after the visitor opted back in, or after the
        # worker ran while CDP was unconfigured). Completed deletions remain
        # terminal because account erasure is one-way.
        if existing.status == "failed" or (
            action == CDP_ACTION_OPT_OUT and existing.status == "completed"
        ):
            existing.status = "pending"
            existing.attempts = 0
            existing.last_error_code = None
            existing.next_attempt_at = now
            existing.completed_at = None
            existing.updated_at = now
            if requested_by:
                existing.requested_by = str(requested_by).strip()[:36] or None
            changed = True
        if changed:
            existing.updated_at = now
        if commit:
            await db.commit()
        return existing
    job = PosthogPropagationJob(
        id=str(uuid.uuid4()),
        action=action,
        subject_digest=digest,
        subject_id=uid,
        status="pending",
        attempts=0,
        requested_by=(str(requested_by or "").strip()[:36] or None),
        next_attempt_at=now,
        created_at=now,
        updated_at=now,
    )
    try:
        async with db.begin_nested():
            db.add(job)
            await db.flush()
    except IntegrityError:
        existing = (
            await db.execute(
                select(PosthogPropagationJob).where(
                    PosthogPropagationJob.action == action,
                    PosthogPropagationJob.subject_digest == digest,
                )
            )
        ).scalar_one_or_none()
        if existing is None:
            raise
        job = existing
    if commit:
        await db.commit()
    return job


async def enqueue_opt_out_job(
    db: AsyncSession,
    *,
    user_id: str,
    requested_by: str | None = None,
    commit: bool = False,
) -> PosthogPropagationJob:
    return await _enqueue_job(
        db,
        action=CDP_ACTION_OPT_OUT,
        user_id=user_id,
        requested_by=requested_by,
        commit=commit,
    )


async def enqueue_deletion_job(
    db: AsyncSession,
    *,
    user_id: str,
    requested_by: str | None = None,
    commit: bool = False,
) -> PosthogPropagationJob:
    return await _enqueue_job(
        db,
        action=CDP_ACTION_DELETION,
        user_id=user_id,
        requested_by=requested_by,
        commit=commit,
    )


async def get_job_for_subject(
    db: AsyncSession, *, action: str, user_id: str
) -> PosthogPropagationJob | None:
    try:
        digest = subject_digest(action, user_id)
    except (ValueError, CDPInvalidSubject):
        return None
    return (
        await db.execute(
            select(PosthogPropagationJob).where(
                PosthogPropagationJob.action == action,
                PosthogPropagationJob.subject_digest == digest,
            )
        )
    ).scalar_one_or_none()


def safe_job_status(
    job: PosthogPropagationJob | None, *, action: str = CDP_ACTION_DELETION
) -> dict[str, Any]:
    if job is None:
        return {
            "action": action,
            "status": "not_queued",
            "queued": False,
            "attempts": 0,
            "last_error_code": None,
            "created_at": None,
            "updated_at": None,
            "completed_at": None,
            "completed": False,
        }
    return {
        "action": job.action,
        "status": job.status,
        "queued": True,
        "attempts": int(job.attempts or 0),
        "last_error_code": job.last_error_code,
        "created_at": job.created_at.isoformat() if job.created_at else None,
        "updated_at": job.updated_at.isoformat() if job.updated_at else None,
        "completed_at": job.completed_at.isoformat() if job.completed_at else None,
        "completed": job.status == "completed",
    }


def backoff_seconds(attempts: int) -> int:
    exponent = max(0, min(int(attempts) - 1, 10))
    return min(MAX_BACKOFF_SECONDS, BASE_BACKOFF_SECONDS * (2**exponent))


async def process_due_jobs(
    db: AsyncSession,
    *,
    now: datetime | None = None,
    limit: int = DEFAULT_BATCH_LIMIT,
) -> dict[str, int]:
    """Claim and process due outbox jobs without holding a DB transaction on I/O."""

    current = now or datetime.now(timezone.utc)
    bounded_limit = max(1, min(int(limit), MAX_BATCH_LIMIT))
    # Never claim or consume attempts while privacy writes are disabled or
    # incompletely configured; queued jobs wait until the operator enables them.
    if not cdp_config().write_configured:
        return {"processed": 0, "completed": 0, "retried": 0, "failed": 0}
    stale_cutoff = current - timedelta(seconds=PROCESSING_STALE_SECONDS)
    await db.execute(
        update(PosthogPropagationJob)
        .where(
            PosthogPropagationJob.status == "processing",
            PosthogPropagationJob.updated_at < stale_cutoff,
        )
        .values(
            status="pending",
            next_attempt_at=current,
            last_error_code="stale_processing",
            updated_at=current,
        )
    )
    await db.commit()

    completed = 0
    retried = 0
    failed = 0
    processed = 0

    for _ in range(bounded_limit):
        job = (
            await db.execute(
                select(PosthogPropagationJob)
                .where(
                    PosthogPropagationJob.status == "pending",
                    PosthogPropagationJob.next_attempt_at <= current,
                )
                .order_by(
                    PosthogPropagationJob.next_attempt_at.asc(),
                    PosthogPropagationJob.created_at.asc(),
                )
                .limit(1)
                .with_for_update(skip_locked=True)
            )
        ).scalar_one_or_none()
        if job is None:
            await db.commit()
            break
        job.status = "processing"
        job.attempts = int(job.attempts or 0) + 1
        job.last_error_code = None
        job.updated_at = current
        job_id = job.id
        action = job.action
        subject_id = job.subject_id
        attempts = int(job.attempts)
        await db.commit()

        processed += 1
        error_code: str | None = None
        if not subject_id:
            error_code = "invalid_subject"
        elif action == CDP_ACTION_OPT_OUT:
            try:
                await process_opt_out(subject_id)
            except Exception as exc:  # noqa: BLE001 - mapped to a safe code below
                error_code = _safe_error_code(exc)
                if not isinstance(exc, (admin.PostHogAdminError, PostHogCDPError)):
                    logger.warning(
                        "PostHog CDP opt-out job failed (%s)",
                        type(exc).__name__,
                    )
        elif action == CDP_ACTION_DELETION:
            try:
                await process_deletion(subject_id)
            except Exception as exc:  # noqa: BLE001 - mapped to a safe code below
                error_code = _safe_error_code(exc)
                if not isinstance(exc, (admin.PostHogAdminError, PostHogCDPError)):
                    logger.warning(
                        "PostHog CDP deletion job failed (%s)",
                        type(exc).__name__,
                    )
        else:
            error_code = "unsupported_action"

        row = (
            await db.execute(
                select(PosthogPropagationJob)
                .where(PosthogPropagationJob.id == job_id)
                .with_for_update()
            )
        ).scalar_one_or_none()
        if row is None:
            await db.commit()
            continue
        if error_code is None:
            row.status = "completed"
            row.last_error_code = None
            row.completed_at = current
            row.next_attempt_at = current
            row.updated_at = current
            completed += 1
        elif attempts >= MAX_ATTEMPTS:
            row.status = "failed"
            row.last_error_code = error_code
            row.completed_at = current
            row.updated_at = current
            failed += 1
        else:
            row.status = "pending"
            row.last_error_code = error_code
            row.next_attempt_at = current + timedelta(seconds=backoff_seconds(attempts))
            row.updated_at = current
            retried += 1
        await db.commit()

    return {
        "processed": processed,
        "completed": completed,
        "retried": retried,
        "failed": failed,
    }


# --------------------------------------------------------------------------- #
#  Admin status projection                                                    #
# --------------------------------------------------------------------------- #


async def queue_status(
    db: AsyncSession, *, now: datetime | None = None
) -> dict[str, Any]:
    now = now or datetime.now(timezone.utc)
    rows = (
        await db.execute(
            select(
                PosthogPropagationJob.status,
                func.count(PosthogPropagationJob.id),
                func.min(PosthogPropagationJob.created_at),
            ).group_by(PosthogPropagationJob.status)
        )
    ).all()
    counts = {status: 0 for status in ("pending", "processing", "completed", "failed")}
    oldest: dict[str, datetime | None] = {
        status: None for status in counts
    }
    for status, count, oldest_at in rows:
        if status in counts:
            counts[status] = int(count or 0)
            oldest[status] = oldest_at
    last_error = (
        await db.execute(
            select(PosthogPropagationJob.last_error_code)
            .where(PosthogPropagationJob.last_error_code.is_not(None))
            .order_by(PosthogPropagationJob.updated_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()

    def age(value: datetime | None) -> int | None:
        if value is None:
            return None
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return max(0, int((now - value).total_seconds()))

    return {
        "pending": counts["pending"],
        "processing": counts["processing"],
        "completed": counts["completed"],
        "failed": counts["failed"],
        "total": sum(counts.values()),
        "oldest_pending_age_seconds": age(oldest["pending"]),
        "oldest_processing_age_seconds": age(oldest["processing"]),
        "oldest_failed_age_seconds": age(oldest["failed"]),
        "last_error_code": last_error if isinstance(last_error, str) else None,
    }


_DELIVERY_SUCCESS_NAMES = frozenset({"succeeded", "success", "successes"})
_DELIVERY_FAILURE_NAMES = frozenset(
    {
        "failed",
        "failure",
        "failures",
        "inputs_failed",
        "input_failed",
        "error",
        "errors",
        "disabled_permanently",
        "quota_limited",
    }
)
_DELIVERY_FILTERED_NAMES = frozenset({"filtered", "dropped", "budget_skipped"})


def _project_metrics(payload: Mapping[str, Any] | None) -> dict[str, Any]:
    if not isinstance(payload, Mapping):
        return {
            "status": "unknown",
            "series": [],
            "total": None,
            "points": 0,
            "succeeded": None,
            "failed": None,
            "filtered": None,
        }
    raw_series = payload.get("series")
    if not isinstance(raw_series, list):
        return {
            "status": "unknown",
            "series": [],
            "total": None,
            "points": 0,
            "succeeded": None,
            "failed": None,
            "filtered": None,
        }
    series: list[dict[str, Any]] = []
    total = 0
    points = 0
    succeeded_total = 0
    failed_total = 0
    filtered_total = 0
    succeeded_seen = False
    failed_seen = False
    filtered_seen = False
    for item in raw_series[:20]:
        if not isinstance(item, Mapping):
            continue
        raw_name = item.get("name")
        name = (
            raw_name.strip()
            if isinstance(raw_name, str) and _SAFE_ID_RE.fullmatch(raw_name.strip())
            else None
        )
        name = name or "unknown"
        raw_values = item.get("values")
        values = []
        if isinstance(raw_values, list):
            for value in raw_values[:200]:
                bounded = _bounded_int(value, minimum=0)
                if bounded is not None:
                    values.append(bounded)
        series_total = sum(values)
        bounded_total = min(series_total, MAX_COUNTER_VALUE)
        total += bounded_total
        points += len(values)
        normalized = name.lower()
        if normalized in _DELIVERY_SUCCESS_NAMES:
            succeeded_seen = True
            succeeded_total = min(MAX_COUNTER_VALUE, succeeded_total + bounded_total)
        elif normalized in _DELIVERY_FAILURE_NAMES:
            failed_seen = True
            failed_total = min(MAX_COUNTER_VALUE, failed_total + bounded_total)
        elif normalized in _DELIVERY_FILTERED_NAMES:
            filtered_seen = True
            filtered_total = min(MAX_COUNTER_VALUE, filtered_total + bounded_total)
        series.append(
            {
                "name": name,
                "points": len(values),
                "total": bounded_total,
                "last": values[-1] if values else None,
            }
        )
    return {
        "status": "ok",
        "series": series,
        "total": min(total, MAX_COUNTER_VALUE),
        "points": points,
        "succeeded": succeeded_total if succeeded_seen else None,
        "failed": failed_total if failed_seen else None,
        "filtered": filtered_total if filtered_seen else None,
    }


async def _destination_metrics(
    project_id: str, destination_id: str
) -> dict[str, Any]:
    try:
        payload = await admin._posthog_request(
            "GET",
            f"/api/projects/{project_id}/hog_functions/{destination_id}/metrics/",
            params={"after": "-7d", "interval": "day", "breakdown_by": "name"},
        )
    except Exception as exc:  # noqa: BLE001 - metrics are optional/unknown
        code = _safe_error_code(exc)
        if isinstance(exc, admin.PostHogAdminError):
            code = exc.code
        return {
            "status": "unknown",
            "series": [],
            "total": None,
            "points": 0,
            "succeeded": None,
            "failed": None,
            "filtered": None,
            "reason_code": code,
        }
    return _project_metrics(payload)


def _fallback_url(cfg: CDPConfig) -> str | None:
    if not cfg.api_host or not cfg.project_id:
        return None
    return f"{cfg.api_host}/project/{cfg.project_id}/pipeline/destinations"


async def fetch_destination_status() -> dict[str, Any]:
    """Project PostHog hog functions and optional metrics without secrets/inputs."""

    cfg = cdp_config()
    fallback = _fallback_url(cfg)
    approved_set = set(cfg.approved_destination_ids)
    if not admin.admin_config().configured:
        return {
            "destinations_status": "not_configured",
            "destinations_error_code": "not_configured",
            "destinations": [],
            "approved_destination_count": len(approved_set),
            "fallback_url": fallback,
        }
    admin_cfg = admin.admin_config()
    try:
        upstream = await admin._posthog_request(
            "GET", f"/api/projects/{admin_cfg.project_id}/hog_functions/"
        )
    except Exception as exc:  # noqa: BLE001 - status must stay safe/available
        code = _safe_error_code(exc)
        if isinstance(exc, admin.PostHogAdminError):
            code = exc.code
        logger.warning("PostHog CDP destination status failed (%s)", type(exc).__name__)
        return {
            "destinations_status": "error",
            "destinations_error_code": code,
            "destinations": [],
            "approved_destination_count": len(approved_set),
            "fallback_url": fallback,
        }
    raw_items = upstream.get("results")
    if not isinstance(raw_items, list):
        raw_items = upstream if isinstance(upstream, list) else []
    destinations: list[dict[str, Any]] = []
    for raw in raw_items:
        if len(destinations) >= MAX_DESTINATIONS_RETURNED:
            break
        if not isinstance(raw, Mapping):
            continue
        raw_type = _safe_clean_text(raw.get("type"), 40)
        normalized_type = (raw_type or "").lower()
        if normalized_type != "destination":
            continue
        destination_id = _safe_id(raw.get("id"))
        if not destination_id:
            continue
        enabled = raw.get("enabled") is True
        metrics = await _destination_metrics(admin_cfg.project_id, destination_id)
        destinations.append(
            {
                "id": destination_id,
                "name": _safe_clean_text(raw.get("name"), 120) or "Untitled destination",
                "type": normalized_type,
                "enabled": enabled,
                "approved": destination_id.lower() in approved_set,
                "updated_at": admin._safe_iso(raw.get("updated_at")),
                "delivery": metrics,
            }
        )
    return {
        "destinations_status": "ok",
        "destinations_error_code": None,
        "destinations": destinations,
        "approved_destination_count": len(approved_set),
        "fallback_url": fallback,
    }


async def admin_status(db: AsyncSession, *, now: datetime | None = None) -> dict[str, Any]:
    """Convenience composition for callers that do not need split DB release."""

    current = now or datetime.now(timezone.utc)
    queue = await queue_status(db, now=current)
    upstream = await fetch_destination_status()
    return {
        **cdp_config_status(),
        **upstream,
        "lifecycle_events": [
            {"event": event, "properties": sorted(props)}
            for event, props in CDP_LIFECYCLE_EVENTS.items()
        ],
        "queue": queue,
        "generated_at": current.isoformat(),
        "read_only": False,
        "destination_setup": "operator_only",
        "destination_control": "approved_disable",
        "secrets_exposed": False,
    }


# --------------------------------------------------------------------------- #
#  Admin destination disable (approved ids only)                              #
# --------------------------------------------------------------------------- #


def _verified_destination_payload(
    payload: Mapping[str, Any],
    expected_id: str,
    *,
    require_disabled: bool = False,
) -> tuple[bool, str | None]:
    """Verify an upstream hog function is the approved destination and enabled."""

    raw_id = _safe_id(payload.get("id"))
    if not raw_id or raw_id.lower() != expected_id:
        raise CDPUpstreamMismatch()
    raw_type = payload.get("type")
    if not isinstance(raw_type, str) or raw_type.strip().lower() != "destination":
        raise CDPUpstreamMismatch()
    enabled = payload.get("enabled")
    if not isinstance(enabled, bool):
        raise CDPUpstreamMismatch()
    if require_disabled and enabled is not False:
        raise CDPUpstreamMismatch()
    return enabled, admin._safe_iso(payload.get("updated_at"))


async def disable_approved_destination(
    destination_id: Any, *, reason: Any, confirm: Any
) -> dict[str, Any]:
    """Disable one operator-approved CDP destination using the admin key.

    The destination id must be an exact canonical UUID present in the parsed
    ``POSTHOG_CDP_APPROVED_DESTINATION_IDS`` allowlist. An already-disabled
    destination is an idempotent no-op without an upstream PATCH. Responses
    contain only the safe destination id, enabled state, changed flag and
    optional ISO timestamp; inputs, filters, URLs and raw bodies never survive.
    """

    admin._require_confirm(confirm)
    admin._validate_reason(reason)
    canonical = canonical_destination_id(destination_id)
    if canonical is None:
        raise CDPInvalidDestination()
    approved, approved_valid, _ = parse_approved_destination_ids(
        getattr(settings, "POSTHOG_CDP_APPROVED_DESTINATION_IDS", "")
    )
    if not approved_valid:
        raise CDPNotConfigured("PostHog CDP destination allowlist is invalid.")
    if canonical not in approved:
        raise CDPUnapprovedDestination()
    cfg = admin._require_config()
    path = f"/api/projects/{cfg.project_id}/hog_functions/{canonical}/"
    before = await admin._posthog_request("GET", path)
    before_enabled, before_updated_at = _verified_destination_payload(before, canonical)
    if before_enabled is False:
        return {
            "id": canonical,
            "enabled": False,
            "changed": False,
            "updated_at": before_updated_at,
        }
    after = await admin._posthog_request(
        "PATCH",
        path,
        json_body={"enabled": False},
    )
    _, updated_at = _verified_destination_payload(
        after, canonical, require_disabled=True
    )
    return {
        "id": canonical,
        "enabled": False,
        "changed": True,
        "updated_at": updated_at,
    }
