"""Idempotent job cancellation shared by REST and WebSocket callers.

The PostgreSQL finalization arbiter is the linearization point.  Only the call
that actually transitions a job to ``cancelled`` materializes the Redis
terminal snapshot and asks the single terminal publisher for the one allowed
``job.cancelled`` event.  A repeat cancel returns the existing terminal state
without appending anything.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from typing import Any, Optional

from ..core.log_sanitize import sanitize_for_log
from ..core.logging import get_logger
from ..core.terminal_events import publish_cancel_terminal_async
from ..workers.finalization_arbiter import FinalizationOutcome
from ..workers.finalization_arbiter import request_cancel as request_cancel_finalization
from ..workers.job_lifecycle import request_cancel_async

logger = get_logger(__name__)

_JOB_TTL = 86400
_CANCEL_FLAG_TTL = 3600


@dataclass(frozen=True)
class JobCancellation:
    """Outcome of one idempotent cancellation request."""

    accepted: bool
    state: str
    message: str
    event_stream_id: Optional[str] = None

    def as_response(self) -> dict[str, Any]:
        return {
            "success": True,
            "message": self.message,
            "state": self.state,
        }


async def request_job_cancellation(
    session: Any,
    redis_client: Any,
    job_id: str,
    *,
    reason_code: str = "cancelled",
    reason: str = "Cancelled by user",
    ttl: int = _JOB_TTL,
) -> JobCancellation:
    """Linearize cancellation and publish at most one terminal event.

    The caller owns the database session only for error recovery; this helper
    commits on success and rolls back before propagating a failure.
    """
    try:
        outcome = await request_cancel_finalization(
            session,
            job_id=job_id,
            reason_code=reason_code,
        )
        await session.commit()
    except Exception:
        await session.rollback()
        raise

    if outcome is FinalizationOutcome.ALREADY_COMPLETED:
        return JobCancellation(
            accepted=False,
            state="completed",
            message="Job already completed",
        )
    if outcome is FinalizationOutcome.FAILED:
        return JobCancellation(
            accepted=False,
            state="failed",
            message="Job already reached a terminal state",
        )
    if outcome is FinalizationOutcome.FENCED:
        return JobCancellation(
            accepted=False,
            state="failed",
            message="Job already reached a terminal state",
        )
    if outcome is FinalizationOutcome.NO_ROW:
        raise RuntimeError("finalization_row_missing")
    if outcome is FinalizationOutcome.ALREADY_CANCELLED:
        # Re-materialize the snapshot defensively (a Redis restart may have
        # lost it).  The terminal marker makes this publish a no-op after the
        # normal first cancel, while healing the narrow window where the DB
        # decision committed but the publisher failed before writing the event.
        await _materialize_cancelled_snapshot(redis_client, job_id, ttl=ttl)
        event_stream_id = await publish_cancel_terminal_async(
            redis_client,
            job_id,
            reason=reason,
            ttl=ttl,
        )
        return JobCancellation(
            accepted=False,
            state="cancelled",
            message="Job already cancelled",
            event_stream_id=event_stream_id,
        )

    # First cancellation wins.  Queue-side lifecycle fencing and the durable
    # result snapshot must exist before the terminal event becomes visible.
    await redis_client.set(f"latexy:job:{job_id}:cancel", "1", ex=_CANCEL_FLAG_TTL)
    await request_cancel_async(redis_client, job_id)
    try:
        from .compile_admission import QUEUE_KEY as COMPILE_ADMISSION_QUEUE_KEY
        from .compile_admission import release_compile_admission_async

        if await redis_client.zscore(COMPILE_ADMISSION_QUEUE_KEY, job_id) is not None:
            await release_compile_admission_async(redis_client, job_id)
    except Exception:  # noqa: BLE001 - TTL prunes a missed release
        pass

    await _materialize_cancelled_snapshot(redis_client, job_id, ttl=ttl)
    event_stream_id = await publish_cancel_terminal_async(
        redis_client,
        job_id,
        reason=reason,
        ttl=ttl,
    )
    logger.info("Cancellation requested for job %s", sanitize_for_log(job_id))
    return JobCancellation(
        accepted=True,
        state="cancelled",
        message="Cancellation requested",
        event_stream_id=event_stream_id,
    )


async def _materialize_cancelled_snapshot(
    redis_client: Any,
    job_id: str,
    *,
    ttl: int,
) -> None:
    """Write the public cancelled state/result used by REST polling."""
    now = time.time()
    await redis_client.set(
        f"latexy:job:{job_id}:state",
        json.dumps(
            {
                "status": "cancelled",
                "stage": "cancelled",
                "percent": 100,
                "last_updated": now,
            }
        ),
        ex=ttl,
    )
    await redis_client.set(
        f"latexy:job:{job_id}:result",
        json.dumps({"success": False, "job_id": job_id, "cancelled": True}),
        ex=ttl,
    )
