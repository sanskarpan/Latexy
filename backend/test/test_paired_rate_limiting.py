"""Single-round-trip paired token + shared-IP rate limiting coverage (#2455)."""

from __future__ import annotations

import asyncio
import hashlib
import time
from collections import defaultdict

import pytest
from fastapi import FastAPI, Request
from httpx import ASGITransport, AsyncClient

from app.middleware import rate_limiting

FROZEN_NOW = 7_200.0  # minute bucket 120, hour bucket 2 (resets 60s / 3600s)
TOKEN = "paired-token"
USER_HASH = hashlib.sha256(TOKEN.encode()).hexdigest()[:32]
USER_ID = f"user:{USER_HASH}"
HOST = "203.0.113.10"
IP_ID = f"ip:{HOST}"
AUTH_HEADERS = {"Authorization": f"Bearer {TOKEN}"}


class PairedCounterRedis:
    """In-memory stand-in for both counter scripts, counting EVAL round-trips."""

    def __init__(self) -> None:
        self.counts: dict[str, int] = defaultdict(int)
        self.ttls: dict[str, int] = {}
        self.eval_calls: list[tuple[str, int, tuple]] = []
        self.fail: Exception | None = None
        self.delay = 0.0

    def _increment(self, key: str, ttl: int) -> int:
        self.counts[key] += 1
        if self.counts[key] == 1:
            self.ttls[key] = ttl
        return self.counts[key]

    async def eval(self, script, key_count, *args):
        self.eval_calls.append((script, key_count, args))
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.fail is not None:
            raise self.fail

        if script == rate_limiting.RateLimitMiddleware._LUA_INCR_EXPIRE_2:
            assert key_count == 2
            minute_key, hour_key, minute_ttl, hour_ttl = args
            assert (minute_ttl, hour_ttl) == (60, 3600)
            return [
                self._increment(minute_key, 60),
                self._increment(hour_key, 3600),
            ]

        assert script == rate_limiting.RateLimitMiddleware._LUA_INCR_EXPIRE_PAIRED
        assert key_count == 4
        (
            token_minute_key,
            token_hour_key,
            ip_minute_key,
            ip_hour_key,
            token_minute_ttl,
            token_hour_ttl,
            ip_minute_ttl,
            ip_hour_ttl,
            token_minute_limit,
            token_hour_limit,
        ) = args
        assert (
            token_minute_ttl,
            token_hour_ttl,
            ip_minute_ttl,
            ip_hour_ttl,
        ) == (60, 3600, 60, 3600)
        token_minute = self._increment(token_minute_key, 60)
        token_hour = self._increment(token_hour_key, 3600)
        if token_minute > token_minute_limit or token_hour > token_hour_limit:
            return [token_minute, token_hour, 0, 0]
        ip_minute = self._increment(ip_minute_key, 60)
        ip_hour = self._increment(ip_hour_key, 3600)
        return [token_minute, token_hour, ip_minute, ip_hour]


@pytest.fixture
def paired_redis(monkeypatch):
    redis = PairedCounterRedis()
    monkeypatch.setattr(rate_limiting.redis_manager, "redis_client", redis)
    monkeypatch.setattr(rate_limiting.time, "time", lambda: FROZEN_NOW)
    return redis


def _capture_outcomes(monkeypatch):
    outcomes = []

    def fake_enqueue(**kwargs):
        outcomes.append(kwargs)
        return True

    monkeypatch.setattr(rate_limiting, "enqueue_outcome", fake_enqueue)
    return outcomes


def _capture_degraded(monkeypatch):
    reasons = []

    async def fake_mark(reason):
        reasons.append(reason)

    monkeypatch.setattr(rate_limiting, "mark_limiter_fail_open", fake_mark)
    return reasons


def _build_app(
    *,
    calls_per_minute: int = 60,
    calls_per_hour: int = 1000,
    custom_headers: bool = False,
):
    app = FastAPI()
    app.add_middleware(
        rate_limiting.RateLimitMiddleware,
        calls_per_minute=calls_per_minute,
        calls_per_hour=calls_per_hour,
    )

    @app.get("/compile")
    @app.get("/me")
    @app.get("/github/connect")
    async def endpoint(request: Request):
        if not custom_headers:
            return {"ok": True}
        from fastapi.responses import JSONResponse

        return JSONResponse(
            {"ok": True},
            headers={"X-RateLimit-Limit": "1000", "X-RateLimit-Window": "86400"},
        )

    return app


async def _get(app, path: str = "/compile", headers: dict | None = None):
    if headers is None:
        headers = AUTH_HEADERS
    async with AsyncClient(
        transport=ASGITransport(app=app, client=(HOST, 12345)),
        base_url="http://test",
    ) as client:
        return await client.get(path, headers=headers)


def _token_key(suffix: str, window: str, index: int) -> str:
    return f"rate_limit:{USER_ID}{suffix}:{window}:{index}"


def _ip_key(suffix: str, window: str, index: int) -> str:
    return f"rate_limit:{IP_ID}{suffix}:{window}:{index}"


async def test_authenticated_request_uses_one_redis_roundtrip_for_both_budgets(
    paired_redis, monkeypatch
):
    outcomes = _capture_outcomes(monkeypatch)
    response = await _get(_build_app())

    assert response.status_code == 200
    assert len(paired_redis.eval_calls) == 1
    script, key_count, args = paired_redis.eval_calls[0]
    assert script == rate_limiting.RateLimitMiddleware._LUA_INCR_EXPIRE_PAIRED
    assert key_count == 4

    token_minute = _token_key("", "minute", 120)
    token_hour = _token_key("", "hour", 2)
    ip_minute = _ip_key(":ip", "minute", 120)
    ip_hour = _ip_key(":ip", "hour", 2)
    assert args[:4] == (token_minute, token_hour, ip_minute, ip_hour)
    assert paired_redis.counts[token_minute] == 1
    assert paired_redis.counts[token_hour] == 1
    assert paired_redis.counts[ip_minute] == 1
    assert paired_redis.counts[ip_hour] == 1
    assert paired_redis.ttls == {
        token_minute: 60,
        token_hour: 3600,
        ip_minute: 60,
        ip_hour: 3600,
    }

    # Both budgets were checked; the stricter token minute budget supplies headers.
    assert response.headers["X-RateLimit-Limit"] == "60"
    assert response.headers["X-RateLimit-Remaining"] == "59"
    assert response.headers["X-RateLimit-Reset"] == "60"
    assert response.headers["X-RateLimit-Window"] == "60"
    assert outcomes == [
        {
            "client_id": USER_ID,
            "route_bucket": "default:compile",
            "outcome": "allowed",
            "category": "http",
            "request_id": None,
        }
    ]


@pytest.mark.parametrize(
    "credential_headers,raw_token",
    [
        ({"Authorization": "Bearer paired-token"}, "paired-token"),
        (
            {"Cookie": "better-auth.session_token=cookie-token.signature"},
            "cookie-token",
        ),
        (
            {"Authorization": "Bearer lx_sk_live_master_key_123"},
            "lx_sk_live_master_key_123",
        ),
    ],
)
async def test_credentials_and_developer_api_keys_share_single_paired_eval(
    paired_redis, credential_headers, raw_token
):
    response = await _get(_build_app(), headers=credential_headers)

    assert response.status_code == 200
    assert len(paired_redis.eval_calls) == 1
    digest = hashlib.sha256(raw_token.encode()).hexdigest()[:32]
    assert paired_redis.counts[f"rate_limit:user:{digest}:minute:120"] == 1
    assert paired_redis.counts[f"rate_limit:user:{digest}:hour:2"] == 1
    assert paired_redis.counts[_ip_key(":ip", "minute", 120)] == 1


@pytest.mark.parametrize(
    "path,token_suffix,ip_suffix,token_minute_limit,token_hour_limit",
    [
        ("/compile", "", ":ip", 60, 1000),
        ("/me", ":lw", ":lw:ip", 300, 6000),
        ("/github/connect", ":int", ":int:ip", 10, 100),
    ],
)
async def test_paired_eval_preserves_bucket_classes(
    paired_redis,
    path,
    token_suffix,
    ip_suffix,
    token_minute_limit,
    token_hour_limit,
):
    response = await _get(_build_app(), path=path)

    assert response.status_code == 200
    assert len(paired_redis.eval_calls) == 1
    _, _, args = paired_redis.eval_calls[0]
    assert args[:4] == (
        _token_key(token_suffix, "minute", 120),
        _token_key(token_suffix, "hour", 2),
        _ip_key(ip_suffix, "minute", 120),
        _ip_key(ip_suffix, "hour", 2),
    )
    assert args[8:] == (token_minute_limit, token_hour_limit)
    assert paired_redis.counts[_token_key(token_suffix, "minute", 120)] == 1
    assert paired_redis.counts[_ip_key(ip_suffix, "minute", 120)] == 1
    assert response.headers["X-RateLimit-Limit"] == str(token_minute_limit)
    assert response.headers["X-RateLimit-Remaining"] == str(token_minute_limit - 1)


async def test_unauthenticated_request_keeps_single_two_key_eval(paired_redis):
    response = await _get(_build_app(), headers={})

    assert response.status_code == 200
    assert len(paired_redis.eval_calls) == 1
    script, key_count, args = paired_redis.eval_calls[0]
    assert script == rate_limiting.RateLimitMiddleware._LUA_INCR_EXPIRE_2
    assert key_count == 2
    assert args == (
        _ip_key("", "minute", 120),
        _ip_key("", "hour", 2),
        60,
        3600,
    )


@pytest.mark.parametrize(
    "window,limit,seed_key,retry_after,message",
    [
        (
            "minute",
            60,
            _token_key("", "minute", 120),
            "60",
            "Rate limit exceeded: 60 calls per minute",
        ),
        (
            "hour",
            1000,
            _token_key("", "hour", 2),
            "3600",
            "Rate limit exceeded: 1000 calls per hour",
        ),
    ],
)
async def test_token_budget_minute_and_hour_enforced_and_attributed(
    paired_redis,
    monkeypatch,
    window,
    limit,
    seed_key,
    retry_after,
    message,
):
    paired_redis.counts[seed_key] = limit
    outcomes = _capture_outcomes(monkeypatch)
    response = await _get(_build_app())

    assert response.status_code == 429
    assert len(paired_redis.eval_calls) == 1
    assert response.headers["Retry-After"] == retry_after
    assert response.headers["X-RateLimit-Limit"] == str(limit)
    assert response.headers["X-RateLimit-Remaining"] == "0"
    assert response.headers["X-RateLimit-Window"] == retry_after
    body = response.json()
    assert body["error"]["code"] == "rate_limited"
    assert body["error"]["message"] == message
    assert body["error"]["details"] == {"retry_after": int(retry_after)}
    assert body["retry_after"] == int(retry_after)
    # Credential blocks short-circuit before the shared-IP bucket is consumed.
    assert _ip_key(":ip", "minute", 120) not in paired_redis.counts
    assert _ip_key(":ip", "hour", 2) not in paired_redis.counts
    assert outcomes[-1]["outcome"] == "blocked"
    assert outcomes[-1]["client_id"] == USER_ID
    assert outcomes[-1]["route_bucket"] == "default:compile"


@pytest.mark.parametrize(
    "window,limit,seed_key,retry_after,message",
    [
        (
            "minute",
            1200,
            _ip_key(":ip", "minute", 120),
            "60",
            "Rate limit exceeded: 1200 calls per minute",
        ),
        (
            "hour",
            24000,
            _ip_key(":ip", "hour", 2),
            "3600",
            "Rate limit exceeded: 24000 calls per hour",
        ),
    ],
)
async def test_shared_ip_budget_minute_and_hour_enforced_and_attributed(
    paired_redis,
    monkeypatch,
    window,
    limit,
    seed_key,
    retry_after,
    message,
):
    paired_redis.counts[seed_key] = limit
    outcomes = _capture_outcomes(monkeypatch)
    response = await _get(_build_app())

    assert response.status_code == 429
    assert len(paired_redis.eval_calls) == 1
    assert response.headers["Retry-After"] == retry_after
    assert response.headers["X-RateLimit-Limit"] == str(limit)
    assert response.headers["X-RateLimit-Remaining"] == "0"
    assert response.headers["X-RateLimit-Window"] == retry_after
    body = response.json()
    assert body["error"]["code"] == "rate_limited"
    assert body["error"]["message"] == message
    assert body["error"]["details"] == {"retry_after": int(retry_after)}
    assert body["retry_after"] == int(retry_after)
    # The credential budget was already consumed before the IP check, as before.
    assert paired_redis.counts[_token_key("", "minute", 120)] == 1
    assert paired_redis.counts[_token_key("", "hour", 2)] == 1
    # Shared-IP blocks are attributed to the IP hash, not the rotated token.
    assert outcomes[-1]["outcome"] == "blocked"
    assert outcomes[-1]["client_id"] == IP_ID
    assert outcomes[-1]["route_bucket"] == "default:compile"


async def test_headers_choose_ip_budget_when_it_has_less_remaining(
    paired_redis, monkeypatch
):
    monkeypatch.setattr(rate_limiting, "_IP_CALLS_PER_MINUTE", 10)
    monkeypatch.setattr(rate_limiting, "_IP_CALLS_PER_HOUR", 200)

    response = await _get(_build_app(calls_per_minute=60, calls_per_hour=1000))

    assert response.status_code == 200
    assert len(paired_redis.eval_calls) == 1
    # Token remaining 59, IP remaining 9 -> IP budget is stricter.
    assert response.headers["X-RateLimit-Limit"] == "10"
    assert response.headers["X-RateLimit-Remaining"] == "9"
    assert response.headers["X-RateLimit-Reset"] == "60"
    assert response.headers["X-RateLimit-Window"] == "60"


async def test_paired_path_does_not_overwrite_endpoint_specific_headers(
    paired_redis,
):
    response = await _get(_build_app(custom_headers=True))

    assert response.status_code == 200
    assert len(paired_redis.eval_calls) == 1
    assert response.headers["X-RateLimit-Limit"] == "1000"
    assert response.headers["X-RateLimit-Window"] == "86400"


async def test_missing_singleton_redis_client_fails_open_and_marks_degraded(
    monkeypatch,
):
    monkeypatch.setattr(rate_limiting.redis_manager, "redis_client", None)
    monkeypatch.setattr(rate_limiting.time, "time", lambda: FROZEN_NOW)
    outcomes = _capture_outcomes(monkeypatch)
    degraded = _capture_degraded(monkeypatch)

    response = await _get(_build_app())

    assert response.status_code == 200
    assert degraded == ["redis_unavailable"]
    assert outcomes == [
        {
            "client_id": USER_ID,
            "route_bucket": "default:compile",
            "outcome": "allowed",
            "category": "http",
            "request_id": None,
        }
    ]
    for header in (
        "Retry-After",
        "X-RateLimit-Limit",
        "X-RateLimit-Remaining",
        "X-RateLimit-Reset",
        "X-RateLimit-Window",
    ):
        assert header not in response.headers


async def test_redis_error_fails_open_after_single_eval_and_marks_degraded(
    paired_redis, monkeypatch
):
    paired_redis.fail = ConnectionError("redis down")
    outcomes = _capture_outcomes(monkeypatch)
    degraded = _capture_degraded(monkeypatch)

    response = await _get(_build_app())

    assert response.status_code == 200
    assert len(paired_redis.eval_calls) == 1
    assert degraded == ["limiter_fail_open:ConnectionError"]
    assert outcomes[-1]["outcome"] == "allowed"
    assert outcomes[-1]["client_id"] == USER_ID
    assert "X-RateLimit-Limit" not in response.headers


async def test_redis_timeout_fails_open_within_single_roundtrip_budget(
    paired_redis, monkeypatch
):
    paired_redis.delay = 1.0
    monkeypatch.setattr(
        rate_limiting.settings, "RATE_LIMIT_REDIS_TIMEOUT_SECONDS", 0.05
    )
    outcomes = _capture_outcomes(monkeypatch)
    degraded = _capture_degraded(monkeypatch)

    started = time.monotonic()
    response = await _get(_build_app())
    elapsed = time.monotonic() - started

    assert response.status_code == 200
    assert elapsed < 0.5
    assert len(paired_redis.eval_calls) == 1
    assert degraded == ["limiter_fail_open:TimeoutError"]
    assert outcomes[-1]["outcome"] == "allowed"
    assert outcomes[-1]["client_id"] == USER_ID
    assert "X-RateLimit-Limit" not in response.headers
