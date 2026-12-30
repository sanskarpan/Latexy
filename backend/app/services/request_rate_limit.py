"""Reusable fixed-window rate limiting for first-party request endpoints.

Both user and spoof-resistant peer-IP buckets are checked atomically in Redis
and the check fails OPEN when Redis is unavailable so a cache outage cannot
block feature submissions or votes.
"""

from __future__ import annotations

import hashlib

from fastapi import Request

from ..core import redis as redis_module
from ..core.logging import get_logger
from ..middleware.rate_limiting import client_ip_id

logger = get_logger(__name__)

# Kept as a module attribute so tests can replace either this symbol or
# ``app.core.redis.get_redis_cache_client``; both fail-open paths are covered.
get_redis_cache_client = redis_module.get_redis_cache_client
_ORIGINAL_GETTER = get_redis_cache_client


async def _redis_cache_client():
    local = globals()["get_redis_cache_client"]
    if local is not _ORIGINAL_GETTER:
        return await local()
    return await redis_module.get_redis_cache_client()

_LUA_INCR_EXPIRE_PAIR_LIMIT = """
local user_count = redis.call('INCR', KEYS[1])
if user_count == 1 then
  redis.call('EXPIRE', KEYS[1], ARGV[1])
end
local ip_count = redis.call('INCR', KEYS[2])
if ip_count == 1 then
  redis.call('EXPIRE', KEYS[2], ARGV[1])
end
if user_count > tonumber(ARGV[2]) or ip_count > tonumber(ARGV[3]) then
  return 0
end
return 1
"""


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:32]


async def allow_fixed_window_rate_limit(
    request: Request,
    *,
    bucket: str,
    user_id: str | None,
    user_limit: int,
    ip_limit: int,
    window_seconds: int,
) -> bool:
    """Return True when both the user and IP buckets are within their limits.

    Redis failures are logged by type only and fail open (True).
    """
    try:
        redis = await _redis_cache_client()
        user_key = f"ratelimit:{bucket}:user:{_digest(user_id or 'anonymous')}"
        ip_key = f"ratelimit:{bucket}:ip:{_digest(client_ip_id(request))}"
        allowed = await redis.eval(
            _LUA_INCR_EXPIRE_PAIR_LIMIT,
            2,
            user_key,
            ip_key,
            int(window_seconds),
            int(user_limit),
            int(ip_limit),
        )
        return bool(int(allowed))
    except Exception as exc:  # pragma: no cover - exercised via monkeypatch tests
        logger.warning(
            "Feature request rate-limit check failed open (%s)", type(exc).__name__
        )
        return True
