"""Focused single-flight and cache behavior for GET /analytics/admin/overview."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from fastapi import HTTPException

from app.api import analytics_routes


@pytest.fixture(autouse=True)
def _reset_admin_overview_state():
    analytics_routes.reset_admin_overview_cache()
    yield
    analytics_routes.reset_admin_overview_cache()


def _empty_counter() -> dict[str, int]:
    return {
        "system": 0,
        "funnel": 0,
        "series": 0,
        "features": 0,
        "events": 0,
        "operations": 0,
        "kpi": 0,
        "redis_set": 0,
    }


def _system_payload(days: int, include_internal: bool) -> dict[str, Any]:
    return {
        "period_days": days,
        "total_users": days * 10 + int(bool(include_internal)),
        "new_users": 1,
        "total_compilations": 2,
        "successful_compilations": 1,
        "success_rate": 50.0,
        "total_optimizations": 0,
        "active_subscriptions": 0,
        "total_revenue_inr": 0.0,
        "trial_users": 0,
        "conversion_rate": 0.0,
        "real_time_metrics": {},
    }


def _install_service_fakes(
    monkeypatch: pytest.MonkeyPatch,
    counter: dict[str, int],
    *,
    before_system=None,
) -> None:
    async def get_system_analytics(*, db, days, include_internal, now):
        counter["system"] += 1
        if before_system is not None:
            await before_system(days, include_internal)
        return _system_payload(days, include_internal)

    async def get_conversion_funnel(*, db, days, include_internal, now):
        counter["funnel"] += 1
        return {
            "period_days": days,
            "funnel_steps": {"signup": 1},
            "conversion_rates": {"signup": 100.0},
        }

    async def admin_daily_series(*, db, days, include_internal, now):
        counter["series"] += 1
        return (
            [
                {
                    "date": "2026-01-01",
                    "new_users": 1,
                    "active_users": 1,
                    "compilations": 1,
                    "completed_compilations": 1,
                    "failed_compilations": 0,
                    "optimizations": 0,
                    "events": 1,
                    "revenue_inr": 0.0,
                }
            ],
            {"source": "rollup", "fresh": True},
        )

    async def get_admin_top_features(*, db, days, include_internal, now):
        counter["features"] += 1
        return [
            {
                "feature": f"compile-{days}-{int(bool(include_internal))}",
                "count": 1,
                "last_used_at": None,
            }
        ]

    async def get_admin_recent_events(*, db):
        counter["events"] += 1
        return [
            {
                "id": "evt-1",
                "action": "compile",
                "user_id": None,
                "metadata": {},
                "created_at": None,
            }
        ]

    async def get_admin_operations(*, db, include_internal):
        counter["operations"] += 1
        return {
            "queued_jobs": 0,
            "processing_jobs": 0,
            "failed_jobs_24h": 0,
            "completed_jobs_24h": 0,
            "webhook_failures_24h": 0,
            "active_users_24h": 0,
        }

    async def get_admin_kpi_trends(*, db, days, system, timeseries, include_internal, now):
        counter["kpi"] += 1
        total_users = float(system["total_users"])
        return [
            {
                "key": "total_users",
                "label": "Total Users",
                "unit": "count",
                "current": total_users,
                "previous": 0.0,
                "absolute_delta": total_users,
                "percent_delta": None,
                "baseline_zero": True,
                "sparkline": [],
            }
        ]

    monkeypatch.setattr(
        analytics_routes.analytics_service,
        "get_system_analytics",
        get_system_analytics,
    )
    monkeypatch.setattr(
        analytics_routes.analytics_service,
        "get_conversion_funnel",
        get_conversion_funnel,
    )
    monkeypatch.setattr(analytics_routes, "admin_daily_series", admin_daily_series)
    monkeypatch.setattr(
        analytics_routes.analytics_service,
        "get_admin_top_features",
        get_admin_top_features,
    )
    monkeypatch.setattr(
        analytics_routes.analytics_service,
        "get_admin_recent_events",
        get_admin_recent_events,
    )
    monkeypatch.setattr(
        analytics_routes.analytics_service,
        "get_admin_operations",
        get_admin_operations,
    )
    monkeypatch.setattr(
        analytics_routes.analytics_service,
        "get_admin_kpi_trends",
        get_admin_kpi_trends,
    )


async def _overview(days: int = 7, include_internal: bool = False):
    return await analytics_routes.get_admin_analytics_overview(
        days=days,
        include_internal=include_internal,
        db=object(),
        admin_user="admin",
    )


async def test_concurrent_cold_misses_compute_once_and_return_identical_payloads(
    monkeypatch: pytest.MonkeyPatch,
):
    analytics_routes.reset_admin_overview_cache()
    counter = _empty_counter()
    compute_started = asyncio.Event()
    release_compute = asyncio.Event()
    all_missed = asyncio.Event()
    redis_get_calls = 0

    async def slow_system(days: int, include_internal: bool) -> None:
        compute_started.set()
        await release_compute.wait()

    _install_service_fakes(monkeypatch, counter, before_system=slow_system)

    async def fake_get(key: str):
        nonlocal redis_get_calls
        redis_get_calls += 1
        if redis_get_calls >= 3:
            all_missed.set()
        return None

    async def fake_set(key: str, value: Any, ttl: int | None = None) -> None:
        counter["redis_set"] += 1

    monkeypatch.setattr(analytics_routes.cache_manager, "get", fake_get)
    monkeypatch.setattr(analytics_routes.cache_manager, "set", fake_set)

    leader = asyncio.create_task(_overview())
    followers: list[asyncio.Task[Any]] = []
    tasks = [leader]
    try:
        await asyncio.wait_for(compute_started.wait(), timeout=2)
        followers = [asyncio.create_task(_overview()) for _ in range(2)]
        tasks.extend(followers)
        await asyncio.wait_for(all_missed.wait(), timeout=2)
        release_compute.set()
        responses = await asyncio.wait_for(asyncio.gather(leader, *followers), timeout=2)
    finally:
        release_compute.set()
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    payloads = [response.model_dump() for response in responses]
    assert counter["system"] == 1
    assert counter["funnel"] == 1
    assert counter["series"] == 1
    assert counter["features"] == 1
    assert counter["events"] == 1
    assert counter["operations"] == 1
    assert counter["kpi"] == 1
    assert counter["redis_set"] == 1
    assert payloads[1] == payloads[0]
    assert payloads[2] == payloads[0]


async def test_failed_cold_miss_releases_single_flight_for_retry(
    monkeypatch: pytest.MonkeyPatch,
):
    analytics_routes.reset_admin_overview_cache()
    counter = _empty_counter()
    fail = {"enabled": True}

    async def maybe_fail(days: int, include_internal: bool) -> None:
        if fail["enabled"]:
            raise RuntimeError("db exploded")

    _install_service_fakes(monkeypatch, counter, before_system=maybe_fail)

    async def fake_get(key: str):
        return None

    async def fake_set(key: str, value: Any, ttl: int | None = None) -> None:
        counter["redis_set"] += 1

    monkeypatch.setattr(analytics_routes.cache_manager, "get", fake_get)
    monkeypatch.setattr(analytics_routes.cache_manager, "set", fake_set)

    with pytest.raises(HTTPException) as exc_info:
        await _overview()
    assert exc_info.value.status_code == 500
    assert counter["system"] == 1
    assert counter["funnel"] == 0
    assert counter["redis_set"] == 0

    fail["enabled"] = False
    response = await _overview()
    assert response.system.total_users == 70
    assert counter["system"] == 2
    assert counter["funnel"] == 1
    assert counter["redis_set"] == 1

    cached = await _overview()
    assert cached.model_dump() == response.model_dump()
    assert counter["system"] == 2


async def test_different_query_keys_do_not_share_single_flight(
    monkeypatch: pytest.MonkeyPatch,
):
    analytics_routes.reset_admin_overview_cache()
    counter = _empty_counter()
    base_started = asyncio.Event()
    release_base = asyncio.Event()
    stored: list[tuple[str, int | None]] = []

    async def slow_base(days: int, include_internal: bool) -> None:
        if days == 7 and not include_internal:
            base_started.set()
            await release_base.wait()

    _install_service_fakes(monkeypatch, counter, before_system=slow_base)

    async def fake_get(key: str):
        return None

    async def fake_set(key: str, value: Any, ttl: int | None = None) -> None:
        counter["redis_set"] += 1
        stored.append((key, ttl))

    monkeypatch.setattr(analytics_routes.cache_manager, "get", fake_get)
    monkeypatch.setattr(analytics_routes.cache_manager, "set", fake_set)

    base_task = asyncio.create_task(_overview(7, False))
    try:
        await asyncio.wait_for(base_started.wait(), timeout=2)

        # Different include_internal and days keys must compute independently
        # instead of waiting on the blocked (7, false) single-flight.
        internal = await asyncio.wait_for(_overview(7, True), timeout=2)
        other_days = await asyncio.wait_for(_overview(30, False), timeout=2)
        assert internal.system.total_users == 71
        assert other_days.system.total_users == 300
    finally:
        release_base.set()
        if not base_task.done():
            await asyncio.wait_for(asyncio.gather(base_task, return_exceptions=True), timeout=2)

    base = base_task.result()
    assert base.system.total_users == 70
    assert counter["system"] == 3
    assert ("analytics:admin_overview:7:0", 60) in stored
    assert ("analytics:admin_overview:7:1", 60) in stored
    assert ("analytics:admin_overview:30:0", 60) in stored

    again_internal = await _overview(7, True)
    again_base = await _overview(7, False)
    assert again_internal.system.total_users == 71
    assert again_base.system.total_users == 70
    assert counter["system"] == 3


async def test_local_cache_hit_skips_compute_and_redis(
    monkeypatch: pytest.MonkeyPatch,
):
    analytics_routes.reset_admin_overview_cache()
    counter = _empty_counter()
    _install_service_fakes(monkeypatch, counter)

    async def fake_get(key: str):
        return None

    async def fake_set(key: str, value: Any, ttl: int | None = None) -> None:
        counter["redis_set"] += 1

    monkeypatch.setattr(analytics_routes.cache_manager, "get", fake_get)
    monkeypatch.setattr(analytics_routes.cache_manager, "set", fake_set)

    first = await _overview()
    assert counter["system"] == 1
    assert counter["redis_set"] == 1

    async def boom(*args, **kwargs):
        raise AssertionError("local cache hit must not compute or touch Redis")

    monkeypatch.setattr(analytics_routes.cache_manager, "get", boom)
    monkeypatch.setattr(analytics_routes.cache_manager, "set", boom)
    monkeypatch.setattr(analytics_routes.analytics_service, "get_system_analytics", boom)
    monkeypatch.setattr(analytics_routes, "admin_daily_series", boom)

    second = await _overview()
    assert second.model_dump() == first.model_dump()
    assert counter["system"] == 1


async def test_redis_cache_hit_skips_compute_and_does_not_extend_local_ttl(
    monkeypatch: pytest.MonkeyPatch,
):
    analytics_routes.reset_admin_overview_cache()
    counter = _empty_counter()
    _install_service_fakes(monkeypatch, counter)

    async def redis_miss(key: str):
        return None

    async def fake_set(key: str, value: Any, ttl: int | None = None) -> None:
        counter["redis_set"] += 1

    monkeypatch.setattr(analytics_routes.cache_manager, "get", redis_miss)
    monkeypatch.setattr(analytics_routes.cache_manager, "set", fake_set)

    first = await _overview()
    payload = first.model_dump()
    assert counter["system"] == 1
    analytics_routes.reset_admin_overview_cache()

    async def redis_hit(key: str):
        assert key == "analytics:admin_overview:7:0"
        return payload

    async def no_store(*args, **kwargs):
        raise AssertionError("Redis hit must not refresh the cache")

    async def no_compute(*args, **kwargs):
        raise AssertionError("service must not run on a Redis cache hit")

    monkeypatch.setattr(analytics_routes.cache_manager, "get", redis_hit)
    monkeypatch.setattr(analytics_routes.cache_manager, "set", no_store)
    for method in (
        "get_system_analytics",
        "get_conversion_funnel",
        "get_admin_top_features",
        "get_admin_recent_events",
        "get_admin_operations",
        "get_admin_kpi_trends",
    ):
        monkeypatch.setattr(analytics_routes.analytics_service, method, no_compute)
    monkeypatch.setattr(analytics_routes, "admin_daily_series", no_compute)

    second = await _overview()
    assert second.model_dump() == payload
    assert counter["system"] == 1
    assert analytics_routes._admin_overview_cache == {}


async def test_redis_outage_falls_through_to_compute_and_local_cache(
    monkeypatch: pytest.MonkeyPatch,
):
    analytics_routes.reset_admin_overview_cache()
    counter = _empty_counter()
    _install_service_fakes(monkeypatch, counter)

    async def failing_get(key: str):
        raise RuntimeError("redis unavailable")

    async def failing_set(key: str, value: Any, ttl: int | None = None) -> None:
        raise RuntimeError("redis unavailable")

    monkeypatch.setattr(analytics_routes.cache_manager, "get", failing_get)
    monkeypatch.setattr(analytics_routes.cache_manager, "set", failing_set)

    response = await _overview()
    assert response.system.total_users == 70
    assert counter["system"] == 1

    second = await _overview()
    assert second.model_dump() == response.model_dump()
    assert counter["system"] == 1
