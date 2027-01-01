"""
Rate limiting middleware for API endpoints.
"""

import asyncio
import hashlib
import time
from typing import Optional

from fastapi import HTTPException, Request, status
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware

from ..core.config import settings
from ..core.errors import error_body
from ..core.logging import get_logger
from ..core.redis import redis_manager
from ..services.rate_limit_metrics_service import (
    BYOK_LIMITS,
    enqueue_outcome,
    mark_limiter_fail_open,
    route_bucket_for_path,
    sanitize_request_id,
)

logger = get_logger(__name__)

# Throttle the fail-open "Redis unavailable" warning so a sustained Redis outage
# does not flood the logs (one line per interval instead of one per request).
_FAIL_OPEN_WARN_INTERVAL = 60.0
_last_fail_open_warn = 0.0


def _client_addr_was_rewritten(request: Request) -> bool:
    """Whether uvicorn's proxy-headers layer replaced ``request.client`` from XFF.

    That layer runs outside the app, so by the time we look, a rewritten address is
    indistinguishable from a real one BY VALUE — checking whether the host looks like
    a trusted proxy is useless, because the host we can see is already the spoofed
    one. It does leave a fingerprint though: it cannot recover the peer's port and
    sets ``(host, 0)`` (uvicorn/middleware/proxy_headers.py). A real TCP peer never
    has port 0, so this identifies exactly the requests whose address is untrustworthy
    — and only those, instead of everything that merely carries an XFF.
    """
    client = request.client
    return client is not None and getattr(client, "port", None) == 0


def client_ip_id(request: Request) -> str:
    """Peer-IP rate-limit bucket, ``ip:<addr>``.

    Proxy headers are only honoured behind a trusted proxy (TRUST_PROXY_HEADERS,
    shipped as true in every manifest that puts the bundled nginx in front of us);
    otherwise any caller could rotate them for a fresh bucket per request.

    When trusted, prefer ``X-Real-IP``: nginx sets it with ``$remote_addr``, which
    fully OVERWRITES whatever the client sent. ``X-Forwarded-For`` is built with
    ``$proxy_add_x_forwarded_for``, i.e. the client's own value with the real peer
    APPENDED — so the trustworthy hop is the last one, never ``split(",")[0]``.

    When we do NOT trust proxies, the peer address is used — it is a real socket
    address and cannot be spoofed — UNLESS uvicorn already rewrote it from the header
    (see _client_addr_was_rewritten), in which case those requests, and only those,
    share one bucket. Collapsing every request that merely CARRIES an X-Forwarded-For
    would be a self-DoS: nginx always adds the header, so one attacker could 429 the
    whole site any time TRUST_PROXY_HEADERS is unset.
    """
    forwarded_for = request.headers.get("X-Forwarded-For")
    if getattr(settings, "TRUST_PROXY_HEADERS", False):
        real_ip = (request.headers.get("X-Real-IP") or "").strip()
        if real_ip:
            return f"ip:{real_ip}"
        if forwarded_for:
            return f"ip:{forwarded_for.rsplit(',', 1)[-1].strip()}"
    elif forwarded_for and _client_addr_was_rewritten(request):
        return "ip:untrusted-proxy"
    return f"ip:{request.client.host if request.client else 'unknown'}"


def _presented_token(request: Request) -> Optional[str]:
    token: Optional[str] = None
    auth = request.headers.get("Authorization")
    if auth and auth.lower().startswith("bearer "):
        token = auth[7:].strip()
    if not token:
        cookie_tok = (
            request.cookies.get("better-auth.session_token")
            or request.cookies.get("__Secure-better-auth.session_token")
        )
        if cookie_tok:
            token = cookie_tok.split(".", 1)[0]
    return token or None


def _spoof_resistant_client_id(request: Request) -> str:
    """Shared, spoofing-resistant client identifier used by all rate limiters.

    Keys on the caller's own credential (session token / bearer) when present —
    unforgeable, unlike a plain X-User-ID header. Falls back to the peer IP;
    X-Forwarded-For is only honoured behind a trusted proxy (TRUST_PROXY_HEADERS).
    """
    token = _presented_token(request)
    if token:
        return "user:" + hashlib.sha256(token.encode()).hexdigest()[:32]

    return client_ip_id(request)


# Public alias — per-route limiters (ATS, scraper, …) must key on this rather than
# rolling their own X-Forwarded-For parsing, which is trivially spoofed.
client_rate_limit_id = _spoof_resistant_client_id


def _warn_fail_open(context: str) -> None:
    """Log a rate-limited WARNING that rate limiting is failing OPEN.

    Behavior is intentionally fail-OPEN (requests are allowed) so a Redis blip
    never takes the whole API down; we just make that explicit and visible.
    """
    global _last_fail_open_warn
    now = time.monotonic()
    if now - _last_fail_open_warn >= _FAIL_OPEN_WARN_INTERVAL:
        _last_fail_open_warn = now
        logger.warning(
            "Redis unavailable for %s — failing OPEN (requests allowed, not rate limited)",
            context,
        )


async def _note_fail_open(context: str, reason: str) -> None:
    """Log and mark limiter fail-open so the ops dashboard reports degraded."""
    _warn_fail_open(context)
    try:
        await mark_limiter_fail_open(reason)
    except Exception:
        # Telemetry must never alter fail-open availability behaviour.
        pass


def _set_metric_context(
    request: Request,
    *,
    client_id: str,
    route_bucket: str,
    category: str,
) -> None:
    """Attach the single metric descriptor for this request (outermost wins)."""
    if getattr(request.state, "rate_limit_metric_recorded", False):
        return
    existing = getattr(request.state, "rate_limit_metric", None)
    if existing is not None:
        # A more specific BYOK descriptor wins over the generic limiter's
        # descriptor regardless of middleware nesting order; otherwise keep
        # the descriptor already attached (outermost generic wins).
        if category == "byok" and existing.get("category") != "byok":
            request.state.rate_limit_metric = {
                "client_id": client_id,
                "route_bucket": route_bucket,
                "category": category,
            }
        return
    request.state.rate_limit_metric = {
        "client_id": client_id,
        "route_bucket": route_bucket,
        "category": category,
    }


def _finalize_metric(request: Request, response) -> None:
    """Record exactly one outcome per request using the final response status.

    Whichever limiter middleware finishes first records the metric and flags
    the request; a stacked outer middleware then skips recording. Outcome is
    derived from the final status code (so application-level 429s are counted
    as blocked too) plus the explicit limiter-short-circuit flag.
    """
    if getattr(request.state, "rate_limit_metric_recorded", False):
        return
    descriptor = getattr(request.state, "rate_limit_metric", None)
    if not isinstance(descriptor, dict):
        return
    request.state.rate_limit_metric_recorded = True
    blocked = bool(getattr(request.state, "rate_limit_blocked", False))
    if response is not None and getattr(response, "status_code", None) == 429:
        blocked = True
    outcome = "blocked" if blocked else "allowed"
    request_id = sanitize_request_id(getattr(request.state, "request_id", None))
    try:
        enqueue_outcome(
            client_id=descriptor.get("client_id"),
            route_bucket=descriptor.get("route_bucket"),
            outcome=outcome,
            category=descriptor.get("category", "http"),
            request_id=request_id if blocked else None,
        )
    except Exception:
        # Best-effort telemetry must never affect the response.
        pass



# Paths hit on essentially every page load/navigation (session bootstrap
# reads, feature flags, tenant context, best-effort telemetry) — cheap,
# read-mostly, and not a meaningful abuse target on their own. Previously
# these shared ONE bucket with expensive routes (compile, AI optimize),
# keyed only by client_id with no per-endpoint segmentation at all — so a
# user opening a few tabs, or a shared/NAT IP, could exhaust the budget
# during completely normal browsing and get 429'd on these background calls.
# Confirmed in production: a 429 here was being misread by the frontend as
# "not authenticated" and evicting signed-in users mid-session (see
# useRequireAuth.ts for the client-side half of this fix). Giving them their
# own, more generous budget — not full exemption — fixes the false-eviction
# trigger without losing rate limiting on these routes altogether.
_LIGHTWEIGHT_PATHS = {
    "/me",
    "/config/entitlements",
    "/config/feature-flags",
    "/tenants/current-context",
    "/telemetry/frontend",
}
_LIGHTWEIGHT_CALLS_PER_MINUTE = 300
_LIGHTWEIGHT_CALLS_PER_HOUR = 6000

# Third-party "Connect" buttons on the Settings page (GitHub, Zotero, Mendeley,
# Dropbox, Google Drive) — a single deliberate click that kicks off an OAuth redirect, not
# automated background traffic. These previously shared the SAME default
# per-IP bucket as everything else, including expensive compile/AI calls, so
# a user who had already spent their default per-minute budget on normal
# navigation could get 429'd just clicking "Connect GitHub" (production
# audit). These are low-frequency by nature (nobody clicks Connect more than
# a handful of times), so the budget is intentionally much tighter than the
# lightweight background-poll bucket above — generous enough for legitimate
# retries (e.g. fixing a misconfigured OAuth app) without exposing an
# expensive-relative-to-compile redirect endpoint to abuse.
_INTEGRATION_PATHS = {
    "/github/connect",
    "/zotero/connect",
    "/mendeley/connect",
    "/dropbox/connect",
    "/google-drive/connect",
    "/identity/digilocker/connect",
}
_INTEGRATION_CALLS_PER_MINUTE = 10
_INTEGRATION_CALLS_PER_HOUR = 100

# Shared per-IP ceilings for requests that present a credential. A token bucket
# alone is bypassable by sending a fresh random Bearer value per request, but a
# single all-endpoint IP bucket lets ordinary bootstrap polling exhaust the
# budget before an expensive read happens. These therefore mirror the per-token
# bucket classes and are generous multiples of them, so one active browser or a
# shared office NAT does not 429 itself while rotated-token abuse stays bounded.
_IP_CALLS_PER_MINUTE = 1200
_IP_CALLS_PER_HOUR = 24000
_IP_LIGHTWEIGHT_CALLS_PER_MINUTE = 1800
_IP_LIGHTWEIGHT_CALLS_PER_HOUR = 36000
_IP_INTEGRATION_CALLS_PER_MINUTE = 30
_IP_INTEGRATION_CALLS_PER_HOUR = 300


class RateLimitExceeded(HTTPException):
    """A 429 carrying the standard envelope and proactive rate headers."""

    def __init__(
        self,
        *,
        limit: int,
        reset: int,
        window: int,
        message: str,
        remaining: int = 0,
        scope: str = "token",
    ) -> None:
        super().__init__(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=message,
            headers=_rate_limit_headers(limit, remaining, reset, window),
        )
        self.limit = limit
        self.remaining = remaining
        self.reset = reset
        self.window = window
        # "token" for the credential bucket, "ip" for the shared-IP bucket.
        # Dispatch uses this to attribute blocks to the right metric client.
        self.scope = scope


def _rate_limit_headers(
    limit: int,
    remaining: int,
    reset: int,
    window: int,
) -> dict[str, str]:
    return {
        "Retry-After": str(max(1, reset)),
        "X-RateLimit-Limit": str(limit),
        "X-RateLimit-Remaining": str(max(0, remaining)),
        "X-RateLimit-Reset": str(max(0, reset)),
        "X-RateLimit-Window": str(window),
    }


def _rate_limit_response(request: Request, exc: HTTPException) -> JSONResponse:
    """Serialize a rate rejection with the same envelope as every other API error."""
    retry_after = 60
    headers = dict(exc.headers or {})
    try:
        retry_after = int(headers.get("Retry-After", "60"))
    except (TypeError, ValueError):
        pass
    message = exc.detail if isinstance(exc.detail, str) else "Rate limit exceeded"
    request_id = getattr(request.state, "request_id", None)
    body = error_body(
        "rate_limited",
        message,
        request_id,
        details={"retry_after": retry_after},
        detail_compat=message,
    )
    body["retry_after"] = retry_after
    headers["Content-Type"] = "application/json"
    return JSONResponse(status_code=exc.status_code, content=body, headers=headers)


class RateLimitMiddleware(BaseHTTPMiddleware):
    """Rate limiting middleware using Redis for storage."""

    def __init__(self, app, calls_per_minute: int = 60, calls_per_hour: int = 1000):
        super().__init__(app)
        self.calls_per_minute = calls_per_minute
        self.calls_per_hour = calls_per_hour

    async def dispatch(self, request: Request, call_next):
        # Skip rate limiting for preflight requests and static/meta endpoints
        if request.method == "OPTIONS":
            return await call_next(request)
        if (
            request.url.path in [
                "/health", "/livez", "/readyz", "/metrics",
                "/jobs/health", "/docs", "/openapi.json",
            ]
            or request.url.path.startswith("/static")
        ):
            return await call_next(request)

        # Get client identifier (IP address or user ID)
        client_id = self.get_client_id(request)
        ip_id = client_ip_id(request)
        byok_operation = None
        if request.url.path.startswith("/byok/"):
            byok_operation = APIKeyRateLimitMiddleware.get_operation_type(None, request)
        if byok_operation:
            metric_route = route_bucket_for_path(
                request.url.path, category="byok", operation=byok_operation
            )
            metric_category = "byok"
        else:
            metric_route = route_bucket_for_path(request.url.path)
            metric_category = "http"

        # Check rate limits. A token-based bucket alone is bypassable by sending
        # a fresh random Bearer value per request, so authenticated calls also
        # consume a shared IP budget. The budget is split by endpoint class so
        # bootstrap polling cannot starve an expensive read on the same IP.
        # Authenticated requests check both budgets in one atomic Redis EVAL
        # (one Upstash RTT) instead of two sequential round-trips.
        try:
            if client_id != ip_id:
                budget = await self.check_paired_rate_limits(
                    client_id, ip_id, request.url.path
                )
            else:
                budget = await self.check_rate_limit(client_id, request.url.path)
        except HTTPException as e:
            if getattr(e, "scope", "token") == "ip":
                # A shared IP-budget block must be attributed to the IP hash:
                # rotating bearer tokens must not evade the offender view.
                existing_descriptor = getattr(request.state, "rate_limit_metric", None)
                if isinstance(existing_descriptor, dict):
                    request.state.rate_limit_metric = {
                        **existing_descriptor,
                        "client_id": ip_id,
                    }
                else:
                    _set_metric_context(
                        request,
                        client_id=ip_id,
                        route_bucket=metric_route,
                        category=metric_category,
                    )
            else:
                _set_metric_context(
                    request,
                    client_id=client_id,
                    route_bucket=metric_route,
                    category=metric_category,
                )
            request.state.rate_limit_blocked = True
            response = _rate_limit_response(request, e)
            _finalize_metric(request, response)
            return response

        _set_metric_context(
            request,
            client_id=client_id,
            route_bucket=metric_route,
            category=metric_category,
        )
        try:
            response = await call_next(request)
        except Exception:
            _finalize_metric(request, None)
            raise
        _finalize_metric(request, response)
        if budget["limit"] > 0:
            # Endpoint-specific budgets (for example the developer daily
            # allowance) are more precise than this generic request limiter.
            # Preserve them instead of overwriting them after the handler runs.
            for header, value in _rate_limit_headers(
                budget["limit"],
                budget["remaining"],
                budget["reset"],
                budget["window"],
            ).items():
                response.headers.setdefault(header, value)
        return response

    def get_client_id(self, request: Request) -> str:
        """Get a spoofing-resistant client identifier for rate limiting."""
        return _spoof_resistant_client_id(request)

    @staticmethod
    def ip_budget(endpoint: str) -> tuple[str, int, int]:
        """Return the shared-IP bucket suffix, minute cap and hour cap."""
        if endpoint in _LIGHTWEIGHT_PATHS:
            return (
                ":lw:ip",
                _IP_LIGHTWEIGHT_CALLS_PER_MINUTE,
                _IP_LIGHTWEIGHT_CALLS_PER_HOUR,
            )
        if endpoint in _INTEGRATION_PATHS:
            return (
                ":int:ip",
                _IP_INTEGRATION_CALLS_PER_MINUTE,
                _IP_INTEGRATION_CALLS_PER_HOUR,
            )
        return ":ip", _IP_CALLS_PER_MINUTE, _IP_CALLS_PER_HOUR

    # Lua script: atomically INCR+EXPIRE BOTH the minute and hour windows in a
    # single round-trip (was two separate EVALs = two ~100ms Upstash RTTs).
    # Returns {minute_count, hour_count}.
    _LUA_INCR_EXPIRE_2 = """
local m = redis.call('INCR', KEYS[1])
if m == 1 then redis.call('EXPIRE', KEYS[1], ARGV[1]) end
local h = redis.call('INCR', KEYS[2])
if h == 1 then redis.call('EXPIRE', KEYS[2], ARGV[2]) end
return {m, h}
"""

    # Lua script: atomically INCR+EXPIRE BOTH windows for the credential bucket
    # AND the shared-IP bucket in one EVAL. Authenticated requests previously
    # ran two sequential scripts (~400ms Upstash RTT total); this keeps the
    # exact two-budget behavior in a single round-trip. The IP windows are only
    # consumed when the credential budget passes, preserving the old
    # short-circuit where a token 429 never charged the IP bucket.
    # KEYS: token minute, token hour, ip minute, ip hour.
    # ARGV: token minute TTL, token hour TTL, ip minute TTL, ip hour TTL,
    #       token minute limit, token hour limit.
    # Returns {token_minute, token_hour, ip_minute, ip_hour}.
    _LUA_INCR_EXPIRE_PAIRED = """
local tm = redis.call('INCR', KEYS[1])
if tm == 1 then redis.call('EXPIRE', KEYS[1], ARGV[1]) end
local th = redis.call('INCR', KEYS[2])
if th == 1 then redis.call('EXPIRE', KEYS[2], ARGV[2]) end
if tm > tonumber(ARGV[5]) or th > tonumber(ARGV[6]) then
  return {tm, th, 0, 0}
end
local im = redis.call('INCR', KEYS[3])
if im == 1 then redis.call('EXPIRE', KEYS[3], ARGV[3]) end
local ih = redis.call('INCR', KEYS[4])
if ih == 1 then redis.call('EXPIRE', KEYS[4], ARGV[4]) end
return {tm, th, im, ih}
"""

    def _resolve_budget(
        self,
        client_id: str,
        endpoint: str,
        *,
        per_minute: int | None = None,
        per_hour: int | None = None,
        bucket_suffix: str = "",
    ) -> tuple[int, int, str]:
        """Resolve (minute limit, hour limit, bucket) for a budget class."""
        if per_minute is not None:
            minute_limit, hour_limit = per_minute, per_hour or per_minute * 20
            bucket = f"rate_limit:{client_id}{bucket_suffix}"
        # Lightweight paths get their own bucket (namespaced ":lw:") so they
        # never share budget with compile/AI calls — see _LIGHTWEIGHT_PATHS.
        elif endpoint in _LIGHTWEIGHT_PATHS:
            minute_limit, hour_limit = _LIGHTWEIGHT_CALLS_PER_MINUTE, _LIGHTWEIGHT_CALLS_PER_HOUR
            bucket = f"rate_limit:{client_id}:lw"
        # OAuth "Connect" buttons get their own, distinct bucket (namespaced
        # ":int:") so a busy session's default-bucket usage can never 429 a
        # deliberate, infrequent click — see _INTEGRATION_PATHS.
        elif endpoint in _INTEGRATION_PATHS:
            minute_limit, hour_limit = _INTEGRATION_CALLS_PER_MINUTE, _INTEGRATION_CALLS_PER_HOUR
            bucket = f"rate_limit:{client_id}:int"
        else:
            minute_limit, hour_limit = self.calls_per_minute, self.calls_per_hour
            bucket = f"rate_limit:{client_id}"
        return minute_limit, hour_limit, bucket

    @staticmethod
    def _enforce_budget(
        minute_count: int,
        hour_count: int,
        minute_limit: int,
        hour_limit: int,
        minute_reset: int,
        hour_reset: int,
        *,
        scope: str = "token",
    ) -> dict[str, int]:
        """Raise the same minute/hour 429s and return the minute budget."""
        if minute_count > minute_limit:
            raise RateLimitExceeded(
                limit=minute_limit,
                reset=minute_reset,
                window=60,
                message=f"Rate limit exceeded: {minute_limit} calls per minute",
                scope=scope,
            )
        if hour_count > hour_limit:
            raise RateLimitExceeded(
                limit=hour_limit,
                reset=hour_reset,
                window=3600,
                message=f"Rate limit exceeded: {hour_limit} calls per hour",
                scope=scope,
            )
        return {
            "limit": minute_limit,
            "remaining": max(0, minute_limit - minute_count),
            "reset": minute_reset,
            "window": 60,
        }

    async def check_rate_limit(
        self,
        client_id: str,
        endpoint: str,
        *,
        per_minute: int | None = None,
        per_hour: int | None = None,
        bucket_suffix: str = "",
    ):
        """Check if client has exceeded rate limits using a single atomic script.

        Returns the minute-window budget for proactive response headers.
        """
        if not redis_manager.redis_client:
            # If Redis is not available, allow the request (fail-open).
            await _note_fail_open("rate limiting", "redis_unavailable")
            return {"limit": 0, "remaining": 0, "reset": 60, "window": 60}

        minute_limit, hour_limit, bucket = self._resolve_budget(
            client_id,
            endpoint,
            per_minute=per_minute,
            per_hour=per_hour,
            bucket_suffix=bucket_suffix,
        )

        current_time = int(time.time())
        minute_key = f"{bucket}:minute:{current_time // 60}"
        hour_key = f"{bucket}:hour:{current_time // 3600}"

        try:
            limiter_timeout = float(
                getattr(settings, "RATE_LIMIT_REDIS_TIMEOUT_SECONDS", 0.25) or 0.25
            )
            counts = await asyncio.wait_for(
                redis_manager.redis_client.eval(
                    self._LUA_INCR_EXPIRE_2, 2, minute_key, hour_key, 60, 3600
                ),
                timeout=max(0.01, limiter_timeout),
            )
            minute_count, hour_count = int(counts[0]), int(counts[1])
            return self._enforce_budget(
                minute_count,
                hour_count,
                minute_limit,
                hour_limit,
                60 - (current_time % 60),
                3600 - (current_time % 3600),
            )

        except HTTPException:
            raise
        except Exception as e:
            logger.error("Rate limiting error", extra={"error_type": type(e).__name__})
            # If there's an error with rate limiting, allow the request but
            # leave a shared degraded marker so the ops dashboard reflects it.
            await _note_fail_open("rate limiting", f"limiter_fail_open:{type(e).__name__}")
            return {"limit": 0, "remaining": 0, "reset": 60, "window": 60}

    async def check_paired_rate_limits(
        self,
        client_id: str,
        ip_id: str,
        endpoint: str,
    ) -> dict[str, int]:
        """Check credential and shared-IP budgets in one atomic Redis EVAL.

        Enforces the same bucket classes, limits, 429 ordering/headers, fail-open
        behavior, and strictest-minute-budget selection as two sequential
        ``check_rate_limit`` calls. Raises ``RateLimitExceeded`` with
        ``scope="token"`` or ``scope="ip"`` so dispatch can attribute blocks and
        metrics to the offending bucket.
        """
        if not redis_manager.redis_client:
            # If Redis is not available, allow the request (fail-open).
            await _note_fail_open("rate limiting", "redis_unavailable")
            return {"limit": 0, "remaining": 0, "reset": 60, "window": 60}

        token_minute_limit, token_hour_limit, token_bucket = self._resolve_budget(
            client_id, endpoint
        )
        ip_suffix, ip_minute_limit, ip_hour_limit = self.ip_budget(endpoint)
        _, _, ip_bucket = self._resolve_budget(
            ip_id,
            endpoint,
            per_minute=ip_minute_limit,
            per_hour=ip_hour_limit,
            bucket_suffix=ip_suffix,
        )

        current_time = int(time.time())
        token_minute_key = f"{token_bucket}:minute:{current_time // 60}"
        token_hour_key = f"{token_bucket}:hour:{current_time // 3600}"
        ip_minute_key = f"{ip_bucket}:minute:{current_time // 60}"
        ip_hour_key = f"{ip_bucket}:hour:{current_time // 3600}"

        try:
            limiter_timeout = float(
                getattr(settings, "RATE_LIMIT_REDIS_TIMEOUT_SECONDS", 0.25) or 0.25
            )
            counts = await asyncio.wait_for(
                redis_manager.redis_client.eval(
                    self._LUA_INCR_EXPIRE_PAIRED,
                    4,
                    token_minute_key,
                    token_hour_key,
                    ip_minute_key,
                    ip_hour_key,
                    60,
                    3600,
                    60,
                    3600,
                    token_minute_limit,
                    token_hour_limit,
                ),
                timeout=max(0.01, limiter_timeout),
            )
            token_minute_count, token_hour_count = int(counts[0]), int(counts[1])
            ip_minute_count, ip_hour_count = int(counts[2]), int(counts[3])
            minute_reset = 60 - (current_time % 60)
            hour_reset = 3600 - (current_time % 3600)

            token_budget = self._enforce_budget(
                token_minute_count,
                token_hour_count,
                token_minute_limit,
                token_hour_limit,
                minute_reset,
                hour_reset,
                scope="token",
            )
            ip_budget = self._enforce_budget(
                ip_minute_count,
                ip_hour_count,
                ip_minute_limit,
                ip_hour_limit,
                minute_reset,
                hour_reset,
                scope="ip",
            )
            # Preserve the old selection: proxy headers come from the stricter
            # (smaller remaining) of the two minute budgets; ties keep token.
            if ip_budget["remaining"] < token_budget["remaining"]:
                return ip_budget
            return token_budget

        except HTTPException:
            raise
        except Exception as e:
            logger.error("Rate limiting error", extra={"error_type": type(e).__name__})
            # If there's an error with rate limiting, allow the request but
            # leave a shared degraded marker so the ops dashboard reflects it.
            await _note_fail_open("rate limiting", f"limiter_fail_open:{type(e).__name__}")
            return {"limit": 0, "remaining": 0, "reset": 60, "window": 60}


class APIKeyRateLimitMiddleware(BaseHTTPMiddleware):
    """Enhanced rate limiting for API key operations."""

    def __init__(self, app):
        super().__init__(app)
        self.byok_limits = {
            operation: dict(limit) for operation, limit in BYOK_LIMITS.items()
        }

    async def dispatch(self, request: Request, call_next):
        # Skip preflight requests — OPTIONS must reach CORSMiddleware uninhibited
        if request.method == "OPTIONS":
            return await call_next(request)
        # Only apply to BYOK endpoints
        if not request.url.path.startswith("/byok/"):
            return await call_next(request)

        # Determine operation type
        operation = self.get_operation_type(request)
        if not operation:
            return await call_next(request)

        client_id = self.get_client_id(request)
        metric_route = route_bucket_for_path(
            request.url.path, category="byok", operation=operation
        )
        _set_metric_context(
            request,
            client_id=client_id,
            route_bucket=metric_route,
            category="byok",
        )

        try:
            budget = await self.check_operation_limit(client_id, operation)
        except HTTPException as e:
            request.state.rate_limit_blocked = True
            response = _rate_limit_response(request, e)
            _finalize_metric(request, response)
            return response

        try:
            response = await call_next(request)
        except Exception:
            _finalize_metric(request, None)
            raise
        _finalize_metric(request, response)
        response.headers.update(
            _rate_limit_headers(
                budget["limit"],
                budget["remaining"],
                budget["reset"],
                budget["window"],
            )
        )
        return response

    def get_operation_type(self, request: Request) -> Optional[str]:
        """Determine the type of BYOK operation."""
        path = request.url.path
        method = request.method

        if path == "/byok/validate" and method == "POST":
            return "validate"
        elif path == "/byok/api-keys" and method == "POST":
            return "add_key"
        elif path.startswith("/byok/api-keys/") and method == "DELETE":
            return "delete_key"

        return None

    def get_client_id(self, request: Request) -> str:
        """Get a spoofing-resistant client identifier (shared with the main limiter)."""
        return _spoof_resistant_client_id(request)

    async def check_operation_limit(self, client_id: str, operation: str) -> dict[str, int]:
        """Check operation-specific rate limits and return the remaining budget."""
        limit_config = self.byok_limits[operation]
        window = int(limit_config["window"])
        limit = int(limit_config["calls"])
        if not redis_manager.redis_client:
            # Fail-open when Redis is down (availability over strict limiting).
            await _note_fail_open("operation rate limiting", "redis_unavailable")
            return {"limit": limit, "remaining": limit, "reset": window, "window": window}

        current_time = int(time.time())
        window_start = current_time - window

        key = f"op_limit:{client_id}:{operation}"

        try:
            # Use sorted set to track requests in time window
            pipe = redis_manager.redis_client.pipeline()

            # Remove old entries
            pipe.zremrangebyscore(key, 0, window_start)

            # Count current requests in window
            pipe.zcard(key)

            # Add current request with unique member (prevents score collision in same second)
            import uuid as _uuid
            pipe.zadd(key, {f"{current_time}:{_uuid.uuid4().hex[:8]}": current_time})

            # Set expiration
            pipe.expire(key, window)

            limiter_timeout = float(
                getattr(settings, "RATE_LIMIT_REDIS_TIMEOUT_SECONDS", 0.25) or 0.25
            )
            results = await asyncio.wait_for(
                pipe.execute(), timeout=max(0.01, limiter_timeout)
            )
            current_count = results[1]  # Result of zcard

            if current_count >= limit:
                raise RateLimitExceeded(
                    limit=limit,
                    reset=window,
                    window=window,
                    message=(
                        f"Operation rate limit exceeded: {limit} {operation} "
                        f"operations per {window} seconds"
                    ),
                )
            return {
                "limit": limit,
                "remaining": max(0, limit - current_count - 1),
                "reset": window,
                "window": window,
            }

        except HTTPException:
            raise
        except Exception as e:
            logger.error("Operation rate limiting error", extra={"error_type": type(e).__name__})
            # If there's an error, allow the request but mark degraded.
            await _note_fail_open(
                "operation rate limiting",
                f"limiter_fail_open:{type(e).__name__}",
            )
            return {"limit": limit, "remaining": limit, "reset": window, "window": window}
