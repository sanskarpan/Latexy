"""Admin-only server-side HogQL query proxy (issues #2169, #2182).

The request accepts only a server-side allowlisted template id and validated
parameters. It never accepts raw SQL, never returns the PostHog personal API
key or upstream error bodies, and records an append-only audit row containing
the actor, template, outcome and a parameters hash (never raw parameters, SQL
or secrets).
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from ..core.logging import get_logger
from ..database.connection import get_db
from ..middleware.auth_middleware import (
    get_current_user_optional,
    require_admin_actor,
    security,
)
from ..services import admin_hogql_service as hogql
from ..services.admin_audit_service import AdminActor, record_admin_audit

logger = get_logger(__name__)

router = APIRouter(prefix="/admin/analytics", tags=["admin-hogql"])

QUERY_ACTION = "admin.hogql.query"
DENIED_ACTION = "admin.hogql.query.denied"
FAILED_ACTION = "admin.hogql.query.failed"
MAX_REQUEST_BODY_BYTES = 16 * 1024


class HogQLQueryRequest(BaseModel):
    """Strict request shape: no raw SQL, query or project fields are accepted."""

    model_config = ConfigDict(extra="forbid")

    template: str = Field(min_length=1, max_length=64)
    params: dict[str, Any] = Field(default_factory=dict)


async def _write_audit(
    db: AsyncSession,
    *,
    actor: AdminActor,
    action: str,
    target_type: str,
    target_id: str | None,
    reason: str | None,
    metadata: dict[str, Any],
    request: Request,
) -> None:
    """Best-effort audit write; an audit failure must never leak or crash."""

    try:
        await record_admin_audit(
            db,
            actor=actor,
            action=action,
            target_type=target_type,
            target_id=target_id,
            reason=reason,
            metadata=metadata,
            request=request,
            commit=True,
        )
    except Exception as exc:  # pragma: no cover - defensive boundary
        logger.warning("Admin HogQL audit write failed (%s)", type(exc).__name__)
        try:
            await db.rollback()
        except Exception:
            pass


async def _release_db(db: AsyncSession) -> None:
    """End any read transaction so the DB connection is not held during upstream I/O."""

    try:
        await db.commit()
    except Exception:
        try:
            await db.rollback()
        except Exception:
            pass


async def require_hogql_admin(
    request: Request,
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(security),
    db: AsyncSession = Depends(get_db),
) -> AdminActor:
    """Require an admin actor and audit authenticated non-admin denials."""

    try:
        return await require_admin_actor(request, credentials, db)
    except HTTPException as exc:
        if exc.status_code == status.HTTP_403_FORBIDDEN:
            actor: AdminActor | None = None
            try:
                user_id = await get_current_user_optional(request, credentials, db)
                if user_id:
                    identity = getattr(request.state, "admin_identity", None) or {}
                    email = identity.get("email") if isinstance(identity, dict) else None
                    role = identity.get("role") if isinstance(identity, dict) else None
                    if not email:
                        row = (
                            await db.execute(
                                text("SELECT email, role FROM users WHERE id = :uid"),
                                {"uid": user_id},
                            )
                        ).fetchone()
                        if row:
                            email, role = row[0], row[1]
                    actor = AdminActor(
                        user_id=user_id,
                        email=email,
                        role=role or "user",
                    )
            except Exception as lookup_exc:
                logger.warning(
                    "Admin HogQL denial actor lookup failed (%s)",
                    type(lookup_exc).__name__,
                )
            if actor is not None:
                # Bound audit writes from authenticated non-admins hammering the
                # endpoint. The 403 response is unchanged; only audit rows are
                # rate-limited per actor.
                allowed_audit, _ = await hogql.admin_hogql_denial_limiter.check(
                    f"non_admin:{actor.user_id}",
                    limit=hogql.DENIAL_AUDIT_LIMIT_PER_MINUTE,
                    bucket_prefix="admin_hogql:denial",
                )
                if allowed_audit:
                    await _write_audit(
                        db,
                        actor=actor,
                        action=DENIED_ACTION,
                        target_type="hogql_endpoint",
                        target_id=None,
                        reason="non_admin",
                        metadata={
                            "outcome": "denied",
                            "code": "forbidden",
                            "status_code": exc.status_code,
                        },
                        request=request,
                    )
        logger.warning(
            "Admin HogQL access denied (status=%s)",
            exc.status_code,
        )
        raise


def _error_detail(exc: hogql.AdminHogQLError) -> dict[str, Any]:
    return {"code": exc.code, "message": str(exc)}


@router.post("/hogql")
async def query_admin_hogql(
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_db),
    actor: AdminActor = Depends(require_hogql_admin),
) -> dict[str, Any]:
    """Run one server-side allowlisted HogQL template for an admin actor."""

    response.headers["Cache-Control"] = "no-store"
    template_hint = "invalid"
    params_hash = hogql.canonical_params_hash({})

    # Parse/validate the request inside the handler (after admin auth) so
    # malformed bodies, extra fields, non-object params and overlong template
    # ids all produce an audited 4xx instead of an unaudited FastAPI 422.
    try:
        raw_body = await request.body()
        if len(raw_body) > MAX_REQUEST_BODY_BYTES:
            raise hogql.HogQLValidationError("Invalid HogQL query request.")
        raw_body_json = json.loads(raw_body.decode("utf-8")) if raw_body else None
        if not isinstance(raw_body_json, dict):
            raise hogql.HogQLValidationError("Invalid HogQL query request.")
        template_hint = hogql.safe_template_id(raw_body_json.get("template"))
        raw_params = raw_body_json.get("params")
        if isinstance(raw_params, Mapping):
            params_hash = hogql.canonical_params_hash(raw_params)
        body = HogQLQueryRequest.model_validate(raw_body_json)
    except (
        ValueError,
        ValidationError,
        hogql.HogQLValidationError,
        RecursionError,
    ):
        await _write_audit(
            db,
            actor=actor,
            action=DENIED_ACTION,
            target_type="hogql_endpoint",
            target_id=template_hint if template_hint != "invalid" else None,
            reason="invalid_query",
            metadata={
                "template": template_hint,
                "params_hash": params_hash,
                "outcome": "denied",
                "code": "invalid_query",
                "status_code": status.HTTP_422_UNPROCESSABLE_ENTITY,
            },
            request=request,
        )
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={
                "code": "invalid_query",
                "message": "Invalid HogQL query request.",
            },
        ) from None

    base_metadata = {
        "template": template_hint,
        "params_hash": params_hash,
    }

    try:
        validated = hogql.validate_query_request(body.template, body.params)
    except hogql.HogQLValidationError as exc:
        await _write_audit(
            db,
            actor=actor,
            action=DENIED_ACTION,
            target_type="hogql_endpoint",
            target_id=template_hint if template_hint != "invalid" else None,
            reason=exc.code,
            metadata={
                **base_metadata,
                "outcome": "denied",
                "code": exc.code,
                "status_code": status.HTTP_422_UNPROCESSABLE_ENTITY,
            },
            request=request,
        )
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=_error_detail(exc),
        ) from None

    allowed, retry_after = await hogql.admin_hogql_rate_limiter.check(actor.user_id)
    if not allowed:
        await _write_audit(
            db,
            actor=actor,
            action=DENIED_ACTION,
            target_type="hogql_template",
            target_id=validated.template.id,
            reason="rate_limited",
            metadata={
                "template": validated.template.id,
                "params_hash": validated.params_hash,
                "outcome": "rate_limited",
                "code": "rate_limited",
            },
            request=request,
        )
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=_error_detail(hogql.HogQLRateLimited()),
            headers={"Retry-After": str(max(1, retry_after))},
        )

    if not hogql.posthog_query_configured():
        exc = hogql.HogQLNotConfigured()
        await _write_audit(
            db,
            actor=actor,
            action=DENIED_ACTION,
            target_type="hogql_template",
            target_id=validated.template.id,
            reason="not_configured",
            metadata={
                "template": validated.template.id,
                "params_hash": validated.params_hash,
                "outcome": "not_configured",
                "code": exc.code,
            },
            request=request,
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={
                "code": exc.code,
                "status": "not_configured",
                "message": str(exc),
            },
        )

    # Release the request's DB connection/transaction before the upstream HTTP
    # call so a slow PostHog query cannot hold a database connection open.
    await _release_db(db)

    try:
        result = await hogql.execute_validated(validated)
    except hogql.HogQLNotConfigured as exc:
        await _write_audit(
            db,
            actor=actor,
            action=DENIED_ACTION,
            target_type="hogql_template",
            target_id=validated.template.id,
            reason=exc.code,
            metadata={
                "template": validated.template.id,
                "params_hash": validated.params_hash,
                "outcome": "not_configured",
                "code": exc.code,
            },
            request=request,
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={"code": exc.code, "status": "not_configured", "message": str(exc)},
        ) from None
    except hogql.AdminHogQLError as exc:
        await _write_audit(
            db,
            actor=actor,
            action=FAILED_ACTION,
            target_type="hogql_template",
            target_id=validated.template.id,
            reason=exc.code,
            metadata={
                "template": validated.template.id,
                "params_hash": validated.params_hash,
                "outcome": "failed",
                "code": exc.code,
            },
            request=request,
        )
        raise HTTPException(
            status_code=exc.status_code,
            detail=_error_detail(exc),
        ) from None

    await _write_audit(
        db,
        actor=actor,
        action=QUERY_ACTION,
        target_type="hogql_template",
        target_id=validated.template.id,
        reason=None,
        metadata={
            "template": validated.template.id,
            "params_hash": validated.params_hash,
            "outcome": "ok",
            "row_count": result["row_count"],
            "suppressed_count": result["suppressed_count"],
            "truncated": result["truncated"],
        },
        request=request,
    )
    return result
