"""Static regressions for transport-level WebSocket frame limits."""

from pathlib import Path

import pytest

from app.api import ws_routes
from app.api.ws_routes import (
    _check_jobs_rate_limit,
    _check_rate_limit,
    _ws_message_counts,
    _ws_rate_limit_key,
)

ROOT = Path(__file__).resolve().parents[2]
TRANSPORT_MAX = "524288"


def test_every_uvicorn_launch_sets_transport_frame_limit():
    command_files = {
        "docker-compose.yml": "uvicorn app.main:app",
        "Makefile": "uvicorn app.main:app",
        "backend/Dockerfile": '"uvicorn", "app.main:app"',
        "backend/Dockerfile.prod": "uvicorn app.main:app",
        "scripts/dev.sh": '"$UVICORN" app.main:app',
        "scripts/ci/full-stack-smoke.sh": '"${backend_uvicorn[@]}" app.main:app',
    }

    for relative_path, marker in command_files.items():
        source = (ROOT / relative_path).read_text(encoding="utf-8")
        assert marker in source, relative_path
        assert "--ws-max-size" in source, relative_path
        assert TRANSPORT_MAX in source, relative_path


def test_direct_uvicorn_runner_uses_same_transport_limit():
    source = (ROOT / "backend/app/main.py").read_text(encoding="utf-8")
    assert "WS_MAX_SIZE_BYTES = 512 * 1024" in source
    assert "ws_max_size=WS_MAX_SIZE_BYTES" in source


def test_modal_entrypoint_documents_managed_ingress_limit_behavior():
    source = (ROOT / "backend/modal_app.py").read_text(encoding="utf-8")
    assert "managed ingress rather than" in source
    assert "64 KiB/256 KiB app-level" in source


def test_jobs_rate_limiter_does_not_store_rejected_frame_timestamps():
    connection_id = "rate-limit-regression"
    _ws_message_counts.pop(connection_id, None)
    try:
        assert all(_check_rate_limit(connection_id, max_per_second=20) for _ in range(20))
        assert not any(_check_rate_limit(connection_id, max_per_second=20) for _ in range(2_000))
        assert len(_ws_message_counts[connection_id]) == 20
    finally:
        _ws_message_counts.pop(connection_id, None)


class _FakeRateRedis:
    def __init__(self):
        self.counts: dict[str, int] = {}

    async def eval(self, _script: str, _keys: int, key: str, _window: int) -> int:
        self.counts[key] = self.counts.get(key, 0) + 1
        return self.counts[key]


@pytest.mark.asyncio
async def test_jobs_rate_limit_is_shared_across_connections_for_one_user(monkeypatch):
    redis = _FakeRateRedis()

    async def fake_client():
        return redis

    monkeypatch.setattr(ws_routes, "get_redis_client", fake_client)

    # Two sockets on two API processes are two connection ids but one user
    # budget. The 21st frame across either socket must be rejected.
    decisions = [
        await _check_jobs_rate_limit(f"connection-{index % 2}", "user-123")
        for index in range(20)
    ]
    assert all(decisions)
    assert not await _check_jobs_rate_limit("connection-0", "user-123")
    assert len(redis.counts) == 1
    key = next(iter(redis.counts))
    assert "user-123" not in key
    assert key == _ws_rate_limit_key("user:user-123")


@pytest.mark.asyncio
async def test_jobs_rate_limit_keeps_anonymous_connections_separate(monkeypatch):
    redis = _FakeRateRedis()

    async def fake_client():
        return redis

    monkeypatch.setattr(ws_routes, "get_redis_client", fake_client)

    decisions = [
        await _check_jobs_rate_limit(f"anonymous-{index}", None)
        for index in range(20)
    ]
    assert all(decisions)
    assert await _check_jobs_rate_limit("anonymous-new", None)
    assert len(redis.counts) == 21


@pytest.mark.asyncio
async def test_jobs_rate_limit_degrades_to_bounded_local_bucket_when_redis_fails(monkeypatch):
    async def unavailable():
        raise ConnectionError("redis down")

    monkeypatch.setattr(ws_routes, "get_redis_client", unavailable)
    connection_id = "rate-limit-redis-down"
    _ws_message_counts.pop(connection_id, None)
    try:
        decisions = [
            await _check_jobs_rate_limit(connection_id, "user-down")
            for _ in range(20)
        ]
        assert all(decisions)
        assert not await _check_jobs_rate_limit(connection_id, "user-down")
        assert len(_ws_message_counts[connection_id]) == 20
    finally:
        _ws_message_counts.pop(connection_id, None)
