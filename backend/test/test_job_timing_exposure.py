"""Queue, Modal spawn, boot and worker-claim timestamps stay separate (#2321)."""

from __future__ import annotations

import json
import os
import time
import uuid

import pytest
import redis
from httpx import AsyncClient

from app.core.modal_job_state import mark_started
from app.core.redis import get_redis_client
from app.services.job_timing import build_job_timing
from app.workers.job_lifecycle import (
    begin_dispatch,
    claim_worker,
    lifecycle_key,
    mark_dispatch_accepted,
)


@pytest.fixture
def queue_redis():
    client = redis.from_url(os.environ.get("TEST_REDIS_URL", "redis://localhost:6380/12"))
    client.flushdb()
    try:
        yield client
    finally:
        client.flushdb()
        client.close()


def test_timing_payload_keeps_each_phase_distinct():
    timing = build_job_timing(
        {"submitted_at": 100.0},
        {
            "accepted_at": 101.0,
            "booted_at": 104.0,
            "claimed_at": 105.0,
            "started_at": 105.5,
        },
        {"spawned_at": 102.0},
    )

    assert timing is not None
    assert timing["timestamps"] == {
        "submitted_at": 100.0,
        "accepted_at": 101.0,
        "spawned_at": 102.0,
        "booted_at": 104.0,
        "claimed_at": 105.0,
        "started_at": 105.5,
    }
    assert timing["durations"]["queue_wait_seconds"] == 1.0
    assert timing["durations"]["dispatch_to_spawn_seconds"] == 1.0
    assert timing["durations"]["spawn_to_boot_seconds"] == 2.0
    assert timing["durations"]["boot_to_claim_seconds"] == 1.0
    assert timing["durations"]["claim_to_start_seconds"] == 0.5
    assert timing["durations"]["submitted_to_claim_seconds"] == 5.0


def test_timing_payload_never_invents_a_missing_phase():
    timing = build_job_timing({"submitted_at": 10.0}, {"accepted_at": 12.0})
    assert timing is not None
    assert timing["timestamps"]["booted_at"] is None
    assert timing["durations"]["spawn_to_boot_seconds"] is None
    assert build_job_timing({}, {}, {}) is None


def test_lifecycle_claim_records_a_separate_claimed_at(queue_redis):
    job_id = f"timing-claim-{uuid.uuid4()}"
    try:
        assert begin_dispatch(queue_redis, job_id)
        assert mark_dispatch_accepted(queue_redis, job_id)
        assert claim_worker(queue_redis, job_id, "worker-a")
        raw = queue_redis.hgetall(lifecycle_key(job_id))
        assert float(raw[b"accepted_at"]) > 0
        assert float(raw[b"claimed_at"]) >= float(raw[b"accepted_at"])
    finally:
        queue_redis.delete(lifecycle_key(job_id))


def test_modal_function_start_records_boot_before_the_worker_claim(queue_redis):
    job_id = f"timing-boot-{uuid.uuid4()}"
    try:
        assert begin_dispatch(queue_redis, job_id)
        assert mark_dispatch_accepted(queue_redis, job_id)
        mark_started(job_id)
        raw = queue_redis.hgetall(lifecycle_key(job_id))
        assert float(raw[b"booted_at"]) > 0
        assert b"claimed_at" not in raw
        assert claim_worker(queue_redis, job_id, "worker-a")
        raw = queue_redis.hgetall(lifecycle_key(job_id))
        assert float(raw[b"claimed_at"]) >= float(raw[b"booted_at"])
    finally:
        queue_redis.delete(lifecycle_key(job_id))


@pytest.mark.asyncio
async def test_state_endpoint_exposes_split_timing(client: AsyncClient):
    job_id = str(uuid.uuid4())
    now = time.time()
    redis_client = await get_redis_client()
    try:
        await redis_client.set(
            f"latexy:job:{job_id}:meta",
            json.dumps({"job_id": job_id, "user_id": None, "job_type": "latex_compilation"}),
            ex=60,
        )
        await redis_client.set(
            f"latexy:job:{job_id}:state",
            json.dumps({"status": "running", "stage": "compile", "percent": 50, "last_updated": now}),
            ex=60,
        )
        await redis_client.hset(
            lifecycle_key(job_id),
            mapping={
                "accepted_at": now - 8,
                "booted_at": now - 5,
                "claimed_at": now - 4,
                "started_at": now - 4,
            },
        )
        await redis_client.hset(
            f"latexy:job:{job_id}:modal-call",
            mapping={"spawned_at": now - 6},
        )

        response = await client.get(f"/jobs/{job_id}/state")

        assert response.status_code == 200, response.text
        timing = response.json()["timing"]
        assert timing["timestamps"]["submitted_at"] is None
        assert timing["timestamps"]["spawned_at"] == pytest.approx(now - 6, abs=0.01)
        assert timing["timestamps"]["booted_at"] == pytest.approx(now - 5, abs=0.01)
        assert timing["durations"]["spawn_to_boot_seconds"] == pytest.approx(1.0, abs=0.01)
        assert timing["durations"]["boot_to_claim_seconds"] == pytest.approx(1.0, abs=0.01)
    finally:
        await redis_client.delete(
            f"latexy:job:{job_id}:meta",
            f"latexy:job:{job_id}:state",
            lifecycle_key(job_id),
            f"latexy:job:{job_id}:modal-call",
        )
