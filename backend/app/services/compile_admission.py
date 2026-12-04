"""Bounded product-side admission for compile-worker dispatch.

The Modal compile worker owns a hard ``max_containers`` ceiling. This module
keeps an accepted-jobs registry in Redis so the API never puts more work in
front of that ceiling than the configured backlog allows.

Only opaque job ids and timestamps are stored. No source, user, document,
provider or credential value is ever written or returned. Reservations are
idempotent per job id: reserving or starting the same job twice cannot consume
two slots or dispatch two workers. A reservation that outlives the TTL is
treated as abandoned and pruned by the next decision.

The registry is advisory backpressure, not a correctness fence. Exactly-once
finalization still belongs to ``JobFinalization``/the lifecycle lease, so a
Redis outage fails open and never changes a terminal decision.
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any

from ..core.config import settings
from ..core.engine_capacity import compile_pool_options
from ..core.logging import get_logger
from ..core.observability import (
    observe_compile_queue_wait,
    record_compile_acquisition,
    record_compile_admission_decision,
    set_compile_admission_gauges,
)

logger = get_logger(__name__)

QUEUE_KEY = "latexy:compile:admission:queue"
ACTIVE_KEY = "latexy:compile:admission:active"
ACQUISITIONS_KEY = "latexy:compile:admission:acquisitions"

# Atomic reservation. It prunes abandoned entries, treats an existing job as
# idempotent, and only appends when the combined queue + in-flight count is
# below the configured ceiling.
_RESERVE_SCRIPT = """
local queue_key = KEYS[1]
local active_key = KEYS[2]
local now = tonumber(ARGV[1])
local ttl = tonumber(ARGV[2])
local max_total = tonumber(ARGV[3])
local job_id = ARGV[4]

redis.call('ZREMRANGEBYSCORE', queue_key, '-inf', now - ttl)
redis.call('ZREMRANGEBYSCORE', active_key, '-inf', now - ttl)

local queue_rank = redis.call('ZRANK', queue_key, job_id)
if queue_rank then
  return {1, 1, queue_rank, redis.call('ZCARD', queue_key), redis.call('ZCARD', active_key), 0}
end
if redis.call('ZSCORE', active_key, job_id) then
  return {1, 1, -1, redis.call('ZCARD', queue_key), redis.call('ZCARD', active_key), 0}
end

local queue_depth = redis.call('ZCARD', queue_key)
local in_flight = redis.call('ZCARD', active_key)
if queue_depth + in_flight >= max_total then
  return {0, 0, -1, queue_depth, in_flight, 1}
end

redis.call('ZADD', queue_key, now, job_id)
return {1, 0, redis.call('ZRANK', queue_key, job_id), queue_depth + 1, in_flight, 0}
"""

# Move a job from waiting to in-flight. The previous queue score is returned so
# the caller can observe the true reservation-to-start wait exactly once.
_MARK_STARTED_SCRIPT = """
local score = redis.call('ZSCORE', KEYS[1], ARGV[1])
redis.call('ZREM', KEYS[1], ARGV[1])
redis.call('ZADD', KEYS[2], ARGV[2], ARGV[1])
if score then
  return tonumber(score)
end
return -1
"""


@dataclass(frozen=True)
class CompileAdmissionDecision:
    """One bounded admission decision; safe to include in an API response."""

    allowed: bool
    reason: str
    queue_position: int | None
    queue_depth: int
    in_flight: int
    max_queue_depth: int
    max_in_flight: int
    max_pending: int
    retry_after_seconds: int | None
    already_reserved: bool = False

    def public_dict(self) -> dict[str, Any]:
        return {
            "allowed": self.allowed,
            "reason": self.reason,
            "queue_position": self.queue_position,
            "queue_depth": self.queue_depth,
            "in_flight": self.in_flight,
            "max_queue_depth": self.max_queue_depth,
            "max_in_flight": self.max_in_flight,
            "max_pending": self.max_pending,
            "retry_after_seconds": self.retry_after_seconds,
        }


def _int_result(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _capacity_limits() -> tuple[int, int, int]:
    """Return ``(max_in_flight, max_queue_depth, max_pending)``.

    The in-flight ceiling is the same configured ``max_containers`` value the
    Modal decorator received. The waiting backlog is the product-side setting,
    so a deployment can tune queueing separately from pool size.
    """
    pool = compile_pool_options()
    max_in_flight = max(1, int(pool.get("max_containers", 1)))
    max_queue_depth = max(0, int(settings.COMPILE_ADMISSION_MAX_QUEUE_DEPTH))
    return max_in_flight, max_queue_depth, max_in_flight + max_queue_depth


def spawn_backlog(queue_depth: int, in_flight: int, max_in_flight: int) -> int:
    """Waiting jobs that cannot start even with the whole pool allocated."""
    available = max(0, int(max_in_flight) - int(in_flight))
    return max(0, int(queue_depth) - available)


def _decision(
    *,
    allowed: bool,
    reason: str,
    queue_position: int | None,
    queue_depth: int,
    in_flight: int,
    max_in_flight: int,
    max_queue_depth: int,
    max_pending: int,
    retry_after_seconds: int | None,
    already_reserved: bool = False,
) -> CompileAdmissionDecision:
    return CompileAdmissionDecision(
        allowed=allowed,
        reason=reason,
        queue_position=queue_position,
        queue_depth=queue_depth,
        in_flight=in_flight,
        max_queue_depth=max_queue_depth,
        max_in_flight=max_in_flight,
        max_pending=max_pending,
        retry_after_seconds=retry_after_seconds,
        already_reserved=already_reserved,
    )


def _record_decision(decision: CompileAdmissionDecision) -> None:
    try:
        record_compile_admission_decision(decision.reason)
        set_compile_admission_gauges(
            queue_depth=decision.queue_depth,
            in_flight=decision.in_flight,
            spawn_backlog=spawn_backlog(
                decision.queue_depth, decision.in_flight, decision.max_in_flight,
            ),
        )
    except Exception:  # noqa: BLE001 - metrics must never block admission
        pass


async def reserve_compile_admission_async(
    redis_client: Any,
    job_id: str,
    *,
    now: float | None = None,
) -> CompileAdmissionDecision:
    """Reserve one compile slot or report the bounded rejection.

    Fails open on a Redis error: the lifecycle/dispatch path below is the
    correctness fence and will fail closed if Redis is genuinely unavailable.
    """
    try:
        max_in_flight, max_queue_depth, max_pending = _capacity_limits()
    except Exception as exc:  # noqa: BLE001 - invalid deploy config must not 500 submits
        logger.warning(
            "Compile admission configuration invalid; allowing dispatch",
            extra={"error_type": type(exc).__name__},
        )
        decision = _decision(
            allowed=True,
            reason="unavailable",
            queue_position=0,
            queue_depth=0,
            in_flight=0,
            max_in_flight=1,
            max_queue_depth=0,
            max_pending=1,
            retry_after_seconds=None,
        )
        _record_decision(decision)
        return decision

    if not settings.COMPILE_ADMISSION_ENABLED:
        decision = _decision(
            allowed=True,
            reason="disabled",
            queue_position=0,
            queue_depth=0,
            in_flight=0,
            max_in_flight=max_in_flight,
            max_queue_depth=max_queue_depth,
            max_pending=max_pending,
            retry_after_seconds=None,
        )
        _record_decision(decision)
        return decision

    timestamp = time.time() if now is None else float(now)
    try:
        raw = await redis_client.eval(
            _RESERVE_SCRIPT,
            2,
            QUEUE_KEY,
            ACTIVE_KEY,
            timestamp,
            settings.COMPILE_ADMISSION_RESERVATION_TTL_SECONDS,
            max_pending,
            job_id,
        )
    except Exception as exc:  # noqa: BLE001 - availability over backpressure
        logger.warning(
            "Compile admission registry unavailable; allowing dispatch",
            extra={"error_type": type(exc).__name__},
        )
        decision = _decision(
            allowed=True,
            reason="unavailable",
            queue_position=0,
            queue_depth=0,
            in_flight=0,
            max_in_flight=max_in_flight,
            max_queue_depth=max_queue_depth,
            max_pending=max_pending,
            retry_after_seconds=None,
        )
        _record_decision(decision)
        return decision

    allowed = bool(_int_result(raw[0])) if raw else False
    already_reserved = bool(_int_result(raw[1])) if raw else False
    queue_rank = _int_result(raw[2], -1) if raw else -1
    queue_depth = _int_result(raw[3]) if raw else 0
    in_flight = _int_result(raw[4]) if raw else 0

    if not allowed:
        decision = _decision(
            allowed=False,
            reason="queue_full",
            queue_position=None,
            queue_depth=queue_depth,
            in_flight=in_flight,
            max_in_flight=max_in_flight,
            max_queue_depth=max_queue_depth,
            max_pending=max_pending,
            retry_after_seconds=settings.COMPILE_ADMISSION_RETRY_AFTER_SECONDS,
        )
    else:
        decision = _decision(
            allowed=True,
            reason="already_reserved" if already_reserved else "admitted",
            queue_position=(queue_rank + 1) if queue_rank >= 0 else 0,
            queue_depth=queue_depth,
            in_flight=in_flight,
            max_in_flight=max_in_flight,
            max_queue_depth=max_queue_depth,
            max_pending=max_pending,
            retry_after_seconds=None,
            already_reserved=already_reserved,
        )
    _record_decision(decision)
    return decision


async def release_compile_admission_async(redis_client: Any, job_id: str) -> None:
    """Release a reservation that never reached a worker. Idempotent."""
    try:
        await redis_client.zrem(QUEUE_KEY, job_id)
        await redis_client.zrem(ACTIVE_KEY, job_id)
    except Exception as exc:  # noqa: BLE001 - TTL prunes abandoned entries
        logger.warning(
            "Compile admission release failed",
            extra={"error_type": type(exc).__name__},
        )


def mark_compile_started_sync(
    redis_client: Any,
    job_id: str,
    *,
    now: float | None = None,
) -> float | None:
    """Move an admitted job to in-flight and return its queue wait, if known.

    Idempotent for duplicate delivery: the job appears at most once in each
    registry, and an unknown (legacy) job is simply added to the in-flight set.
    """
    if not settings.COMPILE_ADMISSION_ENABLED:
        return None
    timestamp = time.time() if now is None else float(now)
    try:
        started_at = redis_client.eval(
            _MARK_STARTED_SCRIPT,
            2,
            QUEUE_KEY,
            ACTIVE_KEY,
            job_id,
            timestamp,
        )
    except Exception as exc:  # noqa: BLE001 - diagnostics/backpressure only
        logger.warning(
            "Compile admission start marker failed",
            extra={"error_type": type(exc).__name__},
        )
        return None
    try:
        wait = float(started_at)
    except (TypeError, ValueError):
        return None
    if wait < 0:
        return None
    waited = max(0.0, timestamp - wait)
    try:
        observe_compile_queue_wait(waited)
    except Exception:  # noqa: BLE001
        pass
    return waited


def release_compile_admission_sync(redis_client: Any, job_id: str) -> None:
    """Release an in-flight or waiting job. Idempotent and never raises."""
    try:
        redis_client.zrem(QUEUE_KEY, job_id)
        redis_client.zrem(ACTIVE_KEY, job_id)
    except Exception as exc:  # noqa: BLE001 - TTL prunes abandoned entries
        logger.warning(
            "Compile admission release failed",
            extra={"error_type": type(exc).__name__},
        )


def record_compile_acquisition_sync(redis_client: Any, *, cold: bool) -> None:
    """Count one cold or warm container acquisition (bounded hash fields)."""
    kind = "cold" if cold else "warm"
    try:
        redis_client.hincrby(ACQUISITIONS_KEY, kind, 1)
    except Exception as exc:  # noqa: BLE001 - health enrichment only
        logger.warning(
            "Compile acquisition counter failed",
            extra={"error_type": type(exc).__name__},
        )
    try:
        record_compile_acquisition(kind)
    except Exception:  # noqa: BLE001
        pass


async def compile_admission_snapshot_async(redis_client: Any) -> dict[str, Any]:
    """Return the bounded health payload for compile admission."""
    try:
        max_in_flight, max_queue_depth, max_pending = _capacity_limits()
        pool = compile_pool_options()
    except Exception as exc:  # noqa: BLE001 - health must remain available
        logger.warning(
            "Compile admission configuration invalid",
            extra={"error_type": type(exc).__name__},
        )
        return {
            "available": False,
            "enabled": bool(settings.COMPILE_ADMISSION_ENABLED),
            "error": "invalid_compile_pool_configuration",
        }

    snapshot: dict[str, Any] = {
        "available": True,
        "enabled": bool(settings.COMPILE_ADMISSION_ENABLED),
        "queue_depth": 0,
        "in_flight": 0,
        "spawn_backlog": 0,
        "oldest_queue_wait_seconds": None,
        "max_queue_depth": max_queue_depth,
        "max_in_flight": max_in_flight,
        "max_pending": max_pending,
        "retry_after_seconds": settings.COMPILE_ADMISSION_RETRY_AFTER_SECONDS,
        "acquisitions": {"warm": 0, "cold": 0},
        "pool": {
            "min_containers": int(pool.get("min_containers", 0)),
            "buffer_containers": int(pool.get("buffer_containers", 0)),
            "max_containers": max_in_flight,
            "scaledown_window": int(pool.get("scaledown_window", 0)),
            "region": pool.get("region"),
            "cpu": float(pool.get("cpu", 0)),
            "memory": int(pool.get("memory", 0)),
            # Descriptive aliases retained for the public health contract.
            "cpu_cores": float(pool.get("cpu", 0)),
            "memory_mib": int(pool.get("memory", 0)),
        },
    }
    if not snapshot["enabled"]:
        return snapshot

    try:
        cutoff = time.time() - settings.COMPILE_ADMISSION_RESERVATION_TTL_SECONDS
        pipeline = redis_client.pipeline()
        pipeline.zremrangebyscore(QUEUE_KEY, "-inf", cutoff)
        pipeline.zremrangebyscore(ACTIVE_KEY, "-inf", cutoff)
        pipeline.zcard(QUEUE_KEY)
        pipeline.zcard(ACTIVE_KEY)
        pipeline.zrange(QUEUE_KEY, 0, 0, withscores=True)
        pipeline.hgetall(ACQUISITIONS_KEY)
        _, _, queue_depth, in_flight, oldest, acquisitions = await pipeline.execute()
    except Exception as exc:  # noqa: BLE001 - health enrichment only
        logger.warning(
            "Compile admission snapshot failed",
            extra={"error_type": type(exc).__name__},
        )
        snapshot["available"] = False
        return snapshot

    queue_depth = _int_result(queue_depth)
    in_flight = _int_result(in_flight)
    oldest_wait = None
    if oldest:
        try:
            first_score = float(oldest[0][1])
            oldest_wait = max(0.0, time.time() - first_score)
        except (TypeError, ValueError, IndexError):
            oldest_wait = None
    warm = _int_result((acquisitions or {}).get("warm"))
    cold = _int_result((acquisitions or {}).get("cold"))

    snapshot.update({
        "queue_depth": queue_depth,
        "in_flight": in_flight,
        "spawn_backlog": spawn_backlog(queue_depth, in_flight, max_in_flight),
        "oldest_queue_wait_seconds": oldest_wait,
        "acquisitions": {"warm": warm, "cold": cold},
    })
    try:
        set_compile_admission_gauges(
            queue_depth=queue_depth,
            in_flight=in_flight,
            spawn_backlog=snapshot["spawn_backlog"],
        )
    except Exception:  # noqa: BLE001
        pass
    return snapshot
