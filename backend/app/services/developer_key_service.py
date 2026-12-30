"""Developer API key management and public API rate limiting."""

from __future__ import annotations

import hashlib
import secrets
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..core.config import get_developer_api_daily_limit
from ..core.logging import get_logger
from ..core.redis import get_redis_cache_client
from ..database.models import DeveloperAPIKey

logger = get_logger(__name__)

# The daily counter is also the source for the 7-day usage history. A plain
# 24-hour TTL expires a day's counter 24 hours after its first request, so the
# history silently lost the previous day at the same time of day. Keep counters
# for the whole history window plus one day of clock skew.
USAGE_RETENTION_DAYS = 8
USAGE_KEY_TTL_SECONDS = USAGE_RETENTION_DAYS * 86400

# INCR and EXPIRE must apply together: a process that dies between them leaves a
# counter with no expiry, which then resets the developer's daily budget at a
# random time. Expire on every increment so a counter repaired from the legacy
# 24-hour TTL also gains the full retention window.
_CONSUME_DAILY_USAGE = """
local count = redis.call('INCR', KEYS[1])
redis.call('EXPIRE', KEYS[1], ARGV[1])
return count
"""

# The developer dashboard polls the usage endpoint on page load. Seven daily
# counters are already fetched in one MGET, but a short process-local snapshot
# removes even that round trip for repeat/refreshed loads. Five seconds keeps
# the displayed budget honest while an API call in another worker still has to
# wait at most one TTL for the dashboard to catch up.
USAGE_HISTORY_CACHE_SECONDS = 5.0
_USAGE_HISTORY_CACHE_MAX_ENTRIES = 512
_usage_history_cache: dict[tuple[str, int], tuple[float, tuple[Dict[str, Any], ...]]] = {}


def _prune_usage_history_cache(now: float) -> None:
    """Keep the small process-local usage cache bounded under many users."""
    if len(_usage_history_cache) < _USAGE_HISTORY_CACHE_MAX_ENTRIES:
        return
    for key, (expires_at, _) in list(_usage_history_cache.items()):
        if expires_at <= now:
            _usage_history_cache.pop(key, None)
    while len(_usage_history_cache) >= _USAGE_HISTORY_CACHE_MAX_ENTRIES:
        oldest = min(_usage_history_cache, key=lambda key: _usage_history_cache[key][0])
        _usage_history_cache.pop(oldest, None)


def rate_limit_headers(limit: int, count: int) -> dict[str, str]:
    """Return both conventional and IETF-style developer budget headers."""
    remaining = max(0, int(limit) - int(count))
    now = datetime.now(timezone.utc)
    reset_at = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    reset_seconds = max(1, int((reset_at - now).total_seconds()))
    return {
        "X-RateLimit-Limit": str(int(limit)),
        "X-RateLimit-Remaining": str(remaining),
        "X-RateLimit-Reset": str(reset_seconds),
        "X-RateLimit-Window": "86400",
        "RateLimit-Limit": str(int(limit)),
        "RateLimit-Remaining": str(remaining),
        "RateLimit-Reset": str(reset_seconds),
    }


class DeveloperKeyService:
    """Helpers for generating, verifying, and metering developer API keys."""

    DEFAULT_SCOPES = ["compile", "optimize", "ats", "export"]
    MAX_KEYS_PER_USER = 5

    def generate_api_key(self) -> tuple[str, str, str]:
        """Return (full_key, key_hash, key_prefix)."""
        random_part = secrets.token_urlsafe(32)
        full_key = f"lx_sk_{random_part}"
        key_hash = hashlib.sha256(full_key.encode("utf-8")).hexdigest()
        key_prefix = full_key[:16]
        return full_key, key_hash, key_prefix

    async def verify_api_key(
        self,
        key: str,
        db: AsyncSession,
    ) -> Optional[DeveloperAPIKey]:
        """Return the matching active key record if valid."""
        if not key or not key.startswith("lx_sk_"):
            return None

        key_hash = hashlib.sha256(key.encode("utf-8")).hexdigest()
        result = await db.execute(
            select(DeveloperAPIKey).where(
                DeveloperAPIKey.key_hash == key_hash,
                DeveloperAPIKey.is_active.is_(True),
            )
        )
        return result.scalar_one_or_none()

    async def touch_usage(self, api_key: DeveloperAPIKey, db: AsyncSession) -> None:
        """Update key last-used timestamps and aggregate request count."""
        api_key.last_used_at = datetime.now(timezone.utc)
        api_key.request_count = int(api_key.request_count or 0) + 1
        await db.commit()
        from ..core.surface_context import record_surface_metered_request

        record_surface_metered_request(1)

    async def consume_rate_limit(self, user_id: str, plan_id: str) -> Dict[str, Any]:
        """Atomically consume one daily request and report whether it is allowed."""
        limit = get_developer_api_daily_limit(plan_id)

        try:
            redis = await get_redis_cache_client()
            today = datetime.now(timezone.utc).strftime("%Y%m%d")
            key = f"developer_api:usage:{user_id}:{today}"
            count = int(
                await redis.eval(_CONSUME_DAILY_USAGE, 1, key, USAGE_KEY_TTL_SECONDS)
            )
            # A metered request changed today's total; drop the cached
            # dashboard snapshot so the next `/developer/usage` reflects it.
            self.invalidate_usage_history(user_id)
            return {"allowed": count <= limit, "count": count, "limit": limit}
        except Exception as exc:
            # Fail CLOSED: if we cannot account for usage (Redis down), deny the
            # request rather than granting unmetered access to metered endpoints.
            logger.error(
                "Developer API rate-limit unavailable (Redis error), failing closed",
                extra={"error_type": type(exc).__name__},
            )
            return {"allowed": False, "count": limit, "limit": limit, "unavailable": True}

    def invalidate_usage_history(self, user_id: str) -> None:
        """Drop a user's cached usage snapshot after a metered request."""
        for key in [key for key in _usage_history_cache if key[0] == user_id]:
            _usage_history_cache.pop(key, None)

    async def get_usage_history(
        self,
        user_id: str,
        days: int = 7,
        *,
        ttl_seconds: float = 0.0,
    ) -> list[Dict[str, Any]]:
        """Return daily public API request counts for the most recent N days.

        ``ttl_seconds`` opts into a short process-local snapshot. The default
        stays uncached so internal callers and tests always observe Redis.
        """
        now = time.monotonic()
        cache_key = (user_id, days)
        if ttl_seconds > 0:
            cached = _usage_history_cache.get(cache_key)
            if cached and cached[0] > now:
                return [dict(point) for point in cached[1]]
            if cached:
                _usage_history_cache.pop(cache_key, None)

        history: list[Dict[str, Any]] = []

        try:
            redis = await get_redis_cache_client()
        except Exception as exc:
            logger.warning("Developer API usage history unavailable", extra={"error_type": type(exc).__name__})
            redis = None

        today = datetime.now(timezone.utc).date()
        day_values = [today - timedelta(days=offset) for offset in range(days - 1, -1, -1)]
        counts: list[int] = [0] * days
        if redis is not None:
            keys = [f"developer_api:usage:{user_id}:{day.strftime('%Y%m%d')}" for day in day_values]
            try:
                # One MGET replaces seven sequential GETs. This endpoint is on the
                # developer dashboard's hot path and a per-day loop added a full
                # Redis round trip per point.
                raw_values = await redis.mget(keys)
                counts = [int(raw or 0) for raw in (raw_values or [])]
                if len(counts) < days:
                    counts.extend([0] * (days - len(counts)))
            except Exception as exc:
                logger.warning(
                    "Developer API usage history read unavailable (%s)", type(exc).__name__
                )
                counts = [0] * days

        for day, count in zip(day_values, counts, strict=False):
            history.append({"date": day.isoformat(), "count": count})

        if ttl_seconds > 0:
            _prune_usage_history_cache(now)
            _usage_history_cache[cache_key] = (
                now + ttl_seconds,
                tuple(dict(point) for point in history),
            )
        return history

    async def get_usage_snapshot(self, user_id: str, plan_id: str) -> Dict[str, Any]:
        """Return today's used/remaining budget without consuming a request."""
        limit = get_developer_api_daily_limit(plan_id)
        today = datetime.now(timezone.utc).strftime("%Y%m%d")
        count = 0
        try:
            redis = await get_redis_cache_client()
            raw = await redis.get(f"developer_api:usage:{user_id}:{today}")
            count = int(raw or 0)
        except Exception as exc:
            logger.warning("Developer API usage snapshot unavailable", extra={"error_type": type(exc).__name__})
        return {"limit": limit, "count": count, "remaining": max(0, limit - count)}


developer_key_service = DeveloperKeyService()
