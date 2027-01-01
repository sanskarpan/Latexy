"""Session/capability bootstrap reads have an isolated, still-bounded budget."""

from collections import defaultdict

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse
from httpx import ASGITransport, AsyncClient

from app.middleware import rate_limiting


class CounterRedis:
    """Model the atomic counter scripts with time frozen per test."""

    def __init__(self):
        self.counts = defaultdict(int)
        self.eval_calls = 0

    async def eval(self, script, key_count, *args):
        self.eval_calls += 1
        if script == rate_limiting.RateLimitMiddleware._LUA_INCR_EXPIRE_2:
            minute_key, hour_key, minute_ttl, hour_ttl = args
            assert (key_count, minute_ttl, hour_ttl) == (2, 60, 3600)
            self.counts[minute_key] += 1
            self.counts[hour_key] += 1
            return [self.counts[minute_key], self.counts[hour_key]]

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
        assert (token_minute_ttl, token_hour_ttl, ip_minute_ttl, ip_hour_ttl) == (
            60,
            3600,
            60,
            3600,
        )
        self.counts[token_minute_key] += 1
        self.counts[token_hour_key] += 1
        token_minute = self.counts[token_minute_key]
        token_hour = self.counts[token_hour_key]
        if token_minute > token_minute_limit or token_hour > token_hour_limit:
            return [token_minute, token_hour, 0, 0]
        self.counts[ip_minute_key] += 1
        self.counts[ip_hour_key] += 1
        return [
            token_minute,
            token_hour,
            self.counts[ip_minute_key],
            self.counts[ip_hour_key],
        ]


@pytest.fixture
def counter_redis(monkeypatch):
    redis = CounterRedis()
    monkeypatch.setattr(rate_limiting.redis_manager, "redis_client", redis)
    monkeypatch.setattr(rate_limiting.time, "time", lambda: 7200)
    return redis


@pytest.mark.parametrize("window,limit", [("minute", 60), ("hour", 1000)])
async def test_default_exhaustion_cannot_starve_bootstrap(counter_redis, window, limit):
    limiter = rate_limiting.RateLimitMiddleware(FastAPI())
    index = 120 if window == "minute" else 2
    counter_redis.counts[f"rate_limit:user:test:{window}:{index}"] = limit

    with pytest.raises(HTTPException) as exc:
        await limiter.check_rate_limit("user:test", "/compile")
    assert exc.value.status_code == 429
    assert exc.value.detail == f"Rate limit exceeded: {limit} calls per {window}"

    for path in ("/me", "/config/entitlements"):
        await limiter.check_rate_limit("user:test", path)
    assert counter_redis.counts["rate_limit:user:test:lw:minute:120"] == 2
    assert counter_redis.counts["rate_limit:user:test:lw:hour:2"] == 2

    # Bootstrap reads do not reset or enlarge the exhausted expensive budget.
    with pytest.raises(HTTPException) as exc:
        await limiter.check_rate_limit("user:test", "/compile")
    assert exc.value.status_code == 429


@pytest.mark.parametrize("path", ["/me", "/config/entitlements"])
@pytest.mark.parametrize("window,limit,retry_after", [("minute", 300, "60"), ("hour", 6000, "3600")])
async def test_bootstrap_keeps_existing_lightweight_caps(counter_redis, path, window, limit, retry_after):
    limiter = rate_limiting.RateLimitMiddleware(FastAPI())
    index = 120 if window == "minute" else 2
    counter_redis.counts[f"rate_limit:user:test:lw:{window}:{index}"] = limit - 1

    await limiter.check_rate_limit("user:test", path)
    with pytest.raises(HTTPException) as exc:
        await limiter.check_rate_limit("user:test", path)
    assert exc.value.status_code == 429
    assert exc.value.detail == f"Rate limit exceeded: {limit} calls per {window}"
    assert exc.value.headers["Retry-After"] == retry_after
    assert exc.value.headers["X-RateLimit-Limit"] == str(limit)
    assert exc.value.headers["X-RateLimit-Remaining"] == "0"
    assert exc.value.headers["X-RateLimit-Window"] in {"60", "3600"}

    # The shared lightweight budget cannot be bypassed by rotating these paths.
    for other_path in ("/me", "/config/entitlements", "/config/feature-flags"):
        with pytest.raises(HTTPException) as exc:
            await limiter.check_rate_limit("user:test", other_path)
        assert exc.value.status_code == 429

    await limiter.check_rate_limit("user:other", path)
    await limiter.check_rate_limit("user:test", "/compile")


@pytest.mark.parametrize("path", ["/me/preferences", "/me/other", "/config/entitlements/other"])
async def test_bootstrap_allowlist_does_not_include_related_routes(counter_redis, path):
    limiter = rate_limiting.RateLimitMiddleware(FastAPI())
    counter_redis.counts["rate_limit:user:test:minute:120"] = 60
    with pytest.raises(HTTPException) as exc:
        await limiter.check_rate_limit("user:test", path)
    assert exc.value.status_code == 429
    assert exc.value.detail == "Rate limit exceeded: 60 calls per minute"
    assert "rate_limit:user:test:lw:minute:120" not in counter_redis.counts


async def test_shared_ip_budget_caps_rotated_tokens(counter_redis):
    limiter = rate_limiting.RateLimitMiddleware(FastAPI())
    suffix, per_minute, per_hour = limiter.ip_budget("/compile")
    assert (suffix, per_minute, per_hour) == (":ip", 1200, 24000)
    counter_redis.counts[f"rate_limit:ip:1.2.3.4{suffix}:minute:120"] = per_minute
    with pytest.raises(HTTPException) as exc:
        await limiter.check_rate_limit(
            "ip:1.2.3.4",
            "/compile",
            per_minute=per_minute,
            per_hour=per_hour,
            bucket_suffix=suffix,
        )
    assert exc.value.status_code == 429
    assert exc.value.detail == f"Rate limit exceeded: {per_minute} calls per minute"


def test_shared_ip_budgets_are_segmented_by_endpoint_class():
    limiter = rate_limiting.RateLimitMiddleware(FastAPI())
    assert limiter.ip_budget("/me") == (":lw:ip", 1800, 36000)
    assert limiter.ip_budget("/config/entitlements") == (":lw:ip", 1800, 36000)
    assert limiter.ip_budget("/github/connect") == (":int:ip", 30, 300)
    assert limiter.ip_budget("/compile") == (":ip", 1200, 24000)


async def test_middleware_ip_budget_survives_token_rotation(counter_redis):
    app = FastAPI()
    app.add_middleware(rate_limiting.RateLimitMiddleware)

    @app.get("/compile")
    async def endpoint():
        return {"ok": True}

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        first = await client.get("/compile", headers={"Authorization": "Bearer rotated-token-one"})
        assert first.status_code == 200

        ip_key = next(
            key for key in counter_redis.counts
            if key.startswith("rate_limit:ip:") and key.endswith(":ip:minute:120")
        )
        counter_redis.counts[ip_key] = rate_limiting._IP_CALLS_PER_MINUTE

        second = await client.get("/compile", headers={"Authorization": "Bearer rotated-token-two"})
        assert second.status_code == 429
        body = second.json()
        assert body["error"]["code"] == "rate_limited"
        assert body["error"]["message"] == "Rate limit exceeded: 1200 calls per minute"
        assert body["retry_after"] == 60
        assert second.headers["Retry-After"] == "60"
        assert second.headers["X-RateLimit-Limit"] == "1200"
        assert second.headers["X-RateLimit-Remaining"] == "0"


async def test_lightweight_ip_pressure_does_not_429_expensive_requests(counter_redis):
    app = FastAPI()
    app.add_middleware(rate_limiting.RateLimitMiddleware)

    @app.get("/me")
    @app.get("/compile")
    async def endpoint():
        return {"ok": True}

    headers = {"Authorization": "Bearer shared-session-token"}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.get("/me", headers=headers)).status_code == 200
        lw_ip_key = next(
            key for key in counter_redis.counts
            if key.startswith("rate_limit:ip:") and key.endswith(":lw:ip:minute:120")
        )
        counter_redis.counts[lw_ip_key] = rate_limiting._IP_LIGHTWEIGHT_CALLS_PER_MINUTE

        assert (await client.get("/me", headers=headers)).status_code == 429
        assert (await client.get("/compile", headers=headers)).status_code == 200


async def test_middleware_routes_bootstrap_to_bounded_lightweight_budget(counter_redis):
    app = FastAPI()
    app.add_middleware(rate_limiting.RateLimitMiddleware)

    @app.get("/compile")
    @app.get("/me")
    @app.get("/config/entitlements")
    async def endpoint():
        return {"ok": True}

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        for _ in range(60):
            assert (await client.get("/compile")).status_code == 200
        assert (await client.get("/compile")).status_code == 429
        assert (await client.get("/me")).status_code == 200
        assert (await client.get("/config/entitlements")).status_code == 200
        assert (await client.get("/compile")).status_code == 429

        for _ in range(298):
            assert (await client.get("/me")).status_code == 200
        response = await client.get("/config/entitlements")
        assert response.status_code == 429
        assert response.headers["Retry-After"] == "60"
        body = response.json()
        assert body["error"]["code"] == "rate_limited"
        assert body["error"]["message"] == "Rate limit exceeded: 300 calls per minute"
        assert body["error"]["details"] == {"retry_after": 60}
        assert body["retry_after"] == 60
        assert response.headers["X-RateLimit-Limit"] == "300"
        assert response.headers["X-RateLimit-Window"] == "60"


class OperationLimitRedis:
    """Sorted-set pipeline stand-in for the BYOK operation limiter."""

    def __init__(self, count: int):
        self.count = count

    def pipeline(self):
        return self

    def zremrangebyscore(self, *args):
        return self

    def zcard(self, *args):
        return self

    def zadd(self, *args):
        return self

    def expire(self, *args):
        return self

    async def execute(self):
        current = self.count
        self.count += 1
        return [None, current, None, None]


async def test_byok_429_uses_standard_envelope_and_rate_headers(monkeypatch):
    app = FastAPI()
    app.add_middleware(rate_limiting.APIKeyRateLimitMiddleware)

    @app.post("/byok/validate")
    async def validate():
        return {"valid": False}

    monkeypatch.setattr(
        rate_limiting.redis_manager,
        "redis_client",
        OperationLimitRedis(count=9),
    )

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        allowed = await client.post("/byok/validate")
        assert allowed.status_code == 200
        assert allowed.headers["X-RateLimit-Limit"] == "10"
        assert allowed.headers["X-RateLimit-Remaining"] == "0"

        rejected = await client.post("/byok/validate")
        assert rejected.status_code == 429
        body = rejected.json()
        assert body["error"]["code"] == "rate_limited"
        assert body["error"]["details"] == {"retry_after": 300}
        assert body["retry_after"] == 300
        assert rejected.headers["Retry-After"] == "300"
        assert rejected.headers["X-RateLimit-Limit"] == "10"
        assert rejected.headers["X-RateLimit-Remaining"] == "0"
        assert rejected.headers["X-RateLimit-Window"] == "300"


async def test_endpoint_specific_rate_headers_survive_generic_middleware(counter_redis):
    """The generic request limiter must not overwrite a handler's daily budget."""
    app = FastAPI()
    app.add_middleware(rate_limiting.RateLimitMiddleware)

    @app.get("/developer/usage")
    async def developer_usage():
        return JSONResponse(
            {"plan_id": "pro"},
            headers={
                "X-RateLimit-Limit": "1000",
                "X-RateLimit-Remaining": "999",
                "X-RateLimit-Reset": "42",
                "X-RateLimit-Window": "86400",
            },
        )

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/developer/usage")
        assert response.status_code == 200
        assert response.headers["X-RateLimit-Limit"] == "1000"
        assert response.headers["X-RateLimit-Remaining"] == "999"
        assert response.headers["X-RateLimit-Window"] == "86400"
