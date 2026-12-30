"""Public candidate priority-signal page API.

Returns only an explicit self-reported priority label and disclosure while the
owning candidate has the signal visible and the admin feature flag is enabled.
All absent, revoked, hidden or disabled cases share one uniform 404.
"""

from __future__ import annotations

from fastapi import Depends
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession

from ..database.connection import get_db
from ..middleware.capability_router import CapabilityRouter as APIRouter
from ..services import application_outcome_service as outcomes
from ..services.feature_flag_service import feature_flag_service

router = APIRouter(tags=["application-signal"])

_NO_STORE_HEADERS = {
    "Cache-Control": "no-store",
    "Pragma": "no-cache",
    "X-Robots-Tag": "noindex, nofollow, noarchive",
    "Referrer-Policy": "no-referrer",
}


def _not_found() -> JSONResponse:
    return JSONResponse(
        status_code=404,
        content={"detail": "Signal not found"},
        headers=_NO_STORE_HEADERS,
    )


@router.get("/application-signal/{token}")
async def get_public_application_signal(token: str, db: AsyncSession = Depends(get_db)):
    if not await feature_flag_service.get_flag("tracker_candidate_signal", db):
        return _not_found()
    payload = await outcomes.get_public_signal_payload(db, token)
    if payload is None:
        return _not_found()
    return JSONResponse(status_code=200, content=payload, headers=_NO_STORE_HEADERS)
