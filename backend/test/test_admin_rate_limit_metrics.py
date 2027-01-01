"""Rate-limit and abuse operations dashboard coverage (#2141).

Pure unit tests cover metric aggregation, hashing, route normalization, small
cohort suppression, BYOK buckets, fail-open/unavailable display, log-link
configuration and review validation. Database-backed tests cover admin RBAC,
audit persistence and privacy boundaries in CI where Postgres is available.
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import hmac
import json
import logging
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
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
FIXED_BUCKET_START = datetime.fromtimestamp(FIXED_NOW, tz=timezone.utc)
REQ_ALLOWED = "11111111-1111-4111-8111-111111111111"
REQ_BLOCKED_1 = "22222222-2222-4222-8222-222222222222"
REQ_BLOCKED_2 = "33333333-3333-4333-8333-333333333333"


def _uuid() -> str:
    return str(uuid.uuid4())


def _expected_client_hash(raw_client_id: str) -> str:
    secret = (getattr(metrics.settings, "RATE_LIMIT_METRICS_HMAC_KEY", "") or "").strip()
    if not secret:
        secret = (
            getattr(metrics.settings, "BETTER_AUTH_SECRET", "")
            or getattr(metrics.settings, "JWT_SECRET_KEY", "")
        ).strip()
    key = hmac.new(
        secret.encode(),
        b"latexy.rate-limit.metrics.client-hash.key.v1",
        hashlib.sha256,
    ).digest()
    return hmac.new(key, raw_client_id.encode(), hashlib.sha256).hexdigest()[:12]


def _bucket_start_iso(window: str = "minute", now: float | None = None) -> str:
    moment = time.time() if now is None else now
    seconds = metrics.WINDOW_SECONDS[window]
    start = int(moment) // seconds * seconds
    return metrics._iso(float(start))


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

    def set(self, name: str, value: str, ex: int | None = None):
        self.ops.append(("set", (name, value, ex)))
        return self

    def get(self, name: str):
        self.ops.append(("get", (name,)))
        return self

    async def execute(self):
        redis = self.redis
        redis.pipeline_execute_calls += 1
        if redis.pipeline_started is not None:
            redis.pipeline_started.set()
        if redis.pipeline_gate is not None:
            await redis.pipeline_gate.wait()
        if redis.pipeline_delay:
            await asyncio.sleep(redis.pipeline_delay)
        if redis.pipeline_failures_remaining > 0:
            redis.pipeline_failures_remaining -= 1
            raise ConnectionError("redis pipeline down")
        if redis.fail or redis.fail_pipeline:
            raise ConnectionError("redis pipeline down")
        result = [getattr(redis, f"_{op}")(*args) for op, args in self.ops]
        if redis.pipeline_succeeded is not None:
            redis.pipeline_succeeded.set()
        return result


class FakeRedis:
    """Implements exactly the async Redis surface used by middleware/metrics."""

    def __init__(self) -> None:
        self.fail = False
        self.fail_ping = False
        self.fail_eval = False
        self.fail_pipeline = False
        self.pipeline_delay = 0.0
        self.eval_delay = 0.0
        self.pipeline_started: asyncio.Event | None = None
        self.pipeline_gate: asyncio.Event | None = None
        self.pipeline_succeeded: asyncio.Event | None = None
        self.pipeline_failures_remaining = 0
        self.pipeline_execute_calls = 0
        self.hashes: dict[str, dict[str, str]] = {}
        self.zsets: dict[str, dict[str, float]] = {}
        self.lists: dict[str, list[str]] = {}
        self.strings: dict[str, str] = {}
        self.ttls: dict[str, int] = {}
        self.kv: dict[str, int] = {}

    def pipeline(self, transaction: bool = True):
        return _FakePipeline(self)

    async def ping(self):
        if self.fail or self.fail_ping:
            raise ConnectionError("redis down")
        return True

    async def eval(self, script, key_count, *args):
        if self.eval_delay:
            await asyncio.sleep(self.eval_delay)
        if self.fail or self.fail_eval:
            raise ConnectionError("redis eval down")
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

    def _set(self, name, value, ex=None):
        self.strings[name] = value
        if ex is not None:
            self.ttls[name] = int(ex)
        return True

    def _get(self, name):
        return self.strings.get(name)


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
        "strings": copy.deepcopy(redis.strings),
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
    def test_client_ids_are_keyed_hmac_hashed_and_truncated(self, monkeypatch):
        raw_ip_id = "ip:203.0.113.55"
        raw_user_id = f"user:{hashlib.sha256(b'secret-token').hexdigest()[:32]}"
        ip_hash = metrics.hash_client_id(raw_ip_id)
        user_hash = metrics.hash_client_id(raw_user_id)
        assert ip_hash == _expected_client_hash(raw_ip_id)
        assert ip_hash != hashlib.sha256(raw_ip_id.encode()).hexdigest()[:12]
        assert len(ip_hash) == 12
        assert len(user_hash) == 12
        assert ip_hash != user_hash
        # Same input is stable for cooldown/metrics and contains no raw address.
        assert metrics.hash_client_id(raw_ip_id) == ip_hash
        assert "203.0.113.55" not in ip_hash
        assert "secret-token" not in user_hash
        assert metrics.hash_client_id("") is None
        assert metrics.hash_client_id(None) is None

        # A different server secret produces a different digest.
        monkeypatch.setattr(metrics.settings, "RATE_LIMIT_METRICS_HMAC_KEY", "dedicated-review-key")
        changed = metrics.hash_client_id(raw_ip_id)
        assert changed != ip_hash
        assert changed == _expected_client_hash(raw_ip_id)

        # Missing server secret fails safe: no reversible hash is stored.
        monkeypatch.setattr(metrics.settings, "RATE_LIMIT_METRICS_HMAC_KEY", "")
        monkeypatch.setattr(metrics.settings, "BETTER_AUTH_SECRET", "")
        monkeypatch.setattr(metrics.settings, "JWT_SECRET_KEY", "")
        assert metrics.hash_client_id(raw_ip_id) is None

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
            request_id=REQ_BLOCKED_1,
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
            {"request_id": REQ_BLOCKED_1, "log_url": None}
        ]
        # Only one client was blocked and there are 7 distinct clients in the
        # minute bucket; the cohort floor passes and hashes are keyed HMAC.
        assert len(minute["top_clients"]) == 1
        client_row = minute["top_clients"][0]
        assert client_row["client_hash"] == _expected_client_hash("ip:203.0.113.50")
        assert client_row["blocked"] == 2
        assert client_row["allowed"] == 0
        assert minute["suppression"]["applied"] is False
        assert minute["suppression"]["distinct_clients"] == 7
        assert minute["log_links"]["available"] is False
        assert "log_link_template" not in minute
        assert minute["privacy"]["client_identifiers"] == "hmac_sha256_keyed_truncated_12_hex"
        assert minute["allowed_route_buckets"] == list(metrics.ROUTE_BUCKET_CHOICES)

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
        for malicious in (
            "req-valid-1",
            "sk-live-1234567890abcdef",
            "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.signature",
            "203.0.113.50:443",
            ".",
            "..",
            "<script>alert(1)</script>",
            "../admin",
        ):
            assert metrics.sanitize_request_id(malicious) is None
        assert metrics.sanitize_request_id(REQ_ALLOWED) == REQ_ALLOWED
        assert metrics.sanitize_request_id(REQ_ALLOWED.upper()) == REQ_ALLOWED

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
            assert _expected_client_hash(f"ip:198.51.100.{index}") not in serialized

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
        assert row["client_hash"] == _expected_client_hash("ip:198.51.100.0")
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
        # Redis only tracks a bounded (over-provisioned for delayed trim) set.
        assert (
            len(fake_redis.zsets[f"{metrics.KEY_PREFIX}:minute:120:clients_total"])
            <= metrics.CLIENT_TRACKING_HARD_CAP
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
            request_id=REQ_BLOCKED_2,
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
        assert REQ_BLOCKED_2 not in caplog.text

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
            request_id=REQ_BLOCKED_1,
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
            request_id=REQ_BLOCKED_1,
            now=FIXED_NOW,
        )
        unset = await metrics.get_dashboard("minute", now=FIXED_NOW)
        assert "log_link_template" not in unset
        assert unset["log_links"]["available"] is False
        assert unset["recent_429"][0]["log_url"] is None

        monkeypatch.setenv(
            "OBSERVABILITY_LOG_URL_TEMPLATE",
            "https://logs.example.com/search?request_id={request_id}&env=prod",
        )
        configured = await metrics.get_dashboard("minute", now=FIXED_NOW)
        assert configured["log_links"]["available"] is True
        assert "log_link_template" not in configured
        assert configured["recent_429"][0]["log_url"] == (
            f"https://logs.example.com/search?request_id={REQ_BLOCKED_1}&env=prod"
        )

        for invalid in (
            "javascript:alert({request_id})",
            "https://logs.example.com/search",
            "not a url {request_id}",
            "https://user:pass@logs.example.com/search?request_id={request_id}",
            "https://{request_id}.example.com/search",
            "https://logs.example.com/search?request_id={request_id}&other={request_id}",
        ):
            monkeypatch.setenv("OBSERVABILITY_LOG_URL_TEMPLATE", invalid)
            rejected = await metrics.get_dashboard("minute", now=FIXED_NOW)
            assert rejected["log_links"]["available"] is False
            assert "log_link_template" not in rejected
            assert rejected["recent_429"][0]["log_url"] is None
            assert "user:pass" not in json.dumps(rejected)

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
                headers={"Authorization": "Bearer raw-secret-token", "X-Request-ID": REQ_ALLOWED},
            )
            assert allowed.status_code == 200
            blocked = await client.get(
                "/compile",
                headers={
                    "Authorization": "Bearer raw-secret-token",
                    "X-Request-ID": REQ_BLOCKED_1,
                },
            )
            assert blocked.status_code == 429
            assert blocked.json()["error"]["code"] == "rate_limited"
            assert blocked.headers["X-RateLimit-Limit"] == "1"

        await metrics.flush_pending()
        dashboard = await metrics.get_dashboard("minute", now=FIXED_NOW)
        assert dashboard["status"] == "ok"
        assert dashboard["totals"]["allowed"] == 1
        assert dashboard["totals"]["blocked"] == 1
        assert dashboard["by_route"][0]["route_bucket"] == "default:compile"
        assert dashboard["recent_429"] == [
            {"request_id": REQ_BLOCKED_1, "log_url": None}
        ]
        serialized = json.dumps(dashboard) + json.dumps(blocked.json())
        assert "raw-secret-token" not in serialized
        assert "203.0.113" not in serialized

    async def test_app_level_429_is_counted_blocked(self, fake_redis, monkeypatch):
        monkeypatch.setattr(rate_limiting.time, "time", lambda: FIXED_NOW)
        app = FastAPI()
        app.add_middleware(rate_limiting.RateLimitMiddleware, calls_per_minute=60, calls_per_hour=100)
        app.add_middleware(RequestContextMiddleware)

        @app.get("/ai/limited")
        async def app_level_limit():
            return JSONResponse(status_code=429, content={"error": {"code": "handler_limited"}})

        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            response = await client.get(
                "/ai/limited",
                headers={"Authorization": "Bearer raw-secret-token", "X-Request-ID": REQ_BLOCKED_2},
            )
            assert response.status_code == 429

        await metrics.flush_pending()
        dashboard = await metrics.get_dashboard("minute", now=FIXED_NOW)
        assert dashboard["totals"] == {
            "allowed": 0,
            "blocked": 1,
            "total": 1,
            "rate_429": 1.0,
            "http": {"allowed": 0, "blocked": 1},
            "byok": {"allowed": 0, "blocked": 0},
        }
        route = next(row for row in dashboard["by_route"] if row["route_bucket"] == "default:ai")
        assert route["blocked"] == 1
        assert dashboard["recent_429"][0]["request_id"] == REQ_BLOCKED_2

    async def test_byok_middleware_records_operation_buckets(self, fake_redis, monkeypatch):
        monkeypatch.setattr(rate_limiting.time, "time", lambda: FIXED_NOW)
        app = FastAPI()
        app.add_middleware(rate_limiting.APIKeyRateLimitMiddleware)
        app.add_middleware(RequestContextMiddleware)

        @app.post("/byok/validate")
        async def validate_key():
            return {"valid": False}

        request_ids = [_uuid() for _ in range(10)]
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            for request_id in request_ids:
                response = await client.post(
                    "/byok/validate",
                    headers={
                        "Authorization": "Bearer raw-byok-token",
                        "X-Request-ID": request_id,
                    },
                )
                assert response.status_code == 200
            blocked = await client.post(
                "/byok/validate",
                headers={
                    "Authorization": "Bearer raw-byok-token",
                    "X-Request-ID": REQ_BLOCKED_1,
                },
            )
            assert blocked.status_code == 429
            assert blocked.json()["error"]["code"] == "rate_limited"

        await metrics.flush_pending()
        dashboard = await metrics.get_dashboard("minute", now=FIXED_NOW)
        observed = dashboard["byok"]["observed"]["validate"]
        assert observed["allowed"] == 10
        assert observed["blocked"] == 1
        assert observed["total"] == 11
        assert observed["rate_429"] == round(1 / 11, 4)
        assert dashboard["recent_429"][0]["request_id"] == REQ_BLOCKED_1
        route = next(
            row for row in dashboard["by_route"] if row["route_bucket"] == "byok:validate"
        )
        assert route["category"] == "byok"
        assert route["total"] == 11
        assert "raw-byok-token" not in json.dumps(dashboard)
        assert len(dashboard["by_route"]) == 1

    async def test_stacked_byok_middlewares_record_once_not_twice(self, fake_redis, monkeypatch):
        monkeypatch.setattr(rate_limiting.time, "time", lambda: FIXED_NOW)
        app = FastAPI()
        app.add_middleware(rate_limiting.APIKeyRateLimitMiddleware)
        app.add_middleware(
            rate_limiting.RateLimitMiddleware,
            calls_per_minute=60,
            calls_per_hour=1000,
        )
        app.add_middleware(RequestContextMiddleware)

        @app.post("/byok/validate")
        async def validate_key():
            return {"valid": False}

        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            response = await client.post(
                "/byok/validate",
                headers={
                    "Authorization": "Bearer raw-byok-token",
                    "X-Request-ID": REQ_ALLOWED,
                },
            )
            assert response.status_code == 200

        await metrics.flush_pending()
        dashboard = await metrics.get_dashboard("minute", now=FIXED_NOW)
        assert dashboard["totals"]["total"] == 1
        assert dashboard["totals"]["allowed"] == 1
        assert dashboard["by_route"] == [
            {
                "route_bucket": "byok:validate",
                "category": "byok",
                "allowed": 1,
                "blocked": 0,
                "total": 1,
                "rate_429": 0.0,
            }
        ]
        assert dashboard["byok"]["observed"]["validate"]["total"] == 1

    async def test_stacked_byok_blocked_429_recorded_once_with_correct_outcome(
        self, fake_redis, monkeypatch
    ):
        # Simulate the inner generic limiter rejecting the first request while
        # the outer BYOK limiter sees a 429 response. The old double-record bug
        # recorded that inner 429 as an outer "allowed" plus a duplicate row.
        monkeypatch.setattr(rate_limiting.time, "time", lambda: FIXED_NOW)
        app = FastAPI()
        app.add_middleware(
            rate_limiting.RateLimitMiddleware,
            calls_per_minute=0,
            calls_per_hour=0,
        )
        # APIKeyRateLimitMiddleware is registered last (outermost), matching
        # production order in app.main.
        app.add_middleware(rate_limiting.APIKeyRateLimitMiddleware)
        app.add_middleware(RequestContextMiddleware)

        @app.post("/byok/validate")
        async def validate_key():
            return {"valid": False}

        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            response = await client.post(
                "/byok/validate",
                headers={
                    "Authorization": "Bearer raw-byok-token",
                    "X-Request-ID": REQ_BLOCKED_1,
                },
            )
            assert response.status_code == 429
            assert response.json()["error"]["code"] == "rate_limited"

        await metrics.flush_pending()
        dashboard = await metrics.get_dashboard("minute", now=FIXED_NOW)
        assert dashboard["totals"]["total"] == 1
        assert dashboard["totals"]["allowed"] == 0
        assert dashboard["totals"]["blocked"] == 1
        assert dashboard["by_route"][0]["route_bucket"] == "byok:validate"
        assert dashboard["by_route"][0]["blocked"] == 1
        assert dashboard["byok"]["observed"]["validate"] == {
            "allowed": 0,
            "blocked": 1,
            "total": 1,
            "rate_429": 1.0,
        }
        assert dashboard["recent_429"][0]["request_id"] == REQ_BLOCKED_1

    async def test_malicious_request_id_headers_are_rejected_and_not_persisted(
        self, fake_redis, monkeypatch
    ):
        monkeypatch.setattr(rate_limiting.time, "time", lambda: FIXED_NOW)
        app = FastAPI()
        app.add_middleware(rate_limiting.RateLimitMiddleware, calls_per_minute=60, calls_per_hour=100)
        app.add_middleware(RequestContextMiddleware)

        @app.get("/compile")
        async def compile_endpoint():
            return {"ok": True}

        malicious_values = [
            "sk-live-1234567890abcdef1234567890",
            "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.signature",
            "203.0.113.50:443",
            "req-client-supplied",
            "../admin",
        ]
        accepted_ids: list[str] = []
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            for malicious in malicious_values:
                response = await client.get(
                    "/compile",
                    headers={
                        "Authorization": "Bearer raw-secret-token",
                        "X-Request-ID": malicious,
                    },
                )
                assert response.status_code == 200
                returned_id = response.headers["X-Request-ID"]
                assert returned_id != malicious
                assert metrics.sanitize_request_id(returned_id) == returned_id
                accepted_ids.append(returned_id)

        # Force a blocked request carrying a malicious header; only the server
        # generated UUID may be stored for recent_429/log links.
        app_blocked = FastAPI()
        app_blocked.add_middleware(
            rate_limiting.RateLimitMiddleware, calls_per_minute=0, calls_per_hour=0
        )
        app_blocked.add_middleware(RequestContextMiddleware)

        @app_blocked.get("/compile")
        async def compile_blocked_endpoint():
            return {"ok": True}

        malicious_blocked = "sk-live-blocked-secret-value"
        async with AsyncClient(
            transport=ASGITransport(app=app_blocked), base_url="http://test"
        ) as client:
            blocked = await client.get(
                "/compile",
                headers={
                    "Authorization": "Bearer raw-secret-token",
                    "X-Request-ID": malicious_blocked,
                },
            )
            assert blocked.status_code == 429
            assert blocked.headers["X-Request-ID"] != malicious_blocked
            blocked_id = blocked.headers["X-Request-ID"]
            assert metrics.sanitize_request_id(blocked_id) == blocked_id
            assert blocked.json()["error"]["request_id"] == blocked_id

        await metrics.flush_pending()
        dashboard = await metrics.get_dashboard("minute", now=FIXED_NOW)
        assert [entry["request_id"] for entry in dashboard["recent_429"]] == [blocked_id]
        serialized = json.dumps(dashboard) + json.dumps(blocked.json())
        redis_dump = json.dumps(
            {
                "hashes": fake_redis.hashes,
                "zsets": fake_redis.zsets,
                "lists": fake_redis.lists,
                "strings": fake_redis.strings,
            }
        )
        for malicious in [*malicious_values, malicious_blocked]:
            assert malicious not in serialized
            assert malicious not in redis_dump
        assert all(request_id not in serialized for request_id in accepted_ids)

    async def test_slow_redis_does_not_delay_response_and_gap_becomes_partial(
        self, fake_redis, monkeypatch
    ):
        monkeypatch.setattr(rate_limiting.time, "time", lambda: FIXED_NOW)
        monkeypatch.setattr(metrics.settings, "RATE_LIMIT_METRICS_FLUSH_INTERVAL_SECONDS", 10.0)
        monkeypatch.setattr(metrics.settings, "RATE_LIMIT_METRICS_WRITE_TIMEOUT_SECONDS", 0.05)
        fake_redis.pipeline_delay = 2.0
        app = FastAPI()
        app.add_middleware(rate_limiting.RateLimitMiddleware, calls_per_minute=60, calls_per_hour=100)
        app.add_middleware(RequestContextMiddleware)

        @app.get("/compile")
        async def compile_endpoint():
            return {"ok": True}

        started = time.monotonic()
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            response = await client.get(
                "/compile",
                headers={"Authorization": "Bearer raw-secret-token", "X-Request-ID": REQ_ALLOWED},
            )
        elapsed = time.monotonic() - started
        assert response.status_code == 200
        # The request path never waits on the slow metric pipeline.
        assert elapsed < 0.4

        flush_started = time.monotonic()
        ok = await metrics.flush_pending()
        flush_elapsed = time.monotonic() - flush_started
        assert ok is False
        assert flush_elapsed < 0.4
        assert metrics._counts_buffer == {}
        assert metrics._clients_buffer == {}
        assert metrics._pending_gap_buckets

        # Redis recovers: the failed window is persisted as a gap marker and
        # reported as partial (not ok/zero-filled), including from a fresh
        # process-local state (multi-instance visibility via Redis).
        fake_redis.pipeline_delay = 0.0
        partial_dashboard = await metrics.get_dashboard("minute", now=FIXED_NOW)
        assert partial_dashboard["status"] == "partial"
        assert partial_dashboard["partial"] is True
        assert partial_dashboard["gap"]["detected"] is True
        assert partial_dashboard["totals"]["total"] == 0
        assert "incomplete" in partial_dashboard["detail"]

        metrics.reset_state()
        other_instance = await metrics.get_dashboard("minute", now=FIXED_NOW)
        assert other_instance["status"] == "partial"
        assert other_instance["gap"]["detected"] is True
        assert f"{metrics.GAP_KEY_PREFIX}:minute:120" in fake_redis.strings

    async def test_limiter_fail_open_marks_shared_degraded_even_when_metrics_write_succeeds(
        self, fake_redis, monkeypatch
    ):
        monkeypatch.setattr(rate_limiting.time, "time", lambda: FIXED_NOW)
        fake_redis.fail_eval = True
        app = FastAPI()
        app.add_middleware(rate_limiting.RateLimitMiddleware, calls_per_minute=60, calls_per_hour=100)
        app.add_middleware(RequestContextMiddleware)

        @app.get("/compile")
        async def compile_endpoint():
            return {"ok": True}

        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            response = await client.get(
                "/compile",
                headers={"Authorization": "Bearer raw-secret-token", "X-Request-ID": REQ_ALLOWED},
            )
        assert response.status_code == 200
        await metrics.flush_pending()
        # Metric count write succeeded, but the limiter failed open so the
        # dashboard must not report "ok" for this window.
        minute_counts_key = f"{metrics.KEY_PREFIX}:minute:120:counts"
        assert fake_redis.hashes[minute_counts_key]["total:allowed"] == "1"
        assert fake_redis.strings[metrics.DEGRADED_KEY].startswith("limiter_fail_open")
        degraded = await metrics.get_dashboard("minute", now=FIXED_NOW)
        assert degraded["status"] == "unavailable"
        assert degraded["fail_open"] is True
        assert degraded["totals"] is None

        # Shared marker is visible to another instance after local state resets.
        metrics.reset_state()
        other_instance = await metrics.get_dashboard("minute", now=FIXED_NOW)
        assert other_instance["status"] == "unavailable"
        assert other_instance["fail_open"] is True
        assert "limiter_fail_open" in other_instance["degrade_reason"]

    async def test_mark_limiter_fail_open_queues_marker_without_sync_redis_write(
        self, fake_redis, monkeypatch
    ):
        monkeypatch.setattr(metrics.settings, "RATE_LIMIT_METRICS_FLUSH_INTERVAL_SECONDS", 10.0)
        pipeline_calls: list[bool] = []
        original_pipeline = fake_redis.pipeline

        def counting_pipeline(transaction: bool = True):
            pipeline_calls.append(transaction)
            return original_pipeline(transaction=transaction)

        monkeypatch.setattr(fake_redis, "pipeline", counting_pipeline)
        fake_redis.pipeline_delay = 1.0

        started = time.monotonic()
        await metrics.mark_limiter_fail_open("limiter_fail_open:TimeoutError")
        elapsed = time.monotonic() - started

        # Request path only sets local state and queues the shared marker.
        assert elapsed < 0.1
        assert pipeline_calls == []
        assert metrics.DEGRADED_KEY not in fake_redis.strings
        assert metrics.degraded_recently() is True
        assert metrics._pending_degraded_reason == "limiter_fail_open:TimeoutError"
        assert metrics._pending_degraded_at is not None

        # The existing bounded flush persists the queued marker and clears it.
        fake_redis.pipeline_delay = 0.0
        assert await metrics.flush_pending() is True
        assert fake_redis.strings[metrics.DEGRADED_KEY] == "limiter_fail_open:TimeoutError"
        assert fake_redis.ttls[metrics.DEGRADED_KEY] > 0
        assert metrics._pending_degraded_reason is None
        assert metrics._pending_degraded_at is None

        dashboard = await metrics.get_dashboard("minute", now=FIXED_NOW)
        assert dashboard["status"] == "unavailable"
        assert dashboard["fail_open"] is True

        # Other instances see the shared marker even after local state resets.
        metrics.reset_state()
        other_instance = await metrics.get_dashboard("minute", now=FIXED_NOW)
        assert other_instance["status"] == "unavailable"
        assert other_instance["fail_open"] is True
        assert "limiter_fail_open" in other_instance["degrade_reason"]

    async def test_failed_degraded_marker_flush_retains_pending_and_retries(
        self, fake_redis, monkeypatch
    ):
        monkeypatch.setattr(metrics.settings, "RATE_LIMIT_METRICS_FLUSH_INTERVAL_SECONDS", 10.0)
        await metrics.mark_limiter_fail_open("limiter_fail_open:ConnectionError")
        assert fake_redis.strings == {}

        fake_redis.fail_pipeline = True
        assert await metrics.flush_pending(timeout=0.05) is False
        assert metrics.DEGRADED_KEY not in fake_redis.strings
        assert metrics._pending_degraded_reason == "limiter_fail_open:ConnectionError"
        assert metrics._pending_degraded_at is not None
        assert metrics.degraded_recently() is True

        fake_redis.fail_pipeline = False
        assert await metrics.flush_pending() is True
        assert fake_redis.strings[metrics.DEGRADED_KEY] == "limiter_fail_open:ConnectionError"
        assert metrics._pending_degraded_reason is None
        assert metrics._pending_degraded_at is None
        dashboard = await metrics.get_dashboard("minute", now=FIXED_NOW)
        assert dashboard["status"] == "unavailable"
        assert dashboard["fail_open"] is True

    async def test_background_worker_persists_queued_fail_open_marker(
        self, fake_redis, monkeypatch
    ):
        monkeypatch.setattr(metrics.settings, "RATE_LIMIT_METRICS_FLUSH_INTERVAL_SECONDS", 0.05)
        await metrics.mark_limiter_fail_open("limiter_fail_open:TimeoutError")
        assert metrics.DEGRADED_KEY not in fake_redis.strings
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline and metrics.DEGRADED_KEY not in fake_redis.strings:
            await asyncio.sleep(0.01)
        assert fake_redis.strings[metrics.DEGRADED_KEY] == "limiter_fail_open:TimeoutError"
        assert metrics._pending_degraded_reason is None
        assert metrics._pending_degraded_at is None

    async def test_default_write_timeout_tolerates_managed_redis_rtt(
        self, fake_redis, monkeypatch
    ):
        assert 0.35 <= metrics.settings.RATE_LIMIT_METRICS_WRITE_TIMEOUT_SECONDS <= 0.5
        assert 0.35 <= metrics._write_timeout() <= 0.5
        monkeypatch.setattr(metrics.settings, "RATE_LIMIT_METRICS_FLUSH_INTERVAL_SECONDS", 10.0)
        fake_redis.pipeline_delay = 0.2
        assert (
            await metrics.record_outcome(
                client_id="ip:203.0.113.200",
                route_bucket="default:compile",
                outcome="allowed",
                now=FIXED_NOW,
            )
            is True
        )
        assert (
            fake_redis.hashes[f"{metrics.KEY_PREFIX}:minute:120:counts"]["total:allowed"]
            == "1"
        )

    async def test_fail_open_request_skips_slow_marker_write_and_flushes_later(
        self, fake_redis, monkeypatch
    ):
        monkeypatch.setattr(rate_limiting.time, "time", lambda: FIXED_NOW)
        monkeypatch.setattr(metrics.settings, "RATE_LIMIT_METRICS_FLUSH_INTERVAL_SECONDS", 10.0)
        fake_redis.fail_eval = True
        fake_redis.pipeline_delay = 2.0
        app = FastAPI()
        app.add_middleware(rate_limiting.RateLimitMiddleware, calls_per_minute=60, calls_per_hour=100)
        app.add_middleware(RequestContextMiddleware)

        @app.get("/compile")
        async def compile_endpoint():
            return {"ok": True}

        started = time.monotonic()
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            response = await client.get(
                "/compile",
                headers={"Authorization": "Bearer raw-secret-token", "X-Request-ID": REQ_ALLOWED},
            )
        elapsed = time.monotonic() - started
        assert response.status_code == 200
        # Old request-path marker write would have waited on pipeline_delay.
        assert elapsed < 0.25
        assert metrics.DEGRADED_KEY not in fake_redis.strings
        assert metrics._pending_degraded_reason
        assert metrics._pending_degraded_reason.startswith("limiter_fail_open")

        fake_redis.pipeline_delay = 0.0
        assert await metrics.flush_pending() is True
        assert fake_redis.strings[metrics.DEGRADED_KEY].startswith("limiter_fail_open")
        dashboard = await metrics.get_dashboard("minute", now=FIXED_NOW)
        assert dashboard["status"] == "unavailable"
        assert dashboard["fail_open"] is True

    async def test_worker_flush_failure_rearms_once_for_marker_queued_during_flush(
        self, fake_redis, monkeypatch
    ):
        monkeypatch.setattr(metrics.settings, "RATE_LIMIT_METRICS_FLUSH_INTERVAL_SECONDS", 0.05)
        monkeypatch.setattr(metrics.settings, "RATE_LIMIT_METRICS_WRITE_TIMEOUT_SECONDS", 5.0)
        fake_redis.pipeline_started = asyncio.Event()
        fake_redis.pipeline_gate = asyncio.Event()
        fake_redis.pipeline_succeeded = asyncio.Event()
        fake_redis.pipeline_failures_remaining = 1
        assert metrics.enqueue_outcome(
            client_id="ip:203.0.113.201",
            route_bucket="default:compile",
            outcome="allowed",
            now=FIXED_NOW,
            schedule_worker=True,
        )
        worker = metrics._worker_task
        assert worker is not None
        await asyncio.wait_for(fake_redis.pipeline_started.wait(), timeout=1.0)

        # Queue a marker while the worker's first flush is in flight and has
        # already snapshotted the buffers.
        await metrics.mark_limiter_fail_open("limiter_fail_open:TimeoutError")
        assert metrics._worker_task is worker
        assert metrics._marker_rearm_requested is True
        assert metrics.DEGRADED_KEY not in fake_redis.strings

        fake_redis.pipeline_gate.set()
        await asyncio.wait_for(fake_redis.pipeline_succeeded.wait(), timeout=1.0)
        await asyncio.wait_for(worker, timeout=1.0)

        assert fake_redis.pipeline_execute_calls == 2
        assert metrics._worker_task is None
        assert metrics._marker_rearm_requested is False
        assert fake_redis.strings[metrics.DEGRADED_KEY] == "limiter_fail_open:TimeoutError"
        assert fake_redis.ttls[metrics.DEGRADED_KEY] > 0
        assert metrics._pending_degraded_reason is None
        assert metrics._pending_degraded_at is None
        assert metrics._pending_gap_buckets == {}

    async def test_worker_flush_failure_without_new_marker_does_not_rearm(
        self, fake_redis, monkeypatch
    ):
        monkeypatch.setattr(metrics.settings, "RATE_LIMIT_METRICS_FLUSH_INTERVAL_SECONDS", 0.05)
        monkeypatch.setattr(metrics.settings, "RATE_LIMIT_METRICS_WRITE_TIMEOUT_SECONDS", 5.0)
        fake_redis.pipeline_started = asyncio.Event()
        fake_redis.pipeline_gate = asyncio.Event()
        fake_redis.pipeline_failures_remaining = 1
        assert metrics.enqueue_outcome(
            client_id="ip:203.0.113.202",
            route_bucket="default:compile",
            outcome="allowed",
            now=FIXED_NOW,
            schedule_worker=True,
        )
        worker = metrics._worker_task
        assert worker is not None
        await asyncio.wait_for(fake_redis.pipeline_started.wait(), timeout=1.0)
        fake_redis.pipeline_gate.set()
        await asyncio.wait_for(worker, timeout=1.0)

        # Stop-on-failure is preserved: restored gap markers stay pending but
        # no new marker was queued while the worker was active.
        assert fake_redis.pipeline_execute_calls == 1
        assert metrics._worker_task is None
        assert metrics._marker_rearm_requested is False
        assert metrics._pending_gap_buckets
        assert metrics._pending_degraded_reason is None

    async def test_non_marker_enqueue_during_failed_flush_does_not_rearm(
        self, fake_redis, monkeypatch
    ):
        monkeypatch.setattr(metrics.settings, "RATE_LIMIT_METRICS_FLUSH_INTERVAL_SECONDS", 0.05)
        monkeypatch.setattr(metrics.settings, "RATE_LIMIT_METRICS_WRITE_TIMEOUT_SECONDS", 5.0)
        fake_redis.pipeline_started = asyncio.Event()
        fake_redis.pipeline_gate = asyncio.Event()
        fake_redis.pipeline_failures_remaining = 1
        assert metrics.enqueue_outcome(
            client_id="ip:203.0.113.203",
            route_bucket="default:compile",
            outcome="allowed",
            now=FIXED_NOW,
            schedule_worker=True,
        )
        worker = metrics._worker_task
        assert worker is not None
        await asyncio.wait_for(fake_redis.pipeline_started.wait(), timeout=1.0)

        # Ordinary event traffic must not arm the degraded-marker rearm flag.
        assert metrics.enqueue_outcome(
            client_id="ip:203.0.113.203",
            route_bucket="default:compile",
            outcome="allowed",
            now=FIXED_NOW + 60,
            schedule_worker=True,
        )
        assert metrics._marker_rearm_requested is False

        fake_redis.pipeline_gate.set()
        await asyncio.wait_for(worker, timeout=1.0)
        assert fake_redis.pipeline_execute_calls == 1
        assert metrics._worker_task is None
        assert metrics._marker_rearm_requested is False
        assert metrics._counts_buffer

    async def test_rearmed_followup_failure_stops_without_infinite_retry(
        self, fake_redis, monkeypatch
    ):
        monkeypatch.setattr(metrics.settings, "RATE_LIMIT_METRICS_FLUSH_INTERVAL_SECONDS", 0.05)
        monkeypatch.setattr(metrics.settings, "RATE_LIMIT_METRICS_WRITE_TIMEOUT_SECONDS", 5.0)
        fake_redis.pipeline_started = asyncio.Event()
        fake_redis.pipeline_gate = asyncio.Event()
        fake_redis.pipeline_failures_remaining = 2
        assert metrics.enqueue_outcome(
            client_id="ip:203.0.113.204",
            route_bucket="default:compile",
            outcome="allowed",
            now=FIXED_NOW,
            schedule_worker=True,
        )
        worker = metrics._worker_task
        assert worker is not None
        await asyncio.wait_for(fake_redis.pipeline_started.wait(), timeout=1.0)

        await metrics.mark_limiter_fail_open("limiter_fail_open:ConnectionError")
        assert metrics._marker_rearm_requested is True
        fake_redis.pipeline_gate.set()
        await asyncio.wait_for(worker, timeout=1.0)

        # One bounded follow-up was consumed; the second failure stops the
        # worker and leaves the marker pending without spinning.
        assert fake_redis.pipeline_execute_calls == 2
        assert metrics._worker_task is None
        assert metrics._marker_rearm_requested is False
        assert metrics._pending_degraded_reason == "limiter_fail_open:ConnectionError"
        assert metrics._pending_degraded_at is not None
        assert metrics.DEGRADED_KEY not in fake_redis.strings

    async def test_cancelled_worker_with_queued_marker_does_not_spawn_task(
        self, fake_redis, monkeypatch
    ):
        monkeypatch.setattr(metrics.settings, "RATE_LIMIT_METRICS_FLUSH_INTERVAL_SECONDS", 0.05)
        monkeypatch.setattr(metrics.settings, "RATE_LIMIT_METRICS_WRITE_TIMEOUT_SECONDS", 5.0)
        fake_redis.pipeline_started = asyncio.Event()
        fake_redis.pipeline_gate = asyncio.Event()
        baseline_tasks = set(asyncio.all_tasks())
        assert metrics.enqueue_outcome(
            client_id="ip:203.0.113.205",
            route_bucket="default:compile",
            outcome="allowed",
            now=FIXED_NOW,
            schedule_worker=True,
        )
        worker = metrics._worker_task
        assert worker is not None
        await asyncio.wait_for(fake_redis.pipeline_started.wait(), timeout=1.0)
        await metrics.mark_limiter_fail_open("limiter_fail_open:TimeoutError")
        assert metrics._marker_rearm_requested is True

        worker.cancel()
        with pytest.raises(asyncio.CancelledError):
            await worker

        assert metrics._worker_task is None
        assert metrics._marker_rearm_requested is False
        assert fake_redis.pipeline_execute_calls == 1
        assert metrics._pending_degraded_reason == "limiter_fail_open:TimeoutError"
        assert set(asyncio.all_tasks()) == baseline_tasks

    async def test_reset_state_during_inflight_flush_does_not_spawn_task(
        self, fake_redis, monkeypatch
    ):
        monkeypatch.setattr(metrics.settings, "RATE_LIMIT_METRICS_FLUSH_INTERVAL_SECONDS", 0.05)
        monkeypatch.setattr(metrics.settings, "RATE_LIMIT_METRICS_WRITE_TIMEOUT_SECONDS", 5.0)
        fake_redis.pipeline_started = asyncio.Event()
        fake_redis.pipeline_gate = asyncio.Event()
        baseline_tasks = set(asyncio.all_tasks())
        assert metrics.enqueue_outcome(
            client_id="ip:203.0.113.206",
            route_bucket="default:compile",
            outcome="allowed",
            now=FIXED_NOW,
            schedule_worker=True,
        )
        worker = metrics._worker_task
        assert worker is not None
        await asyncio.wait_for(fake_redis.pipeline_started.wait(), timeout=1.0)
        await metrics.mark_limiter_fail_open("limiter_fail_open:TimeoutError")
        assert metrics._marker_rearm_requested is True

        metrics.reset_state()
        assert metrics._worker_task is None
        assert metrics._marker_rearm_requested is False
        assert metrics._pending_degraded_reason is None
        with pytest.raises(asyncio.CancelledError):
            await worker

        assert fake_redis.pipeline_execute_calls == 1
        assert metrics._worker_task is None
        assert metrics._marker_rearm_requested is False
        assert set(asyncio.all_tasks()) == baseline_tasks

    async def test_failed_flush_preserves_newer_degraded_marker_and_ttl(
        self, fake_redis, monkeypatch
    ):
        clock = [1_000.0]
        monkeypatch.setattr(metrics.time, "time", lambda: clock[0])
        metrics._queue_degraded_marker("limiter_fail_open:old")
        assert metrics._pending_degraded_at == 1_000.0
        fake_redis.pipeline_started = asyncio.Event()
        fake_redis.pipeline_gate = asyncio.Event()
        fake_redis.pipeline_failures_remaining = 1
        flush_task = asyncio.create_task(metrics.flush_pending(timeout=5.0))
        await asyncio.wait_for(fake_redis.pipeline_started.wait(), timeout=1.0)

        clock[0] = 1_030.0
        original_redis = metrics.redis_manager.redis_client
        metrics.redis_manager.redis_client = None
        try:
            await metrics.mark_limiter_fail_open("limiter_fail_open:new")
        finally:
            metrics.redis_manager.redis_client = original_redis
        assert metrics._pending_degraded_reason == "limiter_fail_open:new"
        assert metrics._pending_degraded_at == 1_030.0

        clock[0] = 1_035.0
        fake_redis.pipeline_gate.set()
        assert await asyncio.wait_for(flush_task, timeout=1.0) is False
        assert metrics._pending_degraded_reason == "limiter_fail_open:new"
        assert metrics._pending_degraded_at == 1_030.0

        # Recovery at t=1040 persists the newer marker with its remaining TTL
        # (60 - 10 = 50s), not the older snapshot's TTL or a reset timestamp.
        clock[0] = 1_040.0
        assert await metrics.flush_pending(timeout=5.0) is True
        assert fake_redis.strings[metrics.DEGRADED_KEY] == "limiter_fail_open:new"
        assert fake_redis.ttls[metrics.DEGRADED_KEY] == 50
        assert metrics._pending_degraded_reason is None
        assert metrics._pending_degraded_at is None

    async def test_persist_pending_markers_keeps_refreshed_degraded_marker(
        self, fake_redis, monkeypatch
    ):
        clock = [2_000.0]
        monkeypatch.setattr(metrics.time, "time", lambda: clock[0])
        metrics._queue_degraded_marker("limiter_fail_open:TimeoutError")
        fake_redis.pipeline_started = asyncio.Event()
        fake_redis.pipeline_gate = asyncio.Event()
        persist_task = asyncio.create_task(
            metrics._persist_pending_markers(fake_redis, 5.0)
        )
        await asyncio.wait_for(fake_redis.pipeline_started.wait(), timeout=1.0)

        # Same reason refreshed with a newer timestamp while persist is in
        # flight: the persisted snapshot must not clear the newer marker.
        clock[0] = 2_010.0
        metrics._queue_degraded_marker("limiter_fail_open:TimeoutError")
        assert metrics._pending_degraded_reason == "limiter_fail_open:TimeoutError"
        assert metrics._pending_degraded_at == 2_010.0
        clock[0] = 2_015.0
        fake_redis.pipeline_gate.set()
        await asyncio.wait_for(persist_task, timeout=1.0)

        assert fake_redis.strings[metrics.DEGRADED_KEY] == "limiter_fail_open:TimeoutError"
        assert fake_redis.ttls[metrics.DEGRADED_KEY] == 60
        assert metrics._pending_degraded_reason == "limiter_fail_open:TimeoutError"
        assert metrics._pending_degraded_at == 2_010.0

        # Later flush persists the refreshed marker using its newer age/TTL.
        clock[0] = 2_020.0
        assert await metrics.flush_pending(timeout=5.0) is True
        assert fake_redis.ttls[metrics.DEGRADED_KEY] == 50
        assert metrics._pending_degraded_reason is None
        assert metrics._pending_degraded_at is None

        # Normal persist still clears an unchanged marker on success.
        fake_redis.pipeline_gate = None
        metrics._queue_degraded_marker("limiter_fail_open:TimeoutError")
        await metrics._persist_pending_markers(fake_redis, 5.0)
        assert metrics._pending_degraded_reason is None
        assert metrics._pending_degraded_at is None

    async def test_rotating_bearer_tokens_attribute_ip_budget_block_to_ip_hash(
        self, fake_redis, monkeypatch
    ):
        monkeypatch.setattr(rate_limiting.time, "time", lambda: FIXED_NOW)
        monkeypatch.setattr(rate_limiting, "_IP_CALLS_PER_MINUTE", 1)
        monkeypatch.setattr(rate_limiting, "_IP_LIGHTWEIGHT_CALLS_PER_MINUTE", 1)
        monkeypatch.setattr(rate_limiting, "_IP_INTEGRATION_CALLS_PER_MINUTE", 1)
        app = FastAPI()
        app.add_middleware(rate_limiting.RateLimitMiddleware, calls_per_minute=60, calls_per_hour=100)
        app.add_middleware(RequestContextMiddleware)

        @app.get("/compile")
        async def compile_endpoint(request: Request):
            return {"host": request.client.host if request.client else "unknown"}

        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            first = await client.get(
                "/compile",
                headers={"Authorization": "Bearer token-one", "X-Request-ID": _uuid()},
            )
            assert first.status_code == 200
            client_host = first.json()["host"]
            second = await client.get(
                "/compile",
                headers={"Authorization": "Bearer token-two", "X-Request-ID": _uuid()},
            )
            assert second.status_code == 429

        await metrics.flush_pending()
        blocked_set = fake_redis.zsets[f"{metrics.KEY_PREFIX}:minute:120:clients_blocked"]
        ip_hash = _expected_client_hash(f"ip:{client_host}")
        assert ip_hash in blocked_set
        assert blocked_set[ip_hash] == 1.0
        assert _expected_client_hash("user:" + hashlib.sha256(b"token-two").hexdigest()[:32]) not in blocked_set

    async def test_late_heavy_hitter_survives_delayed_trim(self, fake_redis):
        minute_clients_total = f"{metrics.KEY_PREFIX}:minute:120:clients_total"
        minute_clients_blocked = f"{metrics.KEY_PREFIX}:minute:120:clients_blocked"
        fake_redis.zsets[minute_clients_total] = {
            f"{index:012x}": 1.0 for index in range(metrics.MAX_TRACKED_CLIENTS)
        }
        fake_redis.zsets[minute_clients_blocked] = {
            f"{index:012x}": 1.0 for index in range(metrics.MAX_TRACKED_CLIENTS)
        }
        newcomer_raw = "ip:203.0.113.250"
        newcomer_hash = _expected_client_hash(newcomer_raw)
        for _ in range(5):
            await metrics.record_outcome(
                client_id=newcomer_raw,
                route_bucket="default:compile",
                outcome="blocked",
                request_id=None,
                now=FIXED_NOW,
            )
        assert fake_redis.zsets[minute_clients_blocked][newcomer_hash] == 5.0
        dashboard = await metrics.get_dashboard("minute", now=FIXED_NOW)
        assert any(
            row["client_hash"] == newcomer_hash and row["blocked"] == 5
            for row in dashboard["top_clients"]
        )
        assert len(fake_redis.zsets[minute_clients_blocked]) <= metrics.CLIENT_TRACKING_HARD_CAP

    async def test_buffer_is_bounded_and_coalesces_identical_events(self, fake_redis, monkeypatch):
        monkeypatch.setattr(metrics.settings, "RATE_LIMIT_METRICS_MAX_BUFFERED_EVENTS", 16)
        for _ in range(1000):
            assert metrics.enqueue_outcome(
                client_id="ip:203.0.113.88",
                route_bucket="default:compile",
                outcome="allowed",
                category="http",
                now=FIXED_NOW,
                schedule_worker=False,
            ) is True
        assert metrics.buffer_size() <= 2
        assert metrics._counts_buffer[
            (120, 2, "allowed", "http", "default:compile")
        ] == 1000

        # Distinct buckets beyond the configured cap are dropped and leave a
        # partial/gap marker instead of growing memory unboundedly.
        for offset in range(40):
            metrics.enqueue_outcome(
                client_id=f"ip:198.51.100.{offset}",
                route_bucket="default:other",
                outcome="allowed",
                category="http",
                now=FIXED_NOW + offset * 3600,
                schedule_worker=False,
            )
        assert len(metrics._counts_buffer) <= 16
        assert metrics._pending_gap_buckets

    async def test_recent_request_ids_are_deduplicated_server_side(self, fake_redis):
        for _ in range(3):
            await metrics.record_outcome(
                client_id="ip:203.0.113.90",
                route_bucket="default:compile",
                outcome="blocked",
                request_id=REQ_BLOCKED_1,
                now=FIXED_NOW,
            )
        # Even a manually duplicated Redis list is deduplicated on read.
        list_key = f"{metrics.KEY_PREFIX}:minute:120:recent_429"
        fake_redis.lists[list_key] = [REQ_BLOCKED_1, REQ_ALLOWED, REQ_BLOCKED_1]
        dashboard = await metrics.get_dashboard("minute", now=FIXED_NOW)
        assert [entry["request_id"] for entry in dashboard["recent_429"]] == [
            REQ_BLOCKED_1,
            REQ_ALLOWED,
        ]

    async def test_metrics_collection_can_be_disabled_by_config(self, fake_redis, monkeypatch):
        monkeypatch.setattr(metrics.settings, "RATE_LIMIT_METRICS_ENABLED", False)
        assert await metrics.record_outcome(
            client_id="ip:203.0.113.91",
            route_bucket="default:compile",
            outcome="allowed",
            now=FIXED_NOW,
        ) is False
        assert fake_redis.hashes == {}
        assert fake_redis.zsets == {}
        disabled = await metrics.get_dashboard("minute", now=FIXED_NOW)
        assert disabled["status"] == "unavailable"
        assert disabled["fail_open"] is True
        assert disabled["degrade_reason"] == "metrics_disabled"
        assert "log_link_template" not in disabled

    async def test_slow_limiter_redis_fails_open_within_budget(self, fake_redis, monkeypatch):
        monkeypatch.setattr(rate_limiting.time, "time", lambda: FIXED_NOW)
        monkeypatch.setattr(metrics.settings, "RATE_LIMIT_METRICS_FLUSH_INTERVAL_SECONDS", 10.0)
        monkeypatch.setattr(
            rate_limiting.settings, "RATE_LIMIT_REDIS_TIMEOUT_SECONDS", 0.1
        )
        fake_redis.eval_delay = 1.5
        app = FastAPI()
        app.add_middleware(rate_limiting.RateLimitMiddleware, calls_per_minute=60, calls_per_hour=100)
        app.add_middleware(RequestContextMiddleware)

        @app.get("/compile")
        async def compile_endpoint():
            return {"ok": True}

        started = time.monotonic()
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            response = await client.get(
                "/compile",
                headers={"Authorization": "Bearer raw-secret-token", "X-Request-ID": REQ_ALLOWED},
            )
        elapsed = time.monotonic() - started
        assert response.status_code == 200
        assert elapsed < 0.6
        await metrics.flush_pending()
        dashboard = await metrics.get_dashboard("minute", now=FIXED_NOW)
        assert dashboard["status"] == "unavailable"
        assert dashboard["fail_open"] is True
        assert "limiter_fail_open" in dashboard["degrade_reason"]

    def test_audit_request_context_only_keeps_canonical_uuid(self):
        from types import SimpleNamespace

        from app.services.admin_audit_service import audit_request_context

        malicious_request = SimpleNamespace(
            state=SimpleNamespace(request_id="sk-live-secret-203.0.113.9"),
            client=SimpleNamespace(host="203.0.113.9"),
        )
        context = audit_request_context(malicious_request)
        assert context.request_id is None
        assert context.ip_address == "203.0.113.9"

        valid_request = SimpleNamespace(
            state=SimpleNamespace(request_id=REQ_ALLOWED.upper()),
            client=SimpleNamespace(host="203.0.113.9"),
        )
        assert audit_request_context(valid_request).request_id == REQ_ALLOWED

    def test_review_request_model_rejects_invalid_and_extra_fields(self):
        valid = RateLimitReviewRequest(
            client_hash="0123456789ab",
            route_bucket="default:compile",
            window="minute",
            bucket_start="2026-12-30T04:00:00Z",
            decision="false_positive",
            reason="Shared office NAT false positive",
            confirm=True,
        )
        assert valid.confirm is True
        base = valid.model_dump()
        base["bucket_start"] = "2026-12-30T04:00:00Z"
        for patch in (
            {"confirm": False},
            {"reason": "x"},
            {"reason": "x" * 501},
            {"reason": "Blocked client 203.0.113.5"},
            {"reason": "Contact user@example.com"},
            {"reason": "ip:203.0.113.5 blocked"},
            {"route_bucket": "/raw/path"},
            {"client_hash": "NOT-A-HASH"},
            {"client_hash": "0123456789ab0"},
            {"window": "day"},
            {"bucket_start": "not-a-timestamp"},
            {"bucket_start": "2026-12-30T04:00:30Z"},
            {"decision": "approve"},
            {"ip_address": "203.0.113.5"},
            {"user_agent": "Mozilla/5.0"},
        ):
            payload = {**base, **patch}
            with pytest.raises(ValidationError):
                RateLimitReviewRequest(**payload)
        missing_bucket = dict(base)
        missing_bucket.pop("bucket_start")
        with pytest.raises(ValidationError):
            RateLimitReviewRequest(**missing_bucket)

    async def test_create_review_validation_observation_and_audit_metadata(self, fake_redis):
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
        target_raw = "ip:203.0.113.70"
        target_hash = _expected_client_hash(target_raw)
        await metrics.record_outcome(
            client_id=target_raw,
            route_bucket="default:compile",
            outcome="blocked",
            request_id=REQ_BLOCKED_1,
            now=FIXED_NOW,
        )
        for index in range(4):
            await metrics.record_outcome(
                client_id=f"ip:203.0.113.{index + 80}",
                route_bucket="default:compile",
                outcome="allowed",
                now=FIXED_NOW,
            )
        result = await metrics.create_review(
            db,
            client_hash=target_hash,
            route_bucket="default:compile",
            window="minute",
            bucket_start=FIXED_BUCKET_START,
            decision="false_positive",
            reason="  Shared   office NAT false positive  ",
            confirm=True,
            actor=actor,
            now=FIXED_NOW,
        )
        assert db.committed is True
        assert result["decision"] == "false_positive"
        assert result["target_id"] == target_hash
        assert result["advisory_only"] is True
        assert result["limiter_mutated"] is False
        assert result["reason"] == "Shared office NAT false positive"
        assert result["bucket_start"] == metrics._iso(FIXED_NOW)
        assert result["observed"] is True
        assert result["observed_client"] is True
        assert result["observed_route"] is True
        row = db.added[0]
        assert row.action == "rate_limit.review"
        assert row.target_type == "rate_limit_client"
        assert row.target_id == target_hash
        assert row.event_metadata["decision"] == "false_positive"
        assert row.event_metadata["route_bucket"] == "default:compile"
        assert row.event_metadata["window"] == "minute"
        assert row.event_metadata["bucket_start"] == metrics._iso(FIXED_NOW)
        assert row.event_metadata["observed"] is True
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
        assert target_raw not in serialized

        # Unknown/unobserved client + route are still recorded, but explicitly
        # marked observed:false instead of pretending the target was seen.
        unobserved = await metrics.create_review(
            db,
            client_hash="fedcba987654",
            route_bucket="default:ai",
            window="minute",
            bucket_start=FIXED_BUCKET_START,
            decision="expected",
            reason="Expected burst from unobserved bucket",
            confirm=True,
            actor=actor,
            now=FIXED_NOW,
        )
        assert unobserved["observed"] is False
        assert unobserved["observed_client"] is False
        assert unobserved["observed_route"] is False
        assert db.added[-1].event_metadata["observed"] is False
        assert db.added[-1].event_metadata["bucket_start"] == metrics._iso(FIXED_NOW)

        existing_count = len(db.added)
        for kwargs in (
            {"confirm": False},
            {"reason": "x"},
            {"reason": "Shared office NAT for 203.0.113.5"},
            {"reason": "Shared office NAT for person@example.com"},
            {"route_bucket": "default:/secret"},
            {"client_hash": "ip:203.0.113.5"},
            {"window": "week"},
            {"decision": "approve"},
            {"bucket_start": None},
            {"bucket_start": "2026-12-30T04:00:30Z"},
            {"bucket_start": "2099-01-01T00:00:00Z"},
        ):
            args = {
                "client_hash": target_hash,
                "route_bucket": "default:compile",
                "window": "minute",
                "bucket_start": FIXED_BUCKET_START,
                "decision": "expected",
                "reason": "Valid reason text",
                "confirm": True,
                "now": FIXED_NOW,
                **kwargs,
            }
            with pytest.raises(metrics.RateLimitReviewError):
                await metrics.create_review(db, actor=actor, **args)
        assert len(db.added) == existing_count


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
                        "bucket_start": _bucket_start_iso("minute"),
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
                            "bucket_start": _bucket_start_iso("minute"),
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
                request_id=REQ_BLOCKED_1,
            )
            await metrics.record_outcome(
                client_id=target_client_id,
                route_bucket="byok:validate",
                outcome="blocked",
                category="byok",
                request_id=REQ_BLOCKED_2,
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
            assert body["recent_429"][0]["request_id"] == REQ_BLOCKED_2
            assert body["recent_429"][1]["request_id"] == REQ_BLOCKED_1
            client_hash = _expected_client_hash(target_client_id)
            assert any(
                row["client_hash"] == client_hash for row in body["top_clients"]
            )
            serialized = dashboard.text
            assert "203.0.113." not in serialized
            assert raw_user_agent not in serialized
            assert REQ_BLOCKED_1 in serialized
            assert "log_link_template" not in body

            bucket_start = body["bucket_start"]
            before = _limiter_snapshot(fake_redis)
            review = await client.post(
                "/admin/operations/rate-limits/reviews",
                json={
                    "client_hash": client_hash,
                    "route_bucket": "default:compile",
                    "window": "minute",
                    "bucket_start": bucket_start,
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
                    "bucket_start": bucket_start,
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
            assert decision["bucket_start"] == bucket_start
            assert decision["observed"] is True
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
                {"confirm": True, "reason": "Blocked 203.0.113.20 again"},
                {"confirm": True, "reason": "Contact person@example.com"},
                {"confirm": True, "route_bucket": "/raw/path"},
                {"confirm": True, "client_hash": "203.0.113.20"},
                {"confirm": True, "decision": "approve"},
                {"confirm": True, "window": "day"},
                {"confirm": True, "bucket_start": "2026-12-30T04:00:30Z"},
                {"confirm": True, "bucket_start": "2099-01-01T00:00:00Z"},
            ):
                payload = {
                    "client_hash": client_hash,
                    "route_bucket": "default:compile",
                    "window": "minute",
                    "bucket_start": bucket_start,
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
            assert row.event_metadata["bucket_start"] == bucket_start
            assert row.event_metadata["observed"] is True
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
            assert matching[0]["bucket_start"] == bucket_start
            assert matching[0]["observed"] is True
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
