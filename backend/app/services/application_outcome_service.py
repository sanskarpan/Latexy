"""Application-outcome signals: candidate reports, priority signal, employer events.

Privacy and trust boundaries:

* Employer-reported and candidate-reported events always carry an explicit
  ``source``. Summaries never derive a "ghosted" boolean or relabel candidate
  activity as employer activity.
* Raw applicant email addresses are never stored or logged. Employer ingestion
  hashes the normalized email immediately with HMAC-SHA256 before correlation.
* Public signal links return only a self-reported priority label and disclosure
  while the owner-visible token is active. They never include company, role,
  events, notes, email or analytics identifiers.
* Employer integration bearer keys are shown once at creation; only a bounded
  prefix and SHA-256 hash are persisted.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Mapping, Optional, Sequence
from urllib.parse import urlsplit

from sqlalchemy import or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from ..core.config import settings
from ..core.logging import get_logger
from ..database.models import (
    ApplicationCandidateSignal,
    ApplicationOutcomeEvent,
    ApplicationSubmission,
    EmployerIntegration,
    JobApplication,
)

logger = get_logger(__name__)

CANDIDATE_EVENT_TYPES = frozenset({"interview", "offer", "rejected", "withdrawn", "no_response"})
EMPLOYER_EVENT_TYPES = frozenset({"viewed", "downloaded", "responded", "rejected", "offer", "interview"})
OUTCOME_EVENT_TYPES = CANDIDATE_EVENT_TYPES | EMPLOYER_EVENT_TYPES
CANDIDATE_STATUS_SYNC = {
    "offer": "offer",
    "rejected": "rejected",
    "withdrawn": "withdrawn",
}
REJECTION_REASON_CODES = frozenset({"qualifications", "experience", "timing", "role_closed", "other"})
EMPLOYER_RESPONSE_EVENTS = frozenset({"responded", "rejected", "offer", "interview"})
FUTURE_SKEW = timedelta(minutes=5)
MAX_NOTE_LENGTH = 500
MAX_IDENTIFIER_LENGTH = 128
MAX_EMPLOYER_BATCH = 50
EMAIL_HASH_DOMAIN = b"latexy.application_outcome.email.v1:"
FALLBACK_SECRET_DOMAIN = b"latexy.application_outcome.match.v1:"
_OPAQUE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_COMPANY_TOKEN_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_EMPLOYER_KEY_PREFIX = "lx_emp_"
PROVIDERS = frozenset({"greenhouse", "lever"})

PUBLIC_SIGNAL_LABEL = "Priority candidate"
PUBLIC_SIGNAL_DISCLOSURE = (
    "Self-reported by the candidate. Latexy has not verified this signal and it "
    "does not represent an employer endorsement or interest."
)


class OutcomeError(Exception):
    """Base user-safe outcome service error."""

    status_code = 400
    code = "outcome_error"

    def __init__(self, message: str, *, code: Optional[str] = None, status_code: Optional[int] = None):
        super().__init__(message)
        self.message = message
        if code:
            self.code = code
        if status_code is not None:
            self.status_code = status_code


class OutcomeValidationError(OutcomeError, ValueError):
    status_code = 422
    code = "invalid_outcome"


class OutcomeNotFound(OutcomeError, LookupError):
    status_code = 404
    code = "not_found"


# --------------------------------------------------------------------------- #
#  Email matching and provider response extraction                            #
# --------------------------------------------------------------------------- #


def normalize_email(email: str) -> str:
    if not isinstance(email, str):
        raise OutcomeValidationError("Invalid applicant email")
    normalized = email.strip().casefold()
    if not normalized or len(normalized) > 320 or "@" not in normalized:
        raise OutcomeValidationError("Invalid applicant email")
    return normalized


def _match_key() -> bytes:
    configured = (getattr(settings, "APPLICATION_OUTCOME_MATCH_KEY", "") or "").strip()
    if configured:
        return configured.encode("utf-8")
    fallback = (settings.BETTER_AUTH_SECRET or settings.JWT_SECRET_KEY or "").strip()
    if not fallback:
        raise OutcomeValidationError("Outcome matching key is not configured")
    return hashlib.sha256(FALLBACK_SECRET_DOMAIN + fallback.encode("utf-8")).digest()


def hash_applicant_email(email: str) -> str:
    """Return a keyed, domain-separated hash of a normalized applicant email."""
    normalized = normalize_email(email)
    return hmac.new(
        _match_key(),
        EMAIL_HASH_DOMAIN + normalized.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def _bounded_opaque(value: Any) -> Optional[str]:
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        return None
    candidate = str(value).strip()
    if not candidate or len(candidate) > MAX_IDENTIFIER_LENGTH:
        return None
    if not _OPAQUE_ID_RE.fullmatch(candidate):
        return None
    return candidate


def extract_external_application_id(provider_response: Any, provider: Optional[str] = None) -> Optional[str]:
    """Extract a bounded opaque provider application id from an apply response.

    Provider responses vary between ids under ``id``/``application_id``/``applicationId``
    and occasional wrapper objects. Values that are not bounded opaque identifiers
    are ignored rather than persisted.
    """
    if not isinstance(provider_response, Mapping):
        return None
    sources: list[Mapping[str, Any]] = [provider_response]
    data = provider_response.get("data")
    if isinstance(data, Mapping):
        sources.append(data)
    keys_by_provider = {
        "greenhouse": ("application_id", "applicationId", "id"),
        "lever": ("applicationId", "application_id", "id"),
    }
    keys = keys_by_provider.get(provider or "", ("application_id", "applicationId", "id"))
    for source in sources:
        for key in keys:
            if key in source:
                value = _bounded_opaque(source.get(key))
                if value is not None:
                    return value
    return None


# --------------------------------------------------------------------------- #
#  Validation helpers                                                         #
# --------------------------------------------------------------------------- #


def _as_utc(value: Optional[datetime]) -> Optional[datetime]:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def normalize_event_type(event: Any, source: str) -> str:
    if not isinstance(event, str):
        raise OutcomeValidationError("Invalid outcome event")
    canonical = event.strip().lower()
    if source == "employer" and canonical == "response":
        # Accept the natural synonym while storing one canonical employer event.
        canonical = "responded"
    allowed = CANDIDATE_EVENT_TYPES if source == "candidate" else EMPLOYER_EVENT_TYPES
    if canonical not in allowed:
        raise OutcomeValidationError("Unsupported outcome event for this source")
    return canonical


def normalize_reason_code(reason_code: Any, event: str) -> Optional[str]:
    if reason_code is None:
        return None
    if not isinstance(reason_code, str):
        raise OutcomeValidationError("Invalid rejection reason")
    canonical = reason_code.strip().lower()
    if not canonical:
        return None
    if event != "rejected":
        raise OutcomeValidationError("reason_code is only allowed for rejected outcomes")
    if canonical not in REJECTION_REASON_CODES:
        raise OutcomeValidationError("Unsupported rejection reason")
    return canonical


def normalize_note(note: Any, source: str) -> Optional[str]:
    if note is None:
        return None
    if not isinstance(note, str):
        raise OutcomeValidationError("Invalid outcome note")
    if source == "employer":
        if note.strip():
            raise OutcomeValidationError("Employer events cannot include notes")
        return None
    cleaned = note.strip()
    if not cleaned:
        return None
    if len(cleaned) > MAX_NOTE_LENGTH:
        raise OutcomeValidationError(f"Note must be at most {MAX_NOTE_LENGTH} characters")
    return cleaned


def normalize_occurred_at(value: Any, *, now: Optional[datetime] = None) -> datetime:
    current = _as_utc(now) or _now()
    if value is None:
        return current
    if isinstance(value, str):
        raw = value.strip()
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(raw)
        except ValueError as exc:
            raise OutcomeValidationError("Invalid occurrence timestamp") from exc
    elif isinstance(value, datetime):
        parsed = value
    else:
        raise OutcomeValidationError("Invalid occurrence timestamp")
    occurred = _as_utc(parsed)
    if occurred is None:
        raise OutcomeValidationError("Invalid occurrence timestamp")
    if occurred > current + FUTURE_SKEW:
        raise OutcomeValidationError("Outcome timestamp cannot be in the future")
    return occurred


def normalize_external_event_id(value: Any) -> str:
    if not isinstance(value, str):
        raise OutcomeValidationError("Invalid external event id")
    cleaned = value.strip()
    if not cleaned or len(cleaned) > MAX_IDENTIFIER_LENGTH:
        raise OutcomeValidationError("Invalid external event id")
    if not _OPAQUE_ID_RE.fullmatch(cleaned):
        raise OutcomeValidationError("Invalid external event id")
    return cleaned


def _get_field(item: Any, name: str, default: Any = None) -> Any:
    if isinstance(item, Mapping):
        return item.get(name, default)
    return getattr(item, name, default)


def _event_source(item: Any) -> str:
    return str(_get_field(item, "source", "") or "").lower()


def _event_type(item: Any) -> str:
    return str(_get_field(item, "event", "") or "").lower()


def _event_time(item: Any) -> Optional[datetime]:
    return _as_utc(_get_field(item, "occurred_at"))


def _event_received(item: Any) -> Optional[datetime]:
    return _as_utc(_get_field(item, "received_at"))


def _iso(value: Optional[datetime]) -> Optional[str]:
    aware = _as_utc(value)
    return aware.isoformat() if aware else None


def serialize_event(event: ApplicationOutcomeEvent) -> dict[str, Any]:
    """Owner-safe event serialization; never exposes integration ids or hashes."""
    return {
        "id": str(event.id),
        "application_id": str(event.application_id),
        "source": event.source,
        "event": event.event,
        "reason_code": event.reason_code,
        "note": event.note if event.source == "candidate" else None,
        "occurred_at": _iso(event.occurred_at),
        "received_at": _iso(event.received_at),
    }


# --------------------------------------------------------------------------- #
#  Summaries                                                                  #
# --------------------------------------------------------------------------- #


def summarize_events(
    events: Iterable[Any],
    applied_at: Optional[datetime] = None,
) -> dict[str, Any]:
    """Summarize events without deriving an employer-ghosting claim.

    Only rows explicitly sourced ``employer`` populate viewed/downloaded/
    response fields and response days. Candidate ``no_response`` is surfaced as
    a separate self-reported boolean. There is deliberately no ``ghosted`` key.
    """
    event_list = list(events)
    employer_events = [item for item in event_list if _event_source(item) == "employer"]
    candidate_events = [item for item in event_list if _event_source(item) == "candidate"]

    def _first(kind: str) -> Optional[datetime]:
        times = [
            _event_time(item)
            for item in employer_events
            if _event_type(item) == kind and _event_time(item) is not None
        ]
        return min(times) if times else None

    viewed_at = _first("viewed")
    downloaded_at = _first("downloaded")
    response_times = [
        _event_time(item)
        for item in employer_events
        if _event_type(item) in EMPLOYER_RESPONSE_EVENTS and _event_time(item) is not None
    ]
    first_response_at = min(response_times) if response_times else None

    applied = _as_utc(applied_at)
    days_to_response: Optional[int] = None
    if first_response_at is not None and applied is not None:
        days_to_response = max(0, int((first_response_at - applied).total_seconds() // 86400))

    latest_employer_event: Optional[dict[str, Any]] = None
    if employer_events:
        latest = max(
            employer_events,
            key=lambda item: (
                _event_time(item) or datetime.min.replace(tzinfo=timezone.utc),
                _event_received(item) or datetime.min.replace(tzinfo=timezone.utc),
            ),
        )
        latest_employer_event = {
            "event": _event_type(latest),
            "occurred_at": _iso(_event_time(latest)),
            "reason_code": _get_field(latest, "reason_code"),
        }

    return {
        "employer_viewed_at": _iso(viewed_at),
        "employer_downloaded_at": _iso(downloaded_at),
        "first_employer_response_at": _iso(first_response_at),
        "days_to_first_employer_response": days_to_response,
        "latest_employer_event": latest_employer_event,
        "candidate_no_response_reported": any(
            _event_type(item) == "no_response" for item in candidate_events
        ),
    }


def _empty_summary() -> dict[str, Any]:
    summary = summarize_events([])
    summary["priority"] = False
    summary["visible_to_employer"] = False
    return summary


def _serialize_candidate_signal(
    signal: Optional[ApplicationCandidateSignal],
    *,
    include_share_url: bool = True,
) -> dict[str, Any]:
    if signal is None:
        return {
            "priority": False,
            "visible_to_employer": False,
            "share_url": None,
            "share_token_created_at": None,
        }
    share_url = None
    if include_share_url and signal.visible_to_employer and signal.share_token:
        share_url = f"{settings.FRONTEND_URL.rstrip('/')}/application-signal/{signal.share_token}"
    return {
        "priority": bool(signal.priority),
        "visible_to_employer": bool(signal.visible_to_employer),
        "share_url": share_url,
        "share_token_created_at": _iso(signal.share_token_created_at),
    }


async def load_outcome_summaries(
    db: AsyncSession,
    application_ids: Sequence[str],
    *,
    user_id: Optional[str] = None,
) -> dict[str, dict[str, Any]]:
    """Batch-load tracker outcome summaries for applications in two queries."""
    ids = list(dict.fromkeys(str(item) for item in application_ids if item))
    if not ids:
        return {}

    applied_stmt = select(JobApplication.id, JobApplication.applied_at).where(
        JobApplication.id.in_(ids)
    )
    events_stmt = select(ApplicationOutcomeEvent).where(
        ApplicationOutcomeEvent.application_id.in_(ids)
    )
    signals_stmt = select(ApplicationCandidateSignal).where(
        ApplicationCandidateSignal.application_id.in_(ids)
    )
    if user_id is not None:
        applied_stmt = applied_stmt.where(JobApplication.user_id == user_id)
        events_stmt = events_stmt.where(ApplicationOutcomeEvent.user_id == user_id)
        signals_stmt = signals_stmt.where(ApplicationCandidateSignal.user_id == user_id)

    applied_rows = (await db.execute(applied_stmt)).all()
    applied_map = {str(row[0]): row[1] for row in applied_rows}
    event_rows = (await db.execute(events_stmt)).scalars().all()
    signal_rows = (await db.execute(signals_stmt)).scalars().all()

    grouped_events: dict[str, list[ApplicationOutcomeEvent]] = {app_id: [] for app_id in ids}
    for event in event_rows:
        grouped_events.setdefault(str(event.application_id), []).append(event)
    signals_map = {str(signal.application_id): signal for signal in signal_rows}

    summaries: dict[str, dict[str, Any]] = {}
    for app_id in ids:
        summary = summarize_events(grouped_events.get(app_id, []), applied_map.get(app_id))
        signal = signals_map.get(app_id)
        summary["priority"] = bool(signal.priority) if signal else False
        summary["visible_to_employer"] = bool(signal.visible_to_employer) if signal else False
        summaries[app_id] = summary
    return summaries


# --------------------------------------------------------------------------- #
#  Candidate operations                                                       #
# --------------------------------------------------------------------------- #


async def _owned_application(db: AsyncSession, user_id: str, application_id: str) -> Optional[JobApplication]:
    result = await db.execute(
        select(JobApplication).where(
            JobApplication.id == application_id,
            JobApplication.user_id == user_id,
        )
    )
    return result.scalar_one_or_none()


async def record_candidate_outcome(
    db: AsyncSession,
    *,
    user_id: str,
    application_id: str,
    event: str,
    reason_code: Optional[str] = None,
    note: Optional[str] = None,
    occurred_at: Optional[datetime] = None,
    update_tracker_status: bool = True,
    now: Optional[datetime] = None,
) -> tuple[ApplicationOutcomeEvent, JobApplication]:
    app = await _owned_application(db, user_id, application_id)
    if app is None:
        raise OutcomeNotFound("Application not found")
    canonical_event = normalize_event_type(event, "candidate")
    canonical_reason = normalize_reason_code(reason_code, canonical_event)
    canonical_note = normalize_note(note, "candidate")
    current = _as_utc(now) or _now()
    occurred = normalize_occurred_at(occurred_at, now=current)
    row = ApplicationOutcomeEvent(
        application_id=app.id,
        user_id=user_id,
        source="candidate",
        event=canonical_event,
        reason_code=canonical_reason,
        note=canonical_note,
        occurred_at=occurred,
        received_at=current,
    )
    db.add(row)
    if update_tracker_status and canonical_event in CANDIDATE_STATUS_SYNC:
        app.status = CANDIDATE_STATUS_SYNC[canonical_event]
        app.updated_at = current
    await db.flush()
    await db.refresh(row)
    return row, app


async def delete_candidate_outcome(
    db: AsyncSession,
    *,
    user_id: str,
    application_id: str,
    event_id: str,
) -> ApplicationOutcomeEvent:
    app = await _owned_application(db, user_id, application_id)
    if app is None:
        raise OutcomeNotFound("Application not found")
    result = await db.execute(
        select(ApplicationOutcomeEvent).where(
            ApplicationOutcomeEvent.id == event_id,
            ApplicationOutcomeEvent.application_id == application_id,
            ApplicationOutcomeEvent.user_id == user_id,
            ApplicationOutcomeEvent.source == "candidate",
        )
    )
    row = result.scalar_one_or_none()
    if row is None:
        raise OutcomeNotFound("Outcome event not found")
    await db.delete(row)
    await db.flush()
    return row


async def get_application_outcome_view(
    db: AsyncSession,
    *,
    user_id: str,
    application_id: str,
) -> dict[str, Any]:
    app = await _owned_application(db, user_id, application_id)
    if app is None:
        raise OutcomeNotFound("Application not found")
    summaries = await load_outcome_summaries(db, [application_id], user_id=user_id)
    summary = summaries.get(application_id) or _empty_summary()
    events_result = await db.execute(
        select(ApplicationOutcomeEvent)
        .where(
            ApplicationOutcomeEvent.application_id == application_id,
            ApplicationOutcomeEvent.user_id == user_id,
        )
        .order_by(
            ApplicationOutcomeEvent.occurred_at.desc(),
            ApplicationOutcomeEvent.received_at.desc(),
            ApplicationOutcomeEvent.id.desc(),
        )
    )
    events = events_result.scalars().all()
    signal_result = await db.execute(
        select(ApplicationCandidateSignal).where(
            ApplicationCandidateSignal.application_id == application_id,
            ApplicationCandidateSignal.user_id == user_id,
        )
    )
    signal = signal_result.scalar_one_or_none()
    return {
        "application_id": str(app.id),
        "summary": summary,
        "events": [serialize_event(row) for row in events],
        "candidate_signal": _serialize_candidate_signal(signal),
    }


async def update_candidate_signal(
    db: AsyncSession,
    *,
    user_id: str,
    application_id: str,
    priority: Optional[bool] = None,
    visible_to_employer: Optional[bool] = None,
) -> dict[str, Any]:
    if priority is None and visible_to_employer is None:
        raise OutcomeValidationError("Provide priority or visible_to_employer")
    app = await _owned_application(db, user_id, application_id)
    if app is None:
        raise OutcomeNotFound("Application not found")

    result = await db.execute(
        select(ApplicationCandidateSignal).where(
            ApplicationCandidateSignal.application_id == application_id,
            ApplicationCandidateSignal.user_id == user_id,
        )
    )
    signal = result.scalar_one_or_none()
    if signal is None:
        signal = ApplicationCandidateSignal(
            application_id=application_id,
            user_id=user_id,
            priority=False,
            visible_to_employer=False,
        )
        db.add(signal)

    current_priority = bool(signal.priority)
    current_visible = bool(signal.visible_to_employer)
    next_priority = current_priority if priority is None else bool(priority)
    next_visible = current_visible if visible_to_employer is None else bool(visible_to_employer)

    if next_visible and not next_priority:
        raise OutcomeValidationError("Priority must be enabled before the signal can be shared")
    if not next_priority and current_visible and visible_to_employer is None:
        raise OutcomeValidationError("Disable sharing before removing priority")

    now = _now()
    signal.priority = next_priority
    signal.visible_to_employer = next_visible
    if next_visible:
        if not signal.share_token:
            signal.share_token = secrets.token_urlsafe(32)
            signal.share_token_created_at = now
    else:
        # Revocation clears the token permanently. Re-sharing later mints a new
        # token, so an old public link can never be revived.
        signal.share_token = None
        signal.share_token_created_at = None
    signal.updated_at = now
    await db.flush()
    await db.refresh(signal)
    return _serialize_candidate_signal(signal)


async def get_public_signal_payload(db: AsyncSession, token: str) -> Optional[dict[str, Any]]:
    if not token or len(token) > 128:
        return None
    result = await db.execute(
        select(ApplicationCandidateSignal.application_id).where(
            ApplicationCandidateSignal.share_token == token,
            ApplicationCandidateSignal.visible_to_employer.is_(True),
            ApplicationCandidateSignal.priority.is_(True),
        )
    )
    if result.scalar_one_or_none() is None:
        return None
    return {
        "priority": True,
        "label": PUBLIC_SIGNAL_LABEL,
        "disclosure": PUBLIC_SIGNAL_DISCLOSURE,
    }


# --------------------------------------------------------------------------- #
#  Employer integrations and ingestion                                        #
# --------------------------------------------------------------------------- #


def _employer_key_hash(raw_key: str) -> str:
    return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()


def normalize_integration_name(name: Any) -> str:
    if not isinstance(name, str):
        raise OutcomeValidationError("Invalid integration name")
    cleaned = name.strip()
    if not 1 <= len(cleaned) <= 120:
        raise OutcomeValidationError("Integration name must be 1-120 characters")
    if any(ord(ch) < 32 for ch in cleaned):
        raise OutcomeValidationError("Integration name contains control characters")
    return cleaned


def normalize_provider(provider: Any) -> str:
    if not isinstance(provider, str):
        raise OutcomeValidationError("Invalid provider")
    normalized = provider.strip().lower()
    if normalized not in PROVIDERS:
        raise OutcomeValidationError("Provider must be greenhouse or lever")
    return normalized


def normalize_company_token(value: Any) -> str:
    if not isinstance(value, str):
        raise OutcomeValidationError("Invalid company_token")
    cleaned = value.strip().lower()
    if not _COMPANY_TOKEN_RE.fullmatch(cleaned):
        raise OutcomeValidationError(
            "company_token must be 1-64 lowercase letters, digits, dots, underscores or hyphens"
        )
    return cleaned


def _submission_company_token(provider: str, application_url: Any) -> Optional[str]:
    """Extract the employer board/company token from a submission URL.

    Greenhouse hosted boards use ``/<board_token>/jobs/...`` on
    ``*.greenhouse.io``; Lever hosted boards use ``/<company>/<posting>`` on
    ``*.lever.co``. Anything else fails closed so a key for one company can
    never inject outcomes for another company's applicants.
    """
    if provider not in PROVIDERS or not isinstance(application_url, str):
        return None
    raw = application_url.strip()
    if not raw:
        return None
    try:
        parsed = urlsplit(raw)
    except ValueError:
        return None
    if parsed.scheme not in {"http", "https"}:
        return None
    host = (parsed.hostname or "").lower().rstrip(".")
    if provider == "greenhouse":
        if host != "greenhouse.io" and not host.endswith(".greenhouse.io"):
            return None
    else:
        if host != "lever.co" and not host.endswith(".lever.co"):
            return None
    segments = [segment for segment in parsed.path.split("/") if segment]
    if not segments:
        return None
    candidate = segments[0].strip().lower()
    return candidate if _COMPANY_TOKEN_RE.fullmatch(candidate) else None


def generate_employer_key() -> tuple[str, str, str]:
    raw_key = f"{_EMPLOYER_KEY_PREFIX}{secrets.token_urlsafe(32)}"
    key_prefix = raw_key[:16]
    return raw_key, key_prefix, _employer_key_hash(raw_key)


async def create_employer_integration(
    db: AsyncSession,
    *,
    name: str,
    provider: str,
    company_token: str,
    created_by: Optional[str],
) -> tuple[EmployerIntegration, str]:
    canonical_name = normalize_integration_name(name)
    canonical_provider = normalize_provider(provider)
    canonical_company = normalize_company_token(company_token)
    raw_key, key_prefix, key_hash = generate_employer_key()
    integration = EmployerIntegration(
        name=canonical_name,
        provider=canonical_provider,
        company_token=canonical_company,
        key_prefix=key_prefix,
        key_hash=key_hash,
        is_active=True,
        created_by=created_by,
        request_count=0,
    )
    db.add(integration)
    await db.flush()
    await db.refresh(integration)
    return integration, raw_key


def serialize_integration(integration: EmployerIntegration) -> dict[str, Any]:
    """Metadata only: never returns the key hash or raw bearer key."""
    return {
        "id": str(integration.id),
        "name": integration.name,
        "provider": integration.provider,
        "company_token": integration.company_token,
        "key_prefix": integration.key_prefix,
        "is_active": bool(integration.is_active),
        "created_by": str(integration.created_by) if integration.created_by else None,
        "last_used_at": _iso(integration.last_used_at),
        "request_count": int(integration.request_count or 0),
        "created_at": _iso(integration.created_at),
        "updated_at": _iso(integration.updated_at),
    }


async def authenticate_employer_integration(
    db: AsyncSession, raw_key: Optional[str]
) -> Optional[EmployerIntegration]:
    if not raw_key or not isinstance(raw_key, str):
        return None
    cleaned = raw_key.strip()
    if not cleaned.startswith(_EMPLOYER_KEY_PREFIX) or len(cleaned) > 256:
        return None
    result = await db.execute(
        select(EmployerIntegration).where(
            EmployerIntegration.key_hash == _employer_key_hash(cleaned),
            EmployerIntegration.is_active.is_(True),
        )
    )
    return result.scalar_one_or_none()


async def revoke_employer_integration(
    db: AsyncSession, integration_id: str
) -> Optional[EmployerIntegration]:
    result = await db.execute(
        select(EmployerIntegration).where(EmployerIntegration.id == integration_id)
    )
    integration = result.scalar_one_or_none()
    if integration is None:
        return None
    integration.is_active = False
    integration.updated_at = _now()
    await db.flush()
    await db.refresh(integration)
    return integration


async def touch_employer_integration(db: AsyncSession, integration: EmployerIntegration) -> None:
    now = _now()
    integration.last_used_at = now
    integration.request_count = int(integration.request_count or 0) + 1
    integration.updated_at = now
    await db.flush()


def normalize_job_id(job_id: Any) -> str:
    if isinstance(job_id, bool):
        raise OutcomeValidationError("Invalid job_id")
    if isinstance(job_id, int):
        job_id = str(job_id)
    if not isinstance(job_id, str):
        raise OutcomeValidationError("Invalid job_id")
    cleaned = job_id.strip()
    if not cleaned or len(cleaned) > MAX_IDENTIFIER_LENGTH:
        raise OutcomeValidationError("Invalid job_id")
    return cleaned


async def correlate_submission(
    db: AsyncSession,
    *,
    provider: str,
    job_id: str,
    company_token: str,
    external_application_id: Optional[str] = None,
    applicant_email_hash: Optional[str] = None,
) -> Optional[ApplicationSubmission]:
    """Return exactly one submitted, tracker-linked submission matching identifier.

    The submission URL must also belong to the integration's bound employer
    board/company token. Zero matches, multiple matches and ambiguous inputs are
    dropped silently by returning ``None``. The caller must never reveal whether
    correlation matched.
    """
    if not external_application_id and not applicant_email_hash:
        return None
    canonical_company = normalize_company_token(company_token)
    clauses = []
    if external_application_id:
        clauses.append(ApplicationSubmission.external_application_id == external_application_id)
    if applicant_email_hash:
        clauses.append(ApplicationSubmission.applicant_email_hash == applicant_email_hash)

    stmt = select(ApplicationSubmission).where(
        ApplicationSubmission.platform == provider,
        ApplicationSubmission.platform_job_id == job_id,
        ApplicationSubmission.status == "submitted",
        ApplicationSubmission.job_tracker_id.isnot(None),
        or_(*clauses),
    )
    rows = (await db.execute(stmt)).scalars().all()
    matching = [
        row
        for row in rows
        if _submission_company_token(row.platform, row.application_url) == canonical_company
    ]
    if len(matching) != 1:
        return None
    return matching[0]


async def ingest_employer_events(
    db: AsyncSession,
    *,
    integration: EmployerIntegration,
    job_id: str,
    events: Sequence[Any],
    external_application_id: Optional[str] = None,
    applicant_email_hash: Optional[str] = None,
) -> int:
    """Validate, correlate and idempotently persist a bounded employer batch.

    Raw email is not accepted here; callers must hash it before invocation.
    Returns the number of inserted rows (0 when dropped or fully deduplicated).
    """
    canonical_job_id = normalize_job_id(job_id)
    if not events or len(events) > MAX_EMPLOYER_BATCH:
        raise OutcomeValidationError(f"Provide between 1 and {MAX_EMPLOYER_BATCH} events")
    if not external_application_id and not applicant_email_hash:
        raise OutcomeValidationError("external_application_id or applicant_email is required")
    if external_application_id is not None:
        if not isinstance(external_application_id, str) or not _OPAQUE_ID_RE.fullmatch(external_application_id.strip()):
            raise OutcomeValidationError("Invalid external_application_id")
        external_application_id = external_application_id.strip()
    if applicant_email_hash is not None:
        if not isinstance(applicant_email_hash, str) or not re.fullmatch(r"[0-9a-f]{64}", applicant_email_hash):
            raise OutcomeValidationError("Invalid applicant email hash")

    now = _now()
    validated: list[dict[str, Any]] = []
    seen_event_ids: set[str] = set()
    for raw in events:
        event_id = normalize_external_event_id(_get_field(raw, "event_id"))
        if isinstance(raw, Mapping) and "note" in raw and raw.get("note") not in (None, ""):
            raise OutcomeValidationError("Employer events cannot include notes")
        event_type = normalize_event_type(_get_field(raw, "type"), "employer")
        reason_code = normalize_reason_code(_get_field(raw, "reason_code"), event_type)
        occurred_at = normalize_occurred_at(_get_field(raw, "occurred_at"), now=now)
        if event_id in seen_event_ids:
            continue
        seen_event_ids.add(event_id)
        validated.append(
            {
                "event_id": event_id,
                "event": event_type,
                "reason_code": reason_code,
                "occurred_at": occurred_at,
            }
        )
    if not validated:
        raise OutcomeValidationError("No events provided")

    submission = await correlate_submission(
        db,
        provider=integration.provider,
        job_id=canonical_job_id,
        company_token=integration.company_token,
        external_application_id=external_application_id,
        applicant_email_hash=applicant_email_hash,
    )
    if submission is None or submission.job_tracker_id is None:
        return 0

    rows = [
        {
            "application_id": submission.job_tracker_id,
            "user_id": submission.user_id,
            "source": "employer",
            "event": item["event"],
            "reason_code": item["reason_code"],
            "note": None,
            "occurred_at": item["occurred_at"],
            "received_at": now,
            "employer_integration_id": integration.id,
            "external_event_id": item["event_id"],
        }
        for item in validated
    ]
    statement = (
        pg_insert(ApplicationOutcomeEvent)
        .values(rows)
        .on_conflict_do_nothing(
            constraint="uq_application_outcome_events_integration_external"
        )
    )
    result = await db.execute(statement)
    await db.flush()
    return int(result.rowcount or 0)
