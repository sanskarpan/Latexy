"""First-party product feedback intake and admin triage service.

Privacy boundary
----------------
* Feedback rows store only the bounded, sanitized message and allowlisted
  metadata (category, status, tags, route, tenant and staff association). They
  never store an IP address, user-agent, email, secret or document content.
* The tenant is resolved server-side from the submitter's default tenant or
  membership; a client-supplied tenant is rejected by the request model.
* An analytics session id is retained only when the server finds the latest
  first-party consent decision for the opaque session/anonymous id to be
  ``granted``. Denied, withdrawn, unknown or missing consent stores NULL/false.
* Admin triage snapshots store only allowlisted fields plus a message hash and
  length; the message body never enters the audit log or its metadata.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import re
import uuid
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Mapping, Sequence

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ..database import models
from .admin_audit_service import AdminActor, record_admin_audit
from .admin_export_service import safe_csv_cell
from .consent_analytics_service import (
    CONSENT_EVENT_ACTIONS,
    DECISION_BY_ACTION,
    GRANTED,
    normalize_identifier,
)
from .rate_limit_service import RateLimitRule, allow_rate_limits
from .user_content_safety import (
    CONTROL_CHARS_RE,
    clean_slug_tag,
    clean_slug_tags,
    reject_unsafe_user_content,
)

CATEGORIES: tuple[str, ...] = (
    "bug",
    "feature_request",
    "ux",
    "performance",
    "billing",
    "other",
)
STATUSES: tuple[str, ...] = (
    "new",
    "triaged",
    "in_progress",
    "resolved",
    "closed",
    "duplicate",
)
# Explicit state machine: every transition outside this map is rejected 422.
ALLOWED_TRANSITIONS: dict[str, frozenset[str]] = {
    "new": frozenset({"triaged", "in_progress", "duplicate", "closed"}),
    "triaged": frozenset({"in_progress", "resolved", "duplicate", "closed"}),
    "in_progress": frozenset({"triaged", "resolved", "closed"}),
    "resolved": frozenset({"in_progress", "closed"}),
    "closed": frozenset({"triaged", "duplicate"}),
    "duplicate": frozenset({"triaged", "closed"}),
}
CONFIRM_STATUSES = frozenset({"duplicate", "closed"})

MIN_MESSAGE = 10
MAX_MESSAGE = 4000
MAX_TAGS = 8
MAX_ROUTE = 128
MAX_SESSION = 128
MAX_SEARCH = 100
DEFAULT_PAGE_SIZE = 50
MAX_PAGE_SIZE = 100
MAX_EXPORT_ROWS = 10_000
ROLE_ASSIGNABLE = ("admin", "support")

_ROUTE_RE = re.compile(r"^/[A-Za-z0-9/_.:-]{0,127}$")
_BLOCKED_ROUTE_RE = re.compile(
    r"^/(?:workspace|workspaces|try|r|u|share|portfolio|application-signal)(?:/|$)",
    re.IGNORECASE,
)
_ROUTE_TOKEN_RE = re.compile(r"/r/[^/]+")
_USERNAME_ROUTE_RE = re.compile(r"/u/[^/]+")
_SESSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_EMAIL_RE = re.compile(r"\b[A-Z0-9._%+\-]+@[A-Z0-9.\-]+\.[A-Z]{2,}\b", re.IGNORECASE)
_MULTI_BLANK_LINES = re.compile(r"\n{4,}")

INTAKE_USER_RULES: tuple[RateLimitRule, ...] = (
    RateLimitRule(name="minute", limit=3, window_seconds=60),
    RateLimitRule(name="day", limit=20, window_seconds=86_400),
)
INTAKE_IP_RULES: tuple[RateLimitRule, ...] = (
    RateLimitRule(name="minute", limit=30, window_seconds=60),
    RateLimitRule(name="day", limit=200, window_seconds=86_400),
)
EXPORT_RULES: tuple[RateLimitRule, ...] = (
    RateLimitRule(name="minute", limit=10, window_seconds=60),
    RateLimitRule(name="day", limit=100, window_seconds=86_400),
)

FEEDBACK_EXPORT_COLUMNS: tuple[str, ...] = (
    "id",
    "category",
    "status",
    "message",
    "route",
    "submitter_user_id",
    "tenant_id",
    "assignee_user_id",
    "tags",
    "analytics_consent_granted",
    "replay_available",
    "analytics_session_id",
    "consent_recorded_at",
    "version",
    "created_at",
    "updated_at",
    "resolved_at",
    "resolved_by",
)


class FeedbackError(ValueError):
    """Validation failure mapped to HTTP 422 by the route layer."""

    code = "product_feedback_invalid"


class FeedbackConfirmationRequired(FeedbackError):
    """A duplicate/closed status change lacked explicit confirmation."""

    code = "product_feedback_confirmation_required"


class FeedbackVersionConflict(RuntimeError):
    """The caller's optimistic-concurrency token is stale."""

    code = "product_feedback_version_conflict"


class FeedbackPermissionError(PermissionError):
    """Only an admin actor may mutate or export feedback."""

    code = "product_feedback_forbidden"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def _iso(value: datetime | None) -> str | None:
    normalized = _utc(value)
    return normalized.isoformat() if normalized else None


def _uuid_text(value: Any, *, field: str = "id") -> str:
    try:
        return str(uuid.UUID(str(value)))
    except (TypeError, ValueError, AttributeError):
        raise FeedbackError(f"{field} must be a UUID") from None


def _message_digest(message: str) -> str:
    return hashlib.sha256(message.encode("utf-8")).hexdigest()


def clean_message(value: Any) -> str:
    if not isinstance(value, str):
        raise FeedbackError("Message must be text")
    text = value.replace("\r\n", "\n").replace("\r", "\n").replace("\t", " ")
    if CONTROL_CHARS_RE.search(text):
        raise FeedbackError("Message must not contain control characters")
    text = "\n".join(line.rstrip() for line in text.split("\n")).strip()
    text = _MULTI_BLANK_LINES.sub("\n\n\n", text)
    if not MIN_MESSAGE <= len(text) <= MAX_MESSAGE:
        raise FeedbackError(f"Message must be between {MIN_MESSAGE} and {MAX_MESSAGE} characters")
    reject_unsafe_user_content(
        text,
        field="Message",
        reject_all_markup=True,
        error_cls=FeedbackError,
    )
    return text


def clean_category(value: Any) -> str:
    if not isinstance(value, str):
        raise FeedbackError("category must be text")
    category = value.strip().lower()
    if category not in CATEGORIES:
        raise FeedbackError(f"category must be one of: {', '.join(CATEGORIES)}")
    return category


def clean_route(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    raw = value.strip()
    if not raw:
        return None
    # Drop any query string or fragment before validation; secrets in a query
    # can never reach the database. Anything still not a bounded relative
    # application path is discarded rather than stored.
    raw = raw.split("?", 1)[0].split("#", 1)[0].strip()
    if not raw:
        return None
    if _BLOCKED_ROUTE_RE.match(raw):
        # Document/workspace/share/portfolio routes are excluded from feedback
        # intake entirely, matching the client guard.
        return None
    if len(raw) > MAX_ROUTE or not _ROUTE_RE.fullmatch(raw):
        return None
    if "//" in raw or any(segment in {".", ".."} for segment in raw.split("/")):
        return None
    if CONTROL_CHARS_RE.search(raw):
        return None
    # Defense in depth: never persist opaque identifiers in route segments.
    raw = _ROUTE_TOKEN_RE.sub("/r/:token", raw)
    raw = _USERNAME_ROUTE_RE.sub("/u/:username", raw)
    if len(raw) > MAX_ROUTE:
        return None
    return raw


def _clean_opaque_session(value: Any) -> str | None:
    if value is None or not isinstance(value, str):
        return None
    raw = value.strip()
    if not raw or len(raw) > MAX_SESSION or not _SESSION_RE.fullmatch(raw):
        return None
    if _EMAIL_RE.search(raw):
        return None
    try:
        reject_unsafe_user_content(
            raw,
            field="session",
            reject_all_markup=True,
            check_phone=False,
            error_cls=FeedbackError,
        )
    except FeedbackError:
        return None
    return raw


def _clean_tags(value: Any) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, (list, tuple)):
        raise FeedbackError("tags must be a list")
    return clean_slug_tags(list(value), max_tags=MAX_TAGS, error_cls=FeedbackError)


def _clean_reason(value: Any) -> str:
    cleaned = " ".join(str(value or "").split())
    if len(cleaned) < 3:
        raise FeedbackError("A reason of at least 3 characters is required")
    if len(cleaned) > 1000:
        raise FeedbackError("reason must be at most 1000 characters")
    return cleaned


async def allow_feedback_intake(user_id: str, ip_identity: str) -> bool:
    return await allow_rate_limits(
        [
            ("feedback:intake:user", str(user_id), INTAKE_USER_RULES),
            ("feedback:intake:ip", str(ip_identity), INTAKE_IP_RULES),
        ]
    )


async def allow_feedback_export(actor_user_id: str) -> bool:
    return await allow_rate_limits(
        [("admin:feedback_export", str(actor_user_id), EXPORT_RULES)]
    )


async def verify_consent_evidence(
    db: AsyncSession,
    *,
    anonymous_id: Any,
    session_id: Any,
) -> tuple[bool, datetime | None]:
    """Require the latest consent decision for every supplied identifier.

    Both the opaque browser id and the per-tab session id (when supplied) must
    resolve to a granted decision. A grant for an anonymous id alone cannot
    authorize an unrelated session id, and a newer denial/withdrawal for either
    identifier wins.
    """

    anonymous = normalize_identifier(anonymous_id) if anonymous_id is not None else None
    session = normalize_identifier(session_id) if session_id is not None else None
    if not anonymous and not session:
        return False, None
    metadata = models.UsageAnalytics.event_metadata
    clauses = []
    if anonymous:
        clauses.append(metadata["anonymous_id"].as_string() == anonymous)
    if session:
        clauses.append(metadata["session_id"].as_string() == session)
    verified_at: list[datetime] = []
    for clause in clauses:
        row = (
            await db.execute(
                select(
                    models.UsageAnalytics.action,
                    models.UsageAnalytics.created_at,
                )
                .where(
                    models.UsageAnalytics.action.in_(CONSENT_EVENT_ACTIONS),
                    clause,
                )
                .order_by(
                    models.UsageAnalytics.created_at.desc(),
                    models.UsageAnalytics.id.desc(),
                )
                .limit(1)
            )
        ).first()
        if row is None or DECISION_BY_ACTION.get(row[0]) != GRANTED:
            return False, None
        recorded = _utc(row[1])
        if recorded is not None:
            verified_at.append(recorded)
    if not verified_at:
        return False, None
    return True, max(verified_at)


async def resolve_tenant_id(db: AsyncSession, user_id: str) -> str | None:
    """Resolve one server-side tenant from default membership or first join."""

    user = await db.get(models.User, str(user_id))
    default_tenant_id = getattr(user, "default_tenant_id", None) if user else None
    if default_tenant_id:
        # ``default_tenant_id`` is a server-owned user preference; accept it
        # only when it still points at an active tenant.
        matched = await db.scalar(
            select(models.Tenant.id)
            .where(
                models.Tenant.id == str(default_tenant_id),
                models.Tenant.active.is_(True),
            )
            .limit(1)
        )
        if matched is not None:
            return str(matched)
    first_membership = await db.scalar(
        select(models.TenantMember.tenant_id)
        .join(models.Tenant, models.Tenant.id == models.TenantMember.tenant_id)
        .where(
            models.TenantMember.user_id == str(user_id),
            models.Tenant.active.is_(True),
        )
        .order_by(models.TenantMember.joined_at.asc(), models.TenantMember.tenant_id.asc())
        .limit(1)
    )
    return str(first_membership) if first_membership is not None else None


def feedback_payload(
    row: models.ProductFeedback, *, include_investigation_links: bool = True
) -> dict[str, Any]:
    has_session = bool(row.analytics_session_id)
    consented = bool(row.analytics_consent_granted)
    replay_available = bool(
        include_investigation_links and consented and has_session
    )
    return {
        "id": str(row.id),
        "submitter_user_id": (
            str(row.submitter_user_id)
            if include_investigation_links and row.submitter_user_id
            else None
        ),
        "tenant_id": str(row.tenant_id) if row.tenant_id else None,
        "category": row.category,
        "message": row.message,
        "status": row.status,
        "assignee_user_id": str(row.assignee_user_id) if row.assignee_user_id else None,
        "tags": list(row.tags or []),
        "route": row.route,
        "analytics_session_id": (
            row.analytics_session_id
            if include_investigation_links and replay_available
            else None
        ),
        "analytics_consent_granted": consented,
        "consent_recorded_at": _iso(row.consent_recorded_at),
        "replay_available": replay_available,
        "replay_unavailable_reason": (
            None
            if replay_available
            else (
                "admin_only"
                if not include_investigation_links
                else ("no_consent" if not consented else "no_session")
            )
        ),
        "version": int(row.version),
        "created_at": _iso(row.created_at),
        "updated_at": _iso(row.updated_at),
        "resolved_at": _iso(row.resolved_at),
        "resolved_by": str(row.resolved_by) if row.resolved_by else None,
    }


async def submit_feedback(
    db: AsyncSession,
    *,
    user_id: str,
    category: Any,
    message: Any,
    route: Any = None,
    analytics_session_id: Any = None,
    consent_anonymous_id: Any = None,
    consent_session_id: Any = None,
) -> dict[str, Any]:
    canonical_category = clean_category(category)
    canonical_message = clean_message(message)
    canonical_route = clean_route(route)
    session_token = _clean_opaque_session(analytics_session_id)

    consent_granted = False
    consent_recorded_at: datetime | None = None
    if session_token:
        # Consent ids are Latexy's first-party identifiers and need not equal
        # the PostHog session id; both, when supplied, must verify as granted.
        consent_session = _clean_opaque_session(consent_session_id)
        if consent_session is not None:
            consent_granted, consent_recorded_at = await verify_consent_evidence(
                db,
                anonymous_id=consent_anonymous_id,
                session_id=consent_session,
            )
    if not consent_granted:
        session_token = None
        consent_recorded_at = None

    tenant_id = await resolve_tenant_id(db, str(user_id))
    row = models.ProductFeedback(
        id=str(uuid.uuid4()),
        submitter_user_id=str(user_id),
        tenant_id=tenant_id,
        category=canonical_category,
        message=canonical_message,
        status="new",
        assignee_user_id=None,
        tags=[],
        route=canonical_route,
        analytics_session_id=session_token,
        analytics_consent_granted=bool(consent_granted),
        consent_recorded_at=consent_recorded_at,
        version=1,
    )
    db.add(row)
    # Category-only first-party usage event; the message body is never recorded.
    db.add(
        models.UsageAnalytics(
            user_id=str(user_id),
            action="product_feedback_submitted",
            resource_type="product_feedback",
            event_metadata={"category": canonical_category},
        )
    )
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise FeedbackError("Feedback could not be saved") from None
    await db.refresh(row)
    return {
        "id": str(row.id),
        "category": row.category,
        "status": row.status,
        "version": int(row.version),
        "created_at": _iso(row.created_at),
    }


def _parse_date(value: Any, *, field: str) -> date | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value).strip())
    except ValueError:
        raise FeedbackError(f"{field} must use YYYY-MM-DD") from None


def normalize_filters(
    *,
    status: Any = None,
    assignee: Any = None,
    tag: Any = None,
    category: Any = None,
    tenant_id: Any = None,
    start_date: Any = None,
    end_date: Any = None,
    search: Any = None,
    actor: AdminActor,
) -> dict[str, Any]:
    filters: dict[str, Any] = {}
    if status is not None and str(status).strip().lower() not in {"", "all"}:
        clean_status = clean_status_value(status)
        filters["status"] = clean_status
    if category is not None and str(category).strip().lower() not in {"", "all"}:
        filters["category"] = clean_category(category)
    if assignee is not None and str(assignee).strip() not in {"", "all"}:
        raw_assignee = str(assignee).strip()
        if raw_assignee == "me":
            filters["assignee"] = str(actor.user_id)
        elif raw_assignee == "unassigned":
            filters["assignee"] = "unassigned"
        else:
            filters["assignee"] = _uuid_text(raw_assignee, field="assignee")
    if tag is not None and str(tag).strip():
        filters["tag"] = clean_slug_tag(str(tag), field="tag", error_cls=FeedbackError)
    if tenant_id is not None and str(tenant_id).strip():
        filters["tenant_id"] = _uuid_text(str(tenant_id).strip(), field="tenant_id")
    parsed_start = _parse_date(start_date, field="start_date")
    parsed_end = _parse_date(end_date, field="end_date")
    if parsed_start and parsed_end and parsed_start > parsed_end:
        raise FeedbackError("start_date must be on or before end_date")
    if parsed_start:
        filters["start_date"] = parsed_start.isoformat()
    if parsed_end:
        filters["end_date"] = parsed_end.isoformat()
    if search is not None and str(search).strip():
        cleaned_search = str(search).strip()
        if len(cleaned_search) > MAX_SEARCH:
            raise FeedbackError(f"search must be at most {MAX_SEARCH} characters")
        if CONTROL_CHARS_RE.search(cleaned_search):
            raise FeedbackError("search must not contain control characters")
        # Keep the literal search term only for the SQL predicate; responses,
        # CSV metadata and audit rows expose only that a search was applied.
        filters["_search"] = cleaned_search
        filters["has_search"] = True
    return filters


def public_filters(filters: Mapping[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in filters.items() if key != "_search"}


def clean_status_value(value: Any) -> str:
    if not isinstance(value, str):
        raise FeedbackError("status must be text")
    normalized = value.strip().lower()
    if normalized not in STATUSES:
        raise FeedbackError(f"status must be one of: {', '.join(STATUSES)}")
    return normalized


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _filter_conditions(filters: Mapping[str, Any]) -> list[Any]:
    conditions: list[Any] = []
    status = filters.get("status")
    if status:
        conditions.append(models.ProductFeedback.status == status)
    category = filters.get("category")
    if category:
        conditions.append(models.ProductFeedback.category == category)
    assignee = filters.get("assignee")
    if assignee == "unassigned":
        conditions.append(models.ProductFeedback.assignee_user_id.is_(None))
    elif assignee:
        conditions.append(models.ProductFeedback.assignee_user_id == str(assignee))
    tag = filters.get("tag")
    if tag:
        conditions.append(models.ProductFeedback.tags.contains([tag]))
    tenant_id = filters.get("tenant_id")
    if tenant_id:
        conditions.append(models.ProductFeedback.tenant_id == str(tenant_id))
    start = filters.get("start_date")
    if start:
        start_at = datetime.combine(date.fromisoformat(start), time.min, tzinfo=timezone.utc)
        conditions.append(models.ProductFeedback.created_at >= start_at)
    end = filters.get("end_date")
    if end:
        end_at = datetime.combine(
            date.fromisoformat(end) + timedelta(days=1), time.min, tzinfo=timezone.utc
        )
        conditions.append(models.ProductFeedback.created_at < end_at)
    search = filters.get("_search")
    if search:
        pattern = f"%{_escape_like(str(search))}%"
        conditions.append(
            models.ProductFeedback.message.ilike(pattern, escape="\\")
        )
    return conditions


def _page(limit: int, offset: int) -> tuple[int, int]:
    clean_limit = limit if isinstance(limit, int) and not isinstance(limit, bool) else DEFAULT_PAGE_SIZE
    clean_offset = offset if isinstance(offset, int) and not isinstance(offset, bool) else 0
    return max(1, min(clean_limit, MAX_PAGE_SIZE)), max(0, clean_offset)


async def list_feedback(
    db: AsyncSession,
    *,
    actor: AdminActor,
    status: Any = None,
    assignee: Any = None,
    tag: Any = None,
    category: Any = None,
    tenant_id: Any = None,
    start_date: Any = None,
    end_date: Any = None,
    search: Any = None,
    limit: int = DEFAULT_PAGE_SIZE,
    offset: int = 0,
) -> dict[str, Any]:
    filters = normalize_filters(
        status=status,
        assignee=assignee,
        tag=tag,
        category=category,
        tenant_id=tenant_id,
        start_date=start_date,
        end_date=end_date,
        search=search,
        actor=actor,
    )
    conditions = _filter_conditions(filters)
    page_limit, page_offset = _page(limit, offset)
    count_stmt = select(func.count()).select_from(models.ProductFeedback)
    if conditions:
        count_stmt = count_stmt.where(*conditions)
    total = int((await db.scalar(count_stmt)) or 0)
    stmt = select(models.ProductFeedback)
    if conditions:
        stmt = stmt.where(*conditions)
    rows = (
        await db.execute(
            stmt.order_by(
                models.ProductFeedback.created_at.desc(),
                models.ProductFeedback.id.desc(),
            )
            .limit(page_limit)
            .offset(page_offset)
        )
    ).scalars().all()
    include_links = actor.role == "admin"
    items = [
        feedback_payload(row, include_investigation_links=include_links)
        for row in rows
    ]
    return {
        "items": items,
        "total": total,
        "limit": page_limit,
        "offset": page_offset,
        "has_more": page_offset + len(items) < total,
        "next_offset": page_offset + len(items) if page_offset + len(items) < total else None,
        "filters": public_filters(filters),
        "generated_at": _now().isoformat(),
    }


async def get_feedback(
    db: AsyncSession, *, feedback_id: str, actor: AdminActor
) -> dict[str, Any]:
    try:
        canonical_id = _uuid_text(feedback_id, field="Feedback")
    except FeedbackError:
        raise KeyError("Feedback not found") from None
    row = await db.get(models.ProductFeedback, canonical_id)
    if row is None:
        raise KeyError("Feedback not found")
    return feedback_payload(row, include_investigation_links=actor.role == "admin")


def _audit_snapshot(row: models.ProductFeedback) -> dict[str, Any]:
    """Only allowlisted fields; the message body never enters the audit log."""
    return {
        "feedback_id": str(row.id),
        "category": row.category,
        "status": row.status,
        "assignee_user_id": str(row.assignee_user_id) if row.assignee_user_id else None,
        "tags": list(row.tags or []),
        "version": int(row.version),
        "resolved_at": _iso(row.resolved_at),
        "resolved_by": str(row.resolved_by) if row.resolved_by else None,
    }


async def _require_assignable_user(db: AsyncSession, value: Any) -> str | None:
    if value is None:
        return None
    candidate = _uuid_text(value, field="assignee_user_id")
    role = await db.scalar(select(models.User.role).where(models.User.id == candidate))
    if role not in ROLE_ASSIGNABLE:
        raise FeedbackError("Assignee must be an active admin or support user")
    return candidate


async def update_feedback(
    db: AsyncSession,
    *,
    actor: AdminActor,
    feedback_id: str,
    expected_version: int,
    changes: Mapping[str, Any],
    reason: Any,
    request: Any = None,
) -> dict[str, Any]:
    if actor.role != "admin":
        raise FeedbackPermissionError("Only an admin may update product feedback")
    cleaned_reason = _clean_reason(reason)
    canonical_id = _uuid_text(feedback_id, field="Feedback")
    try:
        expected = int(expected_version)
    except (TypeError, ValueError):
        raise FeedbackError("expected_version must be an integer") from None
    if expected < 1:
        raise FeedbackError("expected_version must be at least 1")

    allowed_fields = {"status", "assignee_user_id", "tags"}
    supplied = set(changes) & allowed_fields
    if not supplied:
        raise FeedbackError("No feedback changes were supplied")

    row = (
        await db.execute(
            select(models.ProductFeedback)
            .where(models.ProductFeedback.id == canonical_id)
            .with_for_update()
        )
    ).scalar_one_or_none()
    if row is None:
        raise KeyError("Feedback not found")
    if int(row.version) != expected:
        raise FeedbackVersionConflict("Feedback changed elsewhere; reload before retrying")

    before = _audit_snapshot(row)
    before_message_length = len(row.message or "")
    before_message_digest = _message_digest(row.message or "")

    new_status = row.status
    if "status" in changes:
        new_status = clean_status_value(changes["status"])
        if new_status != row.status:
            if new_status not in ALLOWED_TRANSITIONS.get(row.status, frozenset()):
                raise FeedbackError(
                    f"status cannot transition from {row.status} to {new_status}"
                )
            if new_status in CONFIRM_STATUSES and changes.get("confirm") is not True:
                raise FeedbackConfirmationRequired(
                    f"confirm=true is required to mark feedback as {new_status}"
                )
    new_assignee = row.assignee_user_id
    if "assignee_user_id" in changes:
        new_assignee = await _require_assignable_user(db, changes["assignee_user_id"])
    new_tags = list(row.tags or [])
    if "tags" in changes:
        new_tags = _clean_tags(changes["tags"])

    status_changed = new_status != row.status
    assignee_changed = str(new_assignee or "") != str(row.assignee_user_id or "")
    tags_changed = new_tags != list(row.tags or [])

    row.status = new_status
    row.assignee_user_id = new_assignee
    row.tags = new_tags
    now = _now()
    if status_changed:
        if new_status in {"resolved", "closed"}:
            row.resolved_at = now
            row.resolved_by = str(actor.user_id)
        else:
            row.resolved_at = None
            row.resolved_by = None
    row.version = int(row.version) + 1
    row.updated_at = now

    if status_changed and not assignee_changed and not tags_changed:
        action = "admin.feedback.status_changed"
    elif assignee_changed and not status_changed and not tags_changed:
        action = "admin.feedback.assigned"
    elif tags_changed and not status_changed and not assignee_changed:
        action = "admin.feedback.tagged"
    else:
        action = "admin.feedback.updated"
    changed_fields = sorted(
        name
        for name, changed in (
            ("status", status_changed),
            ("assignee_user_id", assignee_changed),
            ("tags", tags_changed),
        )
        if changed
    )
    await db.flush()
    await record_admin_audit(
        db,
        actor=actor,
        action=action,
        target_type="product_feedback",
        target_id=str(row.id),
        reason=cleaned_reason,
        before=before,
        after=_audit_snapshot(row),
        metadata={
            "feedback_id": str(row.id),
            "changed_fields": changed_fields,
            "message_length": before_message_length,
            "message_sha256": before_message_digest,
            "category": row.category,
        },
        request=request,
    )
    await db.commit()
    await db.refresh(row)
    return feedback_payload(row)


def _csv_line(values: Sequence[Any]) -> str:
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow([safe_csv_cell(value) for value in values])
    return buffer.getvalue()


async def export_feedback_csv(
    db: AsyncSession,
    *,
    actor: AdminActor,
    status: Any = None,
    assignee: Any = None,
    tag: Any = None,
    category: Any = None,
    tenant_id: Any = None,
    start_date: Any = None,
    end_date: Any = None,
    search: Any = None,
    request: Any = None,
) -> dict[str, Any]:
    if actor.role != "admin":
        raise FeedbackPermissionError("Only an admin may export product feedback")
    filters = normalize_filters(
        status=status,
        assignee=assignee,
        tag=tag,
        category=category,
        tenant_id=tenant_id,
        start_date=start_date,
        end_date=end_date,
        search=search,
        actor=actor,
    )
    conditions = _filter_conditions(filters)
    stmt = select(models.ProductFeedback)
    if conditions:
        stmt = stmt.where(*conditions)
    fetched = (
        await db.execute(
            stmt.order_by(
                models.ProductFeedback.created_at.desc(),
                models.ProductFeedback.id.desc(),
            ).limit(MAX_EXPORT_ROWS + 1)
        )
    ).scalars().all()
    truncated = len(fetched) > MAX_EXPORT_ROWS
    rows = list(fetched[:MAX_EXPORT_ROWS])
    generated_at = _now()

    visible_filters = public_filters(filters)
    buffer = io.StringIO()
    buffer.write(_csv_line(["#meta", "generated_at", generated_at.isoformat()]))
    buffer.write(
        _csv_line(
            [
                "#meta",
                "filters",
                json.dumps(visible_filters, sort_keys=True, separators=(",", ":")),
            ]
        )
    )
    buffer.write(_csv_line(["#meta", "row_count", str(len(rows))]))
    buffer.write(_csv_line(["#meta", "row_cap", str(MAX_EXPORT_ROWS)]))
    buffer.write(_csv_line(["#meta", "truncated", "true" if truncated else "false"]))
    buffer.write(_csv_line(FEEDBACK_EXPORT_COLUMNS))
    for row in rows:
        payload = feedback_payload(row)
        buffer.write(
            _csv_line(
                [
                    payload["id"],
                    payload["category"],
                    payload["status"],
                    payload["message"],
                    payload["route"] or "",
                    payload["submitter_user_id"] or "",
                    payload["tenant_id"] or "",
                    payload["assignee_user_id"] or "",
                    json.dumps(payload["tags"], separators=(",", ":")),
                    "true" if payload["analytics_consent_granted"] else "false",
                    "true" if payload["replay_available"] else "false",
                    payload["analytics_session_id"] or "",
                    payload["consent_recorded_at"] or "",
                    str(payload["version"]),
                    payload["created_at"] or "",
                    payload["updated_at"] or "",
                    payload["resolved_at"] or "",
                    payload["resolved_by"] or "",
                ]
            )
        )

    export_id = str(uuid.uuid4())
    filename = f"latexy-feedback-{generated_at.strftime('%Y%m%dT%H%M%SZ')}.csv"
    await record_admin_audit(
        db,
        actor=actor,
        action="admin.feedback.exported",
        target_type="product_feedback_export",
        target_id=export_id,
        metadata={
            "export_id": export_id,
            "format": "csv",
            "filters": visible_filters,
            "row_count": len(rows),
            "row_cap": MAX_EXPORT_ROWS,
            "truncated": truncated,
            "schema_version": 1,
        },
        request=request,
        commit=True,
    )
    return {
        "content": buffer.getvalue(),
        "filename": filename,
        "row_count": len(rows),
        "truncated": truncated,
        "filters": visible_filters,
        "generated_at": generated_at.isoformat(),
    }


__all__ = [
    "ALLOWED_TRANSITIONS",
    "CATEGORIES",
    "CONFIRM_STATUSES",
    "DEFAULT_PAGE_SIZE",
    "EXPORT_RULES",
    "FEEDBACK_EXPORT_COLUMNS",
    "MAX_EXPORT_ROWS",
    "MAX_MESSAGE",
    "MAX_PAGE_SIZE",
    "MIN_MESSAGE",
    "STATUSES",
    "FeedbackConfirmationRequired",
    "FeedbackError",
    "FeedbackPermissionError",
    "FeedbackVersionConflict",
    "allow_feedback_export",
    "allow_feedback_intake",
    "clean_category",
    "clean_message",
    "clean_route",
    "export_feedback_csv",
    "feedback_payload",
    "get_feedback",
    "list_feedback",
    "normalize_filters",
    "resolve_tenant_id",
    "safe_csv_cell",
    "submit_feedback",
    "update_feedback",
    "verify_consent_evidence",
]
