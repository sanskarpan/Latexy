"""Signed internal synthetic production check ingestion (issue #2120).

The production launch smoke script calls ``POST /internal/synthetic-runs`` only
when ingestion is explicitly configured. The endpoint fails closed when
``SYNTHETIC_CHECK_INGEST_SECRET`` is unset, verifies a timestamped HMAC over the
raw body before parsing, rejects replays outside the configured window, and
appends idempotent rows. There is no update or delete route.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from ..core.logging import get_logger
from ..database.connection import get_db
from ..services.synthetic_check_service import (
    SYNTHETIC_SIGNATURE_HEADER,
    SYNTHETIC_TIMESTAMP_HEADER,
    SyntheticRunIngestRequest,
    configured_synthetic_check_secret,
    ingest_synthetic_run,
    validation_error_details,
    verify_synthetic_signature,
)

router = APIRouter(tags=["internal"])
logger = get_logger(__name__)


@router.post("/internal/synthetic-runs")
async def ingest_synthetic_run_route(
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Verify and append one signed synthetic production smoke run."""
    secret = configured_synthetic_check_secret()
    if not secret:
        logger.error("Synthetic check ingest secret is not configured or invalid")
        raise HTTPException(
            status_code=503,
            detail="Synthetic check ingestion is not configured",
        )

    raw_body = await request.body()
    timestamp = request.headers.get(SYNTHETIC_TIMESTAMP_HEADER)
    signature = request.headers.get(SYNTHETIC_SIGNATURE_HEADER)
    if not verify_synthetic_signature(
        raw_body,
        timestamp=timestamp,
        signature=signature,
        secret=secret,
    ):
        logger.warning("Synthetic check ingest rejected: invalid or replayed signature")
        raise HTTPException(status_code=401, detail="Invalid synthetic run signature")

    try:
        body_text = raw_body.decode("utf-8")
        payload = SyntheticRunIngestRequest.model_validate_json(body_text)
    except UnicodeDecodeError:
        raise HTTPException(
            status_code=422,
            detail=[{"loc": ["body"], "msg": "Body must be UTF-8 JSON", "type": "value_error"}],
        ) from None
    except ValidationError as exc:
        raise HTTPException(
            status_code=422,
            detail=validation_error_details(exc),
        ) from None

    try:
        summary = await ingest_synthetic_run(db, payload)
        await db.commit()
    except Exception as exc:
        await db.rollback()
        logger.error(
            "Synthetic check ingestion failed (%s)", type(exc).__name__
        )
        raise HTTPException(
            status_code=503,
            detail="Synthetic check ingestion unavailable",
        ) from None
    return summary
