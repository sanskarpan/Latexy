"""Counsel-only legal cases, scoped holds and single-use case exports (#2142).

Security model
--------------
* Every route requires ``require_legal_actor``: a Better Auth session belonging
  to a verified account with stored role ``legal``. There is no ADMIN_EMAIL or
  legacy-JWT fallback.
* Holds are scoped to ``user``, ``resume`` or ``payment`` and always carry the
  resolved subject-owner ``user_id`` so deletion/cleanup guards can block the
  whole owner. Cases are immutable; holds may only transition active->released.
* Case exports need a dedicated ``LEGAL_EXPORT_SIGNING_KEY`` (no fallback).
  Tokens are HMAC-signed, actor/export/case/expiry bound and stored only as
  SHA-256 hashes. Bundles are built on demand, never persisted, single-use and
  audited. Raw token/bundle bytes never enter logs or database columns.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Mapping

from fastapi import HTTPException, Request, status
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ..core.config import settings
from ..core.logging import get_logger
from ..database.models import (
    GdprLegalHold,
    LegalCase,
    LegalCaseExport,
    Payment,
    Resume,
    User,
)
from .admin_audit_service import AdminActor, record_admin_audit
from .admin_user_service import mask_email

logger = get_logger(__name__)

SCOPE_TYPES = ("user", "resume", "payment")
MAX_EXPORT_SCOPES = 25
MAX_EXPORT_ROWS = 1000
MAX_RECENT_USAGE_ROWS = 200
MAX_CUSTODY_ROWS = 500
TOKEN_HEADER = "X-Legal-Export-Token"
LEGACY_CASE_NUMBER = "LEGACY-GDPR-LEGAL-HOLDS"

LEGAL_CASE_TARGET = "legal_case"
LEGAL_HOLD_TARGET = "legal_hold"
LEGAL_EXPORT_TARGET = "legal_case_export"


class ExportBuildError(Exception):
    def __init__(self, code: str, message: str, *, status_code: int = 409):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _as_aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def _minutes(value: int) -> timedelta:
    return timedelta(minutes=value)


def _http(status_code: int, code: str, message: str, **extra: Any) -> HTTPException:
    detail: dict[str, Any] = {"code": code, "message": message}
    detail.update(extra)
    return HTTPException(status_code=status_code, detail=detail)


# --------------------------------------------------------------------------- #
#  Shared helpers used by deletion/cleanup/retention call sites                #
# --------------------------------------------------------------------------- #


def active_held_users_subquery():
    """Select the distinct owner user ids with at least one active legal hold."""
    return (
        select(GdprLegalHold.user_id)
        .where(GdprLegalHold.active.is_(True))
        .distinct()
    )


async def is_user_held(db: AsyncSession, user_id: str | uuid.UUID | None) -> bool:
    if not user_id:
        return False
    result = await db.execute(
        select(GdprLegalHold.id)
        .where(
            GdprLegalHold.user_id == str(user_id),
            GdprLegalHold.active.is_(True),
        )
        .limit(1)
    )
    return result.scalar_one_or_none() is not None


async def assert_user_not_held(db: AsyncSession, user_id: str | uuid.UUID | None) -> None:
    """Raise HTTP 409 ``legal_hold`` when the owner has any active legal hold."""
    if await is_user_held(db, user_id):
        raise _http(
            status.HTTP_409_CONFLICT,
            "legal_hold",
            "This account is under a legal hold; this action is blocked.",
        )


async def held_scopes(
    db: AsyncSession,
    *,
    case_id: str | None = None,
    user_id: str | None = None,
    active_only: bool = True,
) -> List[GdprLegalHold]:
    """Return hold rows for a case and/or subject owner (active by default)."""
    stmt = select(GdprLegalHold)
    if case_id is not None:
        stmt = stmt.where(GdprLegalHold.case_id == str(case_id))
    if user_id is not None:
        stmt = stmt.where(GdprLegalHold.user_id == str(user_id))
    if active_only:
        stmt = stmt.where(GdprLegalHold.active.is_(True))
    rows = (
        await db.execute(
            stmt.order_by(GdprLegalHold.placed_at.asc(), GdprLegalHold.id.asc())
        )
    ).scalars().all()
    return list(rows)


# --------------------------------------------------------------------------- #
#  Payloads                                                                    #
# --------------------------------------------------------------------------- #


def case_payload(row: LegalCase) -> Dict[str, Any]:
    return {
        "id": str(row.id),
        "case_number": row.case_number,
        "title": row.title,
        "description": row.description,
        "created_by": row.created_by,
        "created_by_email": row.created_by_email,
        "created_at": _iso(row.created_at),
        "immutable": True,
    }


def hold_payload(
    row: GdprLegalHold,
    *,
    user_email: str | None = None,
) -> Dict[str, Any]:
    return {
        "id": str(row.id),
        "case_id": str(row.case_id),
        "user_id": str(row.user_id),
        "user_email_masked": mask_email(user_email),
        "scope_type": row.scope_type,
        "scope_id": str(row.scope_id),
        "active": bool(row.active),
        "reason": row.reason,
        "placed_by": row.placed_by,
        "placed_email": row.placed_email,
        "placed_at": _iso(row.placed_at),
        "released_by": row.released_by,
        "released_email": row.released_email,
        "released_at": _iso(row.released_at),
        "release_reason": row.release_reason,
    }


def export_payload(row: LegalCaseExport, *, now: datetime | None = None) -> Dict[str, Any]:
    current = now or _now()
    effective_status = row.status
    expires_at = _as_aware(row.expires_at)
    if row.status == "ready" and expires_at is not None and expires_at <= current:
        effective_status = "expired"
    return {
        "id": str(row.id),
        "case_id": str(row.case_id),
        "status": effective_status,
        "stored_status": row.status,
        "reason": row.reason,
        "created_by": row.created_by,
        "created_by_email": row.created_by_email,
        "created_at": _iso(row.created_at),
        "expires_at": _iso(row.expires_at),
        "expired": effective_status == "expired",
        "downloaded_at": _iso(row.downloaded_at),
        "downloaded_by": row.downloaded_by,
        "downloaded_email": row.downloaded_email,
        "revoked_at": _iso(row.revoked_at),
        "revoked_by": row.revoked_by,
        "revoked_email": row.revoked_email,
        "revoke_reason": row.revoke_reason,
        "payload_sha256": row.payload_sha256,
        "bundle_sha256": row.bundle_sha256,
        "size_bytes": row.size_bytes,
        "scope_snapshot": row.scope_snapshot or [],
        "row_counts": row.row_counts or {},
        "failure_code": row.failure_code,
        "single_use": True,
    }


# --------------------------------------------------------------------------- #
#  Scope resolution                                                            #
# --------------------------------------------------------------------------- #


async def _resolve_scope_owner(
    db: AsyncSession,
    *,
    scope_type: str,
    scope_id: str,
) -> tuple[str, str, User, Any]:
    normalized = (scope_type or "").strip().lower()
    if normalized not in SCOPE_TYPES:
        raise _http(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "invalid_scope_type",
            "scope_type must be user, resume or payment",
        )
    try:
        normalized_id = str(uuid.UUID(str(scope_id)))
    except (TypeError, ValueError, AttributeError):
        raise _http(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "invalid_scope_id",
            "scope_id must be a UUID",
        ) from None

    entity: Any
    if normalized == "user":
        entity = await db.get(User, normalized_id)
        if entity is None:
            raise _http(status.HTTP_404_NOT_FOUND, "scope_not_found", "Scope not found")
        owner = entity
    elif normalized == "resume":
        entity = await db.get(Resume, normalized_id)
        if entity is None:
            raise _http(status.HTTP_404_NOT_FOUND, "scope_not_found", "Scope not found")
        owner = await db.get(User, str(entity.user_id))
    else:
        entity = await db.get(Payment, normalized_id)
        if entity is None:
            raise _http(status.HTTP_404_NOT_FOUND, "scope_not_found", "Scope not found")
        owner = await db.get(User, str(entity.user_id))
    if owner is None:
        raise _http(status.HTTP_404_NOT_FOUND, "scope_owner_not_found", "Scope owner not found")
    if not owner.email or owner.email.endswith("@privacy.invalid"):
        raise _http(
            status.HTTP_409_CONFLICT,
            "account_anonymized",
            "Scope owner account is anonymized and cannot be placed on hold",
        )
    return normalized, normalized_id, owner, entity


# --------------------------------------------------------------------------- #
#  Cases                                                                       #
# --------------------------------------------------------------------------- #


async def create_case(
    db: AsyncSession,
    *,
    case_number: str,
    title: str,
    description: str | None,
    actor: AdminActor,
    request: Request | None = None,
) -> Dict[str, Any]:
    cleaned_number = (case_number or "").strip()
    cleaned_title = (title or "").strip()
    cleaned_description = (description or "").strip() or None
    if not 1 <= len(cleaned_number) <= 64:
        raise _http(422, "invalid_case_number", "case_number must be 1-64 characters")
    if not 1 <= len(cleaned_title) <= 200:
        raise _http(422, "invalid_case_title", "title must be 1-200 characters")
    if cleaned_description is not None and len(cleaned_description) > 4000:
        raise _http(422, "invalid_case_description", "description must be at most 4000 characters")
    existing = await db.scalar(
        select(LegalCase.id).where(LegalCase.case_number == cleaned_number)
    )
    if existing is not None:
        raise _http(409, "case_exists", "A legal case with this case_number already exists")
    row = LegalCase(
        id=str(uuid.uuid4()),
        case_number=cleaned_number,
        title=cleaned_title,
        description=cleaned_description,
        created_by=str(actor.user_id)[:36],
        created_by_email=actor.email,
    )
    try:
        async with db.begin_nested():
            db.add(row)
            await db.flush()
    except IntegrityError:
        raise _http(409, "case_exists", "A legal case with this case_number already exists") from None
    await record_admin_audit(
        db,
        actor=actor,
        action="legal.case.created",
        target_type=LEGAL_CASE_TARGET,
        target_id=str(row.id),
        reason=f"Created legal case {cleaned_number}",
        after={
            "case_number": cleaned_number,
            "title": cleaned_title,
            "created_by": str(actor.user_id)[:36],
        },
        metadata={
            "legal_case_id": str(row.id),
            "case_number": cleaned_number,
        },
        request=request,
    )
    await db.commit()
    await db.refresh(row)
    logger.info(
        "Legal case created case_id=%s actor=%s",
        str(row.id),
        str(actor.user_id)[:36],
    )
    return case_payload(row)


async def list_cases(
    db: AsyncSession,
    *,
    actor: AdminActor,
    request: Request | None = None,
    limit: int = 50,
    offset: int = 0,
) -> Dict[str, Any]:
    bounded = max(1, min(int(limit), 200))
    bounded_offset = max(0, int(offset))
    from sqlalchemy import func

    total = int(
        (await db.execute(select(func.count()).select_from(LegalCase))).scalar_one() or 0
    )
    rows = (
        await db.execute(
            select(LegalCase)
            .order_by(LegalCase.created_at.desc(), LegalCase.id.desc())
            .offset(bounded_offset)
            .limit(bounded)
        )
    ).scalars().all()
    await record_admin_audit(
        db,
        actor=actor,
        action="legal.cases.listed",
        target_type=LEGAL_CASE_TARGET,
        target_id=None,
        reason="Listed legal cases",
        metadata={"limit": bounded, "offset": bounded_offset, "returned": len(rows)},
        request=request,
        commit=True,
    )
    return {
        "items": [case_payload(row) for row in rows],
        "total": total,
        "limit": bounded,
        "offset": bounded_offset,
    }


async def get_case(
    db: AsyncSession,
    *,
    case_id: str,
    actor: AdminActor,
    request: Request | None = None,
) -> Dict[str, Any]:
    case = await db.get(LegalCase, str(case_id))
    if case is None:
        raise _http(404, "case_not_found", "Legal case not found")
    holds = (
        await db.execute(
            select(GdprLegalHold)
            .where(GdprLegalHold.case_id == str(case.id))
            .order_by(GdprLegalHold.placed_at.asc(), GdprLegalHold.id.asc())
        )
    ).scalars().all()
    owner_ids = {str(hold.user_id) for hold in holds}
    owners = (
        {
            str(user.id): user.email
            for user in (
                await db.execute(select(User).where(User.id.in_(owner_ids)))
            ).scalars().all()
        }
        if owner_ids
        else {}
    )
    exports = (
        await db.execute(
            select(LegalCaseExport)
            .where(LegalCaseExport.case_id == str(case.id))
            .order_by(LegalCaseExport.created_at.desc(), LegalCaseExport.id.desc())
            .limit(200)
        )
    ).scalars().all()
    now = _now()
    payload = case_payload(case)
    payload.update(
        {
            "holds": [
                hold_payload(hold, user_email=owners.get(str(hold.user_id)))
                for hold in holds
            ],
            "active_holds": [
                hold_payload(hold, user_email=owners.get(str(hold.user_id)))
                for hold in holds
                if hold.active
            ],
            "exports": [export_payload(row, now=now) for row in exports],
        }
    )
    await record_admin_audit(
        db,
        actor=actor,
        action="legal.case.viewed",
        target_type=LEGAL_CASE_TARGET,
        target_id=str(case.id),
        reason="Viewed legal case",
        metadata={"legal_case_id": str(case.id)},
        request=request,
        commit=True,
    )
    return payload


# --------------------------------------------------------------------------- #
#  Holds                                                                       #
# --------------------------------------------------------------------------- #


async def place_hold(
    db: AsyncSession,
    *,
    case_id: str,
    scope_type: str,
    scope_id: str,
    reason: str,
    actor: AdminActor,
    request: Request | None = None,
) -> Dict[str, Any]:
    case = await db.get(LegalCase, str(case_id))
    if case is None:
        raise _http(404, "case_not_found", "Legal case not found")
    resolved_type, resolved_id, owner, _entity = await _resolve_scope_owner(
        db, scope_type=scope_type, scope_id=scope_id
    )
    cleaned_reason = (reason or "").strip()
    if not 5 <= len(cleaned_reason) <= 2000:
        raise _http(422, "invalid_hold_reason", "reason must be 5-2000 characters")
    existing = await db.scalar(
        select(GdprLegalHold.id).where(
            GdprLegalHold.case_id == str(case.id),
            GdprLegalHold.scope_type == resolved_type,
            GdprLegalHold.scope_id == resolved_id,
            GdprLegalHold.active.is_(True),
        )
    )
    if existing is not None:
        raise _http(
            409,
            "hold_exists",
            "An active legal hold already exists for this case and scope",
        )
    row = GdprLegalHold(
        id=str(uuid.uuid4()),
        case_id=str(case.id),
        user_id=str(owner.id),
        scope_type=resolved_type,
        scope_id=resolved_id,
        active=True,
        reason=cleaned_reason,
        placed_by=str(actor.user_id)[:36],
        placed_email=actor.email,
    )
    try:
        async with db.begin_nested():
            db.add(row)
            await db.flush()
    except IntegrityError:
        raise _http(
            409,
            "hold_exists",
            "An active legal hold already exists for this case and scope",
        ) from None
    await record_admin_audit(
        db,
        actor=actor,
        action="legal.hold.placed",
        target_type=LEGAL_HOLD_TARGET,
        target_id=str(row.id),
        reason=cleaned_reason,
        after={
            "active": True,
            "case_id": str(case.id),
            "user_id": str(owner.id),
            "scope_type": resolved_type,
            "scope_id": resolved_id,
        },
        metadata={
            "legal_case_id": str(case.id),
            "legal_hold_id": str(row.id),
            "target_user_id": str(owner.id),
            "scope_type": resolved_type,
            "scope_id": resolved_id,
        },
        request=request,
    )
    await db.commit()
    await db.refresh(row)
    logger.warning(
        "Legal hold placed hold_id=%s case_id=%s scope=%s:%s actor=%s",
        str(row.id),
        str(case.id),
        resolved_type,
        resolved_id,
        str(actor.user_id)[:36],
    )
    return hold_payload(row, user_email=owner.email)


async def release_hold(
    db: AsyncSession,
    *,
    hold_id: str,
    reason: str,
    actor: AdminActor,
    request: Request | None = None,
) -> Dict[str, Any]:
    row = (
        await db.execute(
            select(GdprLegalHold)
            .where(
                GdprLegalHold.id == str(hold_id),
                GdprLegalHold.active.is_(True),
            )
            .with_for_update()
        )
    ).scalar_one_or_none()
    if row is None:
        raise _http(404, "hold_not_found", "Active legal hold not found")
    cleaned_reason = (reason or "").strip()
    if not 5 <= len(cleaned_reason) <= 2000:
        raise _http(422, "invalid_release_reason", "reason must be 5-2000 characters")
    row.active = False
    row.released_by = str(actor.user_id)[:36]
    row.released_email = actor.email
    row.released_at = _now()
    row.release_reason = cleaned_reason
    await record_admin_audit(
        db,
        actor=actor,
        action="legal.hold.released",
        target_type=LEGAL_HOLD_TARGET,
        target_id=str(row.id),
        reason=cleaned_reason,
        before={"active": True},
        after={"active": False, "released_by": str(actor.user_id)[:36]},
        metadata={
            "legal_case_id": str(row.case_id),
            "legal_hold_id": str(row.id),
            "target_user_id": str(row.user_id),
            "scope_type": row.scope_type,
            "scope_id": str(row.scope_id),
        },
        request=request,
    )
    await db.commit()
    await db.refresh(row)
    owner = await db.get(User, str(row.user_id))
    logger.info(
        "Legal hold released hold_id=%s case_id=%s actor=%s",
        str(row.id),
        str(row.case_id),
        str(actor.user_id)[:36],
    )
    return hold_payload(row, user_email=owner.email if owner else None)


# --------------------------------------------------------------------------- #
#  Export tokens & signing                                                     #
# --------------------------------------------------------------------------- #


def _signing_key() -> bytes:
    configured = (getattr(settings, "LEGAL_EXPORT_SIGNING_KEY", "") or "").strip()
    if not configured:
        raise _http(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "legal_export_signing_unavailable",
            "Legal export signing is not configured",
        )
    return configured.encode("utf-8")


def _b64url_encode(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).decode("ascii").rstrip("=")


def _b64url_decode(value: str) -> bytes:
    padded = value + "=" * (-len(value) % 4)
    return base64.urlsafe_b64decode(padded.encode("ascii"))


def _json_default(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, (bytes, bytearray, memoryview)):
        return None
    return str(value)


def _canonical_bytes(data: Mapping[str, Any]) -> bytes:
    return json.dumps(
        data,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        default=_json_default,
    ).encode("utf-8")


def issue_export_token(
    *,
    export_id: str,
    case_id: str,
    actor_user_id: str,
    expires_at: datetime,
) -> str:
    """Create an HMAC token over version/export/case/actor/expiry/nonce."""
    payload = {
        "v": 1,
        "eid": str(export_id),
        "cid": str(case_id),
        "uid": str(actor_user_id),
        "exp": int(expires_at.timestamp()),
        "nonce": uuid.uuid4().hex,
    }
    body = _b64url_encode(_canonical_bytes(payload))
    signature = hmac.new(
        _signing_key(),
        b"latexy.legal.export.token.v1\0" + body.encode("ascii"),
        hashlib.sha256,
    ).digest()
    return f"{body}.{_b64url_encode(signature)}"


def validate_export_token(
    token: str,
    *,
    export_id: str,
    case_id: str,
    actor_user_id: str,
    now: datetime | None = None,
) -> Dict[str, Any]:
    if not token or token.count(".") != 1:
        raise _http(403, "invalid_export_token", "Invalid export token")
    body, signature = token.split(".", 1)
    try:
        expected = hmac.new(
            _signing_key(),
            b"latexy.legal.export.token.v1\0" + body.encode("ascii"),
            hashlib.sha256,
        ).digest()
        provided = _b64url_decode(signature)
        payload = json.loads(_b64url_decode(body).decode("utf-8"))
        expires_at = datetime.fromtimestamp(int(payload["exp"]), tz=timezone.utc)
    except HTTPException:
        raise
    except (
        ValueError,
        TypeError,
        KeyError,
        UnicodeError,
        json.JSONDecodeError,
        binascii.Error,
        hmac.HMACError,
    ):
        raise _http(403, "invalid_export_token", "Invalid export token") from None
    if not hmac.compare_digest(expected, provided):
        raise _http(403, "invalid_export_token", "Invalid export token")
    if payload.get("v") != 1:
        raise _http(403, "invalid_export_token", "Invalid export token")
    if (
        str(payload.get("eid")) != str(export_id)
        or str(payload.get("cid")) != str(case_id)
        or str(payload.get("uid")) != str(actor_user_id)
    ):
        raise _http(
            403,
            "invalid_export_token",
            "Export token does not match this export or actor",
        )
    if expires_at <= (now or _now()):
        raise _http(410, "export_expired", "This legal export has expired")
    return payload


def hash_export_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


# --------------------------------------------------------------------------- #
#  Exports                                                                     #
# --------------------------------------------------------------------------- #


async def create_export(
    db: AsyncSession,
    *,
    case_id: str,
    reason: str,
    actor: AdminActor,
    request: Request | None = None,
) -> Dict[str, Any]:
    _signing_key()  # fail 503 before creating any row when unconfigured
    case = await db.get(LegalCase, str(case_id))
    if case is None:
        raise _http(404, "case_not_found", "Legal case not found")
    active = await held_scopes(db, case_id=str(case.id), active_only=True)
    if not active:
        raise _http(
            409,
            "no_active_holds",
            "A case export requires at least one active legal hold",
        )
    if len(active) > MAX_EXPORT_SCOPES:
        raise _http(
            409,
            "too_many_scopes",
            f"A case export can include at most {MAX_EXPORT_SCOPES} held scopes",
        )
    cleaned_reason = (reason or "").strip()
    if not 5 <= len(cleaned_reason) <= 2000:
        raise _http(422, "invalid_export_reason", "reason must be 5-2000 characters")
    snapshot = [
        {
            "hold_id": str(hold.id),
            "scope_type": hold.scope_type,
            "scope_id": str(hold.scope_id),
            "user_id": str(hold.user_id),
            "placed_at": _iso(hold.placed_at),
        }
        for hold in active
    ]
    now = _now()
    ttl = int(settings.LEGAL_EXPORT_TTL_MINUTES)
    expires_at = now + _minutes(ttl)
    row = LegalCaseExport(
        id=str(uuid.uuid4()),
        case_id=str(case.id),
        status="ready",
        reason=cleaned_reason,
        created_by=str(actor.user_id)[:36],
        created_by_email=actor.email,
        created_at=now,
        expires_at=expires_at,
        scope_snapshot=snapshot,
        row_counts={},
    )
    db.add(row)
    await db.flush()
    token = issue_export_token(
        export_id=str(row.id),
        case_id=str(case.id),
        actor_user_id=str(actor.user_id),
        expires_at=expires_at,
    )
    row.token_hash = hash_export_token(token)
    await record_admin_audit(
        db,
        actor=actor,
        action="legal.export.created",
        target_type=LEGAL_EXPORT_TARGET,
        target_id=str(row.id),
        reason=cleaned_reason,
        after={
            "case_id": str(case.id),
            "status": "ready",
            "expires_at": _iso(expires_at),
            "scope_count": len(snapshot),
        },
        metadata={
            "legal_case_id": str(case.id),
            "legal_export_id": str(row.id),
            "scope_count": len(snapshot),
            "ttl_minutes": ttl,
        },
        request=request,
    )
    await db.commit()
    await db.refresh(row)
    logger.info(
        "Legal case export created export_id=%s case_id=%s scopes=%s actor=%s",
        str(row.id),
        str(case.id),
        len(snapshot),
        str(actor.user_id)[:36],
    )
    return {
        "export": export_payload(row, now=now),
        "download_token": token,
        "download_token_header": TOKEN_HEADER,
        "download_path": f"/legal/case-exports/{row.id}/download",
        "expires_at": _iso(expires_at),
    }


async def revoke_export(
    db: AsyncSession,
    *,
    export_id: str,
    reason: str,
    actor: AdminActor,
    request: Request | None = None,
) -> Dict[str, Any]:
    row = (
        await db.execute(
            select(LegalCaseExport)
            .where(LegalCaseExport.id == str(export_id))
            .with_for_update()
        )
    ).scalar_one_or_none()
    if row is None:
        raise _http(404, "export_not_found", "Legal case export not found")
    now = _now()
    if row.status == "revoked":
        raise _http(409, "already_revoked", "This export has already been revoked")
    if row.status == "expired" or (
        row.status == "ready"
        and _as_aware(row.expires_at) is not None
        and _as_aware(row.expires_at) <= now
    ):
        if row.status == "ready":
            row.status = "expired"
            row.token_hash = None
            await record_admin_audit(
                db,
                actor=actor,
                action="legal.export.expired",
                target_type=LEGAL_EXPORT_TARGET,
                target_id=str(row.id),
                reason="Export expired before revocation",
                before={"status": "ready"},
                after={"status": "expired"},
                metadata={
                    "legal_case_id": str(row.case_id),
                    "legal_export_id": str(row.id),
                },
                request=request,
            )
            await db.commit()
        raise _http(410, "export_expired", "This legal export has expired")
    if row.status != "ready":
        raise _http(409, "export_not_revocable", "This export can no longer be revoked")
    cleaned_reason = (reason or "").strip()
    if not 5 <= len(cleaned_reason) <= 2000:
        raise _http(422, "invalid_revoke_reason", "reason must be 5-2000 characters")
    row.status = "revoked"
    row.revoked_at = now
    row.revoked_by = str(actor.user_id)[:36]
    row.revoked_email = actor.email
    row.revoke_reason = cleaned_reason
    row.token_hash = None
    await record_admin_audit(
        db,
        actor=actor,
        action="legal.export.revoked",
        target_type=LEGAL_EXPORT_TARGET,
        target_id=str(row.id),
        reason=cleaned_reason,
        before={"status": "ready"},
        after={"status": "revoked", "revoked_by": str(actor.user_id)[:36]},
        metadata={
            "legal_case_id": str(row.case_id),
            "legal_export_id": str(row.id),
        },
        request=request,
    )
    await db.commit()
    await db.refresh(row)
    return export_payload(row)


async def _fetch_export_rows(
    db: AsyncSession,
    sql: str,
    params: Mapping[str, Any],
    *,
    collection: str,
    cap: int | None = None,
) -> List[Dict[str, Any]]:
    effective_cap = MAX_EXPORT_ROWS if cap is None else int(cap)
    rows = await _fetch_rows(db, sql, {**params, "limit": effective_cap + 1})
    if len(rows) > effective_cap:
        raise ExportBuildError(
            "row_cap_exceeded",
            f"Export row cap exceeded for {collection}",
        )
    return rows


async def _fetch_rows(
    db: AsyncSession,
    sql: str,
    params: Mapping[str, Any] | None = None,
) -> List[Dict[str, Any]]:
    result = await db.execute(text(sql), dict(params or {}))
    return [dict(row) for row in result.mappings()]


def _scrub(value: Any) -> Any:
    from .gdpr_service import _scrub_sensitive

    return _scrub_sensitive(value)


async def _build_scope_data(
    db: AsyncSession,
    *,
    export_id: str,
    scope: Mapping[str, Any],
) -> tuple[Dict[str, Any], Dict[str, int]]:
    scope_type = str(scope.get("scope_type") or "")
    scope_id = str(scope.get("scope_id") or "")
    owner_id = str(scope.get("user_id") or "")
    owner = await db.get(User, owner_id) if owner_id else None
    if owner is None:
        raise ExportBuildError("scope_owner_missing", "Held scope owner no longer exists")
    counts: Dict[str, int] = {}
    if scope_type == "user":
        from . import gdpr_service

        try:
            data = await gdpr_service.build_subject_export_data(
                db,
                owner,
                reference_id=f"legal:{export_id}:{scope_id}",
                strict_caps=True,
            )
        except gdpr_service.ExportRowCapExceeded as exc:
            raise ExportBuildError(
                "row_cap_exceeded",
                f"Export row cap exceeded for {exc.collection}",
            ) from None
        for key in (
            "resumes",
            "resume_files",
            "cover_letters",
            "job_applications",
            "payments",
            "subscriptions",
            "identity_verifications",
            "application_outcome_events",
            "application_candidate_signals",
            "surface_usage",
            "product_feedback",
            "feature_requests",
            "feature_request_votes",
        ):
            value = data.get(key)
            if isinstance(value, list):
                counts[key] = len(value)
        if isinstance(data.get("usage"), Mapping):
            usage = data["usage"]
            if isinstance(usage.get("recent"), list):
                counts["usage_recent"] = len(usage["recent"])
            if isinstance(usage.get("summary"), list):
                counts["usage_summary"] = len(usage["summary"])
        credentials = data.get("credentials") if isinstance(data.get("credentials"), Mapping) else {}
        if isinstance(credentials.get("byok_keys"), list):
            counts["byok_keys"] = len(credentials["byok_keys"])
        if isinstance(credentials.get("developer_keys"), list):
            counts["developer_keys"] = len(credentials["developer_keys"])
        # ``build_subject_export_data`` already scrubs sensitive metadata and
        # omits secret columns; keep structural keys such as ``credentials``.
        return data, counts

    if scope_type == "resume":
        resume_rows = await _fetch_export_rows(
            db,
            """
            SELECT id, user_id, title, is_template, tags, created_at, updated_at,
                   parent_resume_id, metadata, document_type, structured_content,
                   structured_version, selected_template_id, content_source,
                   builder_status, portfolio_visible, variant_visibility,
                   content_revision, archived_at, github_sync_enabled,
                   github_repo_name, github_last_sync_at, dropbox_sync_enabled,
                   dropbox_folder_path, dropbox_last_sync_at, latex_content
            FROM resumes
            WHERE id = CAST(:sid AS uuid) AND user_id = CAST(:uid AS uuid)
            LIMIT :limit
            """,
            {"sid": scope_id, "uid": owner_id},
            collection="resume",
        )
        for item in resume_rows:
            for key in ("metadata", "structured_content"):
                item[key] = _scrub(item.get(key))
        counts["resumes"] = len(resume_rows)
        cover_letters = await _fetch_export_rows(
            db,
            """
            SELECT id, resume_id, company_name, role_title, tone, length_preference,
                   latex_content, created_at, updated_at
            FROM cover_letters
            WHERE resume_id = CAST(:sid AS uuid) AND user_id = CAST(:uid AS uuid)
            ORDER BY created_at
            LIMIT :limit
            """,
            {"sid": scope_id, "uid": owner_id},
            collection="cover_letters",
        )
        counts["cover_letters"] = len(cover_letters)
        resume_files = await _fetch_export_rows(
            db,
            """
            SELECT id, resume_id, filename, source_sha256, size_bytes,
                   extraction_status, adaptation_sha256, expires_at, created_at
            FROM resume_pdf_imports
            WHERE resume_id = CAST(:sid AS uuid) AND user_id = CAST(:uid AS uuid)
            ORDER BY created_at
            LIMIT :limit
            """,
            {"sid": scope_id, "uid": owner_id},
            collection="resume_pdf_imports",
        )
        for item in resume_files:
            item["content_included"] = False
            item["policy_note"] = (
                "Original binary PDF is excluded from the JSON bundle; only "
                "metadata and checksum are exported."
            )
        counts["resume_pdf_imports"] = len(resume_files)
        return _scrub(
            {
                "resumes": resume_rows,
                "cover_letters": cover_letters,
                "resume_pdf_imports": resume_files,
            }
        ), counts

    if scope_type == "payment":
        payments = await _fetch_export_rows(
            db,
            """
            SELECT id, user_id, subscription_id, provider, provider_payment_id,
                   amount, currency, status, payment_method, billing_country,
                   provider_event_at, created_at
            FROM payments
            WHERE id = CAST(:sid AS uuid) AND user_id = CAST(:uid AS uuid)
            LIMIT :limit
            """,
            {"sid": scope_id, "uid": owner_id},
            collection="payment",
        )
        counts["payments"] = len(payments)
        subscriptions = []
        if payments and payments[0].get("subscription_id"):
            subscriptions = await _fetch_export_rows(
                db,
                """
                SELECT id, provider, plan_id, status, current_period_start,
                       current_period_end, cancelled_at, created_at, updated_at
                FROM subscriptions
                WHERE id = CAST(:sub_id AS uuid) AND user_id = CAST(:uid AS uuid)
                LIMIT :limit
                """,
                {"sub_id": str(payments[0]["subscription_id"]), "uid": owner_id},
                collection="subscriptions",
            )
        counts["subscriptions"] = len(subscriptions)
        refunds = await _fetch_export_rows(
            db,
            """
            SELECT id, payment_id, provider, provider_refund_id, amount, currency,
                   status, reason, created_at
            FROM payment_refunds
            WHERE payment_id = CAST(:sid AS uuid)
            ORDER BY created_at
            LIMIT :limit
            """,
            {"sid": scope_id},
            collection="payment_refunds",
        )
        counts["payment_refunds"] = len(refunds)
        refund_requests = await _fetch_export_rows(
            db,
            """
            SELECT id, payment_id, status, amount, currency, request_kind, reason,
                   decision_note, requested_at, decided_at, executed_at
            FROM admin_refund_requests
            WHERE payment_id = CAST(:sid AS uuid)
            ORDER BY requested_at
            LIMIT :limit
            """,
            {"sid": scope_id},
            collection="admin_refund_requests",
        )
        counts["admin_refund_requests"] = len(refund_requests)
        return _scrub(
            {
                "payments": payments,
                "subscriptions": subscriptions,
                "payment_refunds": refunds,
                "admin_refund_requests": refund_requests,
            }
        ), counts

    raise ExportBuildError("invalid_scope_snapshot", "Export scope snapshot is invalid")


async def _chain_of_custody(
    db: AsyncSession,
    *,
    case_id: str,
    export_id: str,
    generated_at: datetime,
) -> List[Dict[str, Any]]:
    rows = await _fetch_rows(
        db,
        """
        SELECT action, target_type, target_id, reason, actor_user_id,
               actor_email, created_at
        FROM admin_audit_log
        WHERE action LIKE 'legal.%'
          AND (
            target_id = :case_id
            OR target_id = :export_id
            OR event_metadata->>'legal_case_id' = :case_id
            OR target_id IN (
                SELECT id::text FROM gdpr_legal_holds WHERE case_id = CAST(:case_id AS uuid)
            )
            OR target_id IN (
                SELECT id::text FROM legal_case_exports WHERE case_id = CAST(:case_id AS uuid)
            )
          )
        ORDER BY created_at DESC, id DESC
        LIMIT :limit
        """,
        {
            "case_id": str(case_id),
            "export_id": str(export_id),
            "limit": MAX_CUSTODY_ROWS + 1,
        },
    )
    if len(rows) > MAX_CUSTODY_ROWS:
        raise ExportBuildError(
            "row_cap_exceeded",
            f"Case chain of custody exceeds {MAX_CUSTODY_ROWS} entries",
        )
    rows.reverse()
    chain = [
        {
            "action": row["action"],
            "target_type": row["target_type"],
            "target_id": row["target_id"],
            "reason": row["reason"],
            "actor_user_id": row["actor_user_id"],
            "actor_email": row["actor_email"],
            "recorded_at": _iso(_as_aware(row["created_at"])),
        }
        for row in rows
    ]
    chain.append(
        {
            "action": "legal.export.bundle_generated",
            "target_type": LEGAL_EXPORT_TARGET,
            "target_id": str(export_id),
            "reason": "Bundle assembled on demand for single-use download",
            "actor_user_id": None,
            "actor_email": None,
            "recorded_at": _iso(generated_at),
        }
    )
    return chain


async def _build_case_export_bundle(
    db: AsyncSession,
    *,
    row: LegalCaseExport,
    case: LegalCase,
    actor: AdminActor,
    now: datetime,
) -> tuple[Dict[str, Any], Dict[str, int]]:
    snapshots = list(row.scope_snapshot or [])
    if len(snapshots) > MAX_EXPORT_SCOPES:
        raise ExportBuildError(
            "too_many_scopes",
            f"A case export can include at most {MAX_EXPORT_SCOPES} held scopes",
        )
    subject_data: List[Dict[str, Any]] = []
    row_counts: Dict[str, Any] = {}
    for scope in snapshots:
        scope_type = str(scope.get("scope_type") or "")
        scope_id = str(scope.get("scope_id") or "")
        data, counts = await _build_scope_data(
            db, export_id=str(row.id), scope=scope
        )
        row_counts[f"{scope_type}:{scope_id}"] = counts
        subject_data.append(
            {
                "hold_id": str(scope.get("hold_id") or ""),
                "scope_type": scope_type,
                "scope_id": scope_id,
                "subject_user_id": str(scope.get("user_id") or ""),
                "data": data,
            }
        )
    holds = (
        await db.execute(
            select(GdprLegalHold)
            .where(GdprLegalHold.case_id == str(case.id))
            .order_by(GdprLegalHold.placed_at.asc(), GdprLegalHold.id.asc())
        )
    ).scalars().all()
    owners = {str(hold.user_id) for hold in holds}
    emails = (
        {
            str(user.id): user.email
            for user in (
                await db.execute(select(User).where(User.id.in_(owners)))
            ).scalars().all()
        }
        if owners
        else {}
    )
    payload = {
        "schema_version": 1,
        "export_id": str(row.id),
        "case_id": str(case.id),
        "case_number": case.case_number,
        "generated_at": now,
        "expires_at": row.expires_at,
        "scope_snapshot": snapshots,
        "row_counts": row_counts,
        "case": case_payload(case),
        "holds": [
            hold_payload(hold, user_email=emails.get(str(hold.user_id)))
            for hold in holds
        ],
        "chain_of_custody": await _chain_of_custody(
            db,
            case_id=str(case.id),
            export_id=str(row.id),
            generated_at=now,
        ),
        "subject_data": subject_data,
        "export_scope": {
            "included": [
                "case metadata and full hold history (active and released)",
                "chain_of_custody from append-only legal audit records",
                "scoped subject data for each held user/resume/payment",
            ],
            "excluded": [
                "passwords and password hashes",
                "sessions and session tokens",
                "OAuth access and refresh tokens",
                "BYOK encrypted keys and developer key hashes",
                "webhook secrets",
                "binary PDF content (metadata and checksum only)",
                "other users' data",
            ],
        },
    }
    return payload, row_counts


async def _mark_export_failed(
    db: AsyncSession,
    *,
    export_id: str,
    failure_code: str,
    message: str,
    actor: AdminActor,
    request: Request | None,
) -> None:
    row = (
        await db.execute(
            select(LegalCaseExport)
            .where(LegalCaseExport.id == str(export_id))
            .with_for_update()
        )
    ).scalar_one_or_none()
    if row is None:
        return
    row.status = "failed"
    row.failure_code = failure_code[:64]
    row.token_hash = None
    await record_admin_audit(
        db,
        actor=actor,
        action="legal.export.failed",
        target_type=LEGAL_EXPORT_TARGET,
        target_id=str(row.id),
        reason=message[:1000],
        before={"status": "ready"},
        after={"status": "failed", "failure_code": row.failure_code},
        metadata={
            "legal_case_id": str(row.case_id),
            "legal_export_id": str(row.id),
            "failure_code": row.failure_code,
        },
        request=request,
    )
    await db.commit()


async def download_export(
    db: AsyncSession,
    *,
    export_id: str,
    token: str,
    actor: AdminActor,
    request: Request | None = None,
) -> tuple[str, bytes, Dict[str, str]]:
    _signing_key()
    row = (
        await db.execute(
            select(LegalCaseExport)
            .where(LegalCaseExport.id == str(export_id))
            .with_for_update()
        )
    ).scalar_one_or_none()
    if row is None:
        raise _http(404, "export_not_found", "Legal case export not found")
    now = _now()
    expires_at = _as_aware(row.expires_at)
    if row.status == "revoked":
        raise _http(410, "export_revoked", "This legal export has been revoked")
    if row.status == "expired":
        raise _http(410, "export_expired", "This legal export has expired")
    if row.status == "failed":
        raise _http(
            409,
            "export_failed",
            "This legal export failed and cannot be downloaded",
        )
    if row.status == "downloaded":
        raise _http(
            410,
            "export_already_downloaded",
            "This legal export was already downloaded and cannot be reused",
        )
    if row.status != "ready":
        raise _http(409, "export_not_ready", "This legal export is not ready")
    if expires_at is None or expires_at <= now:
        row.status = "expired"
        row.token_hash = None
        await record_admin_audit(
            db,
            actor=actor,
            action="legal.export.expired",
            target_type=LEGAL_EXPORT_TARGET,
            target_id=str(row.id),
            reason="Export expired before download",
            before={"status": "ready"},
            after={"status": "expired"},
            metadata={
                "legal_case_id": str(row.case_id),
                "legal_export_id": str(row.id),
            },
            request=request,
        )
        await db.commit()
        raise _http(410, "export_expired", "This legal export has expired")

    if not token:
        raise _http(403, "invalid_export_token", "Invalid export token")
    if not row.token_hash or not hmac.compare_digest(
        row.token_hash, hash_export_token(token)
    ):
        raise _http(403, "invalid_export_token", "Invalid export token")
    validate_export_token(
        token,
        export_id=str(row.id),
        case_id=str(row.case_id),
        actor_user_id=str(actor.user_id),
        now=now,
    )
    if str(row.created_by) != str(actor.user_id):
        raise _http(
            403,
            "invalid_export_token",
            "Export token is not bound to this legal actor",
        )
    case = await db.get(LegalCase, str(row.case_id))
    if case is None:
        raise _http(404, "case_not_found", "Legal case not found")

    try:
        payload, row_counts = await _build_case_export_bundle(
            db, row=row, case=case, actor=actor, now=now
        )
    except ExportBuildError as exc:
        await _mark_export_failed(
            db,
            export_id=str(row.id),
            failure_code=exc.code,
            message=exc.message,
            actor=actor,
            request=request,
        )
        raise _http(exc.status_code, exc.code, exc.message) from None
    except Exception as exc:  # noqa: BLE001 - fail closed and audit the failure
        logger.error(
            "Legal export bundle failed export_id=%s error_type=%s",
            str(row.id),
            type(exc).__name__,
        )
        await db.rollback()
        await _mark_export_failed(
            db,
            export_id=str(export_id),
            failure_code="export_build_failed",
            message="Case export bundle could not be built",
            actor=actor,
            request=request,
        )
        raise _http(
            500,
            "export_build_failed",
            "Case export bundle could not be built",
        ) from None

    payload_canonical = _canonical_bytes(payload)
    payload_sha256 = hashlib.sha256(payload_canonical).hexdigest()
    payload_signature = hmac.new(
        _signing_key(),
        b"latexy.legal.export.payload.v1\0" + payload_canonical,
        hashlib.sha256,
    ).hexdigest()
    manifest = {
        "schema_version": 1,
        "export_id": str(row.id),
        "case_id": str(case.id),
        "case_number": case.case_number,
        "generated_at": now,
        "expires_at": expires_at,
        "scope_count": len(payload.get("scope_snapshot") or []),
        "row_counts": row_counts,
        "payload_sha256": payload_sha256,
        "payload_signature": payload_signature,
        "signature": payload_signature,
        "signature_algorithm": "HMAC-SHA256",
        "signed_payload": "payload canonical JSON (sorted keys, compact separators)",
    }
    envelope = {"manifest": manifest, "payload": payload}
    raw = _canonical_bytes(envelope)
    bundle_sha256 = hashlib.sha256(raw).hexdigest()

    row.status = "downloaded"
    row.downloaded_at = now
    row.downloaded_by = str(actor.user_id)[:36]
    row.downloaded_email = actor.email
    row.payload_sha256 = payload_sha256
    row.bundle_sha256 = bundle_sha256
    row.size_bytes = len(raw)
    row.row_counts = row_counts
    row.failure_code = None
    row.token_hash = None  # single-use: clear the hash on successful download
    await record_admin_audit(
        db,
        actor=actor,
        action="legal.export.downloaded",
        target_type=LEGAL_EXPORT_TARGET,
        target_id=str(row.id),
        reason=f"Downloaded export for case {case.case_number}",
        before={"status": "ready"},
        after={
            "status": "downloaded",
            "payload_sha256": payload_sha256,
            "bundle_sha256": bundle_sha256,
            "size_bytes": len(raw),
        },
        metadata={
            "legal_case_id": str(case.id),
            "legal_export_id": str(row.id),
            "payload_sha256": payload_sha256,
            "bundle_sha256": bundle_sha256,
            "size_bytes": len(raw),
        },
        request=request,
    )
    await db.commit()
    await db.refresh(row)
    safe_number = "".join(
        character if character.isalnum() or character in "-_." else "_"
        for character in case.case_number
    )[:64] or "case"
    filename = f"legal-case-{safe_number}-export-{row.id}.json"
    headers = {
        "X-Legal-Export-Payload-SHA256": payload_sha256,
        "X-Legal-Export-SHA256": bundle_sha256,
    }
    logger.info(
        "Legal case export downloaded export_id=%s case_id=%s size_bytes=%s actor=%s",
        str(row.id),
        str(case.id),
        len(raw),
        str(actor.user_id)[:36],
    )
    return filename, raw, headers
