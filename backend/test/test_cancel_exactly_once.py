"""Exactly-once terminal cancellation across the API and worker publishers.

Issue #2313: one user cancel produced two ``job.cancelled`` entries (and the
later stream entry could carry the lower sequence).  Both publishers now claim
the same per-job terminal marker, and sequence allocation, XADD and PUBLISH run
inside one Lua script.
"""

from __future__ import annotations

import json
import os
import uuid
from unittest.mock import patch

import pytest
import redis
import redis.asyncio as aioredis

from app.core.terminal_events import publish_cancel_terminal_async, terminal_event_key
from app.workers.event_publisher import publish_event
from app.workers.job_lifecycle import (
    begin_dispatch,
    claim_worker,
    clear_current_owner,
    lifecycle_key,
    mark_dispatch_accepted,
    request_cancel_async,
    set_current_capability,
)


@pytest.fixture
def queue_redis():
    client = redis.from_url(os.environ.get("TEST_REDIS_URL", "redis://localhost:6380/15"))
    client.ping()
    yield client
    client.close()


def _admit(queue_redis: redis.Redis, job_id: str) -> None:
    assert begin_dispatch(queue_redis, job_id)
    assert mark_dispatch_accepted(queue_redis, job_id)
    assert claim_worker(queue_redis, job_id, "worker-a")
    epoch = int(queue_redis.hget(lifecycle_key(job_id), "epoch"))
    set_current_capability(job_id, "worker-a", epoch)


def _cleanup(queue_redis: redis.Redis, job_id: str) -> None:
    clear_current_owner(job_id)
    queue_redis.delete(
        lifecycle_key(job_id),
        terminal_event_key(job_id),
        f"latexy:job:{job_id}:cancel",
        f"latexy:job:{job_id}:result",
        f"latexy:job:{job_id}:seq",
        f"latexy:job:{job_id}:state",
        f"latexy:stream:{job_id}",
    )


def _cancelled_entries(queue_redis: redis.Redis, job_id: str) -> list[dict]:
    entries = queue_redis.xrange(f"latexy:stream:{job_id}")
    return [json.loads(fields[b"payload"]) for _msg_id, fields in entries]


@pytest.mark.asyncio
async def test_api_cancel_wins_and_worker_duplicate_is_suppressed(queue_redis):
    job_id = f"cancel-exactly-once-api-{uuid.uuid4()}"
    async_redis = aioredis.from_url(
        os.environ.get("TEST_REDIS_URL", "redis://localhost:6380/15"),
        decode_responses=True,
    )
    try:
        _admit(queue_redis, job_id)
        await request_cancel_async(async_redis, job_id)
        stream_id = await publish_cancel_terminal_async(async_redis, job_id)
        assert stream_id

        with patch("app.workers.event_publisher.get_worker_redis", return_value=queue_redis):
            assert publish_event(job_id, "job.progress", {"percent": 50, "stage": "latex_compilation"}) == ""
            assert publish_event(job_id, "job.cancelled", {}) == ""

        events = _cancelled_entries(queue_redis, job_id)
        assert [event["type"] for event in events] == ["job.cancelled"]
        assert events[0]["sequence"] == 1
    finally:
        await async_redis.aclose()
        _cleanup(queue_redis, job_id)


@pytest.mark.asyncio
async def test_worker_cancel_wins_and_api_publish_returns_no_entry(queue_redis):
    job_id = f"cancel-exactly-once-worker-{uuid.uuid4()}"
    async_redis = aioredis.from_url(
        os.environ.get("TEST_REDIS_URL", "redis://localhost:6380/15"),
        decode_responses=True,
    )
    try:
        _admit(queue_redis, job_id)
        with patch("app.workers.event_publisher.get_worker_redis", return_value=queue_redis):
            assert publish_event(job_id, "job.cancelled", {})

        assert await publish_cancel_terminal_async(async_redis, job_id) is None

        events = _cancelled_entries(queue_redis, job_id)
        assert [event["type"] for event in events] == ["job.cancelled"]
        assert events[0]["sequence"] == 1
    finally:
        await async_redis.aclose()
        _cleanup(queue_redis, job_id)


@pytest.mark.asyncio
async def test_cancel_terminal_sequence_stays_monotonic_in_stream_order(queue_redis):
    job_id = f"cancel-sequence-{uuid.uuid4()}"
    async_redis = aioredis.from_url(
        os.environ.get("TEST_REDIS_URL", "redis://localhost:6380/15"),
        decode_responses=True,
    )
    try:
        _admit(queue_redis, job_id)
        with patch("app.workers.event_publisher.get_worker_redis", return_value=queue_redis):
            assert publish_event(job_id, "job.started", {"stage": "latex_compilation"})
            assert await publish_cancel_terminal_async(async_redis, job_id)
            assert publish_event(job_id, "job.cancelled", {}) == ""

        entries = queue_redis.xrange(f"latexy:stream:{job_id}")
        sequences = [int(fields[b"sequence"]) for _msg_id, fields in entries]
        assert sequences == sorted(sequences)
        assert sequences == [1, 2]
    finally:
        await async_redis.aclose()
        _cleanup(queue_redis, job_id)
