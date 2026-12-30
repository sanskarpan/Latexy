"""Shared Redis fixed-window rate limiting helpers.

All per-route limiters use this single atomic Lua script so counter increments
and expiry are never duplicated or implemented with a check-then-set race.
The helper is intentionally fail-open: a Redis outage must not take down a
user-facing write path. Identities are hashed before they become Redis keys so
raw user ids and IP addresses are not stored there.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Sequence

from ..core.redis import get_redis_client


@dataclass(frozen=True)
class RateLimitRule:
    name: str
    limit: int
    window_seconds: int


_FIXED_WINDOW_LUA = """
local allowed = 1
for i = 1, #KEYS do
  local n = redis.call('INCR', KEYS[i])
  if n == 1 then
    redis.call('EXPIRE', KEYS[i], tonumber(ARGV[#KEYS + i]))
  end
  if n > tonumber(ARGV[i]) then
    allowed = 0
  end
end
return allowed
"""


def _identity_digest(identity: str) -> str:
    return hashlib.sha256(str(identity).encode("utf-8")).hexdigest()[:32]


async def allow_rate_limits(
    buckets: Sequence[tuple[str, str, Sequence[RateLimitRule]]],
) -> bool:
    """Return True when every bucket/rule is within its fixed window.

    Each bucket is ``(scope_kind, identity, rules)``. The keys for all rules
    are checked in one Lua call. Any Redis failure fails open and returns True.
    """

    keys: list[str] = []
    limits: list[int] = []
    windows: list[int] = []
    for kind, identity, rules in buckets:
        digest = _identity_digest(identity)
        for rule in rules:
            keys.append(f"ratelimit:{kind}:{rule.name}:{digest}")
            limits.append(max(1, int(rule.limit)))
            windows.append(max(1, int(rule.window_seconds)))
    if not keys:
        return True
    try:
        redis = await get_redis_client()
    except Exception:
        return True
    try:
        result = await redis.eval(
            _FIXED_WINDOW_LUA,
            len(keys),
            *keys,
            *limits,
            *windows,
        )
        return int(result) == 1
    except Exception:
        return True
