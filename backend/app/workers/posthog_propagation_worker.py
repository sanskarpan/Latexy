"""Scheduled PostHog CDP propagation worker (#2172).

Processes due rows in ``posthog_propagation_jobs`` with bounded retries and
backoff. Wired into the existing five-minute maintenance cadence (Celery beat
and the Modal scheduler fan-out). No PII, destination inputs or API keys are
logged or returned.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from typing import Any

from ..core.celery_app import celery_app
from ..core.logging import get_logger
from ..services import posthog_cdp_service

logger = get_logger(__name__)


async def _run_due_jobs(limit: int) -> dict[str, int]:
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    from sqlalchemy.pool import NullPool

    from ..core.config import settings
    from ..utils.db_url import normalize_database_url

    engine = create_async_engine(
        normalize_database_url(settings.DATABASE_URL), poolclass=NullPool
    )
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with factory() as session:
            return await posthog_cdp_service.process_due_jobs(
                session,
                now=datetime.now(timezone.utc),
                limit=limit,
            )
    finally:
        await engine.dispose()


@celery_app.task(
    bind=True,
    name="app.workers.posthog_propagation_worker.run_due_posthog_propagation_jobs_task",
    max_retries=0,
)
def run_due_posthog_propagation_jobs_task(self, limit: int = 25) -> dict[str, Any]:
    """Process due PostHog privacy propagation jobs."""

    try:
        return asyncio.run(_run_due_jobs(limit))
    except Exception as exc:  # noqa: BLE001 - scheduler probe must not crash beat
        logger.warning(
            "Scheduled PostHog CDP propagation sweep deferred (%s)",
            type(exc).__name__,
        )
        return {"processed": 0, "completed": 0, "retried": 0, "failed": 0}
