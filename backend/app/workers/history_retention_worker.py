"""Scheduled plan-aware history purge.

Runs daily on the cleanup queue. The task uses its own NullPool engine because
Celery prefork workers must not reuse an event-loop-bound async pool.
"""

from __future__ import annotations

import asyncio
from typing import Any

from ..core.celery_app import celery_app
from ..core.logging import get_logger
from ..services.history_retention_service import purge_expired_history

logger = get_logger(__name__)


async def _purge(limit: int, batch_limit: int) -> dict[str, Any]:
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
            return await purge_expired_history(
                session, user_limit=limit, batch_limit=batch_limit,
            )
    finally:
        await engine.dispose()


@celery_app.task(
    bind=True,
    name="app.workers.history_retention_worker.purge_plan_history_task",
    max_retries=0,
)
def purge_plan_history_task(self, limit: int = 200, batch_limit: int = 500) -> dict[str, Any]:
    """Delete optimization/checkpoint rows outside each account's plan window."""
    try:
        return asyncio.run(_purge(limit, batch_limit))
    except Exception as exc:  # noqa: BLE001 - a scheduler probe must not crash beat
        logger.warning(
            "Scheduled plan history purge deferred",
            extra={"error_type": type(exc).__name__},
        )
        return {"users_scanned": 0, "deleted": 0, "by_plan": {}, "failed": True}
