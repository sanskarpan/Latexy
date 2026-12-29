"""Rate-limit and abuse operations dashboard coverage (#2141).

Pure unit tests cover metric aggregation, hashing, route normalization, small
cohort suppression, BYOK buckets, fail-open/unavailable display, log-link
configuration and review validation. Database-backed tests cover admin RBAC,
audit persistence and privacy boundaries in CI where Postgres is available.
"""

from __future__ import annotations

import copy
import hashlib
import json
import logging
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.admin_rate_limit_routes import RateLimitReviewRequest
from app.middleware import rate_limiting
from app.middleware.request_context import RequestContextMiddleware
from app.services import rate_limit_metrics_service as metrics
from app.services.admin_audit_service import AdminActor

FIXED_NOW = 7_200.0  # 1970-01-01T02:00:00Z: minute 120, hour 2


# ── Minimal in-memory Redis double ──────────────────────────────────────────


class _FakePipeline:
    def __init__(self, redis: "FakeRedis") -> None:
        self.redis = redis
        self.ops: list[tuple[str, tuple[Any, ...]]] = []

    def hincrby(self, name: str, key: str, amount: int = 1):
        self.ops.append(("hincrby", (name, key, amount)))
        return self

    def expire(self, name: str, ttl: int):
        self.ops.append(("expire", (name, ttl)))
        return self

    def zincrby(self, name: str, amount: float, value: str):
        self.ops.append(("zincrby", (name, amount, value)))
        return self

    def zremrangebyrank(self, name: str, start: int, stop: int):
        self.ops.append(("zremrangebyrank", (name, start, stop)))
        return self

    def lpush(self, name: str, value: str):
        self.ops.append(("lpush", (name, value)))
        return self

    def ltrim(self, name: str, start: int, stop: int):
        self.ops.append(("ltrim", (name, start, stop)))
        return self

    def hgetall(self, name: str):
        self.ops.append(("hgetall", (name,)))
        return self

    def zrevrange(self, name: str, start: int, end: int, withscores: bool = False):
        self.ops.append(("zrevrange", (name, start, end, withscores)))
        return self

    def zcard(self, name: str):
        self.ops.append(("zcard", (name,)))
        return self

    def zscore(self, name: str, value: str):
        self.ops.append(("zscore", (name, value)))
        return self

    def lrange(self, name: str, start: int, end: int):
        self.ops.append(("lrange", (name, start, end)))
        return self

    def zremrangebyscore(self, name: str, min_score: float, max_score: float):
        self.ops.append(("zremrangebyscore", (name, min_score, max_score)))
        return self

    def zadd(self, name: str, mapping: dict[str, float]):
        self.ops.append(("zadd", (name, mapping)))
        return self

    async def execute(self):
        if self.redis.fail:
            raise ConnectionError("redis down")
        return [getattr(self.redis, f"_{op}")(*args) for op, args in self.ops]


class FakeRedis:
    """Implements exactly the async Redis surface used by middleware/metrics."""

    def __init__(self) -> None:
        self.fail = False
        self.fail_ping = False
        self.hashes: dict[str, dict[str, str]] = {}
        self.zsets: dict[str, dict[str, float]] = {}
        self.lists: dict[str, list[str]] = {}
        self.ttls: dict[str, int] = {}
        self.kv: dict[str, int] = {}

    def pipeline(self):
        return _FakePipeline(self)

    async def ping(self):
        if self.fail or self.fail_ping:
            raise ConnectionError("redis down")
        return True

    async def eval(self, script, key_count, *args):
        if self.fail:
            raise ConnectionError("redis down")
        keys = args[:key_count]
        ttls = args[key_count:]
        results = []
        for index, key in enumerate(keys):
            self.kv[key] = self.kv.get(key, 0) + 1
            self.ttls[key] = int(ttls[index])
            results.append(self.kv[key])
        return results

    # Individual commands used through pipelines.
    def _hincrby(self, name, key, amount=1):
        bucket = self.hashes.setdefault(name, {})
        bucket[key] = str(int(bucket.get(key, 0)) + int(amount))
        return int(bucket[key])

    def _expire(self, name, ttl):
        self.ttls[name] = int(ttl)
        return 1

    def _zincrby(self, name, amount, value):
        bucket = self.zsets.setdefault(name, {})
        bucket[value] = float(bucket.get(value, 0.0)) + float(amount)
        return bucket[value]

    def _zremrangebyrank(self, name, start, stop):
        bucket = self.zsets.get(name)
        if not bucket:
            return 0
        items = sorted(bucket.items(), key=lambda kv: (kv[1], kv[0]))
        size = len(items)
        start_i = start if start >= 0 else max(0, size + start)
        stop_i = stop if stop >= 0 else size + stop
        start_i = max(0, start_i)
        stop_i = min(size - 1, stop_i)
        if size == 0 or start_i > stop_i:
            return 0
        removed = items[start_i : stop_i + 1]
        for member, _score in removed:
            bucket.pop(member, None)
        return len(removed)

    def _zremrangebyscore(self, name, min_score, max_score):
        bucket = self.zsets.get(name)
        if not bucket:
            return 0
        remove = [
            member
            for member, score in bucket.items()
            if float(min_score) <= score <= float(max_score)
        ]
        for member in remove:
            bucket.pop(member, None)
        return len(remove)

    def _zadd(self, name, mapping):
        bucket = self.zsets.setdefault(name, {})
        added = 0
        for member, score in mapping.items():
            if member not in bucket:
                added += 1
            bucket[member] = float(score)
        return added

    def _lpush(self, name, value):
        items = self.lists.setdefault(name, [])
        items.insert(0, value)
        return len(items)

    def _ltrim(self, name, start, stop):
        items = self.lists.get(name, [])
        start_i = start if start >= 0 else max(0, len(items) + start)
        stop_i = stop if stop >= 0 else len(items) + stop
        stop_i = min(len(items) - 1, stop_i)
        if start_i > stop_i:
            self.lists[name] = []
        else:
            self.lists[name] = items[start_i : stop_i + 1]
        return "OK"

    def _hgetall(self, name):
        return dict(self.hashes.get(name, {}))

    def _zrevrange(self, name, start, end, withscores=False):
        bucket = self.zsets.get(name, {})
        items = sorted(bucket.items(), key=lambda kv: (-kv[1], kv[0]))
        size = len(items)
        start_i = start if start >= 0 else max(0, size + start)
        stop_i = end if end >= 0 else size + end
        stop_i = min(size - 1, stop_i)
        if size == 0 or start_i > stop_i:
            return []
        subset = items[start_i : stop_i + 1]
        if withscores:
            return [(member, float(score)) for member, score in subset]
        return [member for member, _score in subset]

    def _zcard(self, name):
        return len(self.zsets.get(name, {}))

    def _zscore(self, name, value):
        bucket = self.zsets.get(name, {})
        return bucket.get(value)

    def _lrange(self, name, start, end):
        items = self.lists.get(name, [])
        size = len(items)
        start_i = start if start >= 0 else max(0, size + start)
        stop_i = end if end >= 0 else size + end
        stop_i = min(size - 1, stop_i)
        if size == 0 or start_i > stop_i:
            return []
        return list(items[start_i : stop_i + 1])


@pytest.fixture
def fake_redis(monkeypatch):
    fake = FakeRedis()
    monkeypatch.setattr(metrics.redis_manager, "redis_client", fake)
    monkeypatch.delenv("OBSERVABILITY_LOG_URL_TEMPLATE", raising=False)
    monkeypatch.setattr(metrics.settings, "OBSERVABILITY_LOG_URL_TEMPLATE", "")
    metrics.reset_state()
    yield fake
    metrics.reset_state()


def _snapshot_redis(redis: FakeRedis) -> dict[str, Any]:
    return {
        "hashes": copy.deepcopy(redis.hashes),
        "zsets": copy.deepcopy(redis.zsets),
        "lists": copy.deepcopy(redis.lists),
        "kv": copy.deepcopy(redis.kv),
    }


def _limiter_snapshot(redis: FakeRedis) -> dict[str, Any]:
    """Exclude request limiter/observability keys so middleware writes are harmless."""
    snapshot = _snapshot_redis(redis)
    filtered: dict[str, Any] = {}
    for section, entries in snapshot.items():
        filtered[section] = {
            key: value
            for key, value in entries.items()
            if not key.startswith(f"{metrics.KEY_PREFIX}:")
            and not (
                section == "kv" and key.startswith("rate_limit:")
            )
        }
    return filtered


# ── Pure unit coverage ──────────────────────────────────────────────────────


class TestRateLimitMetricsUnit:
    def test_client_ids_are_sha256_hashed_and_truncated(self):
        raw_ip_id = "ip:203.0.113.55"
        raw_user_id = f"user:{hashlib.sha256(b'secret-token').hexdigest()[:32]}"
        ip_hash = metrics.hash_client_id(raw_ip_id)
        user_hash = metrics.hash_client_id(raw_user_id)
        assert ip_hash == hashlib.sha256(raw_ip_id.encode()).hexdigest()[:12]
        assert len(ip_hash) == 12
        assert len(user_hash) == 12
        assert ip_hash != user_hash
        assert "203.0.113.55" not in ip_hash
        assert "secret-token" not in user_hash
        assert metrics.hash_client_id("") is None
        assert metrics.hash_client_id(None) is None

    def test_route_bucket_normalization_is_allowlisted_and_bounded(self):
        cases = {
            "/compile": "default:compile",
            "/public/compile?token=raw-secret": "default:compile",
            "/resumes/123/private?email=a@b.com": "default:resumes",
            "/jobs/abc/result": "default:jobs",
            "/ai/generate-bullets": "default:ai",
            "/ats/score?job=secret": "default:ats",
            "/byok/api-keys/123": "default:byok",
            "/me": "lightweight:bootstrap",
            "/config/feature-flags?x=1": "lightweight:bootstrap",
            "/github/connect": "integration:connect",
            "/totally/unknown/" + "x" * 300: "default:other",
            "": "default:other",
        }
        for path, expected in cases.items():
            label = metrics.route_bucket_for_path(path)
            assert label == expected
            assert label in metrics.ALLOWED_ROUTE_BUCKETS
            assert "?" not in label and "secret" not in label

        assert metrics.route_bucket_for_path("/byok/validate", category="byok", operation="validate") == "byok:validate"
        assert metrics.route_bucket_for_path("/byok/api-keys", category="byok", operation="add_key") == "byok:add_key"
        assert metrics.route_bucket_for_path("/byok/x", category="byok", operation="delete_key") == "byok:delete_key"
        assert metrics.route_bucket_for_path("/byok/x", category="byok", operation="unknown") == "byok:other"
        assert metrics.sanitize_route_bucket("/raw/path") == "default:other"
        assert metrics.sanitize_route_bucket("not-a-label", category="byok") == "byok:other"
        # The allowlist is fixed and small, capping metric cardinality.
        assert len(metrics.ALLOWED_ROUTE_BUCKETS) == len(metrics.ROUTE_BUCKET_CHOICES)
        assert len(metrics.ALLOWED_ROUTE_BUCKETS) <= 32

    async def test_aggregates_minute_and_hour_with_ttls_and_recent_ids(self, fake_redis):
        for index in range(6):
            await metrics.record_outcome(
                client_id=f"ip:203.0.113.{index}",
                route_bucket="default:compile",
                outcome="allowed",
                category="http",
                now=FIXED_NOW,
            )
        await metrics.record_outcome(
            client_id="ip:203.0.113.50",
            route_bucket="default:compile",
            outcome="blocked",
            category="http",
            request_id="req-blocked-1",
            now=FIXED_NOW,
        )
        await metrics.record_outcome(
            client_id="ip:203.0.113.50",
            route_bucket="default:compile",
            outcome="blocked",
            category="http",
            request_id="bad request id with spaces/203.0.113.50",
            now=FIXED_NOW,
        )
        # Next minute in the same hour updates hour totals but resets minute.
        await metrics.record_outcome(
            client_id="ip:203.0.113.77",
            route_bucket="lightweight:bootstrap",
            outcome="allowed",
            category="http",
            now=FIXED_NOW + 60,
        )

        minute = await metrics.get_dashboard("minute", now=FIXED_NOW)
        assert minute["status"] == "ok"
        assert minute["fail_open"] is False
        assert minute["window"] == "minute"
        assert minute["totals"]["allowed"] == 6
        assert minute["totals"]["blocked"] == 2
        assert minute["totals"]["total"] == 8
        assert minute["totals"]["rate_429"] == 0.25
        compile_row = next(
            row for row in minute["by_route"] if row["route_bucket"] == "default:compile"
        )
        assert compile_row == {
            "route_bucket": "default:compile",
            "category": "http",
            "allowed": 6,
            "blocked": 2,
            "total": 8,
            "rate_429": 0.25,
        }
        assert minute["recent_429"] == [
            {"request_id": "req-blocked-1", "log_url": None}
        ]
        # Only one client was blocked and there are 7 distinct clients in the
        # minute bucket; the cohort floor passes and hashes are truncated.
        assert len(minute["top_clients"]) == 1
        client_row = minute["top_clients"][0]
        assert client_row["client_hash"] == hashlib.sha256(
            b"ip:203.0.113.50"
        ).hexdigest()[:12]
        assert client_row["blocked"] == 2
        assert client_row["allowed"] == 0
        assert minute["suppression"]["applied"] is False
        assert minute["suppression"]["distinct_clients"] == 7
        assert minute["log_links"]["available"] is False
        assert minute["log_link_template"] is None

        # TTLs are set on both windows.
        minute_counts_key = f"{metrics.KEY_PREFIX}:minute:120:counts"
        hour_counts_key = f"{metrics.KEY_PREFIX}:hour:2:counts"
        assert fake_redis.ttls[minute_counts_key] == 120
        assert fake_redis.ttls[hour_counts_key] == 7200
        assert fake_redis.ttls[f"{metrics.KEY_PREFIX}:minute:120:recent_429"] == 120
        assert fake_redis.ttls[f"{metrics.KEY_PREFIX}:minute:120:clients_total"] == 120

        # The next minute bucket only contains its own outcome.
        next_minute = await metrics.get_dashboard("minute", now=FIXED_NOW + 60)
        assert next_minute["totals"]["allowed"] == 1
        assert next_minute["totals"]["blocked"] == 0
        assert next_minute["by_route"][0]["route_bucket"] == "lightweight:bootstrap"

        # The hour bucket accumulates both minutes (6+1 allowed, 2 blocked).
        hour = await metrics.get_dashboard("hour", now=FIXED_NOW)
        assert hour["totals"]["allowed"] == 7
        assert hour["totals"]["blocked"] == 2
        assert hour["totals"]["total"] == 9
        route_labels = {row["route_bucket"] for row in hour["by_route"]}
        assert route_labels == {"default:compile", "lightweight:bootstrap"}
        serialized = json.dumps({"minute": minute, "hour": hour})
        for raw in ("203.0.113.50", "203.0.113.55", "bad request id"):
            assert raw not in serialized
        redis_dump = json.dumps(
            {
                "hashes": fake_redis.hashes,
                "zsets": fake_redis.zsets,
                "lists": fake_redis.lists,
            }
        )
        assert "203.0.113." not in redis_dump
        assert "bad request id" not in redis_dump
        assert metrics.sanitize_request_id("203.0.113.50") is None
        assert metrics.sanitize_request_id("req-valid-1") == "req-valid-1"

    async def test_suppresses_top_clients_for_small_cohorts(self, fake_redis):
        # 4 distinct clients (1-4) suppress the offender display.
        for index in range(4):
            await metrics.record_outcome(
                client_id=f"ip:198.51.100.{index}",
                route_bucket="default:ai",
                outcome="blocked" if index == 0 else "allowed",
                request_id=f"req-small-{index}" if index == 0 else None,
                now=FIXED_NOW,
            )
        dashboard = await metrics.get_dashboard("minute", now=FIXED_NOW)
        assert dashboard["top_clients"] == []
        assert dashboard["suppression"]["applied"] is True
        assert dashboard["suppression"]["reason"] == "client_cohort_below_minimum"
        assert dashboard["suppression"]["minimum_cohort_size"] == 5
        assert dashboard["suppression"]["distinct_clients"] == 4
        assert dashboard["suppression"]["visible_clients"] == 0
        serialized = json.dumps(dashboard)
        for index in range(4):
            assert f"198.51.100.{index}" not in serialized
            assert hashlib.sha256(f"ip:198.51.100.{index}".encode()).hexdigest()[:12] not in serialized

        # A fifth distinct client crosses the floor; offenders appear hashed.
        await metrics.record_outcome(
            client_id="ip:198.51.100.4",
            route_bucket="default:ai",
            outcome="allowed",
            now=FIXED_NOW,
        )
        await metrics.record_outcome(
            client_id="ip:198.51.100.0",
            route_bucket="default:ai",
            outcome="blocked",
            now=FIXED_NOW,
        )
        visible = await metrics.get_dashboard("minute", now=FIXED_NOW)
        assert visible["suppression"]["applied"] is False
        assert visible["suppression"]["distinct_clients"] == 5
        assert len(visible["top_clients"]) == 1
        row = visible["top_clients"][0]
        assert row["client_hash"] == hashlib.sha256(b"ip:198.51.100.0").hexdigest()[:12]
        assert row["blocked"] == 2
        assert row["allowed"] == 0
        assert "198.51.100.0" not in json.dumps(visible)

    async def test_top_clients_are_capped(self, fake_redis):
        for index in range(30):
            for _ in range((index % 5) + 1):
                await metrics.record_outcome(
                    client_id=f"ip:192.0.2.{index}",
                    route_bucket="default:other",
                    outcome="blocked",
                    now=FIXED_NOW,
                )
        dashboard = await metrics.get_dashboard("minute", now=FIXED_NOW)
        assert len(dashboard["top_clients"]) == metrics.MAX_TOP_CLIENTS
        blocked_scores = [row["blocked"] for row in dashboard["top_clients"]]
        assert blocked_scores == sorted(blocked_scores, reverse=True)
        assert dashboard["suppression"]["applied"] is False
        assert dashboard["suppression"]["visible_clients"] == metrics.MAX_TOP_CLIENTS
        # Redis only tracks a bounded set of client buckets.
        assert (
            len(fake_redis.zsets[f"{metrics.KEY_PREFIX}:minute:120:clients_total"])
            <= metrics.MAX_TRACKED_CLIENTS
        )

    async def test_redis_outage_is_explicit_unavailable_fail_open_not_zero_filled(
        self, fake_redis, caplog
    ):
        fake_redis.fail = True
        caplog.set_level(logging.WARNING)
        ok = await metrics.record_outcome(
            client_id="ip:203.0.113.9",
            route_bucket="default:compile",
            outcome="blocked",
            request_id="req-outage",
            now=FIXED_NOW,
        )
        assert ok is False
        outage = await metrics.get_dashboard("minute", now=FIXED_NOW)
        assert outage["status"] == "unavailable"
        assert outage["fail_open"] is True
        assert outage["degraded"] is True
        assert outage["totals"] is None
        assert outage["by_route"] == []
        assert outage["top_clients"] == []
        assert outage["recent_429"] == []
        assert outage["byok"]["observed"] is None
        assert outage["byok"]["observed_available"] is False
        # Configured limits are static configuration, not fabricated observations.
        assert outage["byok"]["configured"]["validate"]["calls"] == 10
        assert "zero-filled" in outage["detail"]
        assert "203.0.113.9" not in json.dumps(outage)
        assert "203.0.113.9" not in caplog.text
        assert "req-outage" not in caplog.text

        # Missing Redis client produces the same explicit unavailable shape.
        metrics.reset_state()
        metrics.redis_manager.redis_client = None
        missing = await metrics.get_dashboard("minute", now=FIXED_NOW)
        assert missing["status"] == "unavailable"
        assert missing["fail_open"] is True
        assert missing["totals"] is None

    async def test_dashboard_read_error_returns_unavailable(self, fake_redis):
        await metrics.record_outcome(
            client_id="ip:203.0.113.1",
            route_bucket="default:compile",
            outcome="allowed",
            now=FIXED_NOW,
        )
        fake_redis.fail_ping = True
        result = await metrics.get_dashboard("hour", now=FIXED_NOW)
        assert result["status"] == "unavailable"
        assert result["fail_open"] is True
        assert result["totals"] is None
        assert result["byok"]["observed"] is None

    async def test_byok_configured_limits_match_middleware_and_observe_buckets(
        self, fake_redis
    ):
        middleware = rate_limiting.APIKeyRateLimitMiddleware(None)
        assert middleware.byok_limits == metrics.BYOK_LIMITS
        assert middleware.byok_limits == {
            "validate": {"calls": 10, "window": 300},
            "add_key": {"calls": 5, "window": 3600},
            "delete_key": {"calls": 10, "window": 3600},
        }
        for _ in range(3):
            await metrics.record_outcome(
                client_id="ip:203.0.113.10",
                route_bucket="byok:validate",
                outcome="allowed",
                category="byok",
                now=FIXED_NOW,
            )
        await metrics.record_outcome(
            client_id="ip:203.0.113.10",
            route_bucket="byok:validate",
            outcome="blocked",
            category="byok",
            request_id="req-byok-429",
            now=FIXED_NOW,
        )
        await metrics.record_outcome(
            client_id="ip:203.0.113.11",
            route_bucket="byok:add_key",
            outcome="allowed",
            category="byok",
            now=FIXED_NOW,
        )
        dashboard = await metrics.get_dashboard("minute", now=FIXED_NOW)
        assert dashboard["byok"]["observed_available"] is True
        assert dashboard["byok"]["configured"]["validate"] == {
            "calls": 10,
            "window_seconds": 300,
            "route_bucket": "byok:validate",
        }
        assert dashboard["byok"]["configured"]["add_key"]["calls"] == 5
        assert dashboard["byok"]["configured"]["delete_key"]["calls"] == 10
        assert dashboard["byok"]["observed"]["validate"] == {
            "allowed": 3,
            "blocked": 1,
            "total": 4,
            "rate_429": 0.25,
        }
        assert dashboard["byok"]["observed"]["add_key"]["allowed"] == 1
        assert dashboard["byok"]["observed"]["delete_key"]["total"] == 0
        by_route = {row["route_bucket"]: row for row in dashboard["by_route"]}
        assert by_route["byok:validate"]["category"] == "byok"
        assert by_route["byok:validate"]["blocked"] == 1
        assert dashboard["totals"]["byok"] == {"allowed": 4, "blocked": 1}

    async def test_log_link_template_is_optional_and_validated(
        self, fake_redis, monkeypatch
    ):
        await metrics.record_outcome(
            client_id="ip:203.0.113.12",
            route_bucket="default:compile",
            outcome="blocked",
            request_id="req-log-link",
            now=FIXED_NOW,
        )
        unset = await metrics.get_dashboard("minute", now=FIXED_NOW)
        assert unset["log_link_template"] is None
        assert unset["log_links"]["available"] is False
        assert unset["recent_429"][0]["log_url"] is None

        monkeypatch.setenv(
            "OBSERVABILITY_LOG_URL_TEMPLATE",
            "https://logs.example.com/search?request_id={request_id}&env=prod",
        )
        configured = await metrics.get_dashboard("minute", now=FIXED_NOW)
        assert configured["log_links"]["available"] is True
        assert configured["log_link_template"].startswith("https://logs.example.com/")
        assert configured["recent_429"][0]["log_url"] == (
            "https://logs.example.com/search?request_id=req-log-link&env=prod"
        )

        for invalid in (
            "javascript:alert({request_id})",
            "https://logs.example.com/search",
            "not a url {request_id}",
        ):
            monkeypatch.setenv("OBSERVABILITY_LOG_URL_TEMPLATE", invalid)
            rejected = await metrics.get_dashboard("minute", now=FIXED_NOW)
            assert rejected["log_links"]["available"] is False
            assert rejected["log_link_template"] is None
            assert rejected["recent_429"][0]["log_url"] is None

    async def test_middleware_records_http_outcomes_without_changing_429_contract(
        self, fake_redis, monkeypatch
    ):
        monkeypatch.setattr(rate_limiting.time, "time", lambda: FIXED_NOW)
        app = FastAPI()
        app.add_middleware(rate_limiting.RateLimitMiddleware, calls_per_minute=1, calls_per_hour=10)
        app.add_middleware(RequestContextMiddleware)

        @app.get("/compile")
        async def compile_endpoint():
            return {"ok": True}

        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            allowed = await client.get(
                "/compile",
                headers={"Authorization": "Bearer raw-secret-token", "X-Request-ID": "req-allowed"},
            )
            assert allowed.status_code == 200
            blocked = await client.get(
                "/compile",
                headers={
                    "Authorization": "Bearer raw-secret-token",
                    "X-Request-ID": "req-429-middleware",
                },
            )
            assert blocked.status_code == 429
            assert blocked.json()["error"]["code"] == "rate_limited"
            assert blocked.headers["X-RateLimit-Limit"] == "1"

        dashboard = await metrics.get_dashboard("minute", now=FIXED_NOW)
        assert dashboard["status"] == "ok"
        assert dashboard["totals"]["allowed"] == 1
        assert dashboard["totals"]["blocked"] == 1
        assert dashboard["by_route"][0]["route_bucket"] == "default:compile"
        assert dashboard["recent_429"] == [
            {"request_id": "req-429-middleware", "log_url": None}
        ]
        serialized = json.dumps(dashboard) + json.dumps(blocked.json())
        assert "raw-secret-token" not in serialized
        assert "203.0.113" not in serialized

    async def test_byok_middleware_records_operation_buckets(self, fake_redis, monkeypatch):
        monkeypatch.setattr(rate_limiting.time, "time", lambda: FIXED_NOW)
        app = FastAPI()
        app.add_middleware(rate_limiting.APIKeyRateLimitMiddleware)
        app.add_middleware(RequestContextMiddleware)

        @app.post("/byok/validate")
        async def validate_key():
            return {"valid": False}

        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            for index in range(10):
                response = await client.post(
                    "/byok/validate",
                    headers={
                        "Authorization": "Bearer raw-byok-token",
                        "X-Request-ID": f"req-byok-{index}",
                    },
                )
                assert response.status_code == 200
            blocked = await client.post(
                "/byok/validate",
                headers={
                    "Authorization": "Bearer raw-byok-token",
                    "X-Request-ID": "req-byok-blocked",
                },
            )
            assert blocked.status_code == 429
            assert blocked.json()["error"]["code"] == "rate_limited"

        dashboard = await metrics.get_dashboard("minute", now=FIXED_NOW)
        observed = dashboard["byok"]["observed"]["validate"]
        assert observed["allowed"] == 10
        assert observed["blocked"] == 1
        assert observed["total"] == 11
        assert observed["rate_429"] == round(1 / 11, 4)
        assert dashboard["recent_429"][0]["request_id"] == "req-byok-blocked"
        route = next(
            row for row in dashboard["by_route"] if row["route_bucket"] == "byok:validate"
        )
        assert route["category"] == "byok"
        assert "raw-byok-token" not in json.dumps(dashboard)

    def test_review_request_model_rejects_invalid_and_extra_fields(self):
        valid = RateLimitReviewRequest(
            client_hash="0123456789ab",
            route_bucket="default:compile",
            window="minute",
            decision="false_positive",
            reason="Shared office NAT false positive",
            confirm=True,
        )
        assert valid.confirm is True
        base = valid.model_dump()
        for patch in (
            {"confirm": False},
            {"reason": "x"},
            {"reason": "x" * 501},
            {"route_bucket": "/raw/path"},
            {"client_hash": "NOT-A-HASH"},
            {"client_hash": "0123456789ab0"},
            {"window": "day"},
            {"decision": "approve"},
            {"ip_address": "203.0.113.5"},
            {"user_agent": "Mozilla/5.0"},
        ):
            payload = {**base, **patch}
            with pytest.raises(ValidationError):
                RateLimitReviewRequest(**payload)

    async def test_create_review_validation_and_audit_metadata(self):
        class FakeDb:
            def __init__(self) -> None:
                self.added = []
                self.committed = False
                self.rolled_back = False

            def add(self, obj):
                self.added.append(obj)

            async def flush(self):
                return None

            async def commit(self):
                self.committed = True

            async def refresh(self, obj):
                return None

            async def rollback(self):
                self.rolled_back = True

        actor = AdminActor(user_id="admin-1", email="admin@example.com", role="admin")
        db = FakeDb()
        result = await metrics.create_review(
            db,
            client_hash="0123456789ab",
            route_bucket="default:compile",
            window="minute",
            decision="false_positive",
            reason="  Shared   office NAT false positive  ",
            confirm=True,
            actor=actor,
        )
        assert db.committed is True
        assert result["decision"] == "false_positive"
        assert result["target_id"] == "0123456789ab"
        assert result["advisory_only"] is True
        assert result["limiter_mutated"] is False
        assert result["reason"] == "Shared office NAT false positive"
        row = db.added[0]
        assert row.action == "rate_limit.review"
        assert row.target_type == "rate_limit_client"
        assert row.target_id == "0123456789ab"
        assert row.event_metadata["decision"] == "false_positive"
        assert row.event_metadata["route_bucket"] == "default:compile"
        assert row.event_metadata["window"] == "minute"
        assert row.event_metadata["advisory_only"] is True
        assert row.event_metadata["limiter_mutated"] is False
        serialized = json.dumps(
            {
                "target_id": row.target_id,
                "reason": row.reason,
                "after": row.after_state,
                "metadata": row.event_metadata,
            }
        )
        assert "203.0.113" not in serialized
        assert "Mozilla" not in serialized

        for kwargs in (
            {"confirm": False},
            {"reason": "x"},
            {"route_bucket": "default:/secret"},
            {"client_hash": "ip:203.0.113.5"},
            {"window": "week"},
            {"decision": "approve"},
        ):
            args = {
                "client_hash": "0123456789ab",
                "route_bucket": "default:compile",
                "window": "minute",
                "decision": "expected",
                "reason": "Valid reason text",
                "confirm": True,
                **kwargs,
            }
            with pytest.raises(metrics.RateLimitReviewError):
                await metrics.create_review(db, actor=actor, **args)
        assert len(db.added) == 1


# ── Database-backed API coverage (CI Postgres) ──────────────────────────────


def _now() -> datetime:
    return datetime.now(timezone.utc)


async def _create_user(
    db: AsyncSession, *, role: str = "admin", tag: str | None = None
) -> tuple[str, dict[str, str]]:
    user_id = str(uuid.uuid4())
    marker = tag or uuid.uuid4().hex
    token = f"rlm_sess_{uuid.uuid4().hex}"
    await db.execute(
        text(
            "INSERT INTO users (id, email, name, role, email_verified, "
            "subscription_plan, subscription_status, trial_used) "
            "VALUES (:id, :email, 'Rate Limit Admin Test', :role, true, 'free', 'active', false)"
        ),
        {
            "id": user_id,
            "email": f"test_rl_{marker}@example.com",
            "role": role,
        },
    )
    await db.execute(
        text(
            'INSERT INTO session (id, "userId", "expiresAt", token) '
            "VALUES (:id, :uid, :exp, :tok)"
        ),
        {
            "id": str(uuid.uuid4()),
            "uid": user_id,
            "exp": _now() + timedelta(days=1),
            "tok": token,
        },
    )
    await db.commit()
    return user_id, {"Authorization": f"Bearer {token}"}


async def _cleanup_users(db: AsyncSession) -> None:
    await db.execute(
        text("DELETE FROM session WHERE token LIKE 'rlm_sess_%'")
    )
    await db.execute(
        text("DELETE FROM users WHERE email LIKE 'test_rl_%'")
    )
    await db.commit()


class TestRateLimitAdminApi:
    async def test_admin_authz_401_403_200(
        self, client: AsyncClient, db_session: AsyncSession, fake_redis
    ):
        try:
            assert (await client.get("/admin/operations/rate-limits")).status_code == 401
            assert (
                await client.get("/admin/operations/rate-limits/reviews")
            ).status_code == 401
            assert (
                await client.post(
                    "/admin/operations/rate-limits/reviews",
                    json={
                        "client_hash": "0123456789ab",
                        "route_bucket": "default:compile",
                        "window": "minute",
                        "decision": "false_positive",
                        "reason": "Not an admin",
                        "confirm": True,
                    },
                )
            ).status_code == 401

            for role in ("user", "support"):
                _uid, headers = await _create_user(db_session, role=role)
                assert (
                    await client.get(
                        "/admin/operations/rate-limits", headers=headers
                    )
                ).status_code == 403
                assert (
                    await client.get(
                        "/admin/operations/rate-limits/reviews", headers=headers
                    )
                ).status_code == 403
                assert (
                    await client.post(
                        "/admin/operations/rate-limits/reviews",
                        json={
                            "client_hash": "0123456789ab",
                            "route_bucket": "default:compile",
                            "window": "minute",
                            "decision": "false_positive",
                            "reason": "Not an admin",
                            "confirm": True,
                        },
                        headers=headers,
                    )
                ).status_code == 403

            _admin_id, admin = await _create_user(db_session, role="admin")
            dashboard = await client.get(
                "/admin/operations/rate-limits", headers=admin
            )
            assert dashboard.status_code == 200, dashboard.text
            assert dashboard.json()["status"] == "ok"
            reviews = await client.get(
                "/admin/operations/rate-limits/reviews", headers=admin
            )
            assert reviews.status_code == 200, reviews.text
            assert "items" in reviews.json()
        finally:
            await _cleanup_users(db_session)

    async def test_dashboard_aggregates_and_review_audit_without_raw_identifiers(
        self, client: AsyncClient, db_session: AsyncSession, fake_redis
    ):
        try:
            _admin_id, admin = await _create_user(db_session, role="admin")
            raw_user_agent = f"AbuseBot/9.9 (raw-agent-{uuid.uuid4().hex})"
            target_client_id = f"ip:203.0.113.{uuid.uuid4().hex[:12]}"
            for index in range(6):
                await metrics.record_outcome(
                    client_id=f"ip:203.0.113.{uuid.uuid4().hex[:12]}",
                    route_bucket="default:compile",
                    outcome="allowed",
                    category="http",
                )
            await metrics.record_outcome(
                client_id=target_client_id,
                route_bucket="default:compile",
                outcome="blocked",
                category="http",
                request_id="req-api-blocked-1",
            )
            await metrics.record_outcome(
                client_id=target_client_id,
                route_bucket="byok:validate",
                outcome="blocked",
                category="byok",
                request_id="req-api-byok-blocked",
            )

            dashboard = await client.get(
                "/admin/operations/rate-limits",
                params={"window": "minute"},
                headers={**admin, "User-Agent": raw_user_agent},
            )
            assert dashboard.status_code == 200, dashboard.text
            body = dashboard.json()
            assert body["window"] == "minute"
            assert body["status"] == "ok"
            assert body["fail_open"] is False
            assert body["totals"]["blocked"] == 2
            assert body["byok"]["observed"]["validate"]["blocked"] == 1
            assert body["recent_429"][0]["request_id"] == "req-api-byok-blocked"
            assert body["recent_429"][1]["request_id"] == "req-api-blocked-1"
            client_hash = hashlib.sha256(target_client_id.encode()).hexdigest()[:12]
            assert any(
                row["client_hash"] == client_hash for row in body["top_clients"]
            )
            serialized = dashboard.text
            assert "203.0.113." not in serialized
            assert raw_user_agent not in serialized
            assert "req-api-blocked-1" in serialized

            before = _limiter_snapshot(fake_redis)
            review = await client.post(
                "/admin/operations/rate-limits/reviews",
                json={
                    "client_hash": client_hash,
                    "route_bucket": "default:compile",
                    "window": "minute",
                    "decision": "false_positive",
                    "reason": "Shared office NAT false positive",
                    "confirm": True,
                    "user_agent": raw_user_agent,
                },
                headers=admin,
            )
            # Extra fields (raw identifiers) are rejected by strict validation.
            assert review.status_code == 422

            valid = await client.post(
                "/admin/operations/rate-limits/reviews",
                json={
                    "client_hash": client_hash,
                    "route_bucket": "default:compile",
                    "window": "minute",
                    "decision": "false_positive",
                    "reason": "Shared office NAT false positive",
                    "confirm": True,
                },
                headers={**admin, "User-Agent": raw_user_agent},
            )
            assert valid.status_code == 200, valid.text
            decision = valid.json()
            assert decision["decision"] == "false_positive"
            assert decision["client_hash"] == client_hash
            assert decision["target_type"] == "rate_limit_client"
            assert decision["advisory_only"] is True
            assert decision["limiter_mutated"] is False
            # Advisory only: limiter/allowlist state was not mutated.
            assert _limiter_snapshot(fake_redis) == before
            assert "203.0.113." not in valid.text
            assert raw_user_agent not in valid.text

            for invalid_payload in (
                {
                    "confirm": False,
                    "reason": "Shared office NAT false positive",
                },
                {"confirm": True, "reason": "x"},
                {"confirm": True, "route_bucket": "/raw/path"},
                {"confirm": True, "client_hash": "203.0.113.20"},
                {"confirm": True, "decision": "approve"},
                {"confirm": True, "window": "day"},
            ):
                payload = {
                    "client_hash": client_hash,
                    "route_bucket": "default:compile",
                    "window": "minute",
                    "decision": "expected",
                    "reason": "Shared office NAT false positive",
                    "confirm": True,
                    **invalid_payload,
                }
                rejected = await client.post(
                    "/admin/operations/rate-limits/reviews",
                    json=payload,
                    headers=admin,
                )
                assert rejected.status_code == 422, (invalid_payload, rejected.text)

            row = (
                await db_session.execute(
                    text(
                        "SELECT action, target_type, target_id, reason, before, after, "
                        "event_metadata, actor_user_id FROM admin_audit_log "
                        "WHERE action = 'rate_limit.review' AND target_id = :target "
                        "ORDER BY created_at DESC LIMIT 1"
                    ),
                    {"target": client_hash},
                )
            ).one()
            assert row.action == "rate_limit.review"
            assert row.target_type == "rate_limit_client"
            assert row.target_id == client_hash
            assert row.reason == "Shared office NAT false positive"
            assert row.event_metadata["decision"] == "false_positive"
            assert row.event_metadata["route_bucket"] == "default:compile"
            assert row.event_metadata["window"] == "minute"
            assert row.event_metadata["advisory_only"] is True
            assert row.event_metadata["limiter_mutated"] is False
            audit_text = " ".join(
                str(part)
                for part in (
                    row.action,
                    row.target_type,
                    row.target_id,
                    row.reason,
                    row.before,
                    row.after,
                    row.event_metadata,
                    row.actor_user_id,
                )
            )
            assert "203.0.113." not in audit_text
            assert raw_user_agent not in audit_text

            history = await client.get(
                "/admin/operations/rate-limits/reviews",
                params={"limit": 100},
                headers=admin,
            )
            assert history.status_code == 200, history.text
            history_body = history.json()
            assert history_body["advisory_only"] is True
            matching = [
                item
                for item in history_body["items"]
                if item["client_hash"] == client_hash
                and item["decision"] == "false_positive"
            ]
            assert matching
            assert matching[0]["route_bucket"] == "default:compile"
            assert matching[0]["limiter_mutated"] is False
            history_text = json.dumps(history_body)
            assert "203.0.113." not in history_text
            assert raw_user_agent not in history_text
            assert "ip_address" not in history_text
            assert "user_agent" not in history_text
        finally:
            await _cleanup_users(db_session)

    async def test_dashboard_redis_outage_response_is_explicit(
        self, client: AsyncClient, db_session: AsyncSession, fake_redis
    ):
        try:
            _admin_id, admin = await _create_user(db_session, role="admin")
            fake_redis.fail = True
            outage = await client.get(
                "/admin/operations/rate-limits", headers=admin
            )
            assert outage.status_code == 200, outage.text
            body = outage.json()
            assert body["status"] == "unavailable"
            assert body["fail_open"] is True
            assert body["totals"] is None
            assert body["by_route"] == []
            assert body["top_clients"] == []
            assert body["byok"]["observed"] is None
            assert body["recent_429"] == []
        finally:
            await _cleanup_users(db_session)
