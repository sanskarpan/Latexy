"""First-party feature request board, voting and admin moderation.

Privacy and safety boundaries
-----------------------------
* Public payloads never include ``author_user_id``, ``tenant_id`` or any email
  address. Tenant-scoped requests require a current ``TenantMember`` row and
  otherwise return the same 404 as an unknown request.
* Titles and bodies are bounded, normalized and rejected when they resemble
  credentials, HTML/LaTeX/document content, control characters or direct PII.
* Votes are unique per ``(request_id, user_id)``; repeated votes are idempotent
  and never create another row.
* Admin mutations use optimistic concurrency, reasons, distinct audit actions
  in the same transaction, and never copy title/body text into the audit log
  (only lengths and SHA-256 digests).
* Merging requires equal visibility/tenant scope, rejects cycles/targets that
  are already merged, transfers votes with ``ON CONFLICT DO NOTHING``, deletes
  source votes, marks the source duplicate and bumps both versions.
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
import uuid as uuid_module
from datetime import datetime, timezone
from typing import Any, Mapping, Sequence

from sqlalchemy import delete, exists, func, literal, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from ..database import models
from .admin_audit_service import AdminActor, record_admin_audit

MAX_TITLE = 160
MIN_TITLE = 5
MAX_BODY = 4000
MIN_BODY = 20
MAX_REASON = 1000
MAX_SEARCH = 100
DEFAULT_PAGE_SIZE = 20
MAX_PAGE_SIZE = 100
MAX_MERGE_HOPS = 50

FEATURE_REQUEST_STATUSES = (
    "open",
    "under_review",
    "planned",
    "in_progress",
    "completed",
    "declined",
    "duplicate",
)
FEATURE_REQUEST_VISIBILITIES = ("public", "tenant")
PUBLIC_SORTS = ("top", "new")
ADMIN_SORTS = ("new", "top", "updated", "status")
CLOSED_VOTING_STATUSES = frozenset({"completed", "declined", "duplicate"})

STATUS_TRANSITIONS: dict[str, frozenset[str]] = {
    "open": frozenset(
        {"under_review", "planned", "in_progress", "completed", "declined", "duplicate"}
    ),
    "under_review": frozenset(
        {"open", "planned", "in_progress", "completed", "declined", "duplicate"}
    ),
    "planned": frozenset(
        {"under_review", "in_progress", "completed", "declined", "duplicate"}
    ),
    "in_progress": frozenset(
        {"under_review", "planned", "completed", "declined", "duplicate"}
    ),
    "completed": frozenset({"open", "in_progress", "planned"}),
    "declined": frozenset({"open", "under_review"}),
    "duplicate": frozenset({"open", "under_review"}),
}

_EMAIL_RE = re.compile(r"\b[A-Z0-9._%+\-]+@[A-Z0-9.\-]+\.[A-Z]{2,}\b", re.IGNORECASE)
_SSN_RE = re.compile(r"\b\d{3}-\d{2}-\d{4}\b")
_SECRET_RE = re.compile(
    r"(?i)(?:\bbearer\s+[a-z0-9._\-]{12,}|"
    r"\bsk_(?:live|test)_[a-z0-9]{8,}|\bsk-(?:proj-|ant-)?[a-z0-9_-]{16,}|"
    r"\brk_(?:live|test)_[a-z0-9]{8,}|\bwhsec_[a-z0-9]{16,}|"
    r"\bghp_[a-z0-9]{20,}|\bgithub_pat_[a-z0-9_]{20,}|"
    r"\bxox[baprs]-[a-z0-9\-]{10,}|\bAKIA[0-9A-Z]{16}|"
    r"\bAIza[0-9A-Za-z_-]{20,}|"
    r"\b(?:postgres(?:ql)?|mysql|mongodb(?:\+srv)?|redis|amqp(?:s)?)://[^\s:@]+:[^\s@]+@|"
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----|"
    r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}|"
    r"(?<![A-Za-z0-9_-])"
    r"(?=[A-Za-z0-9_-]*?(?:api[_-]?key|password|passwd|pwd|secret|"
    r"token(?!s|izer)))"
    r"[A-Za-z0-9_-]++['\"]?\s*[:=]\s*"
    r"(?:['\"][^'\"\n]{1,}['\"]|(?=\S*[0-9!@#$%^&*()_+\-=])[^\s]{4,}))"
)
_DOCUMENT_RE = re.compile(
    r"\\(?:documentclass|usepackage|begin|end|section|subsection|subsubsection|"
    r"chapter|title|maketitle|frac|sum|int|alpha|beta|gamma|delta|epsilon|theta|"
    r"lambda|mu|pi|sigma|phi|omega|noindent|par|vspace|hspace|newpage|linebreak|"
    r"textbf|textit|emph|item)\b|\\[A-Za-z]{2,}\*?(?:\s*\[[^\]]*\]|\s*\{)|"
    r"\\[A-Za-z]\s*\{",
    re.IGNORECASE,
)
_HTML_ATTR_VALUE = (
    r"(?>\"[^\"]*\"[^\s>]*|'[^']*'[^\s>]*|[^\s>]+)"
)
_HTML_EQ_ATTR = (
    r"[A-Za-z_:][A-Za-z0-9_.:-]*\s*=\s*" + _HTML_ATTR_VALUE
)
_HTML_BOOL_ATTR = (
    r"(?:accept|action|alt|async|autocapitalize|autocomplete|autofocus|autoplay|"
    r"checked|class|contenteditable|controls|crossorigin|data-[A-Za-z0-9_.:-]+|"
    r"decoding|default|defer|disabled|download|draggable|enctype|enterkeyhint|"
    r"for|form|formnovalidate|height|hidden|href|id|inert|inputmode|ismap|"
    r"itemprop|itemscope|list|loading|loop|max|method|min|multiple|muted|name|"
    r"nomodule|novalidate|open|pattern|placeholder|playsinline|popover|readonly|"
    r"rel|required|reversed|selected|spellcheck|src|step|style|target|title|"
    r"translate|type|value|width)"
)
_HTML_TAG_RE = re.compile(
    r"<\s*/?\s*[A-Za-z][A-Za-z0-9:-]*"
    rf"(?:(?:\s+|/\s*)(?:{_HTML_EQ_ATTR}|{_HTML_BOOL_ATTR})(?=[\s/>]))*\s*/?>"
    r"|<!DOCTYPE\b[^>]*>",
    re.IGNORECASE,
)
_PHONE_SHAPE_RE = re.compile(r"[+\d][\d\s().-]{7,}\d")
_ISO_DATE_RE = re.compile(r"\b\d{4}-\d{2}-\d{2}\b")
_YEAR_LIST_RE = re.compile(r"\b(?:19|20)\d{2}(?:[\s,;/]+(?:19|20)\d{2})+\b")
_WINDOWS_PATH_RE = re.compile(
    r"\b[A-Za-z]:\\(?:[^\\\s{}\[\]]+(?: +[^\\\s{}\[\]]+)*\\)*"
    r"(?:[^\\\s{}\[\]]+(?: +[^\\\s{}\[\]]+)*)?"
)
_LATEX_ARG_RE = re.compile(r"\\[A-Za-z]+\*?\s*[\{\[]")
_CONTROL_RE = re.compile(
    r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f"
    r"\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff]"
)
_MULTI_BLANK_LINES = re.compile(r"\n{4,}")


class FeatureRequestsError(ValueError):
    """Validation failure mapped to HTTP 422."""

    code = "feature_request_invalid"


class FeatureRequestNotFound(KeyError):
    """Missing or non-visible request mapped to a non-disclosing 404."""

    code = "feature_request_not_found"


class FeatureRequestForbidden(PermissionError):
    """Caller lacks tenant membership for a tenant-scoped write."""

    code = "feature_request_forbidden"


class FeatureRequestVersionConflict(RuntimeError):
    """Optimistic concurrency token is stale; mapped to HTTP 409."""

    code = "feature_request_version_conflict"


class FeatureRequestConflict(RuntimeError):
    """Request state does not allow the operation; mapped to HTTP 409."""

    code = "feature_request_conflict"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def _iso(value: datetime | None) -> str | None:
    normalized = _utc(value)
    return normalized.isoformat() if normalized else None


def _uuid(value: Any, *, label: str = "Feature request") -> str:
    try:
        return str(uuid_module.UUID(str(value)))
    except (TypeError, ValueError, AttributeError):
        raise FeatureRequestNotFound(f"{label} not found") from None


def _optional_uuid(value: Any, *, label: str = "Feature request") -> str | None:
    if value is None:
        return None
    if isinstance(value, str) and not value.strip():
        return None
    try:
        return str(uuid_module.UUID(str(value)))
    except (TypeError, ValueError, AttributeError):
        raise FeatureRequestsError(f"{label} must be a valid UUID") from None


def _bounded_page(limit: int, offset: int) -> tuple[int, int]:
    cleaned_limit = limit if isinstance(limit, int) and not isinstance(limit, bool) else DEFAULT_PAGE_SIZE
    cleaned_offset = offset if isinstance(offset, int) and not isinstance(offset, bool) else 0
    return max(1, min(cleaned_limit, MAX_PAGE_SIZE)), max(0, cleaned_offset)


def _normalize_newlines(value: str) -> str:
    return value.replace("\r\n", "\n").replace("\r", "\n")


def _reject_control_chars(text: str, *, field: str) -> None:
    if _CONTROL_RE.search(text):
        raise FeatureRequestsError(f"{field} contains control characters")


def _reject_free_text_risks(text: str, *, field: str) -> None:
    _reject_control_chars(text, field=field)
    normalized = unicodedata.normalize("NFKC", text)
    if _EMAIL_RE.search(normalized):
        raise FeatureRequestsError(f"{field} must not contain email addresses")
    if _SSN_RE.search(normalized):
        raise FeatureRequestsError(f"{field} must not contain national identifiers")
    if _SECRET_RE.search(normalized):
        raise FeatureRequestsError(f"{field} must not contain credentials or secrets")
    if _LATEX_ARG_RE.search(normalized):
        raise FeatureRequestsError(f"{field} must not contain LaTeX or document content")
    document_text = _WINDOWS_PATH_RE.sub(" ", normalized)
    if _DOCUMENT_RE.search(document_text):
        raise FeatureRequestsError(f"{field} must not contain LaTeX or document content")
    if _HTML_TAG_RE.search(normalized):
        raise FeatureRequestsError(f"{field} must not contain HTML or executable markup")
    phone_text = _YEAR_LIST_RE.sub(" ", _ISO_DATE_RE.sub(" ", normalized))
    if len(re.sub(r"\D", "", phone_text)) >= 9 and _PHONE_SHAPE_RE.search(phone_text):
        raise FeatureRequestsError(f"{field} must not contain phone numbers")


def clean_title(value: Any) -> str:
    if not isinstance(value, str):
        raise FeatureRequestsError("title must be text")
    normalized = _normalize_newlines(value)
    _reject_control_chars(normalized, field="title")
    cleaned = " ".join(normalized.split())
    if not MIN_TITLE <= len(cleaned) <= MAX_TITLE:
        raise FeatureRequestsError(f"title must be {MIN_TITLE}-{MAX_TITLE} characters")
    _reject_free_text_risks(cleaned, field="title")
    return cleaned


def clean_body(value: Any) -> str:
    if not isinstance(value, str):
        raise FeatureRequestsError("body must be text")
    normalized = _normalize_newlines(value)
    _reject_control_chars(normalized, field="body")
    lines = [line.rstrip() for line in normalized.split("\n")]
    cleaned = "\n".join(lines).strip()
    cleaned = _MULTI_BLANK_LINES.sub("\n\n\n", cleaned)
    if not MIN_BODY <= len(cleaned) <= MAX_BODY:
        raise FeatureRequestsError(f"body must be {MIN_BODY}-{MAX_BODY} characters")
    _reject_free_text_risks(cleaned, field="body")
    return cleaned


def clean_reason(value: Any) -> str:
    if not isinstance(value, str):
        raise FeatureRequestsError("A reason of at least 3 characters is required")
    normalized = _normalize_newlines(value)
    _reject_control_chars(normalized, field="reason")
    cleaned = " ".join(normalized.split())
    if not 3 <= len(cleaned) <= MAX_REASON:
        raise FeatureRequestsError(f"reason must be 3-{MAX_REASON} characters")
    _reject_free_text_risks(cleaned, field="reason")
    return cleaned


def _clean_search(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise FeatureRequestsError("search must be text")
    normalized = value.strip()
    if not normalized:
        return None
    _reject_control_chars(normalized, field="search")
    if len(normalized) > MAX_SEARCH:
        raise FeatureRequestsError(f"search must be at most {MAX_SEARCH} characters")
    return normalized


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _clean_sort(value: Any, *, allowed: Sequence[str], field: str = "sort") -> str:
    sort = str(value or allowed[0]).strip().lower()
    if sort not in allowed:
        raise FeatureRequestsError(f"{field} must be one of: {', '.join(allowed)}")
    return sort


def _clean_status(value: Any) -> str:
    status = str(value or "").strip().lower()
    if status not in FEATURE_REQUEST_STATUSES:
        raise FeatureRequestsError(
            "status must be one of: " + ", ".join(FEATURE_REQUEST_STATUSES)
        )
    return status


def _clean_visibility(value: Any) -> str:
    visibility = str(value or "").strip().lower()
    if visibility not in FEATURE_REQUEST_VISIBILITIES:
        raise FeatureRequestsError(
            "visibility must be one of: " + ", ".join(FEATURE_REQUEST_VISIBILITIES)
        )
    return visibility


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _vote_count_expr():
    return (
        select(func.count(models.FeatureRequestVote.id))
        .where(models.FeatureRequestVote.request_id == models.FeatureRequest.id)
        .correlate(models.FeatureRequest)
        .scalar_subquery()
    )


def _viewer_voted_expr(viewer_user_id: str | None):
    if not viewer_user_id:
        return literal(False)
    return exists(
        select(1).where(
            models.FeatureRequestVote.request_id == models.FeatureRequest.id,
            models.FeatureRequestVote.user_id == str(viewer_user_id),
        )
    ).correlate(models.FeatureRequest)


def _public_payload(
    row: models.FeatureRequest,
    *,
    vote_count: int,
    viewer_has_voted: bool,
    requested_id: str | None = None,
    canonical_request_id: str | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "id": str(row.id),
        "title": row.title,
        "body": row.body,
        "visibility": row.visibility,
        "status": row.status,
        "vote_count": int(vote_count or 0),
        "viewer_has_voted": bool(viewer_has_voted),
        "merged_into_request_id": (
            str(row.merged_into_request_id) if row.merged_into_request_id else None
        ),
        "created_at": _iso(row.created_at),
        "updated_at": _iso(row.updated_at),
        "closed_at": _iso(row.closed_at),
    }
    if requested_id is not None:
        payload["requested_id"] = requested_id
    if canonical_request_id is not None:
        payload["canonical_request_id"] = canonical_request_id
    return payload


def admin_request_payload(
    row: models.FeatureRequest, *, vote_count: int
) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "title": row.title,
        "body": row.body,
        "visibility": row.visibility,
        "tenant_id": str(row.tenant_id) if row.tenant_id else None,
        "author_user_id": str(row.author_user_id) if row.author_user_id else None,
        "status": row.status,
        "merged_into_request_id": (
            str(row.merged_into_request_id) if row.merged_into_request_id else None
        ),
        "version": int(row.version),
        "vote_count": int(vote_count or 0),
        "created_at": _iso(row.created_at),
        "updated_at": _iso(row.updated_at),
        "closed_at": _iso(row.closed_at),
        "moderated_at": _iso(row.moderated_at),
        "moderated_by": str(row.moderated_by) if row.moderated_by else None,
        "deleted_at": _iso(row.deleted_at),
    }


def _audit_snapshot(row: models.FeatureRequest) -> dict[str, Any]:
    """Allowlisted audit fields only; never the raw title or body text."""
    return {
        "request_id": str(row.id),
        "status": row.status,
        "visibility": row.visibility,
        "tenant_id": str(row.tenant_id) if row.tenant_id else None,
        "author_user_id": str(row.author_user_id) if row.author_user_id else None,
        "merged_into_request_id": (
            str(row.merged_into_request_id) if row.merged_into_request_id else None
        ),
        "version": int(row.version),
        "title_length": len(row.title or ""),
        "title_sha256": _digest(row.title or ""),
        "body_length": len(row.body or ""),
        "body_sha256": _digest(row.body or ""),
        "created_at": _iso(row.created_at),
        "updated_at": _iso(row.updated_at),
        "closed_at": _iso(row.closed_at),
        "moderated_at": _iso(row.moderated_at),
        "moderated_by": str(row.moderated_by) if row.moderated_by else None,
        "deleted_at": _iso(row.deleted_at),
    }


async def _is_tenant_member(db: AsyncSession, *, tenant_id: str | None, user_id: str | None) -> bool:
    if not tenant_id or not user_id:
        return False
    found = await db.scalar(
        select(models.TenantMember.user_id)
        .where(
            models.TenantMember.tenant_id == str(tenant_id),
            models.TenantMember.user_id == str(user_id),
        )
        .limit(1)
    )
    return found is not None


async def _can_read(
    db: AsyncSession,
    row: models.FeatureRequest,
    viewer_user_id: str | None,
) -> bool:
    if row.visibility == "public":
        return True
    if row.visibility != "tenant":
        return False
    return await _is_tenant_member(
        db, tenant_id=str(row.tenant_id) if row.tenant_id else None, user_id=viewer_user_id
    )


async def _count_votes(db: AsyncSession, request_id: str) -> int:
    return int(
        await db.scalar(
            select(func.count(models.FeatureRequestVote.id)).where(
                models.FeatureRequestVote.request_id == str(request_id)
            )
        )
        or 0
    )


async def _fetch_with_counts(
    db: AsyncSession,
    *,
    request_id: str,
    viewer_user_id: str | None,
    include_deleted: bool = False,
) -> tuple[models.FeatureRequest, int, bool] | None:
    conditions = [models.FeatureRequest.id == str(request_id)]
    if not include_deleted:
        conditions.append(models.FeatureRequest.deleted_at.is_(None))
    vote_count = _vote_count_expr().label("vote_count")
    viewer_voted = _viewer_voted_expr(viewer_user_id).label("viewer_has_voted")
    result = await db.execute(
        select(models.FeatureRequest, vote_count, viewer_voted).where(*conditions)
    )
    record = result.first()
    if record is None:
        return None
    row, count, voted = record
    return row, int(count or 0), bool(voted)


# --------------------------------------------------------------------------- #
#  Public surface                                                             #
# --------------------------------------------------------------------------- #


async def list_public_feature_requests(
    db: AsyncSession,
    *,
    viewer_user_id: str | None = None,
    status: str | None = None,
    sort: str = "top",
    limit: int = DEFAULT_PAGE_SIZE,
    offset: int = 0,
) -> dict[str, Any]:
    page_limit, page_offset = _bounded_page(limit, offset)
    cleaned_sort = _clean_sort(sort, allowed=PUBLIC_SORTS)
    conditions: list[Any] = [
        models.FeatureRequest.visibility == "public",
        models.FeatureRequest.deleted_at.is_(None),
    ]
    if status is not None:
        conditions.append(models.FeatureRequest.status == _clean_status(status))
    vote_count = _vote_count_expr()
    viewer_voted = _viewer_voted_expr(viewer_user_id)
    total = int(
        await db.scalar(
            select(func.count()).select_from(models.FeatureRequest).where(*conditions)
        )
        or 0
    )
    order_by = (
        [vote_count.desc(), models.FeatureRequest.created_at.desc(), models.FeatureRequest.id.desc()]
        if cleaned_sort == "top"
        else [models.FeatureRequest.created_at.desc(), models.FeatureRequest.id.desc()]
    )
    rows = (
        await db.execute(
            select(
                models.FeatureRequest,
                vote_count.label("vote_count"),
                viewer_voted.label("viewer_has_voted"),
            )
            .where(*conditions)
            .order_by(*order_by)
            .limit(page_limit)
            .offset(page_offset)
        )
    ).all()
    items = [
        _public_payload(row, vote_count=count, viewer_has_voted=voted)
        for row, count, voted in rows
    ]
    return {
        "items": items,
        "total": total,
        "limit": page_limit,
        "offset": page_offset,
        "has_more": page_offset + len(items) < total,
        "next_offset": page_offset + len(items) if page_offset + len(items) < total else None,
        "sort": cleaned_sort,
        "status": status,
    }


async def list_tenant_feature_requests(
    db: AsyncSession,
    *,
    viewer_user_id: str,
    status: str | None = None,
    sort: str = "top",
    limit: int = DEFAULT_PAGE_SIZE,
    offset: int = 0,
) -> dict[str, Any]:
    page_limit, page_offset = _bounded_page(limit, offset)
    cleaned_sort = _clean_sort(sort, allowed=PUBLIC_SORTS)
    viewer_id = _uuid(viewer_user_id, label="User")
    member_tenants = select(models.TenantMember.tenant_id).where(
        models.TenantMember.user_id == viewer_id
    )
    conditions: list[Any] = [
        models.FeatureRequest.visibility == "tenant",
        models.FeatureRequest.deleted_at.is_(None),
        models.FeatureRequest.tenant_id.in_(member_tenants),
    ]
    if status is not None:
        conditions.append(models.FeatureRequest.status == _clean_status(status))
    vote_count = _vote_count_expr()
    viewer_voted = _viewer_voted_expr(viewer_id)
    total = int(
        await db.scalar(
            select(func.count()).select_from(models.FeatureRequest).where(*conditions)
        )
        or 0
    )
    order_by = (
        [vote_count.desc(), models.FeatureRequest.created_at.desc(), models.FeatureRequest.id.desc()]
        if cleaned_sort == "top"
        else [models.FeatureRequest.created_at.desc(), models.FeatureRequest.id.desc()]
    )
    rows = (
        await db.execute(
            select(
                models.FeatureRequest,
                vote_count.label("vote_count"),
                viewer_voted.label("viewer_has_voted"),
            )
            .where(*conditions)
            .order_by(*order_by)
            .limit(page_limit)
            .offset(page_offset)
        )
    ).all()
    items = [
        _public_payload(row, vote_count=count, viewer_has_voted=voted)
        for row, count, voted in rows
    ]
    return {
        "items": items,
        "total": total,
        "limit": page_limit,
        "offset": page_offset,
        "has_more": page_offset + len(items) < total,
        "next_offset": page_offset + len(items) if page_offset + len(items) < total else None,
        "sort": cleaned_sort,
        "status": status,
    }


async def get_public_feature_request(
    db: AsyncSession,
    *,
    request_id: str,
    viewer_user_id: str | None = None,
) -> dict[str, Any]:
    canonical_id = _uuid(request_id)
    fetched = await _fetch_with_counts(
        db, request_id=canonical_id, viewer_user_id=viewer_user_id
    )
    if fetched is None:
        raise FeatureRequestNotFound("Feature request not found")
    row, count, voted = fetched
    if not await _can_read(db, row, viewer_user_id):
        raise FeatureRequestNotFound("Feature request not found")

    requested_id = str(row.id)
    seen: set[str] = {requested_id}
    current_row = row
    current_count = count
    current_voted = voted
    while current_row.merged_into_request_id:
        next_id = str(current_row.merged_into_request_id)
        if next_id in seen:
            raise FeatureRequestNotFound("Feature request not found")
        seen.add(next_id)
        target = await _fetch_with_counts(
            db, request_id=next_id, viewer_user_id=viewer_user_id
        )
        if target is None:
            raise FeatureRequestNotFound("Feature request not found")
        next_row, next_count, next_voted = target
        if not await _can_read(db, next_row, viewer_user_id):
            raise FeatureRequestNotFound("Feature request not found")
        current_row, current_count, current_voted = next_row, next_count, next_voted

    payload = _public_payload(
        current_row,
        vote_count=current_count,
        viewer_has_voted=current_voted,
        requested_id=requested_id,
        canonical_request_id=str(current_row.id),
    )
    return payload


async def create_feature_request(
    db: AsyncSession,
    *,
    user_id: str,
    title: str,
    body: str,
    visibility: str,
    tenant_id: str | None = None,
) -> dict[str, Any]:
    cleaned_title = clean_title(title)
    cleaned_body = clean_body(body)
    cleaned_visibility = _clean_visibility(visibility)
    cleaned_tenant_id = _optional_uuid(tenant_id, label="Tenant") if tenant_id is not None else None
    author_id = _uuid(user_id, label="User")

    if cleaned_visibility == "public":
        if cleaned_tenant_id is not None:
            raise FeatureRequestsError("tenant_id must be omitted for public requests")
    else:
        if cleaned_tenant_id is None:
            raise FeatureRequestsError("tenant_id is required for tenant visibility")
        tenant_exists = await db.scalar(
            select(models.Tenant.id).where(models.Tenant.id == cleaned_tenant_id).limit(1)
        )
        if tenant_exists is None or not await _is_tenant_member(
            db, tenant_id=cleaned_tenant_id, user_id=author_id
        ):
            # Same response for unknown and non-member tenants avoids existence disclosure.
            raise FeatureRequestNotFound("Tenant not found")

    row = models.FeatureRequest(
        id=str(uuid_module.uuid4()),
        title=cleaned_title,
        body=cleaned_body,
        author_user_id=author_id,
        visibility=cleaned_visibility,
        tenant_id=cleaned_tenant_id,
        status="open",
        version=1,
    )
    db.add(row)
    await db.commit()
    await db.refresh(row)
    return _public_payload(row, vote_count=0, viewer_has_voted=False)


async def vote_on_feature_request(
    db: AsyncSession,
    *,
    request_id: str,
    user_id: str,
) -> dict[str, Any]:
    canonical_id = _uuid(request_id)
    voter_id = _uuid(user_id, label="User")
    row = (
        await db.execute(
            select(models.FeatureRequest)
            .where(
                models.FeatureRequest.id == canonical_id,
                models.FeatureRequest.deleted_at.is_(None),
            )
            .with_for_update()
        )
    ).scalar_one_or_none()
    if row is None:
        raise FeatureRequestNotFound("Feature request not found")
    if not await _can_read(db, row, voter_id):
        raise FeatureRequestNotFound("Feature request not found")
    if row.merged_into_request_id is not None or row.status in CLOSED_VOTING_STATUSES:
        raise FeatureRequestConflict("Feature request is closed for voting")

    insert_stmt = (
        pg_insert(models.FeatureRequestVote)
        .values(
            id=str(uuid_module.uuid4()),
            request_id=str(row.id),
            user_id=voter_id,
        )
        .on_conflict_do_nothing(constraint="uq_feature_request_votes_request_user")
        .returning(models.FeatureRequestVote.id)
    )
    inserted = (await db.execute(insert_stmt)).scalar_one_or_none()
    count = await _count_votes(db, str(row.id))
    await db.commit()
    return {
        "request_id": str(row.id),
        "status": row.status,
        "vote_count": int(count),
        "viewer_has_voted": True,
        "already_voted": inserted is None,
    }


# --------------------------------------------------------------------------- #
#  Admin surface                                                              #
# --------------------------------------------------------------------------- #


async def list_admin_feature_requests(
    db: AsyncSession,
    *,
    actor: AdminActor,
    status: str | None = None,
    visibility: str | None = None,
    tenant_id: str | None = None,
    author_user_id: str | None = None,
    search: str | None = None,
    sort: str = "new",
    include_deleted: bool = False,
    limit: int = DEFAULT_PAGE_SIZE,
    offset: int = 0,
) -> dict[str, Any]:
    del actor
    page_limit, page_offset = _bounded_page(limit, offset)
    cleaned_sort = _clean_sort(sort, allowed=ADMIN_SORTS)
    conditions: list[Any] = []
    if not include_deleted:
        conditions.append(models.FeatureRequest.deleted_at.is_(None))
    if status is not None:
        conditions.append(models.FeatureRequest.status == _clean_status(status))
    if visibility is not None:
        conditions.append(models.FeatureRequest.visibility == _clean_visibility(visibility))
    if tenant_id is not None:
        conditions.append(
            models.FeatureRequest.tenant_id
            == _optional_uuid(tenant_id, label="Tenant")
        )
    if author_user_id is not None:
        conditions.append(
            models.FeatureRequest.author_user_id
            == _optional_uuid(author_user_id, label="Author")
        )
    cleaned_search = _clean_search(search)
    if cleaned_search:
        pattern = f"%{_escape_like(cleaned_search)}%"
        conditions.append(
            or_(
                models.FeatureRequest.title.ilike(pattern, escape="\\"),
                models.FeatureRequest.body.ilike(pattern, escape="\\"),
            )
        )

    vote_count = _vote_count_expr()
    total = int(
        await db.scalar(
            select(func.count()).select_from(models.FeatureRequest).where(*conditions)
        )
        or 0
    )
    if cleaned_sort == "top":
        order_by = (
            vote_count.desc(),
            models.FeatureRequest.created_at.desc(),
            models.FeatureRequest.id.desc(),
        )
    elif cleaned_sort == "updated":
        order_by = (
            models.FeatureRequest.updated_at.desc(),
            models.FeatureRequest.id.desc(),
        )
    elif cleaned_sort == "status":
        order_by = (
            models.FeatureRequest.status.asc(),
            models.FeatureRequest.created_at.desc(),
            models.FeatureRequest.id.desc(),
        )
    else:
        order_by = (
            models.FeatureRequest.created_at.desc(),
            models.FeatureRequest.id.desc(),
        )
    rows = (
        await db.execute(
            select(models.FeatureRequest, vote_count.label("vote_count"))
            .where(*conditions)
            .order_by(*order_by)
            .limit(page_limit)
            .offset(page_offset)
        )
    ).all()
    items = [
        admin_request_payload(row, vote_count=count) for row, count in rows
    ]
    return {
        "items": items,
        "total": total,
        "limit": page_limit,
        "offset": page_offset,
        "has_more": page_offset + len(items) < total,
        "next_offset": page_offset + len(items) if page_offset + len(items) < total else None,
        "sort": cleaned_sort,
        "include_deleted": bool(include_deleted),
    }


async def _load_admin_row(
    db: AsyncSession, *, request_id: str, lock: bool = False
) -> models.FeatureRequest:
    canonical_id = _uuid(request_id)
    stmt = select(models.FeatureRequest).where(
        models.FeatureRequest.id == canonical_id,
        models.FeatureRequest.deleted_at.is_(None),
    )
    if lock:
        stmt = stmt.with_for_update()
    row = (await db.execute(stmt)).scalar_one_or_none()
    if row is None:
        raise FeatureRequestNotFound("Feature request not found")
    return row


async def _tenant_exists(db: AsyncSession, tenant_id: str) -> bool:
    return (
        await db.scalar(
            select(models.Tenant.id).where(models.Tenant.id == tenant_id).limit(1)
        )
        is not None
    )


async def list_merge_targets(
    db: AsyncSession,
    *,
    actor: AdminActor,
    source_request_id: str,
    search: str | None = None,
    limit: int = 100,
) -> dict[str, Any]:
    del actor
    source_id = _uuid(source_request_id)
    source = await _load_admin_row(db, request_id=source_id)
    page_limit = max(1, min(int(limit) if isinstance(limit, int) and not isinstance(limit, bool) else 100, MAX_PAGE_SIZE))
    conditions: list[Any] = [
        models.FeatureRequest.id != source.id,
        models.FeatureRequest.deleted_at.is_(None),
        models.FeatureRequest.merged_into_request_id.is_(None),
        models.FeatureRequest.visibility == source.visibility,
    ]
    if source.tenant_id is None:
        conditions.append(models.FeatureRequest.tenant_id.is_(None))
    else:
        conditions.append(models.FeatureRequest.tenant_id == source.tenant_id)
    cleaned_search = _clean_search(search)
    if cleaned_search:
        pattern = f"%{_escape_like(cleaned_search)}%"
        conditions.append(
            or_(
                models.FeatureRequest.title.ilike(pattern, escape="\\"),
                models.FeatureRequest.body.ilike(pattern, escape="\\"),
            )
        )
    total = int(
        await db.scalar(
            select(func.count()).select_from(models.FeatureRequest).where(*conditions)
        )
        or 0
    )
    vote_count = _vote_count_expr()
    rows = (
        await db.execute(
            select(models.FeatureRequest, vote_count.label("vote_count"))
            .where(*conditions)
            .order_by(
                vote_count.desc(),
                models.FeatureRequest.created_at.desc(),
                models.FeatureRequest.id.desc(),
            )
            .limit(page_limit)
        )
    ).all()
    return {
        "items": [admin_request_payload(row, vote_count=count) for row, count in rows],
        "total": total,
        "limit": page_limit,
        "source_visibility": source.visibility,
        "source_tenant_id": str(source.tenant_id) if source.tenant_id else None,
    }


async def update_feature_request(
    db: AsyncSession,
    *,
    actor: AdminActor,
    request_id: str,
    expected_version: int,
    changes: Mapping[str, Any],
    reason: str,
    request: Any = None,
) -> dict[str, Any]:
    if changes.get("confirm") is False:
        raise FeatureRequestsError("Confirmation must be true when supplied")
    cleaned_reason = clean_reason(reason)
    fields = set(changes) - {"expected_version", "reason", "confirm"}
    valid_fields = {"status", "title", "body", "visibility", "tenant_id"}
    unknown = fields - valid_fields
    if unknown:
        raise FeatureRequestsError("Unsupported feature request field")
    if not fields:
        raise FeatureRequestsError("No feature request changes were supplied")

    row = await _load_admin_row(db, request_id=request_id, lock=True)
    if int(expected_version) != int(row.version):
        raise FeatureRequestVersionConflict(
            "Feature request changed elsewhere; reload before retrying"
        )
    if row.merged_into_request_id is not None:
        merged_scope_or_status_change = False
        if "status" in changes and _clean_status(changes["status"]) != row.status:
            merged_scope_or_status_change = True
        if (
            "visibility" in changes
            and _clean_visibility(changes["visibility"]) != row.visibility
        ):
            merged_scope_or_status_change = True
        if "tenant_id" in changes:
            submitted_tenant = _optional_uuid(changes["tenant_id"], label="Tenant")
            current_tenant = str(row.tenant_id) if row.tenant_id else None
            if submitted_tenant != current_tenant:
                merged_scope_or_status_change = True
        if merged_scope_or_status_change:
            raise FeatureRequestConflict("Merged feature requests must remain duplicate")

    old_status = row.status
    new_status = row.status
    new_title = row.title
    new_body = row.body
    new_visibility = row.visibility
    new_tenant_id = row.tenant_id

    if "status" in changes:
        desired_status = _clean_status(changes["status"])
        if desired_status != row.status:
            allowed = STATUS_TRANSITIONS.get(row.status, frozenset())
            if desired_status not in allowed:
                raise FeatureRequestsError(
                    f"Cannot transition status from {row.status} to {desired_status}"
                )
            new_status = desired_status
    if "title" in changes:
        new_title = clean_title(changes["title"])
    if "body" in changes:
        new_body = clean_body(changes["body"])
    if "visibility" in changes:
        new_visibility = _clean_visibility(changes["visibility"])
    if "tenant_id" in changes:
        new_tenant_id = _optional_uuid(changes["tenant_id"], label="Tenant")
    if "visibility" in changes and new_visibility == "public":
        if "tenant_id" in changes and new_tenant_id is not None:
            raise FeatureRequestsError("tenant_id must be null for public visibility")
        new_tenant_id = None
    if new_visibility == "public":
        if new_tenant_id is not None:
            raise FeatureRequestsError("tenant_id must be null for public visibility")
    else:
        if new_tenant_id is None:
            raise FeatureRequestsError("tenant_id is required for tenant visibility")
        if "visibility" in changes or "tenant_id" in changes:
            if not await _tenant_exists(db, new_tenant_id):
                raise FeatureRequestNotFound("Tenant not found")

    changed_fields = sorted(
        field
        for field, changed in (
            ("status", new_status != row.status),
            ("title", new_title != row.title),
            ("body", new_body != row.body),
            ("visibility", new_visibility != row.visibility),
            ("tenant_id", new_tenant_id != row.tenant_id),
        )
        if changed
    )
    if not changed_fields:
        raise FeatureRequestsError("No effective feature request changes were supplied")

    now = _now()
    before = _audit_snapshot(row)
    row.title = new_title
    row.body = new_body
    row.status = new_status
    row.visibility = new_visibility
    row.tenant_id = new_tenant_id
    if new_status != old_status:
        if new_status in CLOSED_VOTING_STATUSES:
            if row.closed_at is None:
                row.closed_at = now
        elif old_status in CLOSED_VOTING_STATUSES:
            row.closed_at = None
    row.version = int(row.version) + 1
    row.updated_at = now
    row.moderated_at = now
    row.moderated_by = actor.user_id
    await db.flush()

    content_changed = bool({"title", "body"} & set(changed_fields))
    scope_changed = bool({"visibility", "tenant_id"} & set(changed_fields))
    status_changed = "status" in changed_fields
    if status_changed and not content_changed and not scope_changed:
        action = "admin.feature_request.status"
    elif scope_changed and not content_changed and not status_changed:
        action = "admin.feature_request.visibility"
    else:
        action = "admin.feature_request.update"
    await record_admin_audit(
        db,
        actor=actor,
        action=action,
        target_type="feature_request",
        target_id=str(row.id),
        reason=cleaned_reason,
        before=before,
        after=_audit_snapshot(row),
        metadata={
            "changed_fields": changed_fields,
            "title_length": len(row.title),
            "body_length": len(row.body),
            "status": row.status,
            "visibility": row.visibility,
        },
        request=request,
    )
    await db.commit()
    await db.refresh(row)
    return admin_request_payload(row, vote_count=await _count_votes(db, str(row.id)))


async def merge_feature_requests(
    db: AsyncSession,
    *,
    actor: AdminActor,
    source_request_id: str,
    target_request_id: str,
    expected_version: int,
    reason: str,
    confirm: bool,
    request: Any = None,
) -> dict[str, Any]:
    if confirm is not True:
        raise FeatureRequestsError("Merging requires explicit confirmation")
    cleaned_reason = clean_reason(reason)
    source_canonical_id = _uuid(source_request_id)
    target_canonical_id = _uuid(target_request_id, label="Target feature request")
    if target_canonical_id == source_canonical_id:
        raise FeatureRequestsError("A feature request cannot be merged into itself")
    # Lock both rows in a deterministic ID order so concurrent reverse merges
    # (A->B and B->A) cannot deadlock.
    locked_ids = sorted((source_canonical_id, target_canonical_id))
    locked_rows = (
        await db.execute(
            select(models.FeatureRequest)
            .where(
                models.FeatureRequest.id.in_(locked_ids),
                models.FeatureRequest.deleted_at.is_(None),
            )
            .order_by(models.FeatureRequest.id.asc())
            .with_for_update()
        )
    ).scalars().all()
    by_id = {str(row.id): row for row in locked_rows}
    source = by_id.get(source_canonical_id)
    if source is None:
        raise FeatureRequestNotFound("Feature request not found")
    target = by_id.get(target_canonical_id)
    if target is None:
        raise FeatureRequestNotFound("Target feature request not found")
    if int(expected_version) != int(source.version):
        raise FeatureRequestVersionConflict(
            "Feature request changed elsewhere; reload before retrying"
        )
    if source.merged_into_request_id is not None:
        raise FeatureRequestConflict("Feature request is already merged")
    if source.visibility != target.visibility or source.tenant_id != target.tenant_id:
        raise FeatureRequestsError(
            "Feature requests must share visibility and tenant scope to merge"
        )

    # Defensive cycle walk before the already-merged rejection so a manually
    # edited chain back to the source reports the cycle explicitly.
    seen = {str(source.id)}
    current_id: str | None = str(target.id)
    hops = 0
    while current_id:
        if current_id in seen:
            raise FeatureRequestsError("Merge would create a cycle")
        seen.add(current_id)
        hops += 1
        if hops > MAX_MERGE_HOPS:
            raise FeatureRequestsError("Merge chain is too deep")
        next_id = await db.scalar(
            select(models.FeatureRequest.merged_into_request_id).where(
                models.FeatureRequest.id == current_id
            )
        )
        current_id = str(next_id) if next_id else None
    if target.merged_into_request_id is not None:
        raise FeatureRequestConflict("Target feature request is already merged")

    source_vote_user_ids = set(
        (
            await db.execute(
                select(models.FeatureRequestVote.user_id).where(
                    models.FeatureRequestVote.request_id == str(source.id)
                )
            )
        )
        .scalars()
        .all()
    )
    target_vote_user_ids = set(
        (
            await db.execute(
                select(models.FeatureRequestVote.user_id).where(
                    models.FeatureRequestVote.request_id == str(target.id)
                )
            )
        )
        .scalars()
        .all()
    )
    target_vote_count_before = await _count_votes(db, str(target.id))
    to_transfer = source_vote_user_ids - target_vote_user_ids
    deduped = source_vote_user_ids & target_vote_user_ids
    if to_transfer:
        await db.execute(
            pg_insert(models.FeatureRequestVote)
            .values(
                [
                    {
                        "id": str(uuid_module.uuid4()),
                        "request_id": str(target.id),
                        "user_id": str(voter_id),
                    }
                    for voter_id in sorted(to_transfer)
                ]
            )
            .on_conflict_do_nothing(constraint="uq_feature_request_votes_request_user")
        )
    await db.execute(
        delete(models.FeatureRequestVote).where(
            models.FeatureRequestVote.request_id == str(source.id)
        )
    )
    target_vote_count_after = await _count_votes(db, str(target.id))

    now = _now()
    before = _audit_snapshot(source)
    source.status = "duplicate"
    source.merged_into_request_id = target.id
    if source.closed_at is None:
        source.closed_at = now
    source.version = int(source.version) + 1
    source.updated_at = now
    source.moderated_at = now
    source.moderated_by = actor.user_id
    target.version = int(target.version) + 1
    target.updated_at = now
    await db.flush()

    transferred_count = len(to_transfer)
    deduped_count = len(deduped)
    await record_admin_audit(
        db,
        actor=actor,
        action="admin.feature_request.merge",
        target_type="feature_request",
        target_id=str(source.id),
        reason=cleaned_reason,
        before=before,
        after=_audit_snapshot(source),
        metadata={
            "target_request_id": str(target.id),
            "source_vote_count": len(source_vote_user_ids),
            "target_vote_count_before": int(target_vote_count_before),
            "target_vote_count_after": int(target_vote_count_after),
            "transferred_votes": transferred_count,
            "deduped_votes": deduped_count,
            "source_version": int(source.version),
            "target_version": int(target.version),
        },
        request=request,
    )
    await db.commit()
    await db.refresh(source)
    await db.refresh(target)
    source_payload = admin_request_payload(source, vote_count=0)
    target_payload = admin_request_payload(target, vote_count=target_vote_count_after)
    return {
        **source_payload,
        "source": source_payload,
        "target": target_payload,
        "target_request_id": str(target.id),
        "transferred_votes": transferred_count,
        "deduped_votes": deduped_count,
        "transferred_vote_count": transferred_count,
        "deduped_vote_count": deduped_count,
        "source_vote_count": len(source_vote_user_ids),
        "target_vote_count": int(target_vote_count_after),
    }


async def delete_feature_request(
    db: AsyncSession,
    *,
    actor: AdminActor,
    request_id: str,
    expected_version: int,
    reason: str,
    confirm: bool | None = None,
    request: Any = None,
) -> dict[str, Any]:
    if confirm is False:
        raise FeatureRequestsError("Deletion confirmation must be true when supplied")
    cleaned_reason = clean_reason(reason)
    row = await _load_admin_row(db, request_id=request_id, lock=True)
    if int(expected_version) != int(row.version):
        raise FeatureRequestVersionConflict(
            "Feature request changed elsewhere; reload before retrying"
        )
    vote_count = await _count_votes(db, str(row.id))
    before = _audit_snapshot(row)
    now = _now()
    row.deleted_at = now
    row.updated_at = now
    row.moderated_at = now
    row.moderated_by = actor.user_id
    row.version = int(row.version) + 1
    await db.flush()
    await record_admin_audit(
        db,
        actor=actor,
        action="admin.feature_request.delete",
        target_type="feature_request",
        target_id=str(row.id),
        reason=cleaned_reason,
        before=before,
        after=_audit_snapshot(row),
        metadata={
            "soft_delete": True,
            "vote_count": int(vote_count),
            "version": int(row.version),
        },
        request=request,
    )
    await db.commit()
    await db.refresh(row)
    payload = admin_request_payload(row, vote_count=vote_count)
    payload["deleted"] = True
    return payload
