"""Admin feature flag endpoints.

GET  /config/feature-flags       — public, no auth — {key: bool, ...}
GET  /admin/feature-flags        — admin only — full objects
PATCH /admin/feature-flags/{key} — admin only — {enabled: bool, reason: str}
"""

import re
import uuid as uuid_module
from datetime import datetime
from typing import Annotated, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, StringConstraints
from sqlalchemy import func, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from ..core.errors import error_body
from ..core.log_sanitize import sanitize_for_log
from ..core.logging import get_logger
from ..core.plan_capability_matrix import CapabilityBaselineDenied
from ..database.connection import get_db
from ..database.models import (
    AdminRefundRequest,
    Payment,
    PaymentRefund,
    Subscription,
    User,
)
from ..middleware.auth_middleware import (
    require_admin,
    require_admin_actor,
    require_admin_or_support,
)
from ..services.admin_approval_service import ApprovalError, execute_role_escalation
from ..services.admin_audit_service import AdminActor, record_admin_audit
from ..services.admin_user_service import mask_email, mask_name
from ..services.cohort_sync_service import cohort_sync_service
from ..services.entitlement_service import entitlement_service
from ..services.feature_flag_service import RUNTIME_FLAGS, feature_flag_service
from ..services.posthog_service import posthog_service

router = APIRouter()
logger = get_logger(__name__)

# RBAC roles assignable via the admin API.
_ASSIGNABLE_ROLES = frozenset({"user", "support", "admin", "legal"})

# Every flag/entitlement mutation records why it happened. Keep the bound in
# one place so flag, kill-switch, plan-cell and role-cell writes agree.
Reason = Annotated[str, StringConstraints(strip_whitespace=True, min_length=3, max_length=1000)]

# Flags that are safe to expose to unauthenticated clients. Everything else is
# admin-only, so unreleased/internal flag names are not disclosed publicly.
PUBLIC_FLAG_KEYS = frozenset({
    "trial_limits",
    "deep_analysis_trial",
    "compile_timeouts",
    "task_priority",
    "billing",
    "upgrade_ctas",
})


class FlagDetail(BaseModel):
    key: str
    enabled: bool
    label: str
    description: Optional[str]
    updated_at: Optional[datetime]


class FlagUpdateRequest(BaseModel):
    enabled: bool
    reason: Reason


# ------------------------------------------------------------------ #
#  Public — no auth                                                   #
# ------------------------------------------------------------------ #

@router.get("/config/feature-flags", response_model=Dict[str, bool])
async def get_public_feature_flags(db: AsyncSession = Depends(get_db)):
    """Return a flat {key: bool} map of client-facing feature flags. No auth required.

    Only flags in PUBLIC_FLAG_KEYS are exposed; internal/unreleased flags stay
    admin-only to avoid leaking their names and rollout state. A flag that a
    cohort gates is reported ``False`` here: this unauthenticated surface cannot
    prove membership, so cohort-mapped treatment is resolved only by the
    authenticated, consent-gated evaluation route.
    """
    flags = await feature_flag_service.get_all_flags(db)
    cohort_mapped = await cohort_sync_service.mapped_flag_keys(db)
    return {
        f.key: bool(f.enabled and f.key not in cohort_mapped)
        for f in flags
        if f.key in PUBLIC_FLAG_KEYS
    }


# ------------------------------------------------------------------ #
#  Admin — require_admin dependency                                   #
# ------------------------------------------------------------------ #

@router.get("/admin/feature-flags", response_model=list[FlagDetail])
async def get_admin_feature_flags(
    db: AsyncSession = Depends(get_db),
    _: str = Depends(require_admin),
):
    """Return runtime flag objects (operational + application-outcome gates). Product capabilities use entitlements. Admin only."""
    flags = await feature_flag_service.get_all_flags(db)
    return [
        FlagDetail(
            key=f.key,
            enabled=f.enabled,
            label=f.label,
            description=f.description,
            updated_at=f.updated_at,
        )
        for f in flags
        if f.key in RUNTIME_FLAGS
    ]


@router.patch("/admin/feature-flags/{key}", response_model=FlagDetail)
async def update_feature_flag(
    key: str,
    body: FlagUpdateRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    actor: AdminActor = Depends(require_admin_actor),
):
    """Toggle a runtime flag (operational or application-outcome). Product capabilities use the entitlements API."""
    if key not in RUNTIME_FLAGS:
        raise HTTPException(
            status_code=400,
            detail=error_body(
                "capability_control_moved",
                "Product capabilities use /admin/entitlements/global/{key} with disabled=true semantics.",
                None,
            ),
        )
    try:
        before_enabled = await feature_flag_service.get_flag(key, db)
        flag = await feature_flag_service.update_flag(key, body.enabled, db, commit=False)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"Feature flag {key!r} not found")
    # The upsert path may leave the identity-mapped flag partially expired.
    await db.refresh(flag)
    # Snapshot the response before commit expires the ORM instance; accessing an
    # expired attribute after commit would attempt sync IO and raise.
    detail = FlagDetail(
        key=flag.key,
        enabled=flag.enabled,
        label=flag.label,
        description=flag.description,
        updated_at=flag.updated_at,
    )
    try:
        await record_admin_audit(
            db,
            actor=actor,
            action="feature_flag.update",
            target_type="feature_flag",
            target_id=key,
            reason=body.reason,
            before={"enabled": before_enabled},
            after={"enabled": body.enabled},
            request=request,
        )
        await db.commit()
    except Exception:
        await db.rollback()
        raise HTTPException(status_code=500, detail="The change could not be audited, so it was not applied")
    if key in PUBLIC_FLAG_KEYS:
        await feature_flag_service.sync_flag_cache(key, body.enabled)
    # Keep every request-derived value out of the log sink. The immutable admin
    # audit row above is the authoritative actor/target/state record.
    logger.info("admin_feature_flag_updated")
    posthog_service.capture(
        actor.user_id,
        "backend_admin_flag_changed",
        {"feature_key": key, "enabled": body.enabled, "surface": "admin"},
    )
    return detail


# ------------------------------------------------------------------ #
#  Admin — entitlements (kill-switches + per-plan matrix)             #
# ------------------------------------------------------------------ #

class KillSwitchUpdateRequest(BaseModel):
    # Canonical semantics: true means killed/disabled. The legacy ``enabled``
    # field is intentionally not accepted so an operator cannot invert a kill.
    disabled: bool
    expected_disabled: bool | None = None
    reason: Reason


class EntitlementRestoreRequest(BaseModel):
    snapshot: dict
    expected_hash: str | None = None
    reason: Reason


class MatrixUpdateRequest(BaseModel):
    plan_family: str
    feature_key: str
    enabled: bool
    expected_enabled: bool | None = None
    reason: Reason


class RoleMatrixUpdateRequest(BaseModel):
    role: str
    feature_key: str
    enabled: bool
    expected_enabled: bool | None = None
    reason: Reason


@router.get("/admin/entitlements")
async def get_entitlements(
    db: AsyncSession = Depends(get_db),
    _: str = Depends(require_admin),
) -> dict:
    """Return full entitlement state (registry + global_disabled + matrix). Admin only."""
    return await entitlement_service.get_state(db)


@router.get("/admin/entitlements/export")
async def export_entitlements(
    db: AsyncSession = Depends(get_db),
    _: str = Depends(require_admin),
) -> dict:
    """Hash-verified full entitlement snapshot for backup and CI diffing."""
    return await entitlement_service.export_snapshot(db)


@router.post("/admin/entitlements/restore")
async def restore_entitlements(
    body: EntitlementRestoreRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    actor: AdminActor = Depends(require_admin_actor),
) -> dict:
    """Atomically restore a complete snapshot; incomplete snapshots are rejected."""
    try:
        result = await entitlement_service.restore_snapshot(
            body.snapshot, db, expected_hash=body.expected_hash, commit=False,
        )
    except ValueError as exc:
        await db.rollback()
        raise HTTPException(
            status_code=422,
            detail=error_body("invalid_entitlement_snapshot", str(exc), None),
        ) from exc
    try:
        await record_admin_audit(
            db,
            actor=actor,
            action="entitlement.restore",
            target_type="entitlement_snapshot",
            target_id=result["sha256"][:16],
            reason=body.reason,
            before={"sha256": body.expected_hash},
            after={"sha256": result["sha256"], "cells": result["cells"]},
            request=request,
        )
        await db.commit()
    except Exception:
        await db.rollback()
        raise HTTPException(status_code=500, detail="The restore could not be audited, so it was not applied")
    logger.info("admin_entitlement_snapshot_restored")
    return {"restored": True, "sha256": result["sha256"], "cells": result["cells"],
            "state": await entitlement_service.get_state(db)}


@router.patch("/admin/entitlements/kill-switch/{key}")
@router.patch("/admin/entitlements/global/{key}")
async def update_kill_switch(
    key: str,
    body: KillSwitchUpdateRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    actor: AdminActor = Depends(require_admin_actor),
) -> dict:
    """Kill or restore a global feature. ``disabled=true`` means killed."""
    before_state = await entitlement_service.get_state(db)
    try:
        await entitlement_service.set_global_disabled(
            key, body.disabled, db,
            expected_disabled=body.expected_disabled, commit=False,
        )
    except KeyError:
        raise HTTPException(
            status_code=404,
            detail=error_body(
                "feature_not_found",
                f"Unknown or non-gateable feature: {key!r}",
                None,
            ),
        )
    try:
        await record_admin_audit(
            db,
            actor=actor,
            action="entitlement.kill_switch.update",
            target_type="feature_key",
            target_id=key,
            reason=body.reason,
            before={"disabled": before_state["global_disabled"].get(key)},
            after={"disabled": body.disabled},
            request=request,
        )
        await db.commit()
    except Exception:
        await db.rollback()
        raise HTTPException(status_code=500, detail="The change could not be audited, so it was not applied")
    logger.info("admin_kill_switch_updated")
    posthog_service.capture(
        actor.user_id,
        "backend_admin_kill_switch_changed",
        {"feature_key": key, "disabled": body.disabled, "surface": "admin"},
    )
    return await entitlement_service.get_state(db)


@router.patch("/admin/entitlements/matrix")
async def update_matrix_cell(
    body: MatrixUpdateRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    actor: AdminActor = Depends(require_admin_actor),
) -> dict:
    """Set a per-plan-family feature cell. Admin only.

    400 on an unknown plan family, 404 on an unknown/non-gateable feature key.
    """
    from ..core.feature_registry import PLAN_MATRIX_KEYS, is_gateable

    if body.plan_family not in PLAN_MATRIX_KEYS:
        raise HTTPException(
            status_code=400,
            detail=error_body(
                "invalid_plan_family",
                f"Unknown plan family: {body.plan_family!r}",
                None,
            ),
        )
    if not is_gateable(body.feature_key):
        raise HTTPException(
            status_code=404,
            detail=error_body(
                "feature_not_found",
                f"Unknown or non-gateable feature: {body.feature_key!r}",
                None,
            ),
        )
    before_state = await entitlement_service.get_state(db)
    try:
        await entitlement_service.set_matrix_cell(
            body.plan_family, body.feature_key, body.enabled, db,
            expected_enabled=body.expected_enabled, commit=False,
        )
    except CapabilityBaselineDenied as exc:
        await db.rollback()
        raise HTTPException(
            status_code=409,
            detail=error_body("capability_baseline_denied", str(exc), None),
        ) from exc
    try:
        await record_admin_audit(
            db,
            actor=actor,
            action="entitlement.matrix.update",
            target_type="plan_feature",
            target_id=f"{body.plan_family}:{body.feature_key}",
            reason=body.reason,
            before={"enabled": before_state["matrix"].get(body.plan_family, {}).get(body.feature_key)},
            after={"enabled": body.enabled},
            request=request,
        )
        await db.commit()
    except Exception:
        await db.rollback()
        raise HTTPException(status_code=500, detail="The change could not be audited, so it was not applied")
    logger.info(
        "admin_entitlement_matrix_updated",
        extra={
            "admin_user_id": sanitize_for_log(actor.user_id),
            "plan_family": sanitize_for_log(body.plan_family),
            "feature_key": sanitize_for_log(body.feature_key),
        },
    )
    posthog_service.capture(
        actor.user_id,
        "backend_admin_entitlement_changed",
        {"plan_key": body.plan_family, "feature_key": body.feature_key,
         "enabled": body.enabled, "surface": "admin"},
    )
    return await entitlement_service.get_state(db)


def _log_role_toggle(admin_user_id: str, role: str, feature_key: str, enabled: bool) -> None:
    """Keep the audit useful with JSON or plain-text handlers and one record per change."""
    # Inputs are canonical registry values/server-owned identity. Escape line
    # breaks again at the sink so a future caller cannot forge audit records.
    def one_line(value: str) -> str:
        return (value.replace("\r", "\\r").replace("\n", "\\n")
                .replace("\x85", "\\x85").replace("\u2028", "\\u2028").replace("\u2029", "\\u2029"))

    # JsonFormatter intentionally allowlists extra fields and excludes these.
    # Include bounded identifiers in the message so the audit is not empty.
    logger.info(
        "admin_entitlement_role_updated admin_user_id=%s role=%s feature_key=%s enabled=%s",
        one_line(admin_user_id), one_line(role), one_line(feature_key),
        one_line(str(bool(enabled))),
    )


@router.patch("/admin/entitlements/roles")
async def update_role_matrix_cell(
    body: RoleMatrixUpdateRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    actor: AdminActor = Depends(require_admin_actor),
) -> dict:
    """Restrict one account role/context; document and tenant ACLs are unchanged."""
    from ..core.feature_registry import CAPABILITY_ROLES, get_feature

    # Resolve to the registry's canonical objects before persisting or logging.
    # Never send raw request strings to the security audit event.
    role = next((known for known in CAPABILITY_ROLES if known == body.role), None)
    if role is None:
        raise HTTPException(status_code=400, detail=error_body(
            "invalid_capability_role", f"Unknown account role/context: {body.role!r}", None,
        ))
    feature = get_feature(body.feature_key)
    if feature is None or not feature.gateable:
        raise HTTPException(status_code=404, detail=error_body(
            "feature_not_found", f"Unknown or non-gateable feature: {body.feature_key!r}", None,
        ))
    before_state = await entitlement_service.get_state(db)
    await entitlement_service.set_role_cell(
        role, feature.key, body.enabled, db,
        expected_enabled=body.expected_enabled, commit=False,
    )
    try:
        await record_admin_audit(
            db,
            actor=actor,
            action="entitlement.role.update",
            target_type="role_feature",
            target_id=f"{role}:{feature.key}",
            reason=body.reason,
            before={"enabled": (before_state.get("role_matrix") or {}).get(role, {}).get(feature.key)},
            after={"enabled": body.enabled},
            request=request,
        )
        await db.commit()
    except Exception:
        await db.rollback()
        raise HTTPException(status_code=500, detail="The change could not be audited, so it was not applied")
    _log_role_toggle(actor.user_id, role, feature.key, body.enabled)
    posthog_service.capture(
        actor.user_id,
        "backend_admin_role_matrix_changed",
        {"role": role, "feature_key": feature.key, "enabled": body.enabled, "surface": "admin"},
    )
    return await entitlement_service.get_state(db)


# ------------------------------------------------------------------ #
#  Admin — user management                                            #
# ------------------------------------------------------------------ #

class UserSummary(BaseModel):
    id: str
    email: str
    name: Optional[str]
    pii_masked: bool = True
    role: str
    subscription_plan: str
    email_verified: bool
    created_at: Optional[datetime]


class UserListResponse(BaseModel):
    users: List[UserSummary]
    total: int


class RoleUpdateRequest(BaseModel):
    role: str
    # Admin promotion is a sensitive escalation: it requires a second-admin
    # approval id bound to the target user and current role. Non-escalation
    # changes keep the existing immediate workflow.
    reason: Optional[Reason] = None
    approval_id: Optional[str] = None


def _user_summary(user: User) -> UserSummary:
    """Masked-by-default projection; a single field needs the audited reveal."""
    return UserSummary(
        id=user.id,
        email=mask_email(user.email) or "***",
        name=mask_name(user.name),
        pii_masked=True,
        role=user.role,
        subscription_plan=user.subscription_plan,
        email_verified=bool(user.email_verified),
        created_at=user.created_at,
    )


# Provider IDs (Dodo) are opaque, exact-match strings such as ``pay_…``,
# ``sub_…``, ``chk_…`` or ``ref_…``. This bounded shape rejects arbitrary
# free-text (and any embedded ``@``/``.``) so an email never turns into an
# identifier table scan; anything else is a malformed identifier.
_PROVIDER_ID_RE = re.compile(r"^[A-Za-z0-9]{1,16}_[A-Za-z0-9_-]{1,200}$")


def _parse_uuid(value: str) -> Optional[str]:
    """Return the canonical UUID string, or ``None`` for a malformed value.

    ``uuid.UUID`` is deliberately lenient (hex, braces, URN forms), so this only
    fails for strings that are not UUIDs at all — which then fall through to the
    provider-ID path instead of raising a 500.
    """
    try:
        return str(uuid_module.UUID(value))
    except (ValueError, TypeError):
        return None


async def _payment_owner(payment_id: str, db: AsyncSession) -> Optional[str]:
    """Resolve a payment row to its owning user id (indexed PK lookup)."""
    return (
        await db.execute(select(Payment.user_id).where(Payment.id == payment_id))
    ).scalar_one_or_none()


async def _resolve_identifier_to_user_ids(
    value: str, db: AsyncSession
) -> tuple[List[str], str]:
    """Resolve an exact admin identifier to the owning user id(s).

    Returns ``(user_ids, query_type)``. The query type is a fixed enum string —
    never the raw identifier — so it can be logged safely. Every lookup is an
    exact match against a primary key or a unique provider index; there are no
    substring or broad table scans here.
    """
    # 1. Internal UUIDs: user, subscription, payment, refund request, refund.
    uuid_val = _parse_uuid(value)
    if uuid_val is not None:
        user_id = (
            await db.execute(select(User.id).where(User.id == uuid_val))
        ).scalar_one_or_none()
        if user_id is not None:
            return [user_id], "user_id"

        sub_uid = (
            await db.execute(
                select(Subscription.user_id).where(Subscription.id == uuid_val)
            )
        ).scalar_one_or_none()
        if sub_uid is not None:
            return [sub_uid], "subscription_id"

        pay_uid = (
            await db.execute(select(Payment.user_id).where(Payment.id == uuid_val))
        ).scalar_one_or_none()
        if pay_uid is not None:
            return [pay_uid], "payment_id"

        refund_payment_id = (
            await db.execute(
                select(AdminRefundRequest.payment_id).where(
                    AdminRefundRequest.id == uuid_val
                )
            )
        ).scalar_one_or_none()
        if refund_payment_id is not None:
            owner = await _payment_owner(refund_payment_id, db)
            if owner is not None:
                return [owner], "refund_id"

        prefund_payment_id = (
            await db.execute(
                select(PaymentRefund.payment_id).where(PaymentRefund.id == uuid_val)
            )
        ).scalar_one_or_none()
        if prefund_payment_id is not None:
            owner = await _payment_owner(prefund_payment_id, db)
            if owner is not None:
                return [owner], "refund_id"

        return [], "uuid"

    # 2. Provider identifiers (Dodo payment/subscription/checkout/refund IDs).
    if not _PROVIDER_ID_RE.match(value):
        raise HTTPException(
            status_code=400,
            detail=error_body(
                "invalid_identifier",
                "Identifier must be a user UUID or a Dodo payment, subscription, "
                "checkout session, or refund ID.",
                None,
            ),
        )

    pay_uid = (
        await db.execute(
            select(Payment.user_id).where(
                Payment.provider == "dodo", Payment.provider_payment_id == value
            )
        )
    ).scalar_one_or_none()
    if pay_uid is not None:
        return [pay_uid], "payment_id"

    # One identifier could theoretically appear in both provider columns of two
    # different rows; cap the lookup at one row so an odd data state cannot 500.
    sub_uid = (
        await db.execute(
            select(Subscription.user_id)
            .where(
                Subscription.provider == "dodo",
                or_(
                    Subscription.provider_subscription_id == value,
                    Subscription.provider_checkout_session_id == value,
                ),
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    if sub_uid is not None:
        return [sub_uid], "subscription_id"

    prefund_payment_id = (
        await db.execute(
            select(PaymentRefund.payment_id).where(
                PaymentRefund.provider == "dodo",
                PaymentRefund.provider_refund_id == value,
            )
        )
    ).scalar_one_or_none()
    if prefund_payment_id is not None:
        owner = await _payment_owner(prefund_payment_id, db)
        if owner is not None:
            return [owner], "refund_id"

    return [], "provider_id"


def _log_identifier_search(actor: AdminActor, query_type: str) -> None:
    """Log only the query *type*; the raw identifier is never logged."""
    logger.info(
        "admin_user_identifier_search",
        extra={
            "admin_user_id": sanitize_for_log(actor.user_id),
            "query_type": sanitize_for_log(query_type),
        },
    )


@router.get("/admin/users", response_model=UserListResponse)
async def list_users(
    q: Optional[str] = Query(None, description="Email (or name) search substring"),
    id: Optional[str] = Query(
        None,
        max_length=255,
        description="Exact identifier: user UUID, or Dodo payment/subscription/"
        "checkout-session/refund ID",
    ),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    db: AsyncSession = Depends(get_db),
    actor: AdminActor = Depends(require_admin_or_support),
):
    """List users with optional email search + pagination.

    Support and admin both receive the masked projection. Neither role sees a
    full address or name here; an admin must use the audited, rate-limited,
    single-field reveal endpoint.

    ``id`` (when present) resolves an exact typed identifier to its owning user;
    it takes precedence over ``q`` and never falls back to substring search.
    """
    filters = []
    identifier = (id or "").strip()
    if identifier:
        user_ids, query_type = await _resolve_identifier_to_user_ids(identifier, db)
        _log_identifier_search(actor, query_type)
        if not user_ids:
            return UserListResponse(users=[], total=0)
        filters.append(User.id.in_(user_ids))
    elif q:
        pattern = f"%{q.strip()}%"
        filters.append(or_(User.email.ilike(pattern), User.name.ilike(pattern)))

    count_stmt = select(func.count()).select_from(User)
    list_stmt = select(User).order_by(User.created_at.desc()).limit(limit).offset(offset)
    for f in filters:
        count_stmt = count_stmt.where(f)
        list_stmt = list_stmt.where(f)

    total = (await db.execute(count_stmt)).scalar_one()
    rows = (await db.execute(list_stmt)).scalars().all()
    return UserListResponse(
        users=[_user_summary(u) for u in rows],
        total=int(total),
    )


@router.patch("/admin/users/{user_id}/role", response_model=UserSummary)
async def update_user_role(
    user_id: str,
    body: RoleUpdateRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    actor: AdminActor = Depends(require_admin_actor),
):
    """Change a user's RBAC role. Admin only.

    Guards:
      - 400 on an invalid role.
      - 409 when the change would remove the last remaining admin (including an
        admin demoting themselves as the last admin).
    """
    new_role = body.role.strip().lower()
    if new_role not in _ASSIGNABLE_ROLES:
        raise HTTPException(
            status_code=400,
            detail=error_body(
                "invalid_role",
                f"Role must be one of {sorted(_ASSIGNABLE_ROLES)}",
                None,
            ),
        )

    # Serialize role mutations around one transaction-scoped advisory lock so
    # concurrent demotions cannot both observe the same last-admin count.
    await db.execute(
        text("SELECT pg_advisory_xact_lock(:lock_id)"),
        {"lock_id": 4_752_861_103},
    )

    result = await db.execute(select(User).where(User.id == user_id))
    user = result.scalar_one_or_none()
    if user is None:
        raise HTTPException(
            status_code=404,
            detail=error_body("user_not_found", f"User {user_id!r} not found", None),
        )

    # Last-admin guard: block demoting the only remaining admin (covers an admin
    # demoting themselves). No-op if the role is unchanged.
    if user.role == "admin" and new_role != "admin":
        admin_count = (
            await db.execute(
                select(func.count()).select_from(User).where(User.role == "admin")
            )
        ).scalar_one()
        if int(admin_count) <= 1:
            raise HTTPException(
                status_code=409,
                detail=error_body(
                    "last_admin",
                    "Cannot remove the last remaining admin.",
                    None,
                ),
            )

    previous_role = user.role

    # Demoting the last legal account while any legal hold is active would leave
    # no counsel actor able to release holds. Serialized by the advisory lock.
    if previous_role == "legal" and new_role in {"user", "support"}:
        legal_count = (
            await db.execute(select(func.count()).select_from(User).where(User.role == "legal"))
        ).scalar_one()
        if int(legal_count) <= 1:
            active_holds = (
                await db.execute(
                    text("SELECT EXISTS (SELECT 1 FROM gdpr_legal_holds WHERE active)")
                )
            ).scalar_one()
            if active_holds:
                raise HTTPException(
                    status_code=409,
                    detail=error_body(
                        "last_legal",
                        "Cannot remove the last legal account while active legal holds exist.",
                        None,
                    ),
                )

    # Maker-checker: any grant of admin or legal — including admin<->legal
    # moves — executes through an approved request bound to (target, previous
    # role, new role). Demotions to user/support remain direct and audited.
    requires_approval = new_role in {"admin", "legal"} and previous_role != new_role
    if requires_approval:
        if not body.approval_id:
            message = (
                "Promoting a user to admin requires a second admin's approval."
                if new_role == "admin"
                else "Granting the legal role requires a second admin's approval."
            )
            raise HTTPException(
                status_code=409,
                detail=error_body(
                    "approval_required",
                    message,
                    None,
                    {"request_type": "role_escalation", "target_user_id": user_id},
                ),
            )
        try:
            _approval, user = await execute_role_escalation(
                db,
                approval_id=body.approval_id,
                target_user_id=user_id,
                previous_role=previous_role,
                new_role=new_role,
                actor=actor,
                note=body.reason,
                request=request,
            )
        except ApprovalError as exc:
            await db.rollback()
            raise HTTPException(
                status_code=exc.status_code,
                detail=error_body(exc.code, str(exc), None, exc.details),
            ) from None
    else:
        if body.approval_id:
            raise HTTPException(
                status_code=422,
                detail=error_body(
                    "approval_not_applicable",
                    "approval_id is only used for admin or legal role grants or moves.",
                    None,
                ),
            )
        user.role = new_role
        await record_admin_audit(
            db,
            actor=actor,
            action="user.role.change",
            target_type="user",
            target_id=user_id,
            reason=body.reason or "Role change from the admin control plane",
            before={"role": previous_role},
            after={"role": new_role},
            request=request,
        )
        await db.commit()
        await db.refresh(user)
    logger.info(
        "admin_user_role_updated",
        extra={
            "admin_user_id": sanitize_for_log(actor.user_id),
            "target_user_id": sanitize_for_log(user_id),
            "previous_role": sanitize_for_log(previous_role),
            "new_role": sanitize_for_log(new_role),
        },
    )
    posthog_service.capture(
        actor.user_id,
        "backend_admin_user_role_changed",
        {"target_user_id": user_id, "previous_role": previous_role,
         "new_role": new_role, "surface": "admin"},
    )
    return _user_summary(user)
