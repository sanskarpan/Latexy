"""Best-effort Modal spawn/queue observability and cancellation state.

Production runs Modal functions directly; there is no Celery broker queue to
inspect.  The API records a spawn as soon as Modal accepts it, and the worker
removes it from the pending set when it starts executing.  This gives the
health endpoint a real (if intentionally small) backlog signal and lets the
recovery sweep cancel the abandoned Modal call instead of issuing the old,
inert Celery ``revoke``.

Everything here is advisory operational metadata.  A Redis outage must never
make a job submission fail, so every writer is best-effort.
"""

from __future__ import annotations

import threading
import time
from datetime import datetime, timezone
from typing import Any

from .logging import get_logger

logger = get_logger(__name__)

PENDING_SPAWNS_KEY = "latexy:modal:spawn:pending"
SPAWNED_TOTAL_KEY = "latexy:modal:spawn:total"
STARTED_TOTAL_KEY = "latexy:modal:spawn:started"
CALL_KEY_TEMPLATE = "latexy:job:{job_id}:modal-call"

CALL_TTL_SECONDS = 3600
COUNTER_TTL_SECONDS = 7 * 86400
# A spawn that never starts within this window is reported as stale instead of
# being silently treated as normal queue depth.
PENDING_STALE_SECONDS = 900
LIFECYCLE_TTL_SECONDS = 40 * 86400

# Boot is distinct from the worker claim: Modal has started executing the
# function, but the task has not necessarily acquired the durable lifecycle yet.
_MARK_BOOTED_SCRIPT = """
if redis.call('EXISTS', KEYS[1]) == 0 then return 0 end
local clock = redis.call('TIME')
local now = tonumber(clock[1]) + tonumber(clock[2]) / 1000000
local created = redis.call('HSETNX', KEYS[1], 'booted_at', now)
if created == 1 then redis.call('EXPIRE', KEYS[1], ARGV[1]) end
return 1
"""

_client_lock = threading.Lock()
_sync_client = None


def _get_client():
    """Return a sync Redis client for queue-database metadata."""
    global _sync_client

    # Prefer the worker process pool when it already exists; API processes fall
    # back to a lazily-created pool of their own.
    try:
        from ..workers.event_publisher import get_worker_redis

        return get_worker_redis()
    except Exception:
        pass

    with _client_lock:
        if _sync_client is None:
            import redis as sync_redis

            from .config import settings

            _sync_client = sync_redis.from_url(
                settings.REDIS_URL,
                password=settings.REDIS_PASSWORD or None,
                decode_responses=True,
                socket_connect_timeout=3,
                socket_timeout=5,
                retry_on_timeout=True,
            )
        return _sync_client


def close_modal_job_state_client() -> None:
    """Release the fallback sync client owned by this process."""
    global _sync_client
    with _client_lock:
        client = _sync_client
        _sync_client = None
    if client is not None:
        try:
            client.close()
        except Exception:
            pass


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat()


def _bounded_string(value: Any, limit: int = 255) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    if not cleaned:
        return None
    return cleaned[:limit]


def record_spawn(job_id: str, function_name: str, call_id: str | None) -> None:
    """Record one accepted Modal spawn; never raises."""
    job = _bounded_string(job_id)
    function = _bounded_string(function_name, 160)
    call = _bounded_string(call_id, 512)
    if job is None or function is None:
        return
    now = time.time()
    try:
        client = _get_client()
        pipeline = client.pipeline(transaction=False)
        pipeline.zadd(PENDING_SPAWNS_KEY, {job: now})
        if call is not None:
            call_key = CALL_KEY_TEMPLATE.format(job_id=job)
            pipeline.hset(
                call_key,
                mapping={"call_id": call, "function": function, "spawned_at": now},
            )
            pipeline.expire(call_key, CALL_TTL_SECONDS)
        pipeline.incr(SPAWNED_TOTAL_KEY)
        pipeline.expire(SPAWNED_TOTAL_KEY, COUNTER_TTL_SECONDS)
        pipeline.execute()
    except Exception as exc:  # noqa: BLE001 - observability is advisory
        logger.debug(
            "Modal spawn telemetry write failed",
            extra={"error_type": type(exc).__name__},
        )


def mark_started(job_id: str) -> None:
    """Mark an accepted spawn as executing; never raises."""
    job = _bounded_string(job_id)
    if job is None:
        return
    try:
        client = _get_client()
        pipeline = client.pipeline(transaction=False)
        pipeline.zrem(PENDING_SPAWNS_KEY, job)
        pipeline.incr(STARTED_TOTAL_KEY)
        pipeline.expire(STARTED_TOTAL_KEY, COUNTER_TTL_SECONDS)
        pipeline.execute()
        # Only stamp an existing dispatch lifecycle; a legacy/direct invocation
        # must not create an ownerless lifecycle record just to carry telemetry.
        client.eval(
            _MARK_BOOTED_SCRIPT,
            1,
            f"latexy:job:{job}:lifecycle",
            LIFECYCLE_TTL_SECONDS,
        )
    except Exception as exc:  # noqa: BLE001
        logger.debug(
            "Modal start telemetry write failed",
            extra={"error_type": type(exc).__name__},
        )


def record_finished(job_id: str) -> None:
    """Clear the cancellation handle for a worker that reached its handler."""
    job = _bounded_string(job_id)
    if job is None:
        return
    try:
        client = _get_client()
        pipeline = client.pipeline(transaction=False)
        pipeline.zrem(PENDING_SPAWNS_KEY, job)
        pipeline.delete(CALL_KEY_TEMPLATE.format(job_id=job))
        pipeline.execute()
    except Exception as exc:  # noqa: BLE001
        logger.debug(
            "Modal finish telemetry cleanup failed",
            extra={"error_type": type(exc).__name__},
        )


def cancel_modal_job_call(job_id: str) -> bool:
    """Cancel the Modal FunctionCall recorded for ``job_id``.

    Returns ``True`` only when a recorded call was cancelled by Modal.  A
    missing mapping (legacy job, Redis outage, or a completed call) is a normal
    false result; the durable fence remains the authority either way.
    """
    job = _bounded_string(job_id)
    if job is None:
        return False
    call_key = CALL_KEY_TEMPLATE.format(job_id=job)
    try:
        client = _get_client()
        raw = client.hgetall(call_key)
    except Exception as exc:  # noqa: BLE001
        logger.debug(
            "Modal call lookup failed",
            extra={"error_type": type(exc).__name__},
        )
        return False

    if isinstance(raw, dict):
        call_id = raw.get("call_id") or raw.get(b"call_id")
    else:
        call_id = None
    if isinstance(call_id, bytes):
        call_id = call_id.decode("utf-8", "replace")
    if not isinstance(call_id, str) or not call_id:
        return False

    try:
        import modal  # noqa: PLC0415 - optional outside deploy/worker runtime

        modal.FunctionCall.from_id(call_id).cancel()
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "Modal call cancellation failed",
            extra={"error_type": type(exc).__name__},
        )
        return False
    finally:
        try:
            client.zrem(PENDING_SPAWNS_KEY, job)
            client.delete(call_key)
        except Exception:  # noqa: BLE001
            pass
    return True


def _empty_snapshot(sampled: datetime) -> dict[str, Any]:
    return {
        "sampled_at": _iso(sampled),
        "pending_spawns": 0,
        "oldest_pending_age_seconds": None,
        "stale_pending_spawns": 0,
        "spawned_total": 0,
        "started_total": 0,
    }


def _non_negative_int(value: Any) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def _is_modal_deployment() -> bool:
    from .config import settings

    return (getattr(settings, "DEPLOY_TARGET", "") or "").lower() == "modal"


def spawn_snapshot() -> dict[str, Any]:
    """Return the Modal spawn backlog/freshness aggregate for ``/jobs/health``.

    Only Modal deployments produce spawn records.  Non-Modal deployments skip
    the Redis read entirely so stale legacy ``latexy:modal:spawn:*`` entries
    from a previous deployment cannot be mistaken for live backlog or add
    broker latency to the health probe.

    All reads share one pipeline roundtrip and the pending aggregate is derived
    server-side (ZCOUNT/ZRANGE 0 0) so the response stays bounded regardless of
    backlog size.
    """
    sampled = datetime.now(timezone.utc)
    snapshot = _empty_snapshot(sampled)
    if not _is_modal_deployment():
        snapshot["skipped"] = "non_modal_deployment"
        return snapshot
    try:
        client = _get_client()
        cutoff = time.time() - PENDING_STALE_SECONDS
        pipeline = client.pipeline(transaction=False)
        pipeline.zcard(PENDING_SPAWNS_KEY)
        pipeline.zcount(PENDING_SPAWNS_KEY, "-inf", cutoff)
        pipeline.zrange(PENDING_SPAWNS_KEY, 0, 0, withscores=True)
        pipeline.mget(SPAWNED_TOTAL_KEY, STARTED_TOTAL_KEY)
        pending_count, stale_count, oldest, totals = pipeline.execute()
        spawned_total, started_total = totals if isinstance(totals, (list, tuple)) and len(totals) == 2 else (0, 0)
        snapshot["spawned_total"] = _non_negative_int(spawned_total)
        snapshot["started_total"] = _non_negative_int(started_total)
        pending_count = _non_negative_int(pending_count)
        snapshot["pending_spawns"] = pending_count
        snapshot["stale_pending_spawns"] = min(pending_count, _non_negative_int(stale_count))
        if oldest:
            try:
                oldest_age = max(0.0, time.time() - float(oldest[0][1]))
            except (TypeError, ValueError, IndexError):
                oldest_age = None
            if oldest_age is not None:
                snapshot["oldest_pending_age_seconds"] = int(oldest_age)
    except Exception as exc:  # noqa: BLE001 - health enrichment only
        snapshot["error"] = "spawn_state_unavailable"
        logger.warning(
            "Modal spawn snapshot failed",
            extra={"error_type": type(exc).__name__},
        )
    return snapshot
