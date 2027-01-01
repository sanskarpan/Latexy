"""
Authentication middleware.

Validation order for every protected request:
  1. Better Auth session token — extracted from Authorization: Bearer <token>
     or from the better-auth.session_token cookie.
     Validated by querying the `session` table in PostgreSQL.
  2. Legacy JWT fallback — for tokens signed with JWT_SECRET_KEY (HS256).
     Preserved for backward compatibility during migration.

Device fingerprint and client info helpers are unchanged.
"""

import json
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Dict, Optional

import jwt
from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from ..core.config import settings
from ..database.connection import get_db

if TYPE_CHECKING:
    from ..database.models import DeveloperAPIKey
    from ..services.admin_audit_service import AdminActor

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class AuthenticatedUserProfile:
    """Minimal /me account projection; never carries tokens or raw metadata."""

    user_id: str
    email: str
    subscription_plan: str
    role: str
    preferences: Dict[str, Any]


def _preferences_from_metadata(preferences_json: Any) -> Dict[str, Any]:
    """Normalize the JSONB ``user_metadata->'preferences'`` SQL projection.

    The query projects only the preferences sub-object, so account-synced
    integration secrets in sibling metadata keys never enter the request.
    """
    if isinstance(preferences_json, str):
        try:
            preferences_json = json.loads(preferences_json)
        except (TypeError, ValueError):
            return {}
    return dict(preferences_json) if isinstance(preferences_json, dict) else {}


def _profile_from_row(row: Any) -> AuthenticatedUserProfile:
    return AuthenticatedUserProfile(
        user_id=str(row[0]),
        email=row[1],
        subscription_plan=row[2],
        role=row[3] or "user",
        preferences=_preferences_from_metadata(row[4]),
    )


# Account roles assignable on the platform. ``legal`` is a staff-only role
# deliberately excluded from CAPABILITY_ROLES (product capabilities).
ACCOUNT_ROLES: tuple[str, ...] = ("user", "support", "admin", "legal")

# Security scheme for Bearer token extraction
security = HTTPBearer(auto_error=False)


# ------------------------------------------------------------------ #
#  Better Auth session validation (stateful, PostgreSQL-backed)       #
# ------------------------------------------------------------------ #

async def _validate_better_auth_session(
    token: str,
    db: AsyncSession,
) -> Optional[str]:
    """Return userId if the Better Auth session token is valid, else None."""
    try:
        # Better Auth owns the raw-token schema. uq_session_token supplies the
        # exact-match btree used by this lookup (migration 0037 removes the older
        # duplicate non-unique index), so this does not degrade to a table scan.
        result = await db.execute(
            text(
                'SELECT "userId" FROM session '
                'WHERE token = :token AND "expiresAt" > :now'
            ),
            {"token": token, "now": datetime.now(timezone.utc)},
        )
        row = result.fetchone()
        return row[0] if row else None
    except Exception as exc:
        logger.debug("Better Auth session lookup failed", extra={"error_type": type(exc).__name__})
        return None


# ------------------------------------------------------------------ #
#  Legacy JWT validation (stateless, for backward compatibility)      #
# ------------------------------------------------------------------ #

class _LegacyJWTValidator:
    """Validates HS256 JWTs issued before Better Auth was introduced."""

    def __init__(self, secret_key: str):
        self.secret_key = secret_key
        self.algorithm = "HS256"

    def decode(self, token: str) -> Optional[Dict[str, Any]]:
        try:
            # Require an exp claim so forged tokens cannot be non-expiring.
            return jwt.decode(
                token,
                self.secret_key,
                algorithms=[self.algorithm],
                options={"require": ["exp"], "verify_exp": True},
            )
        except jwt.ExpiredSignatureError:
            logger.debug("Legacy JWT expired")
        except jwt.InvalidTokenError:
            logger.debug("Legacy JWT invalid")
        return None

    def user_id(self, token: str) -> Optional[str]:
        payload = self.decode(token)
        if payload:
            return payload.get("sub") or payload.get("user_id")
        return None

    def is_admin(self, token: str) -> bool:
        payload = self.decode(token)
        if payload:
            return payload.get("role") == "admin" or payload.get("is_admin", False)
        return False


_jwt_validator = _LegacyJWTValidator(
    secret_key=settings.JWT_SECRET_KEY
)

# Expose for callers that still reference auth_middleware.is_admin()
auth_middleware = _jwt_validator


# ------------------------------------------------------------------ #
#  Token extraction helper                                            #
# ------------------------------------------------------------------ #

def _extract_token(
    request: Request,
    credentials: Optional[HTTPAuthorizationCredentials],
) -> Optional[str]:
    """Return the raw token string from Bearer header or session cookie.

    The Bearer token (set by AuthSync from session.session.token) is the raw
    DB token. Better Auth cookies instead hold "<token>.<signature>" and, over
    HTTPS, are prefixed with "__Secure-". Strip the signature and honour the
    prefixed name so cookie-based auth actually matches the session table.
    """
    if credentials and credentials.credentials:
        return credentials.credentials
    for name in ("better-auth.session_token", "__Secure-better-auth.session_token"):
        raw = request.cookies.get(name)
        if raw:
            return raw.split(".", 1)[0]
    return None


def extract_session_token(request: Request) -> Optional[str]:
    """Return the raw Better Auth session token from a validated request.

    Used by workflows that need a property of the *session* itself (for
    example the GDPR deletion re-authentication freshness check) after the
    regular auth dependency has already established the caller's identity.
    Unlike the dependency, this helper has no parsed HTTPBearer credentials,
    so it reads the Authorization header itself before cookie fallback.
    """
    authorization = request.headers.get("Authorization") or ""
    scheme, _, value = authorization.partition(" ")
    if scheme.lower() == "bearer" and value.strip():
        return value.strip()
    return _extract_token(request, None)


# ------------------------------------------------------------------ #
#  FastAPI dependency functions                                        #
# ------------------------------------------------------------------ #

async def get_current_user_optional(
    request: Request,
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(security),
    db: AsyncSession = Depends(get_db),
) -> Optional[str]:
    """
    Return the current user_id, or None if no valid credentials are present.
    Never raises — safe for endpoints accessible by both anonymous and
    authenticated users.
    """
    token = _extract_token(request, credentials)
    if not token:
        return None

    # 1. Better Auth session lookup
    user_id = await _validate_better_auth_session(token, db)
    if user_id:
        request.state.user_id = user_id
        return user_id

    # 2. Legacy JWT fallback — OFF by default. Better Auth is the sole token
    # issuer; this stateless path is only enabled for an explicit migration
    # window (settings.LEGACY_JWT_ENABLED) to avoid a standing forgery surface.
    if getattr(settings, "LEGACY_JWT_ENABLED", False):
        user_id = _jwt_validator.user_id(token)
        if user_id:
            request.state.user_id = user_id
        return user_id
    return None


async def get_current_user_required(
    request: Request,
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(security),
    db: AsyncSession = Depends(get_db),
) -> str:
    """
    Return the current user_id or raise HTTP 401.
    Use as a FastAPI dependency on protected endpoints.
    """
    user_id = await get_current_user_optional(request, credentials, db)
    if not user_id:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return user_id


async def get_current_user_profile(
    request: Request,
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(security),
    db: AsyncSession = Depends(get_db),
) -> AuthenticatedUserProfile:
    """Return the authenticated user's /me profile in one SQL statement.

    Route-specific alternative to get_current_user_required() followed by a
    separate users SELECT. Preserves the required-auth 401 contract, the legacy
    JWT fallback flag, request.state.user_id, and the 404 for a valid session
    whose users row is missing.
    """
    token = _extract_token(request, credentials)
    if not token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required",
            headers={"WWW-Authenticate": "Bearer"},
        )

    session_row = None
    try:
        result = await db.execute(
            text(
                'SELECT u.id, u.email, u.subscription_plan, u.role, u.preferences, '
                's."userId" '
                'FROM session s '
                'LEFT JOIN ('
                "SELECT id, email, subscription_plan, role, "
                "user_metadata -> 'preferences' AS preferences FROM users"
                ') u ON u.id = CAST(s."userId" AS uuid) '
                'WHERE s.token = :token AND s."expiresAt" > :now'
            ),
            {"token": token, "now": datetime.now(timezone.utc)},
        )
        session_row = result.fetchone()
    except Exception as exc:
        logger.debug(
            "Better Auth session profile lookup failed",
            extra={"error_type": type(exc).__name__},
        )

    if session_row is not None and session_row[5] is not None:
        # Match the shared auth dependency: identity is established from the
        # session before the account row is checked.
        request.state.user_id = str(session_row[5])
        if session_row[0] is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")
        return _profile_from_row(session_row)

    # 2. Legacy JWT fallback — OFF by default, same gate as the shared helper.
    if getattr(settings, "LEGACY_JWT_ENABLED", False):
        legacy_user_id = _jwt_validator.user_id(token)
        if legacy_user_id:
            request.state.user_id = legacy_user_id
            try:
                result = await db.execute(
                    text(
                        'SELECT id, email, subscription_plan, role, '
                        "user_metadata -> 'preferences' "
                        "FROM users WHERE id = CAST(:uid AS uuid)"
                    ),
                    {"uid": legacy_user_id},
                )
                legacy_row = result.fetchone()
            except Exception as exc:
                # Fail closed on account lookup errors rather than fabricating
                # a profile or surfacing driver details.
                logger.debug(
                    "Legacy JWT user profile lookup failed",
                    extra={"error_type": type(exc).__name__},
                )
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="Authentication required",
                    headers={"WWW-Authenticate": "Bearer"},
                ) from exc
            if legacy_row is None:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")
            return _profile_from_row(legacy_row)

    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Authentication required",
        headers={"WWW-Authenticate": "Bearer"},
    )


async def get_developer_api_key_optional(
    request: Request,
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(security),
    db: AsyncSession = Depends(get_db),
) -> Optional["DeveloperAPIKey"]:
    """Return a validated developer API key record, or None when absent/invalid."""
    token = _extract_token(request, credentials)
    if not token or not token.startswith("lx_sk_"):
        return None

    from ..services.developer_key_service import developer_key_service

    record = await developer_key_service.verify_api_key(token, db)
    if record is not None:
        request.state.user_id = record.user_id
    return record


async def get_developer_api_key_required(
    request: Request,
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(security),
    db: AsyncSession = Depends(get_db),
) -> "DeveloperAPIKey":
    """Return a validated developer API key or raise HTTP 401."""
    record = await get_developer_api_key_optional(request, credentials, db)
    if not record:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Valid developer API key required",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return record


async def get_api_key_user(
    request: Request,
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(security),
    db: AsyncSession = Depends(get_db),
) -> Optional[str]:
    """Return the owner user_id for a developer API key, or None."""
    record = await get_developer_api_key_optional(request, credentials, db)
    return record.user_id if record else None


def _admin_emails(settings_obj) -> set[str]:
    """Collect the configured admin emails from ADMIN_EMAIL + ADMIN_EMAILS.

    Defensive: only treats string attributes as configured values, so it works
    both with the real Settings and with a mock ``settings`` object in tests
    (where unset attributes are Mocks, not strings).
    """
    emails: set[str] = set()
    for attr in ("ADMIN_EMAIL", "ADMIN_EMAILS"):
        val = getattr(settings_obj, attr, "")
        if isinstance(val, str):
            for part in val.split(","):
                cleaned = part.strip().lower()
                if cleaned:
                    emails.add(cleaned)
    return emails


async def require_admin(
    request: Request,
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(security),
    db: AsyncSession = Depends(get_db),
) -> str:
    """
    Return the current user_id if the user has admin privileges, else raise.

    Admin access is granted when EITHER:
      - the user's RBAC role is ``admin`` (role column on ``users``), OR
      - the user's email is in ``settings.admin_email_set()`` (ADMIN_EMAIL +
        ADMIN_EMAILS), and the email is verified.

    A verified email is still required for the email-match path so an attacker
    cannot claim admin by signing up with an admin email (email verification is
    otherwise optional).

    The legacy JWT is_admin claim is intentionally NOT accepted here — a JWT
    with is_admin=true must NOT bypass the RBAC/ADMIN_EMAIL gate (AUTH-001).
    """
    token = _extract_token(request, credentials)
    if not token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required",
            headers={"WWW-Authenticate": "Bearer"},
        )

    user_id = await get_current_user_optional(request, credentials, db)
    if not user_id:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid authentication credentials",
            headers={"WWW-Authenticate": "Bearer"},
        )

    # Load the user's role + email so we can evaluate both admin paths.
    # email_verified is kept LAST in the column list so failure-injection tests
    # keying on the "email_verified FROM users" lookup continue to match.
    try:
        from sqlalchemy import text as _text
        result = await db.execute(
            _text('SELECT email, role, email_verified FROM users WHERE id = :uid'),
            {"uid": user_id},
        )
        row = result.fetchone()
    except Exception as exc:
        # A DB failure is not an authorization decision. Surface it as a 503 so a
        # transient outage does not masquerade as "Admin privileges required",
        # and log at error level so the real cause is diagnosable.
        logger.error("require_admin email lookup failed", extra={"error_type": type(exc).__name__})
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Admin authorization check temporarily unavailable",
        ) from exc

    if row:
        email, role, email_verified = row[0], row[1], bool(row[2])
        # Reuse this identity in require_admin_actor/require_support_actor on the
        # same request instead of repeating the users lookup per endpoint.
        request.state.admin_identity = {"email": email, "role": role}
        # RBAC role path — the role column is the primary admin grant.
        if role == "admin":
            return user_id
        # Email-match path — requires a verified email. Legal staff are never
        # promoted into admin by the ADMIN_EMAIL fallback.
        if (
            role != "legal"
            and email
            and email.lower() in _admin_emails(settings)
            and email_verified
        ):
            return user_id

    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="Admin privileges required",
    )


async def require_admin_actor(
    request: Request,
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(security),
    db: AsyncSession = Depends(get_db),
) -> "AdminActor":
    """Admin gate that also returns the audited actor identity."""
    from ..services.admin_audit_service import AdminActor

    user_id = await require_admin(request, credentials, db)
    identity = getattr(request.state, "admin_identity", None)
    if isinstance(identity, dict):
        email = identity.get("email")
        role = identity.get("role") or "admin"
    else:
        row = (
            await db.execute(
                text("SELECT email, role FROM users WHERE id = :uid"),
                {"uid": user_id},
            )
        ).fetchone()
        email = row[0] if row else None
        role = (row[1] if row else None) or "admin"
    if (
        role != "admin"
        and role != "legal"
        and email
        and email.lower() in _admin_emails(settings)
    ):
        role = "admin"
    return AdminActor(user_id=user_id, email=email, role=role)


async def require_support_actor(
    request: Request,
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(security),
    db: AsyncSession = Depends(get_db),
) -> "AdminActor":
    """Read-mostly support gate. Support never gains admin mutation rights.

    A verified ADMIN_EMAIL account is treated as an admin actor even when its
    stored role is still ``user``, matching ``require_admin``.
    """
    from ..services.admin_audit_service import AdminActor

    token = _extract_token(request, credentials)
    if not token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required",
            headers={"WWW-Authenticate": "Bearer"},
        )
    user_id = await get_current_user_optional(request, credentials, db)
    if not user_id:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid authentication credentials",
            headers={"WWW-Authenticate": "Bearer"},
        )
    row = (
        await db.execute(
            text("SELECT email, role, email_verified FROM users WHERE id = :uid"),
            {"uid": user_id},
        )
    ).fetchone()
    if row:
        email, role, verified = row[0], row[1], bool(row[2])
        if role in {"support", "admin"}:
            return AdminActor(user_id=user_id, email=email, role=role)
        if (
            role != "legal"
            and email
            and email.lower() in _admin_emails(settings)
            and verified
        ):
            return AdminActor(user_id=user_id, email=email, role="admin")
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="Support or admin privileges required",
    )


async def require_legal_actor(
    request: Request,
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(security),
    db: AsyncSession = Depends(get_db),
) -> "AdminActor":
    """Cryptographically separate counsel role gate.

    Requires a Better Auth session (never the legacy JWT fallback), a verified
    email and stored role exactly ``legal``. Unlike admin/support there is no
    ADMIN_EMAIL allowlist fallback: a configured admin email can never read or
    issue case exports. Database failures are authorization outages, not 403s.
    """
    from ..services.admin_audit_service import AdminActor

    token = _extract_token(request, credentials)
    if not token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required",
            headers={"WWW-Authenticate": "Bearer"},
        )
    try:
        session_result = await db.execute(
            text(
                'SELECT "userId" FROM session '
                'WHERE token = :token AND "expiresAt" > :now'
            ),
            {"token": token, "now": datetime.now(timezone.utc)},
        )
        session_row = session_result.fetchone()
    except Exception as exc:
        logger.error(
            "require_legal_actor session lookup failed",
            extra={"error_type": type(exc).__name__},
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Legal authorization check temporarily unavailable",
        ) from exc
    if not session_row or not session_row[0]:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid authentication credentials",
            headers={"WWW-Authenticate": "Bearer"},
        )
    user_id = str(session_row[0])
    try:
        result = await db.execute(
            text("SELECT email, role, email_verified FROM users WHERE id = :uid"),
            {"uid": user_id},
        )
        row = result.fetchone()
    except Exception as exc:
        logger.error(
            "require_legal_actor user lookup failed",
            extra={"error_type": type(exc).__name__},
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Legal authorization check temporarily unavailable",
        ) from exc
    if not row:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Legal privileges required",
        )
    email, role, verified = row[0], row[1], bool(row[2])
    if role == "legal" and verified and email:
        return AdminActor(user_id=user_id, email=email, role="legal")
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="Legal privileges required",
    )


async def require_admin_or_support(
    request: Request,
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(security),
    db: AsyncSession = Depends(get_db),
) -> "AdminActor":
    """Least-privilege gate for masked admin *read* surfaces.

    Support and admin may read masked customer data; revealing PII and mutating
    an account remain admin-only. This is intentionally a thin, named wrapper so
    call sites state which privilege tier they need.
    """
    return await require_support_actor(request, credentials, db)


def require_role(*roles: str):
    """Return a FastAPI dependency requiring the user's role ∈ ``roles``.

    Raises 401 if unauthenticated, 403 if the user's role is not permitted.
    Returns the user_id on success.
    """
    allowed = set(roles)

    async def _dep(
        request: Request,
        credentials: Optional[HTTPAuthorizationCredentials] = Depends(security),
        db: AsyncSession = Depends(get_db),
    ) -> str:
        user_id = await get_current_user_required(request, credentials, db)

        try:
            from sqlalchemy import text as _text
            result = await db.execute(
                _text('SELECT role FROM users WHERE id = :uid'),
                {"uid": user_id},
            )
            row = result.fetchone()
        except Exception as exc:
            logger.error("require_role lookup failed", extra={"error_type": type(exc).__name__})
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Authorization check temporarily unavailable",
            ) from exc

        role = row[0] if row else None
        if role in allowed:
            return user_id

        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Insufficient privileges",
        )

    return _dep


# ------------------------------------------------------------------ #
#  Backward-compatibility aliases                                      #
#  These must be full FastAPI dependencies so DI injects credentials  #
#  and db correctly — not bare callables missing required params.     #
# ------------------------------------------------------------------ #

async def get_user_id_optional(
    request: Request,
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(security),
    db: AsyncSession = Depends(get_db),
) -> Optional[str]:
    return await get_current_user_optional(request, credentials, db)


async def get_user_id_required(
    request: Request,
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(security),
    db: AsyncSession = Depends(get_db),
) -> str:
    return await get_current_user_required(request, credentials, db)


# ------------------------------------------------------------------ #
#  Device / client info helpers (unchanged)                           #
# ------------------------------------------------------------------ #

def extract_device_fingerprint(request: Request) -> Optional[str]:
    """Extract device fingerprint from request headers."""
    fingerprint = request.headers.get("X-Device-Fingerprint")
    if not fingerprint:
        user_agent = request.headers.get("User-Agent", "")
        client_ip = request.client.host if request.client else ""
        if user_agent or client_ip:
            import hashlib
            fingerprint = hashlib.md5(f"{user_agent}:{client_ip}".encode()).hexdigest()
    return fingerprint


def extract_client_info(request: Request) -> Dict[str, Optional[str]]:
    """Extract client information from request."""
    return {
        "ip_address": request.client.host if request.client else None,
        "user_agent": request.headers.get("User-Agent"),
        "device_fingerprint": extract_device_fingerprint(request),
    }
