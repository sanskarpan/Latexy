"""DigiLocker India identity verification pilot routes (#1343).

The pilot is config-gated (``DIGILOCKER_ENABLED``), private to Settings (no
public portfolio badge) and stores only keyed subject metadata. When disabled
every auth'd endpoint fails closed with 503 and the public callback redirects
with an error without touching Redis or the provider.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Optional

from fastapi import Depends, HTTPException, Query
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ..core.config import settings
from ..core.logging import get_logger
from ..database.connection import get_db
from ..database.models import IdentityVerification
from ..middleware.auth_middleware import get_current_user_required
from ..middleware.capability_router import CapabilityRouter as APIRouter
from ..services import legal_service
from ..services.digilocker_service import (
    DigiLockerNotConfiguredError,
    DigiLockerTicketError,
    DigiLockerTicketOwnerError,
    DigiLockerUnavailableError,
    DigiLockerVerificationError,
    digilocker_service,
)

logger = get_logger(__name__)

router = APIRouter(prefix="/identity", tags=["identity"])


class DigiLockerStatusResponse(BaseModel):
    enabled: bool
    verified: bool
    verified_at: Optional[str] = None
    assurance_level: Optional[str] = None


class DigiLockerConnectResponse(BaseModel):
    authorization_url: str


class DigiLockerCompleteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ticket: str = Field(min_length=1, max_length=256)


class DigiLockerCompleteResponse(BaseModel):
    success: bool = True
    verified: bool = True
    verified_at: str
    assurance_level: str
    provider: str = "digilocker"


class DigiLockerUnlinkResponse(BaseModel):
    success: bool = True
    message: str


def _not_configured() -> HTTPException:
    return HTTPException(
        status_code=503,
        detail="DigiLocker verification is not configured",
    )


def _verification_unavailable() -> HTTPException:
    return HTTPException(
        status_code=503,
        detail="DigiLocker verification is temporarily unavailable; please try again",
    )


@router.get("/digilocker/status", response_model=DigiLockerStatusResponse)
async def digilocker_status(
    db: AsyncSession = Depends(get_db),
    user_id: str = Depends(get_current_user_required),
):
    """Return private verification state; never any provider claims or tokens."""
    enabled = settings.digilocker_is_configured()
    row = await db.get(IdentityVerification, user_id)
    if row is None:
        return DigiLockerStatusResponse(enabled=enabled, verified=False)
    verified_at = row.verified_at.isoformat() if row.verified_at else None
    return DigiLockerStatusResponse(
        enabled=enabled,
        verified=True,
        verified_at=verified_at,
        assurance_level=row.assurance_level,
    )


@router.post("/digilocker/connect", response_model=DigiLockerConnectResponse)
async def digilocker_connect(
    user_id: str = Depends(get_current_user_required),
):
    """Create an authenticated, PKCE-protected DigiLocker authorization URL."""
    if not settings.digilocker_is_configured():
        raise _not_configured()
    try:
        authorization_url = await digilocker_service.start_authorization(user_id)
    except DigiLockerNotConfiguredError:
        raise _not_configured() from None
    except DigiLockerUnavailableError:
        raise _verification_unavailable() from None
    return DigiLockerConnectResponse(authorization_url=authorization_url)


@router.get("/digilocker/callback")
async def digilocker_callback(
    code: Optional[str] = Query(None, max_length=2048),
    state: str = Query("", max_length=256),
    error: Optional[str] = Query(None, max_length=128),
):
    """Public provider callback: consume state and redirect with a ticket only."""
    try:
        target = await digilocker_service.handle_callback(
            code=code,
            state=state,
            error=error,
        )
    except Exception as exc:  # noqa: BLE001 - callback must fail closed without leaking details
        logger.warning("DigiLocker callback failed (%s)", type(exc).__name__)
        target = digilocker_service.error_redirect("unavailable")
    return RedirectResponse(url=target, status_code=302)


@router.post("/digilocker/complete", response_model=DigiLockerCompleteResponse)
async def digilocker_complete(
    body: DigiLockerCompleteRequest,
    db: AsyncSession = Depends(get_db),
    user_id: str = Depends(get_current_user_required),
):
    """Redeem the one-shot ticket and persist only HMAC verification metadata."""
    if not settings.digilocker_is_configured():
        raise _not_configured()
    try:
        result = await digilocker_service.complete_verification(
            user_id=user_id,
            ticket=body.ticket.strip(),
        )
    except DigiLockerNotConfiguredError:
        raise _not_configured() from None
    except DigiLockerTicketOwnerError:
        raise HTTPException(
            status_code=403,
            detail="DigiLocker verification belongs to a different user",
        ) from None
    except DigiLockerTicketError:
        raise HTTPException(
            status_code=400,
            detail="DigiLocker verification ticket is invalid or expired",
        ) from None
    except DigiLockerUnavailableError:
        raise _verification_unavailable() from None
    except DigiLockerVerificationError:
        logger.warning("DigiLocker verification rejected")
        raise HTTPException(
            status_code=502,
            detail="DigiLocker verification failed; please try again",
        ) from None

    # One DigiLocker identity may link to at most one Latexy account. Return a
    # generic conflict without echoing the subject, hash or account details.
    duplicate = (
        await db.execute(
            select(IdentityVerification.user_id).where(
                IdentityVerification.provider == result.provider,
                IdentityVerification.issuer == result.issuer,
                IdentityVerification.subject_hash == result.subject_hash,
                IdentityVerification.user_id != user_id,
            )
        )
    ).scalar_one_or_none()
    if duplicate is not None:
        raise HTTPException(
            status_code=409,
            detail="This DigiLocker identity is already linked to another account",
        )

    row = await db.get(IdentityVerification, user_id)
    verified_at = result.verified_at.astimezone(timezone.utc).replace(microsecond=0)
    if row is None:
        row = IdentityVerification(
            user_id=user_id,
            provider=result.provider,
            issuer=result.issuer,
            subject_hash=result.subject_hash,
            assurance_level=result.assurance_level,
            verified_at=verified_at,
        )
        db.add(row)
    else:
        row.provider = result.provider
        row.issuer = result.issuer
        row.subject_hash = result.subject_hash
        row.assurance_level = result.assurance_level
        row.verified_at = verified_at
        row.updated_at = datetime.now(timezone.utc)

    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        logger.warning("DigiLocker verification rejected on subject uniqueness")
        raise HTTPException(
            status_code=409,
            detail="This DigiLocker identity is already linked to another account",
        ) from None

    return DigiLockerCompleteResponse(
        verified_at=verified_at.isoformat(),
        assurance_level=result.assurance_level,
        provider=result.provider,
    )


@router.delete("/digilocker", response_model=DigiLockerUnlinkResponse)
async def digilocker_unlink(
    db: AsyncSession = Depends(get_db),
    user_id: str = Depends(get_current_user_required),
):
    """Idempotently delete the caller's private DigiLocker verification record."""
    await legal_service.assert_user_not_held(db, user_id)
    await db.execute(
        delete(IdentityVerification).where(IdentityVerification.user_id == user_id)
    )
    await db.commit()
    return DigiLockerUnlinkResponse(message="DigiLocker verification unlinked")
