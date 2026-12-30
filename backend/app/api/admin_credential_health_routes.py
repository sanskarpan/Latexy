"""Admin-only read-only credential health metadata.

The route returns strictly allowlisted metadata derived from configuration
presence booleans, operator rotation metadata and aggregate first-party event
evidence. It never returns secret values, prefixes, ciphertext, fingerprints,
tokens, raw provider errors or user identifiers.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from ..database.connection import get_db
from ..middleware.auth_middleware import require_admin_actor
from ..services.admin_audit_service import AdminActor
from ..services.credential_health_service import credential_health

router = APIRouter(prefix="/admin/credentials", tags=["admin", "credentials"])


@router.get("/health")
async def get_admin_credential_health(
    db: AsyncSession = Depends(get_db),
    _: AdminActor = Depends(require_admin_actor),
) -> dict[str, Any]:
    """Read-only credential presence, validation, rotation and webhook health."""
    return await credential_health(db)
