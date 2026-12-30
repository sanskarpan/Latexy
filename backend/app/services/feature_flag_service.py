"""Feature flag service — runtime control of platform restrictions.

Product capabilities delegate to entitlement_service and bypass all caches.
The following legacy access modes apply only to the operational flags:
- Async get_flag(key, db): DB-backed with a 60s in-memory TTL cache. Used by FastAPI routes.
  The billing sales flag always reads the database and fails closed on read errors.
- Sync sync_get_flag(key): reads Redis key latexy:feature_flags:{key} ("1"/"0").
  Current Celery callers use task_priority and compile_timeouts and retain the
  legacy True fallback if Redis is unavailable or a key is absent.

Admin-only application-outcome flags (APPLICATION_OUTCOME_FLAGS) are read from
the DB with no cache and fail closed for missing rows/errors; sync reads fail
closed too.

On update: write DB → set Redis key → clear in-memory cache.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Dict, Tuple

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..core.feature_registry import feature_ancestry, get_feature
from ..database.models import FeatureFlag

logger = logging.getLogger(__name__)

# In-memory cache: key → (enabled: bool, expires_at: float)
_cache: Dict[str, Tuple[bool, float]] = {}
_sync_cache: Dict[str, Tuple[bool, float]] = {}
_CACHE_TTL = 60  # seconds

# Process-local synchronous Redis for flag reads from FastAPI helpers. Creating
# a connection per read cost ~2-3 s across get_task_priority/get_compile_timeout
# on the dispatch path; reuse one bounded client and keep the 60 s flag cache.
_sync_redis = None
_sync_redis_lock = threading.Lock()
_sync_redis_checked_at = 0.0
_SYNC_REDIS_HEALTH_SECONDS = 60.0

REDIS_KEY_PREFIX = "latexy:feature_flags:"
OPERATIONAL_FLAGS = frozenset({"trial_limits", "deep_analysis_trial", "compile_timeouts", "task_priority", "billing", "upgrade_ctas"})
# Admin-only application-outcome gates. They are deliberately excluded from
# OPERATIONAL_FLAGS so experiment assignment/exposure metadata keeps its exact
# six-key runtime contract. Unlike operational flags they are never cached or
# published to Redis: every read is authoritative from the database and any
# missing row/read failure fails closed.
APPLICATION_OUTCOME_FLAGS = frozenset({
    "tracker_candidate_outcomes",
    "tracker_candidate_signal",
    "tracker_employer_outcomes",
})
RUNTIME_FLAGS = OPERATIONAL_FLAGS | APPLICATION_OUTCOME_FLAGS


def _get_sync_redis():
    """Return one process-local Redis client for synchronous flag reads."""
    global _sync_redis, _sync_redis_checked_at

    with _sync_redis_lock:
        now = time.monotonic()
        if _sync_redis is not None and now - _sync_redis_checked_at < _SYNC_REDIS_HEALTH_SECONDS:
            return _sync_redis
        if _sync_redis is not None:
            try:
                _sync_redis.ping()
            except Exception:
                try:
                    _sync_redis.close()
                except Exception:
                    pass
                _sync_redis = None
        if _sync_redis is None:
            import redis as _redis

            from ..core.config import settings

            _sync_redis = _redis.from_url(
                settings.REDIS_URL,
                decode_responses=True,
                socket_connect_timeout=1,
                socket_timeout=1,
                max_connections=2,
            )
            _sync_redis.ping()
        _sync_redis_checked_at = now
        return _sync_redis


def _reset_sync_redis() -> None:
    global _sync_redis
    with _sync_redis_lock:
        if _sync_redis is not None:
            try:
                _sync_redis.close()
            except Exception:
                pass
        _sync_redis = None


class FeatureFlagService:
    # ---------------------------------------------------------------- #
    #  Async access (FastAPI routes)                                    #
    # ---------------------------------------------------------------- #

    async def get_flag(self, key: str, db: AsyncSession) -> bool:
        """Return whether the flag is enabled; billing sales admission is uncached."""
        feature = get_feature(key)
        if feature is not None:
            if not feature.gateable:
                return True
            from .entitlement_service import entitlement_service
            try:
                blob = await entitlement_service._get_blob()
                return all(blob["kill"].get(item.key) is True for item in feature_ancestry(key) if item.gateable)
            except Exception:
                return False
        if key in APPLICATION_OUTCOME_FLAGS:
            # Admin-only gates must observe an immediate off/on change and fail
            # closed when the row is absent or the database is unavailable.
            try:
                result = await db.execute(
                    select(FeatureFlag.enabled).where(FeatureFlag.key == key)
                )
                row = result.scalar_one_or_none()
                return bool(row) if row is not None else False
            except Exception as exc:
                logger.warning(
                    "feature_flag_service.get_flag application outcome DB error",
                    extra={"error_type": type(exc).__name__},
                )
                try:
                    await db.rollback()
                except Exception:
                    pass
                return False
        if key not in OPERATIONAL_FLAGS:
            return False
        billing_gate = key == "billing"
        if billing_gate:
            # Billing controls whether new paid purchases may start. Do not let
            # another API worker's cached "on" value outlive a committed pause.
            _cache.pop(key, None)
        else:
            now = time.monotonic()
            cached = _cache.get(key)
            if cached and cached[1] > now:
                return cached[0]

        try:
            result = await db.execute(
                select(FeatureFlag.enabled).where(FeatureFlag.key == key)
            )
            row = result.scalar_one_or_none()
            # Preserve the legacy default for other operational flags. Without
            # an authoritative billing row, new paid sales remain closed.
            enabled = row if row is not None else not billing_gate
            if not billing_gate:
                _cache[key] = (enabled, now + _CACHE_TTL)
            return enabled
        except Exception as exc:
            logger.warning("feature_flag_service.get_flag DB error", extra={"error_type": type(exc).__name__})
            try:
                await db.rollback()
            except Exception:
                pass
            # Keep legacy operational-flag behavior, but never admit a sale
            # when the authoritative billing read failed.
            return False if billing_gate else True

    async def get_all_flags(self, db: AsyncSession):
        """Return all FeatureFlag rows."""
        result = await db.execute(select(FeatureFlag))
        return result.scalars().all()

    async def update_flag(
        self, key: str, enabled: bool, db: AsyncSession, *, commit: bool = True,
    ) -> FeatureFlag:
        """Update a flag in DB, push to Redis, and clear in-memory cache."""
        feature = get_feature(key)
        if feature is not None:
            if not feature.gateable:
                raise KeyError(f"Always-on capability: {key!r}")
            from .entitlement_service import entitlement_service
            await entitlement_service.set_global_disabled(key, not enabled, db, commit=commit)
            result = await db.execute(select(FeatureFlag).where(FeatureFlag.key == key))
            flag = result.scalar_one()
            if commit:
                await db.refresh(flag)
            return flag
        result = await db.execute(
            select(FeatureFlag).where(FeatureFlag.key == key)
        )
        flag = result.scalar_one_or_none()
        if flag is None:
            raise KeyError(f"Unknown feature flag: {key!r}")

        flag.enabled = enabled
        if commit:
            await db.commit()
            await db.refresh(flag)
        else:
            await db.flush()

        # Clear local cache immediately. When the caller defers the DB commit
        # for an audit write, the route calls sync_flag_cache after committing.
        _cache.pop(key, None)
        _sync_cache.pop(key, None)
        if commit:
            await self._push_to_redis(key, enabled)

        return flag

    async def sync_flag_cache(self, key: str, enabled: bool) -> None:
        """Publish a committed operational flag to Redis workers."""
        _cache.pop(key, None)
        _sync_cache.pop(key, None)
        await self._push_to_redis(key, enabled)

    # ---------------------------------------------------------------- #
    #  Sync access (Celery workers)                                     #
    # ---------------------------------------------------------------- #

    def sync_get_flag(self, key: str) -> bool:
        """Read flag from Redis (sync). Falls back to True if unavailable.

        Tries the worker-local Redis client first (Celery context), then falls
        back to a fresh sync connection using settings.REDIS_URL so callers
        outside Celery workers (e.g. FastAPI route helpers) also get live values.
        """
        feature = get_feature(key)
        if feature is not None:
            if not feature.gateable:
                return True
            from .entitlement_service import entitlement_service
            try:
                blob = entitlement_service._sync_get_blob()
                return all(blob["kill"].get(item.key) is True for item in feature_ancestry(key) if item.gateable)
            except Exception:
                return False
        if key in APPLICATION_OUTCOME_FLAGS:
            # No Redis mirror exists for admin-only outcome gates; synchronous
            # callers must never optimistically enable one.
            return False
        if key not in OPERATIONAL_FLAGS:
            return False
        redis_key = f"{REDIS_KEY_PREFIX}{key}"
        now = time.monotonic()
        cacheable = key != "billing"
        if cacheable:
            cached = _sync_cache.get(key)
            if cached and cached[1] > now:
                return cached[0]

        # 1. Worker-local client (Celery context)
        worker_unavailable = False
        try:
            from ..workers.event_publisher import get_worker_redis

            val = get_worker_redis().get(redis_key)
        except Exception:
            worker_unavailable = True
        if not worker_unavailable:
            enabled = True if val is None else val == "1"
            if cacheable:
                _sync_cache[key] = (enabled, now + _CACHE_TTL)
            return enabled

        # 2. Shared process-local client (FastAPI / non-worker context)
        try:
            val = _get_sync_redis().get(redis_key)
        except Exception as exc:
            _reset_sync_redis()
            logger.debug("sync_get_flag Redis error", extra={"error_type": type(exc).__name__})
            return True  # fail open
        enabled = True if val is None else val == "1"
        if cacheable:
            _sync_cache[key] = (enabled, now + _CACHE_TTL)
        return enabled

    async def _push_to_redis(self, key: str, enabled: bool) -> None:
        """Write flag value to Redis (async, best-effort)."""
        r = None
        try:
            import redis.asyncio as aioredis

            from ..core.config import settings
            r = aioredis.from_url(settings.REDIS_URL, decode_responses=True)
            await r.set(f"{REDIS_KEY_PREFIX}{key}", "1" if enabled else "0")
        except Exception as exc:
            logger.debug("_push_to_redis error", extra={"error_type": type(exc).__name__})
        finally:
            if r is not None:
                try:
                    await r.aclose()
                except Exception as exc:
                    logger.debug("_push_to_redis Redis close error", extra={"error_type": type(exc).__name__})


# Module-level singleton
feature_flag_service = FeatureFlagService()
