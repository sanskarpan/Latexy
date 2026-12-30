"""Consent-gated in-app NPS/CSAT surveys and aggregate-only reporting (issue #2159).

Privacy boundary
----------------
* Definitions hold only bounded, admin-authored prompts and allowlisted
  targeting rules. No respondent data lives on a definition.
* Responses store one numeric score, allowlisted plan/feature/trigger/surface
  snapshots, and a pseudonymous ``respondent_key``: a domain-separated
  HMAC-SHA256 of the server-authenticated user id using ``JWT_SECRET_KEY``.
  No raw user id, email, name, IP address, user agent, comment, document text,
  or other free-form text column exists. Dismissals key on the same HMAC.
* A response write verifies the latest first-party consent decision from the
  ``usage_analytics`` consent rows for the opaque anonymous/session identifiers
  supplied by the client. Denied, withdrawn, missing or stale consent is
  rejected with 403; the raw consent identifiers are not stored, only the
  evidence label (``anonymous_id`` or ``session_id``) and verification time.
* Admin analytics returns aggregate shapes only. Samples below five are fully
  suppressed, small buckets hide a complementary bucket so subtraction cannot
  recover them, and no per-user or per-response row is ever returned.

GDPR / pseudonymous handling
----------------------------
Survey rows are intentionally pseudonymous rather than directly linked by FK to
``users``. Account deletion removes the user row and authentication links; the
remaining HMAC key cannot be tied to a deleted account without the server secret
and an existing user id, and requires re-computation against an account. The
tables contain no direct identifiers and remain aggregate-only, so no separate
GDPR deletion step is required; this is the documented pseudonymous handling.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Mapping, Sequence

from fastapi import Request
from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ..core.config import settings
from ..core.feature_registry import PLAN_FAMILIES, all_feature_keys
from ..core.redis import get_redis_client
from ..database import models
from ..middleware.rate_limiting import client_ip_id
from .admin_audit_service import AdminActor, record_admin_audit
from .analytics_definitions import utc_day_window
from .consent_analytics_service import (
    CONSENT_EVENT_ACTIONS,
    DECISION_BY_ACTION,
    normalize_identifier,
)
from .entitlement_service import entitlement_service

SurveyDefinition = models.SurveyDefinition
SurveyResponse = models.SurveyResponse
SurveyDismissal = models.SurveyDismissal
UsageAnalytics = models.UsageAnalytics

MIN_SAMPLE = 5
MAX_RANGE_DAYS = 365
MAX_RESPONSE_ROWS = 200_000
MAX_LIST_LIMIT = 100
DEFAULT_LIST_LIMIT = 50

SURVEY_KINDS: tuple[str, ...] = ("nps", "csat")
SURVEY_STATUSES: tuple[str, ...] = ("draft", "active", "paused", "archived")
SURVEY_TRIGGER_EVENTS: tuple[str, ...] = (
    "page_view",
    "dashboard_view",
    "compile_completed",
    "optimization_completed",
    "export_completed",
    "session_start",
    "manual",
)
SURVEY_SURFACES: tuple[str, ...] = (
    "app",
    "dashboard",
    "tracker",
    "settings",
    "templates",
    "billing",
    "byok",
    "account",
    "admin",
)
PLAN_FAMILY_ALLOWLIST: tuple[str, ...] = tuple(PLAN_FAMILIES)
FEATURE_KEY_ALLOWLIST: frozenset[str] = frozenset(all_feature_keys())
NPS_BUCKETS: tuple[str, ...] = ("promoters", "passives", "detractors")
CSAT_BUCKETS: tuple[str, ...] = ("score_1", "score_2", "score_3", "score_4", "score_5")
NPS_DERIVED: tuple[str, ...] = (
    "nps_score",
    "promoter_pct",
    "passive_pct",
    "detractor_pct",
    "average_score",
)
CSAT_DERIVED: tuple[str, ...] = (
    "average_score",
    "average",
    "top2_box_pct",
    "top2_box",
    "top2_box_count",
    "score_counts",
)

_KEY_RE = re.compile(r"^[a-z][a-z0-9_-]{1,63}$")
_SLUG_SAFE_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")
_EMAIL_RE = re.compile(r"\b[A-Z0-9._%+\-]+@[A-Z0-9.\-]+\.[A-Z]{2,}\b", re.IGNORECASE)
_SECRET_RE = re.compile(
    r"(?i)(?:bearer\s+[a-z0-9._\-]{12,}|sk_(?:live|test)_[a-z0-9]{8,}|"
    r"ghp_[a-z0-9]{20,}|xox[baprs]-[a-z0-9\-]{10,}|AKIA[0-9A-Z]{16}|"
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----|"
    r"api[_-]?key\s*[:=]\s*\S{8,}|password\s*[:=]\s*\S{4,})"
)

LUA_INCR_EXPIRE = """
local n = redis.call('INCR', KEYS[1])
if n == 1 then
  redis.call('EXPIRE', KEYS[1], ARGV[1])
end
return n
"""
RESPONSE_RATE_LIMIT = 10
RESPONSE_RATE_WINDOW = 60
DISMISS_RATE_LIMIT = 30
DISMISS_RATE_WINDOW = 60
IP_RESPONSE_RATE_LIMIT = 30
IP_DISMISS_RATE_LIMIT = 90
IP_RATE_WINDOW = 60


class SurveyError(ValueError):
    """Base validation/domain error with a route status code."""

    status_code = 422

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.message = message
        if status_code is not None:
            self.status_code = status_code


class SurveyValidationError(SurveyError):
    status_code = 422


class SurveyNotFoundError(SurveyError):
    status_code = 404


class SurveyConflictError(SurveyError):
    status_code = 409


class VersionConflictError(SurveyConflictError):
    """Optimistic concurrency token is stale."""


class SurveyForbiddenError(SurveyError):
    status_code = 403


class ConsentRequiredError(SurveyError):
    status_code = 403


class RateLimitExceeded(SurveyError):
    status_code = 429


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _as_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _iso(value: datetime | None) -> str | None:
    normalized = _as_utc(value)
    return normalized.isoformat() if normalized else None


# --------------------------------------------------------------------------- #
#  Validation helpers                                                          #
# --------------------------------------------------------------------------- #


def _clean_text(value: Any, *, field: str, min_length: int, max_length: int) -> str:
    if not isinstance(value, str):
        raise SurveyValidationError(f"{field} must be text")
    cleaned = " ".join(value.split())
    if not (min_length <= len(cleaned) <= max_length):
        raise SurveyValidationError(
            f"{field} must be {min_length}-{max_length} characters"
        )
    if any(ord(ch) < 32 and ch not in "\t\n\r" for ch in value):
        raise SurveyValidationError(f"{field} contains invalid control characters")
    if _EMAIL_RE.search(cleaned) or _SECRET_RE.search(cleaned):
        raise SurveyValidationError(f"{field} must not contain identifiers or secrets")
    return cleaned


def _normalize_key(value: Any) -> str:
    if not isinstance(value, str):
        raise SurveyValidationError("key must be text")
    normalized = value.strip().lower()
    if not _KEY_RE.fullmatch(normalized):
        raise SurveyValidationError(
            "key must be a 2-64 character lowercase slug beginning with a letter"
        )
    return normalized


def _normalize_enum(value: Any, allowed: Sequence[str], *, field: str) -> str:
    if not isinstance(value, str):
        raise SurveyValidationError(f"{field} must be text")
    normalized = value.strip().lower()
    if normalized not in allowed:
        raise SurveyValidationError(
            f"{field} must be one of: {', '.join(sorted(set(allowed)))}"
        )
    return normalized


def _normalize_plan_families(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple, set)):
        raise SurveyValidationError("target_plan_families must be an array")
    normalized: list[str] = []
    for item in value:
        family = _normalize_enum(
            item, PLAN_FAMILY_ALLOWLIST, field="target_plan_families"
        )
        if family not in normalized:
            normalized.append(family)
    if len(normalized) > len(PLAN_FAMILY_ALLOWLIST):
        raise SurveyValidationError("target_plan_families is too large")
    return normalized


def _normalize_feature_keys(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple, set)):
        raise SurveyValidationError("target_feature_keys must be an array")
    normalized: list[str] = []
    for item in value:
        if not isinstance(item, str):
            raise SurveyValidationError("target_feature_keys must contain text keys")
        key = item.strip()
        if key not in FEATURE_KEY_ALLOWLIST:
            raise SurveyValidationError(
                f"target_feature_keys contains unknown feature key: {key[:64]}"
            )
        if key not in normalized:
            normalized.append(key)
    if len(normalized) > 20:
        raise SurveyValidationError("target_feature_keys may list at most 20 features")
    return normalized


def _normalize_trigger_event(value: Any) -> str:
    return _normalize_enum(value, SURVEY_TRIGGER_EVENTS, field="trigger_event")


def _normalize_surface(value: Any) -> str:
    return _normalize_enum(value, SURVEY_SURFACES, field="surface")


def _normalize_int(value: Any, *, field: str, minimum: int, maximum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise SurveyValidationError(f"{field} must be an integer")
    if not (minimum <= value <= maximum):
        raise SurveyValidationError(f"{field} must be between {minimum} and {maximum}")
    return value


def _normalize_version(value: Any) -> int:
    return _normalize_int(value, field="expected_version", minimum=1, maximum=2_147_483_647)


def _normalize_reason(value: Any) -> str:
    if not isinstance(value, str):
        raise SurveyValidationError("reason is required (3-1000 characters)")
    cleaned = " ".join(value.split())
    if not (3 <= len(cleaned) <= 1000):
        raise SurveyValidationError("reason is required (3-1000 characters)")
    return cleaned


def _score_range(kind: str) -> tuple[int, int]:
    return (0, 10) if kind == "nps" else (1, 5)


def _validate_score(kind: str, score: Any) -> int:
    if isinstance(score, bool) or not isinstance(score, int):
        raise SurveyValidationError("score must be an integer")
    low, high = _score_range(kind)
    if not (low <= score <= high):
        raise SurveyValidationError(
            f"{kind.upper()} score must be between {low} and {high}"
        )
    return score


def _normalize_uuid(value: Any, *, field: str = "survey_id") -> str:
    try:
        return str(uuid.UUID(str(value)))
    except (ValueError, TypeError, AttributeError):
        raise SurveyValidationError(f"{field} must be a valid UUID") from None


# --------------------------------------------------------------------------- #
#  Consent and respondent pseudonymity                                         #
# --------------------------------------------------------------------------- #


def respondent_key_for_user(user_id: str) -> str:
    """Domain-separated HMAC-SHA256 pseudonym for one server-authenticated user."""

    secret = (settings.JWT_SECRET_KEY or "").strip()
    if not secret:
        raise SurveyValidationError("Survey respondent key is not configured")
    message = f"latexy:in-app-surveys:respondent:v1:{user_id}".encode("utf-8")
    return hmac.new(secret.encode("utf-8"), message, hashlib.sha256).hexdigest()


async def verify_response_consent(
    db: AsyncSession,
    *,
    anonymous_id: Any = None,
    session_id: Any = None,
) -> tuple[str, datetime]:
    """Require the latest first-party consent decision to be an active grant.

    The client-supplied opaque identifiers are only used to look up the latest
    consent decision; they are never stored on the survey response.
    """

    anon = normalize_identifier(anonymous_id)
    sess = normalize_identifier(session_id)
    conditions = []
    if anon:
        conditions.append(UsageAnalytics.event_metadata["anonymous_id"].as_string() == anon)
    if sess:
        conditions.append(UsageAnalytics.event_metadata["session_id"].as_string() == sess)
    if not conditions:
        raise ConsentRequiredError(
            "Analytics consent is required before submitting a survey response"
        )

    row = (
        await db.execute(
            select(
                UsageAnalytics.action,
                UsageAnalytics.created_at,
                UsageAnalytics.event_metadata,
            )
            .where(
                UsageAnalytics.action.in_(CONSENT_EVENT_ACTIONS),
                or_(*conditions),
            )
            .order_by(UsageAnalytics.created_at.desc(), UsageAnalytics.id.desc())
            .limit(1)
        )
    ).first()
    if row is None:
        raise ConsentRequiredError(
            "Analytics consent is required before submitting a survey response"
        )
    action, _created_at, metadata = row
    if DECISION_BY_ACTION.get(action) != "granted":
        raise ConsentRequiredError(
            "Analytics consent is required before submitting a survey response"
        )
    meta = metadata if isinstance(metadata, Mapping) else {}
    evidence = (
        "anonymous_id"
        if anon and normalize_identifier(meta.get("anonymous_id")) == anon
        else "session_id"
    )
    return evidence, _now()


# --------------------------------------------------------------------------- #
#  Rate limiting                                                               #
# --------------------------------------------------------------------------- #


async def _rate_limit_ok(key: str, limit: int, window: int) -> bool:
    """Atomic fixed-window limiter; fails open on Redis outage."""

    try:
        redis = await get_redis_client()
        count = await redis.eval(LUA_INCR_EXPIRE, 1, key, window)
        return int(count) <= limit
    except Exception:
        return True


async def enforce_rate_limit(
    scope: str,
    request: Request | None,
    user_id: str,
    *,
    limit: int | None = None,
    window: int | None = None,
    ip_limit: int | None = None,
) -> None:
    """Apply per-user and per-IP ceilings for a survey write."""

    if scope == "response":
        user_limit = RESPONSE_RATE_LIMIT if limit is None else limit
        bucket_window = RESPONSE_RATE_WINDOW if window is None else window
        ip_ceiling = IP_RESPONSE_RATE_LIMIT if ip_limit is None else ip_limit
    else:
        user_limit = DISMISS_RATE_LIMIT if limit is None else limit
        bucket_window = DISMISS_RATE_WINDOW if window is None else window
        ip_ceiling = IP_DISMISS_RATE_LIMIT if ip_limit is None else ip_limit

    if not await _rate_limit_ok(
        f"ratelimit:surveys:{scope}:user:{user_id}", user_limit, bucket_window
    ):
        raise RateLimitExceeded("Too many survey requests; please try again later")
    if request is not None:
        if not await _rate_limit_ok(
            f"ratelimit:surveys:{scope}:{client_ip_id(request)}",
            ip_ceiling,
            IP_RATE_WINDOW,
        ):
            raise RateLimitExceeded("Too many survey requests; please try again later")


# --------------------------------------------------------------------------- #
#  Targeting and definitions                                                   #
# --------------------------------------------------------------------------- #


async def _effective_targeting(
    db: AsyncSession, user_id: str
) -> tuple[str, dict[str, bool]]:
    try:
        snapshot = await entitlement_service.effective_snapshot(user_id, db)
    except Exception:
        snapshot = {}
    plan_family = snapshot.get("plan_family") if isinstance(snapshot, Mapping) else None
    if not isinstance(plan_family, str) or plan_family not in PLAN_FAMILY_ALLOWLIST:
        plan_family = "free"
    features = snapshot.get("features") if isinstance(snapshot, Mapping) else {}
    if not isinstance(features, Mapping):
        features = {}
    return plan_family, {str(key): bool(value) for key, value in features.items()}


def _matches_target(
    survey: SurveyDefinition, plan_family: str, features: Mapping[str, bool]
) -> bool:
    plan_targets = survey.target_plan_families or []
    if plan_targets and plan_family not in plan_targets:
        return False
    feature_targets = survey.target_feature_keys or []
    if feature_targets and not any(bool(features.get(key)) for key in feature_targets):
        return False
    return True


def _matched_feature(
    survey: SurveyDefinition, features: Mapping[str, bool]
) -> str | None:
    for key in survey.target_feature_keys or []:
        if features.get(key):
            return key
    return None


def _definition_payload(row: SurveyDefinition) -> dict[str, Any]:
    return {
        "id": row.id,
        "key": row.key,
        "name": row.name,
        "prompt": row.prompt,
        "kind": row.kind,
        "status": row.status,
        "target_plan_families": list(row.target_plan_families or []),
        "target_feature_keys": list(row.target_feature_keys or []),
        "trigger_event": row.trigger_event,
        "surface": row.surface,
        "cooldown_days": int(row.cooldown_days),
        "display_cap": int(row.display_cap),
        "version": int(row.version),
        "created_by": row.created_by,
        "updated_by": row.updated_by,
        "created_at": _iso(row.created_at),
        "updated_at": _iso(row.updated_at),
        "activated_at": _iso(row.activated_at),
        "archived_at": _iso(row.archived_at),
    }


def _audit_definition_payload(row: SurveyDefinition) -> dict[str, Any]:
    payload = _definition_payload(row)
    return {
        key: payload[key]
        for key in (
            "key",
            "name",
            "prompt",
            "kind",
            "status",
            "target_plan_families",
            "target_feature_keys",
            "trigger_event",
            "surface",
            "cooldown_days",
            "display_cap",
            "version",
            "activated_at",
            "archived_at",
        )
    }


def survey_catalog() -> dict[str, Any]:
    return {
        "kinds": list(SURVEY_KINDS),
        "statuses": list(SURVEY_STATUSES),
        "plan_families": list(PLAN_FAMILY_ALLOWLIST),
        "feature_keys": sorted(FEATURE_KEY_ALLOWLIST),
        "trigger_events": list(SURVEY_TRIGGER_EVENTS),
        "surfaces": list(SURVEY_SURFACES),
        "minimum_sample": MIN_SAMPLE,
        "limits": {
            "key_length": [2, 64],
            "name_length": [1, 120],
            "prompt_length": [1, 500],
            "cooldown_days": [0, 365],
            "display_cap": [1, 20],
        },
    }


def _eligible_payload(row: SurveyDefinition) -> dict[str, Any]:
    low, high = _score_range(row.kind)
    return {
        "id": row.id,
        "key": row.key,
        "name": row.name,
        "prompt": row.prompt,
        "kind": row.kind,
        "trigger_event": row.trigger_event,
        "surface": row.surface,
        "cooldown_days": int(row.cooldown_days),
        "display_cap": int(row.display_cap),
        "version": int(row.version),
        "score_min": low,
        "score_max": high,
    }


def _matches_surface(survey: SurveyDefinition, surface: str) -> bool:
    return survey.surface == "app" or survey.surface == surface


async def eligible_surveys(
    db: AsyncSession,
    *,
    user_id: str,
    now: datetime | None = None,
    surface: str | None = None,
    trigger_event: str | None = None,
) -> dict[str, Any]:
    current = _as_utc(now) or _now()
    definitions = (
        await db.execute(
            select(SurveyDefinition)
            .where(SurveyDefinition.status == "active")
            .order_by(SurveyDefinition.created_at.desc(), SurveyDefinition.id.desc())
        )
    ).scalars().all()
    if not definitions:
        return {
            "surveys": [],
            "total": 0,
            "minimum_sample": MIN_SAMPLE,
            "generated_at": current.isoformat(),
        }

    respondent_key = respondent_key_for_user(user_id)
    answered = {
        str(value)
        for value in (
            await db.execute(
                select(SurveyResponse.survey_id).where(
                    SurveyResponse.respondent_key == respondent_key
                )
            )
        ).scalars().all()
    }
    dismissal_rows = (
        await db.execute(
            select(SurveyDismissal.survey_id, SurveyDismissal.snoozed_until).where(
                SurveyDismissal.respondent_key == respondent_key
            )
        )
    ).all()
    active_dismissals: set[str] = set()
    for survey_id, snoozed_until in dismissal_rows:
        snooze = _as_utc(snoozed_until)
        if snooze is None or snooze > current:
            active_dismissals.add(str(survey_id))

    expected_surface = (
        _normalize_surface(surface) if surface is not None else None
    )
    expected_trigger = (
        _normalize_trigger_event(trigger_event) if trigger_event is not None else None
    )
    plan_family, features = await _effective_targeting(db, user_id)
    surveys = [
        _eligible_payload(row)
        for row in definitions
        if row.id not in answered
        and row.id not in active_dismissals
        and _matches_target(row, plan_family, features)
        and (expected_surface is None or _matches_surface(row, expected_surface))
        and (expected_trigger is None or row.trigger_event == expected_trigger)
    ]
    return {
        "surveys": surveys,
        "total": len(surveys),
        "minimum_sample": MIN_SAMPLE,
        "generated_at": current.isoformat(),
    }


async def _get_definition(
    db: AsyncSession, survey_id: str, *, for_update: bool = False
) -> SurveyDefinition:
    normalized = _normalize_uuid(survey_id)
    statement = select(SurveyDefinition).where(SurveyDefinition.id == normalized)
    if for_update:
        statement = statement.with_for_update()
    row = (await db.execute(statement)).scalar_one_or_none()
    if row is None:
        raise SurveyNotFoundError("Survey not found")
    return row


async def list_definitions(
    db: AsyncSession,
    *,
    status: str | None = None,
    limit: int = DEFAULT_LIST_LIMIT,
    offset: int = 0,
) -> dict[str, Any]:
    if status is not None:
        status = _normalize_enum(status, SURVEY_STATUSES, field="status")
    limit = _normalize_int(limit, field="limit", minimum=1, maximum=MAX_LIST_LIMIT)
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
        raise SurveyValidationError("offset must be non-negative")

    statement = select(SurveyDefinition)
    count_statement = select(func.count()).select_from(SurveyDefinition)
    if status is not None:
        statement = statement.where(SurveyDefinition.status == status)
        count_statement = count_statement.where(SurveyDefinition.status == status)
    total = int((await db.execute(count_statement)).scalar_one())
    rows = (
        await db.execute(
            statement.order_by(
                SurveyDefinition.created_at.desc(), SurveyDefinition.id.desc()
            )
            .limit(limit)
            .offset(offset)
        )
    ).scalars().all()
    return {
        "surveys": [_definition_payload(row) for row in rows],
        "total": total,
        "limit": limit,
        "offset": offset,
        "catalog": survey_catalog(),
        "generated_at": _now().isoformat(),
    }


async def create_definition(
    db: AsyncSession,
    *,
    actor: AdminActor,
    key: Any,
    name: Any,
    prompt: Any,
    kind: Any,
    status: Any = "draft",
    target_plan_families: Any = None,
    target_feature_keys: Any = None,
    trigger_event: Any = "page_view",
    surface: Any = "dashboard",
    cooldown_days: Any = 30,
    display_cap: Any = 1,
    reason: Any,
    request: Request | None = None,
) -> dict[str, Any]:
    cleaned_key = _normalize_key(key)
    cleaned_name = _clean_text(name, field="name", min_length=1, max_length=120)
    cleaned_prompt = _clean_text(prompt, field="prompt", min_length=1, max_length=500)
    cleaned_kind = _normalize_enum(kind, SURVEY_KINDS, field="kind")
    cleaned_status = _normalize_enum(
        status, ("draft", "active", "paused"), field="status"
    )
    plan_targets = _normalize_plan_families(target_plan_families)
    feature_targets = _normalize_feature_keys(target_feature_keys)
    trigger = _normalize_trigger_event(trigger_event)
    surface_value = _normalize_surface(surface)
    cooldown = _normalize_int(
        cooldown_days, field="cooldown_days", minimum=0, maximum=365
    )
    cap = _normalize_int(display_cap, field="display_cap", minimum=1, maximum=20)
    cleaned_reason = _normalize_reason(reason)

    now = _now()
    row = SurveyDefinition(
        id=str(uuid.uuid4()),
        key=cleaned_key,
        name=cleaned_name,
        prompt=cleaned_prompt,
        kind=cleaned_kind,
        status=cleaned_status,
        target_plan_families=plan_targets,
        target_feature_keys=feature_targets,
        trigger_event=trigger,
        surface=surface_value,
        cooldown_days=cooldown,
        display_cap=cap,
        version=1,
        created_at=now,
        updated_at=now,
        activated_at=now if cleaned_status == "active" else None,
        archived_at=None,
        created_by=actor.user_id,
        updated_by=actor.user_id,
    )
    db.add(row)
    try:
        await db.flush()
    except IntegrityError:
        await db.rollback()
        raise SurveyConflictError("A survey with this key already exists") from None

    await record_admin_audit(
        db,
        actor=actor,
        action="admin.survey.create",
        target_type="survey_definition",
        target_id=row.id,
        reason=cleaned_reason,
        after=_audit_definition_payload(row),
        metadata={"survey_key": row.key},
        request=request,
    )
    await db.commit()
    await db.refresh(row)
    return _definition_payload(row)


async def update_definition(
    db: AsyncSession,
    *,
    actor: AdminActor,
    survey_id: str,
    expected_version: Any,
    reason: Any,
    changes: Mapping[str, Any],
    request: Request | None = None,
) -> dict[str, Any]:
    version = _normalize_version(expected_version)
    cleaned_reason = _normalize_reason(reason)
    row = await _get_definition(db, survey_id, for_update=True)
    if row.status == "archived":
        raise SurveyConflictError("Archived surveys cannot be edited")
    if int(row.version) != version:
        raise VersionConflictError(
            "Survey definition changed; reload before saving"
        )

    allowed = {
        "key",
        "name",
        "prompt",
        "kind",
        "status",
        "target_plan_families",
        "target_feature_keys",
        "trigger_event",
        "surface",
        "cooldown_days",
        "display_cap",
    }
    unknown = set(changes) - allowed
    if unknown:
        raise SurveyValidationError(
            f"Unsupported fields: {', '.join(sorted(unknown))}"
        )

    before = _audit_definition_payload(row)
    if "key" in changes and changes["key"] is not None:
        row.key = _normalize_key(changes["key"])
    if "name" in changes and changes["name"] is not None:
        row.name = _clean_text(changes["name"], field="name", min_length=1, max_length=120)
    if "prompt" in changes and changes["prompt"] is not None:
        row.prompt = _clean_text(
            changes["prompt"], field="prompt", min_length=1, max_length=500
        )
    if "kind" in changes and changes["kind"] is not None:
        new_kind = _normalize_enum(changes["kind"], SURVEY_KINDS, field="kind")
        if new_kind != row.kind:
            response_count = int(
                (
                    await db.execute(
                        select(func.count())
                        .select_from(SurveyResponse)
                        .where(SurveyResponse.survey_id == row.id)
                    )
                ).scalar_one()
            )
            if response_count > 0:
                raise SurveyConflictError(
                    "Survey kind cannot change after responses exist"
                )
            row.kind = new_kind
    if "target_plan_families" in changes:
        row.target_plan_families = _normalize_plan_families(
            changes["target_plan_families"]
        )
    if "target_feature_keys" in changes:
        row.target_feature_keys = _normalize_feature_keys(
            changes["target_feature_keys"]
        )
    if "trigger_event" in changes and changes["trigger_event"] is not None:
        row.trigger_event = _normalize_trigger_event(changes["trigger_event"])
    if "surface" in changes and changes["surface"] is not None:
        row.surface = _normalize_surface(changes["surface"])
    if "cooldown_days" in changes and changes["cooldown_days"] is not None:
        row.cooldown_days = _normalize_int(
            changes["cooldown_days"],
            field="cooldown_days",
            minimum=0,
            maximum=365,
        )
    if "display_cap" in changes and changes["display_cap"] is not None:
        row.display_cap = _normalize_int(
            changes["display_cap"], field="display_cap", minimum=1, maximum=20
        )

    now = _now()
    archived_now = False
    if "status" in changes and changes["status"] is not None:
        new_status = _normalize_enum(changes["status"], SURVEY_STATUSES, field="status")
        if new_status != row.status:
            if new_status == "archived":
                row.archived_at = now
                archived_now = True
            if new_status == "active" and row.activated_at is None:
                row.activated_at = now
            row.status = new_status
    row.version = int(row.version) + 1
    row.updated_by = actor.user_id
    row.updated_at = now
    try:
        await db.flush()
    except IntegrityError:
        await db.rollback()
        raise SurveyConflictError("A survey with this key already exists") from None

    await record_admin_audit(
        db,
        actor=actor,
        action="admin.survey.archive" if archived_now else "admin.survey.update",
        target_type="survey_definition",
        target_id=row.id,
        reason=cleaned_reason,
        before=before,
        after=_audit_definition_payload(row),
        metadata={"survey_key": row.key},
        request=request,
    )
    await db.commit()
    await db.refresh(row)
    return _definition_payload(row)


async def archive_definition(
    db: AsyncSession,
    *,
    actor: AdminActor,
    survey_id: str,
    expected_version: Any,
    reason: Any,
    request: Request | None = None,
) -> dict[str, Any]:
    version = _normalize_version(expected_version)
    cleaned_reason = _normalize_reason(reason)
    row = await _get_definition(db, survey_id, for_update=True)
    if row.status == "archived":
        raise SurveyConflictError("Survey is already archived")
    if int(row.version) != version:
        raise VersionConflictError(
            "Survey definition changed; reload before saving"
        )
    before = _audit_definition_payload(row)
    now = _now()
    row.status = "archived"
    row.archived_at = now
    row.updated_at = now
    row.updated_by = actor.user_id
    row.version = int(row.version) + 1
    await db.flush()
    await record_admin_audit(
        db,
        actor=actor,
        action="admin.survey.archive",
        target_type="survey_definition",
        target_id=row.id,
        reason=cleaned_reason,
        before=before,
        after=_audit_definition_payload(row),
        metadata={"survey_key": row.key},
        request=request,
    )
    await db.commit()
    await db.refresh(row)
    return _definition_payload(row)


# --------------------------------------------------------------------------- #
#  Responses and dismissals                                                    #
# --------------------------------------------------------------------------- #


async def record_response(
    db: AsyncSession,
    *,
    survey_id: str,
    user_id: str,
    score: Any,
    survey_key: Any = None,
    trigger_event: Any = None,
    surface: Any = None,
    consent_anonymous_id: Any = None,
    consent_session_id: Any = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    normalized_id = _normalize_uuid(survey_id)
    survey = await _get_definition(db, normalized_id)
    if survey.status != "active":
        raise SurveyConflictError("Survey is not active")
    if survey_key is not None:
        if not isinstance(survey_key, str) or survey_key.strip().lower() != survey.key:
            raise SurveyConflictError("Survey key does not match")

    plan_family, features = await _effective_targeting(db, user_id)
    if not _matches_target(survey, plan_family, features):
        raise SurveyForbiddenError("Survey is not available for this account")
    feature_key = _matched_feature(survey, features)

    clean_score = _validate_score(survey.kind, score)
    trigger = (
        _normalize_trigger_event(trigger_event)
        if trigger_event is not None
        else survey.trigger_event
    )
    if trigger != survey.trigger_event:
        raise SurveyForbiddenError("Survey trigger event does not match its definition")
    surface_value = (
        _normalize_surface(surface) if surface is not None else survey.surface
    )
    if not _matches_surface(survey, surface_value):
        raise SurveyForbiddenError("Survey surface does not match its definition")
    evidence, verified_at = await verify_response_consent(
        db,
        anonymous_id=consent_anonymous_id,
        session_id=consent_session_id,
    )
    respondent_key = respondent_key_for_user(user_id)
    existing = (
        await db.execute(
            select(SurveyResponse.id)
            .where(
                SurveyResponse.survey_id == survey.id,
                SurveyResponse.respondent_key == respondent_key,
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    if existing is not None:
        raise SurveyConflictError("You have already responded to this survey")

    current = _as_utc(now) or _now()
    row = SurveyResponse(
        id=str(uuid.uuid4()),
        survey_id=survey.id,
        respondent_key=respondent_key,
        score=clean_score,
        plan_family=plan_family,
        feature_key=feature_key if feature_key and _SLUG_SAFE_RE.fullmatch(feature_key) else None,
        trigger_event=trigger,
        surface=surface_value,
        consent_evidence=evidence,
        consent_verified_at=verified_at,
        created_at=current,
    )
    db.add(row)
    try:
        await db.flush()
    except IntegrityError:
        await db.rollback()
        raise SurveyConflictError("You have already responded to this survey") from None
    await db.commit()
    return {
        "accepted": True,
        "survey_id": survey.id,
        "survey_key": survey.key,
        "kind": survey.kind,
        "score": clean_score,
        "created_at": _iso(current),
    }


async def record_dismissal(
    db: AsyncSession,
    *,
    survey_id: str,
    user_id: str,
    snooze_days: Any = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    normalized_id = _normalize_uuid(survey_id)
    survey = await _get_definition(db, normalized_id)
    if survey.status != "active":
        raise SurveyConflictError("Survey is not active")
    snooze: int | None = None
    if snooze_days is not None:
        snooze = _normalize_int(snooze_days, field="snooze_days", minimum=1, maximum=365)
    current = _as_utc(now) or _now()
    if snooze is not None:
        snoozed_until = current + timedelta(days=snooze)
    elif int(survey.cooldown_days) > 0:
        snoozed_until = current + timedelta(days=int(survey.cooldown_days))
    else:
        snoozed_until = None

    respondent_key = respondent_key_for_user(user_id)
    existing = (
        await db.execute(
            select(SurveyDismissal)
            .where(
                SurveyDismissal.survey_id == survey.id,
                SurveyDismissal.respondent_key == respondent_key,
            )
            .with_for_update()
        )
    ).scalar_one_or_none()
    if snooze is None and int(survey.cooldown_days) == 0:
        # A zero-day cooldown is a one-render dismissal, not a permanent row.
        if existing is not None:
            await db.delete(existing)
        await db.commit()
        return {
            "dismissed": True,
            "survey_id": survey.id,
            "dismissed_at": _iso(current),
            "snoozed_until": None,
        }
    if existing is None:
        db.add(
            SurveyDismissal(
                id=str(uuid.uuid4()),
                survey_id=survey.id,
                respondent_key=respondent_key,
                dismissed_at=current,
                snoozed_until=snoozed_until,
            )
        )
    else:
        existing.dismissed_at = current
        existing.snoozed_until = snoozed_until
    await db.commit()
    return {
        "dismissed": True,
        "survey_id": survey.id,
        "dismissed_at": _iso(current),
        "snoozed_until": _iso(snoozed_until),
    }


# --------------------------------------------------------------------------- #
#  Aggregate-only analytics                                                    #
# --------------------------------------------------------------------------- #


def _raw_counts(kind: str, scores: Sequence[int]) -> tuple[dict[str, int], int, list[int]]:
    if kind == "nps":
        valid = [int(score) for score in scores if 0 <= int(score) <= 10]
        counts = {
            "promoters": sum(1 for score in valid if score >= 9),
            "passives": sum(1 for score in valid if 7 <= score <= 8),
            "detractors": sum(1 for score in valid if score <= 6),
        }
        return counts, len(valid), valid
    valid = [int(score) for score in scores if 1 <= int(score) <= 5]
    counts = {f"score_{index}": sum(1 for score in valid if score == index) for index in range(1, 6)}
    return counts, len(valid), valid


def _empty_payload(kind: str) -> dict[str, Any]:
    if kind == "nps":
        return {
            "kind": "nps",
            "sample_size": 0,
            "promoters": 0,
            "passives": 0,
            "detractors": 0,
            "promoter_pct": None,
            "passive_pct": None,
            "detractor_pct": None,
            "nps_score": None,
            "average_score": None,
            "suppressed": False,
            "suppressed_cells": [],
            "empty": True,
        }
    return {
        "kind": "csat",
        "sample_size": 0,
        "score_1": 0,
        "score_2": 0,
        "score_3": 0,
        "score_4": 0,
        "score_5": 0,
        "score_counts": {str(index): 0 for index in range(1, 6)},
        "average_score": None,
        "average": None,
        "top2_box_pct": None,
        "top2_box": None,
        "top2_box_count": 0,
        "suppressed": False,
        "suppressed_cells": [],
        "empty": True,
    }


def _suppressed_payload(
    kind: str,
    *,
    total: int | None,
    hidden: Iterable[str],
    counts: Mapping[str, int] | None = None,
    derived_hidden: bool = True,
) -> dict[str, Any]:
    hidden_set = set(hidden)
    hidden_names = sorted(hidden_set)
    if kind == "nps":
        def visible_bucket(name: str) -> int | None:
            if total is None or derived_hidden or name in hidden_set:
                return None
            return int(counts.get(name, 0)) if counts else None

        return {
            "kind": "nps",
            "sample_size": total,
            "promoters": visible_bucket("promoters"),
            "passives": visible_bucket("passives"),
            "detractors": visible_bucket("detractors"),
            "promoter_pct": None,
            "passive_pct": None,
            "detractor_pct": None,
            "nps_score": None,
            "average_score": None,
            "suppressed": True,
            "suppressed_cells": hidden_names,
            "empty": False,
        }
    distribution: dict[str, int | None] = {}
    for index in range(1, 6):
        bucket = f"score_{index}"
        if total is None or derived_hidden or bucket in hidden_set:
            distribution[str(index)] = None
        else:
            distribution[str(index)] = int(counts.get(bucket, 0)) if counts else None
    return {
        "kind": "csat",
        "sample_size": total,
        "score_1": distribution["1"],
        "score_2": distribution["2"],
        "score_3": distribution["3"],
        "score_4": distribution["4"],
        "score_5": distribution["5"],
        "score_counts": distribution,
        "average_score": None,
        "average": None,
        "top2_box_pct": None,
        "top2_box": None,
        "top2_box_count": None,
        "suppressed": True,
        "suppressed_cells": hidden_names,
        "empty": False,
    }


def _hidden_bucket_names(
    kind: str,
    counts: Mapping[str, int],
    total: int,
    *,
    hide_all: bool = False,
) -> set[str]:
    buckets = NPS_BUCKETS if kind == "nps" else CSAT_BUCKETS
    if hide_all:
        return set(buckets) | set(NPS_DERIVED if kind == "nps" else CSAT_DERIVED)
    primary = {bucket for bucket in buckets if 0 < int(counts[bucket]) < MIN_SAMPLE}
    if not primary:
        return set()
    hidden = set(primary)
    hidden_sum = sum(int(counts[bucket]) for bucket in hidden)
    visible_positive = sorted(
        (
            bucket
            for bucket in buckets
            if bucket not in hidden and int(counts[bucket]) > 0
        ),
        key=lambda bucket: (int(counts[bucket]), bucket),
    )
    # Complementary suppression must leave the withheld bucket sum at zero
    # or at least MIN_SAMPLE; hiding a single companion is insufficient when
    # multiple small buckets together sum below five.
    while 0 < hidden_sum < MIN_SAMPLE and visible_positive:
        complement = visible_positive.pop(0)
        hidden.add(complement)
        hidden_sum += int(counts[complement])
    if hidden_sum < MIN_SAMPLE and total >= MIN_SAMPLE:
        return set(buckets) | set(
            NPS_DERIVED if kind == "nps" else CSAT_DERIVED
        )
    hidden.update(NPS_DERIVED if kind == "nps" else CSAT_DERIVED)
    return hidden


def _has_small_bucket(kind: str, scores: Sequence[int]) -> bool:
    counts, total, _valid = _raw_counts(kind, scores)
    if total <= 0 or total < MIN_SAMPLE:
        return False
    buckets = NPS_BUCKETS if kind == "nps" else CSAT_BUCKETS
    return any(0 < int(counts[bucket]) < MIN_SAMPLE for bucket in buckets)


def _format_group(
    kind: str,
    scores: Sequence[int],
    *,
    force_suppress: bool = False,
    hide_buckets: bool = False,
) -> dict[str, Any]:
    counts, total, valid = _raw_counts(kind, scores)
    if total == 0 and not force_suppress:
        return _empty_payload(kind)
    buckets = NPS_BUCKETS if kind == "nps" else CSAT_BUCKETS
    if force_suppress or total < MIN_SAMPLE:
        hidden = {"sample_size", *buckets, *(NPS_DERIVED if kind == "nps" else CSAT_DERIVED)}
        return _suppressed_payload(
            kind,
            total=None,
            hidden=hidden,
            counts=None,
            derived_hidden=True,
        )

    hidden = _hidden_bucket_names(kind, counts, total, hide_all=hide_buckets)
    if hidden:
        return _suppressed_payload(
            kind,
            total=total,
            hidden=hidden,
            counts=counts,
            derived_hidden=False,
        )

    if kind == "nps":
        promoter_pct = round((counts["promoters"] / total) * 100, 2)
        passive_pct = round((counts["passives"] / total) * 100, 2)
        detractor_pct = round((counts["detractors"] / total) * 100, 2)
        nps_score = round(
            ((counts["promoters"] - counts["detractors"]) / total) * 100, 2
        )
        average = round(sum(valid) / total, 2)
        return {
            "kind": "nps",
            "sample_size": total,
            "promoters": counts["promoters"],
            "passives": counts["passives"],
            "detractors": counts["detractors"],
            "promoter_pct": promoter_pct,
            "passive_pct": passive_pct,
            "detractor_pct": detractor_pct,
            "nps_score": nps_score,
            "average_score": average,
            "suppressed": False,
            "suppressed_cells": [],
            "empty": False,
        }

    top2_count = counts["score_4"] + counts["score_5"]
    distribution = {str(index): counts[f"score_{index}"] for index in range(1, 6)}
    average = round(sum(valid) / total, 2)
    top2_pct = round((top2_count / total) * 100, 2)
    return {
        "kind": "csat",
        "sample_size": total,
        "score_1": counts["score_1"],
        "score_2": counts["score_2"],
        "score_3": counts["score_3"],
        "score_4": counts["score_4"],
        "score_5": counts["score_5"],
        "score_counts": distribution,
        "average_score": average,
        "average": average,
        "top2_box_count": top2_count,
        "top2_box_pct": top2_pct,
        "top2_box": top2_pct,
        "suppressed": False,
        "suppressed_cells": [],
        "empty": False,
    }


def _build_group_rows(
    kind: str, groups: Sequence[tuple[dict[str, Any], Sequence[int]]]
) -> list[dict[str, Any]]:
    """Build rows with total-safe complementary suppression.

    Any hidden group sum must be zero or at least MIN_SAMPLE, so visible rows
    subtracted from the kind total cannot recover small groups. If any row has
    a small bucket or is hidden, every row in the table withholds bucket counts
    so overall bucket totals cannot be subtracted against visible breakdown
    rows.
    """

    parsed: list[tuple[dict[str, Any], Sequence[int], int]] = []
    for meta, scores in groups:
        _counts, total, _valid = _raw_counts(kind, scores)
        parsed.append((meta, scores, total))
    hidden_indexes = {
        index
        for index, (_meta, _scores, total) in enumerate(parsed)
        if 0 < total < MIN_SAMPLE
    }
    hidden_total = sum(
        parsed[index][2] for index in hidden_indexes
    )
    visible_indexes = [
        index
        for index, (_meta, _scores, total) in enumerate(parsed)
        if index not in hidden_indexes and total > 0
    ]
    while 0 < hidden_total < MIN_SAMPLE and visible_indexes:
        complement = min(
            visible_indexes, key=lambda index: (parsed[index][2], index)
        )
        visible_indexes.remove(complement)
        hidden_indexes.add(complement)
        hidden_total += parsed[complement][2]

    table_hide_buckets = bool(hidden_indexes) or any(
        _has_small_bucket(kind, scores) for _meta, scores, _total in parsed
    )
    rows: list[dict[str, Any]] = []
    for index, (meta, scores, _total) in enumerate(parsed):
        if index in hidden_indexes:
            payload = _format_group(kind, scores, force_suppress=True)
        else:
            payload = _format_group(
                kind, scores, hide_buckets=table_hide_buckets
            )
        rows.append({**meta, **payload})
    return rows


def _suppressed_cells_in(row: Mapping[str, Any]) -> int:
    cells = row.get("suppressed_cells") or []
    return len(cells) if isinstance(cells, list) else 0


def _parse_filters(
    *,
    days: Any,
    survey_id: Any,
    kind: Any,
    plan_family: Any,
    feature_key: Any,
) -> tuple[int, str | None, str | None, str | None, str | None]:
    if isinstance(days, bool) or not isinstance(days, int) or not (1 <= days <= MAX_RANGE_DAYS):
        raise SurveyValidationError("days must be between 1 and 365")
    normalized_survey: str | None = None
    if survey_id is not None:
        normalized_survey = _normalize_uuid(survey_id, field="survey_id")
    normalized_kind: str | None = None
    if kind is not None:
        normalized_kind = _normalize_enum(kind, SURVEY_KINDS, field="kind")
    normalized_plan: str | None = None
    if plan_family is not None:
        normalized_plan = _normalize_enum(
            plan_family, PLAN_FAMILY_ALLOWLIST, field="plan_family"
        )
    normalized_feature: str | None = None
    if feature_key is not None:
        if not isinstance(feature_key, str) or feature_key.strip() not in FEATURE_KEY_ALLOWLIST:
            raise SurveyValidationError("feature_key is not in the allowlist")
        normalized_feature = feature_key.strip()
    return (
        days,
        normalized_survey,
        normalized_kind,
        normalized_plan,
        normalized_feature,
    )


async def admin_summary(
    db: AsyncSession,
    *,
    days: int = 30,
    survey_id: str | None = None,
    kind: str | None = None,
    plan_family: str | None = None,
    feature_key: str | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    days, survey_id, kind, plan_family, feature_key = _parse_filters(
        days=days,
        survey_id=survey_id,
        kind=kind,
        plan_family=plan_family,
        feature_key=feature_key,
    )
    current = _as_utc(now) or _now()
    start_day, end_day, start_at, end_at, period_days = utc_day_window(
        days, now=current
    )
    statement = (
        select(
            SurveyResponse.survey_id,
            SurveyDefinition.kind,
            SurveyDefinition.key,
            SurveyDefinition.name,
            SurveyResponse.score,
            SurveyResponse.plan_family,
            SurveyResponse.feature_key,
            SurveyResponse.created_at,
        )
        .join(SurveyDefinition, SurveyDefinition.id == SurveyResponse.survey_id)
        .where(
            SurveyResponse.created_at >= start_at,
            SurveyResponse.created_at < end_at,
        )
    )
    if survey_id is not None:
        statement = statement.where(SurveyResponse.survey_id == survey_id)
    if kind is not None:
        statement = statement.where(SurveyDefinition.kind == kind)
    if plan_family is not None:
        statement = statement.where(SurveyResponse.plan_family == plan_family)
    if feature_key is not None:
        statement = statement.where(SurveyResponse.feature_key == feature_key)
    rows = list(
        (
            await db.execute(
                statement.order_by(
                    SurveyResponse.created_at.desc(), SurveyResponse.id.desc()
                ).limit(MAX_RESPONSE_ROWS)
            )
        ).all()
    )
    rows.reverse()

    normalized_rows = [
        {
            "survey_id": str(row.survey_id),
            "kind": str(row.kind),
            "survey_key": str(row.key),
            "survey_name": str(row.name),
            "score": int(row.score),
            "plan_family": str(row.plan_family),
            "feature_key": row.feature_key,
            "created_at": _as_utc(row.created_at),
        }
        for row in rows
        if row.kind in SURVEY_KINDS
    ]
    truncated = len(rows) >= MAX_RESPONSE_ROWS

    nps_scores = [row["score"] for row in normalized_rows if row["kind"] == "nps"]
    csat_scores = [row["score"] for row in normalized_rows if row["kind"] == "csat"]
    nps_payload = _format_group("nps", nps_scores)
    csat_payload = _format_group("csat", csat_scores)

    total_responses = len(normalized_rows)
    total_hidden = False
    if 0 < total_responses < MIN_SAMPLE:
        published_total: int | None = None
        total_hidden = True
    elif (
        (0 < len(nps_scores) < MIN_SAMPLE)
        or (0 < len(csat_scores) < MIN_SAMPLE)
    ):
        # A visible total minus the other visible kind could reveal a small cohort.
        published_total = None
        total_hidden = True
    else:
        published_total = total_responses

    by_day_groups: dict[str, dict[str, list[int]]] = {}
    by_plan_groups: dict[str, dict[str, list[int]]] = {}
    by_feature_groups: dict[str | None, dict[str, list[int]]] = {}
    by_survey_groups: dict[str, dict[str, Any]] = {}
    for row in normalized_rows:
        row_kind = row["kind"]
        created = row["created_at"]
        day_key = created.date().isoformat() if created else ""
        by_day_groups.setdefault(day_key, {}).setdefault(row_kind, []).append(row["score"])
        by_plan_groups.setdefault(row["plan_family"], {}).setdefault(row_kind, []).append(
            row["score"]
        )
        by_feature_groups.setdefault(row["feature_key"], {}).setdefault(row_kind, []).append(
            row["score"]
        )
        survey_bucket = by_survey_groups.setdefault(
            row["survey_id"],
            {
                "survey_id": row["survey_id"],
                "survey_key": row["survey_key"],
                "survey_name": row["survey_name"],
                "scores": {},
            },
        )
        survey_bucket["scores"].setdefault(row_kind, []).append(row["score"])

    trends: dict[str, list[dict[str, Any]]] = {"nps": [], "csat": []}
    trend_groups: dict[str, list[tuple[dict[str, Any], Sequence[int]]]] = {
        "nps": [],
        "csat": [],
    }
    for day_key in sorted(by_day_groups):
        for group_kind in SURVEY_KINDS:
            scores = by_day_groups[day_key].get(group_kind)
            if scores:
                trend_groups[group_kind].append(({"date": day_key}, scores))
    for group_kind in SURVEY_KINDS:
        trends[group_kind] = _build_group_rows(group_kind, trend_groups[group_kind])

    by_plan: list[dict[str, Any]] = []
    plan_groups: dict[str, list[tuple[dict[str, Any], Sequence[int]]]] = {
        "nps": [],
        "csat": [],
    }
    for family in sorted(by_plan_groups):
        for group_kind in SURVEY_KINDS:
            scores = by_plan_groups[family].get(group_kind)
            if scores:
                plan_groups[group_kind].append(({"plan_family": family}, scores))
    for group_kind in SURVEY_KINDS:
        by_plan.extend(_build_group_rows(group_kind, plan_groups[group_kind]))
    by_plan.sort(key=lambda row: (row["plan_family"], row["kind"]))

    by_feature: list[dict[str, Any]] = []
    feature_groups: dict[str, list[tuple[dict[str, Any], Sequence[int]]]] = {
        "nps": [],
        "csat": [],
    }
    for feature in sorted(
        by_feature_groups, key=lambda item: (item is None, item or "")
    ):
        for group_kind in SURVEY_KINDS:
            scores = by_feature_groups[feature].get(group_kind)
            if scores:
                feature_groups[group_kind].append(
                    (
                        {
                            "feature_key": feature,
                            "feature_label": feature or "No feature",
                        },
                        scores,
                    )
                )
    for group_kind in SURVEY_KINDS:
        by_feature.extend(_build_group_rows(group_kind, feature_groups[group_kind]))
    by_feature.sort(
        key=lambda row: (
            row["feature_key"] is None,
            row["feature_key"] or "",
            row["kind"],
        )
    )

    by_survey: list[dict[str, Any]] = []
    survey_groups: dict[str, list[tuple[dict[str, Any], Sequence[int]]]] = {
        "nps": [],
        "csat": [],
    }
    for survey_bucket in sorted(
        by_survey_groups.values(), key=lambda item: (item["survey_key"], item["survey_id"])
    ):
        for group_kind in SURVEY_KINDS:
            scores = survey_bucket["scores"].get(group_kind)
            if scores:
                survey_groups[group_kind].append(
                    (
                        {
                            "survey_id": survey_bucket["survey_id"],
                            "survey_key": survey_bucket["survey_key"],
                            "survey_name": survey_bucket["survey_name"],
                        },
                        scores,
                    )
                )
    for group_kind in SURVEY_KINDS:
        by_survey.extend(_build_group_rows(group_kind, survey_groups[group_kind]))
    by_survey.sort(key=lambda row: (row["survey_key"], row["survey_id"], row["kind"]))

    def rows_suppressed_cells(rows: Sequence[Mapping[str, Any]]) -> int:
        return sum(_suppressed_cells_in(row) for row in rows)

    summary_cells = (
        _suppressed_cells_in(nps_payload)
        + _suppressed_cells_in(csat_payload)
        + (1 if total_hidden else 0)
    )
    breakdown_cells = (
        rows_suppressed_cells(trends["nps"])
        + rows_suppressed_cells(trends["csat"])
        + rows_suppressed_cells(by_plan)
        + rows_suppressed_cells(by_feature)
        + rows_suppressed_cells(by_survey)
    )
    suppressed_rows = sum(
        1
        for row in (
            *trends["nps"],
            *trends["csat"],
            *by_plan,
            *by_feature,
            *by_survey,
        )
        if row.get("suppressed")
    )
    any_suppressed = bool(summary_cells or breakdown_cells)

    by_day = sorted(
        [*trends["nps"], *trends["csat"]],
        key=lambda row: (row["date"], row["kind"]),
    )

    return {
        "days": period_days,
        "period": {
            "start": start_at.isoformat(),
            "end": end_at.isoformat(),
            "timezone": "UTC",
            "half_open": True,
        },
        "filters": {
            "survey_id": survey_id,
            "kind": kind,
            "plan_family": plan_family,
            "feature_key": feature_key,
        },
        "minimum_sample": MIN_SAMPLE,
        "minimum_cohort_size": MIN_SAMPLE,
        "summary": {
            "nps": nps_payload,
            "csat": csat_payload,
            "total_responses": published_total,
            "sample_size": published_total,
        },
        "nps": nps_payload,
        "csat": csat_payload,
        "total_responses": published_total,
        "trends": trends,
        "by_day": by_day,
        "by_plan": by_plan,
        "plan_breakdown": by_plan,
        "by_feature": by_feature,
        "feature_breakdown": by_feature,
        "by_survey": by_survey,
        "suppressed": any_suppressed,
        "suppressed_cells": summary_cells + breakdown_cells,
        "suppressed_rows": suppressed_rows,
        "truncated_responses": truncated,
        "definitions": {
            "nps": (
                "NPS = % promoters (9-10) minus % detractors (0-6); "
                "scores 7-8 are passives."
            ),
            "csat": (
                "CSAT = mean score 1-5; top-2-box = % of responses scoring 4 or 5."
            ),
        },
        "notes": [
            "Aggregate-only report: no account id, email, respondent key, IP address, "
            "user agent or free-form response text is returned.",
            "Scores, counts and trends are suppressed when the sample is below five.",
            "Small buckets hide a complementary bucket so subtraction cannot recover them.",
            "Responses are consent-gated at write time and store only a pseudonymous "
            "HMAC respondent key.",
        ],
        "generated_at": current.isoformat(),
    }
