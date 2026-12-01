"""Developer API key management and public API rate limiting."""

from __future__ import annotations

import hashlib
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..core.config import get_developer_api_daily_limit
from ..core.logging import get_logger
from ..core.redis import get_redis_cache_client
from ..database.models import DeveloperAPIKey

logger = get_logger(__name__)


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

    async def consume_rate_limit(self, user_id: str, plan_id: str) -> Dict[str, Any]:
        """Atomically consume one daily request and report whether it is allowed."""
        limit = get_developer_api_daily_limit(plan_id)

        try:
            redis = await get_redis_cache_client()
            today = datetime.now(timezone.utc).strftime("%Y%m%d")
            key = f"developer_api:usage:{user_id}:{today}"
            count = await redis.incr(key)
            if count == 1:
                await redis.expire(key, 86400)
            return {"allowed": count <= limit, "count": int(count), "limit": limit}
        except Exception as exc:
            # Fail CLOSED: if we cannot account for usage (Redis down), deny the
            # request rather than granting unmetered access to metered endpoints.
            logger.error(
                "Developer API rate-limit unavailable (Redis error), failing closed",
                extra={"error_type": type(exc).__name__},
            )
            return {"allowed": False, "count": limit, "limit": limit, "unavailable": True}

    async def get_usage_history(self, user_id: str, days: int = 7) -> list[Dict[str, Any]]:
        """Return daily public API request counts for the most recent N days."""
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
