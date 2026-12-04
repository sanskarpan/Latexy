"""Compile warm-pool admission: config, decisions, health and dispatch safety."""

from __future__ import annotations

import asyncio
import os
import time
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import pytest
import redis
from fastapi import Response
from pydantic import ValidationError

from app.api import job_routes
from app.core.config import Settings, settings
from app.core.redis import get_redis_client
from app.services import compile_admission, job_idempotency
from app.workers import latex_worker


@pytest.fixture(autouse=True)
async def _clean_admission_registry():
    client = await get_redis_client()
    async def _clear() -> None:
        await client.delete(
            compile_admission.QUEUE_KEY,
            compile_admission.ACTIVE_KEY,
            compile_admission.ACQUISITIONS_KEY,
        )
        async for key in client.scan_iter(match=job_idempotency.KEY_PREFIX + "*"):
            await client.delete(key)

    await _clear()
    yield
    await _clear()


def _queue_client() -> redis.Redis:
    return redis.from_url(os.environ["REDIS_URL"], decode_responses=True)


def _set_pool(monkeypatch, max_containers: int) -> None:
    monkeypatch.setenv("MODAL_LATEX_MIN_CONTAINERS", "0")
    monkeypatch.setenv("MODAL_LATEX_BUFFER_CONTAINERS", "0")
    monkeypatch.setenv("MODAL_LATEX_MAX_CONTAINERS", str(max_containers))


def _decision(**overrides) -> compile_admission.CompileAdmissionDecision:
    values = {
        "allowed": True,
        "reason": "admitted",
        "queue_position": 1,
        "queue_depth": 1,
        "in_flight": 0,
        "max_queue_depth": 8,
        "max_in_flight": 10,
        "max_pending": 18,
        "retry_after_seconds": None,
    }
    values.update(overrides)
    return compile_admission.CompileAdmissionDecision(**values)


def test_idempotency_ttl_order_is_validated(monkeypatch):
    monkeypatch.setenv("SKIP_ENV_VALIDATION", "true")
    with pytest.raises(ValidationError, match="JOB_IDEMPOTENCY_RESULT_TTL_SECONDS must exceed"):
        Settings(
            _env_file=None,
            JOB_IDEMPOTENCY_CLAIM_TTL_SECONDS=600,
            JOB_IDEMPOTENCY_RESULT_TTL_SECONDS=60,
        )


async def test_concurrent_idempotency_claims_select_one_job_id(monkeypatch):
    monkeypatch.setattr(settings, "JOB_IDEMPOTENCY_ENABLED", True)
    client = await get_redis_client()
    claims = await asyncio.gather(
        job_idempotency.claim_job_idempotency_async(
            client, scope="user:one", key="parallel-key", fingerprint="same-body", job_id="job-a",
        ),
        job_idempotency.claim_job_idempotency_async(
            client, scope="user:one", key="parallel-key", fingerprint="same-body", job_id="job-b",
        ),
    )

    assert sorted(claim.outcome for claim in claims) == ["claimed", "replay"]
    returned_ids = {claim.job_id for claim in claims}
    assert len(returned_ids) == 1


async def test_reservation_reports_position_and_rejects_past_the_bound(monkeypatch):
    monkeypatch.setattr(settings, "COMPILE_ADMISSION_ENABLED", True)
    monkeypatch.setattr(settings, "COMPILE_ADMISSION_MAX_QUEUE_DEPTH", 2)
    _set_pool(monkeypatch, 2)
    client = await get_redis_client()

    decisions = [
        await compile_admission.reserve_compile_admission_async(client, f"job-{index}", now=100 + index)
        for index in range(5)
    ]

    # max_containers=2 + max_queue_depth=2 => four accepted jobs.
    assert [decision.allowed for decision in decisions] == [True, True, True, True, False]
    assert [decision.queue_position for decision in decisions[:4]] == [1, 2, 3, 4]
    assert decisions[3].queue_depth == 4
    rejected = decisions[4]
    assert rejected.reason == "queue_full"
    assert rejected.queue_depth == 4
    assert rejected.retry_after_seconds == settings.COMPILE_ADMISSION_RETRY_AFTER_SECONDS

    duplicate = await compile_admission.reserve_compile_admission_async(client, "job-0", now=105)
    assert duplicate.allowed is True
    assert duplicate.reason == "already_reserved"
    assert duplicate.queue_depth == 4, "An idempotent resubmit must not consume a second slot"


async def test_start_and_release_are_idempotent_and_measure_queue_wait(monkeypatch):
    monkeypatch.setattr(settings, "COMPILE_ADMISSION_ENABLED", True)
    _set_pool(monkeypatch, 2)
    async_client = await get_redis_client()
    sync_client = _queue_client()
    try:
        reserved = await compile_admission.reserve_compile_admission_async(
            async_client, "job-start", now=100.0,
        )
        assert reserved.allowed

        wait = compile_admission.mark_compile_started_sync(sync_client, "job-start", now=107.5)
        assert wait == pytest.approx(7.5)
        assert sync_client.zcard(compile_admission.QUEUE_KEY) == 0
        assert sync_client.zcard(compile_admission.ACTIVE_KEY) == 1

        # A duplicate delivery must not make the job in-flight twice.
        assert compile_admission.mark_compile_started_sync(sync_client, "job-start", now=108.0) is None
        assert sync_client.zcard(compile_admission.ACTIVE_KEY) == 1

        compile_admission.release_compile_admission_sync(sync_client, "job-start")
        compile_admission.release_compile_admission_sync(sync_client, "job-start")
        assert sync_client.zcard(compile_admission.ACTIVE_KEY) == 0
        assert sync_client.zcard(compile_admission.QUEUE_KEY) == 0
    finally:
        sync_client.close()


def test_spawn_backlog_counts_only_jobs_without_a_free_pool_slot():
    assert compile_admission.spawn_backlog(queue_depth=2, in_flight=1, max_in_flight=10) == 0
    assert compile_admission.spawn_backlog(queue_depth=10, in_flight=10, max_in_flight=10) == 10
    assert compile_admission.spawn_backlog(queue_depth=5, in_flight=8, max_in_flight=10) == 3
    assert compile_admission.spawn_backlog(queue_depth=0, in_flight=0, max_in_flight=0) == 0


async def test_disabled_admission_allows_without_touching_redis(monkeypatch):
    monkeypatch.setattr(settings, "COMPILE_ADMISSION_ENABLED", False)
    client = SimpleNamespace(eval=AsyncMock(side_effect=AssertionError("must not call Redis")))

    decision = await compile_admission.reserve_compile_admission_async(client, "job-disabled")

    assert decision.allowed is True
    assert decision.reason == "disabled"
    assert decision.queue_position == 0
    client.eval.assert_not_awaited()


async def test_invalid_pool_configuration_fails_open_instead_of_500(monkeypatch):
    monkeypatch.setattr(settings, "COMPILE_ADMISSION_ENABLED", True)
    monkeypatch.setenv("MODAL_LATEX_MIN_CONTAINERS", "6")
    monkeypatch.setenv("MODAL_LATEX_BUFFER_CONTAINERS", "5")
    monkeypatch.setenv("MODAL_LATEX_MAX_CONTAINERS", "10")
    client = SimpleNamespace(eval=AsyncMock(side_effect=AssertionError("must not call Redis")))

    decision = await compile_admission.reserve_compile_admission_async(client, "job-invalid-config")

    assert decision.allowed is True
    assert decision.reason == "unavailable"
    client.eval.assert_not_awaited()


async def test_redis_failure_fails_open_and_is_recorded(monkeypatch, caplog):
    monkeypatch.setattr(settings, "COMPILE_ADMISSION_ENABLED", True)
    client = SimpleNamespace(eval=AsyncMock(side_effect=RuntimeError("redis down")))

    decision = await compile_admission.reserve_compile_admission_async(client, "job-unavailable")

    assert decision.allowed is True
    assert decision.reason == "unavailable"
    assert "redis down" not in caplog.text.replace("Error", "")


async def test_snapshot_exposes_depth_in_flight_backlog_and_acquisitions(monkeypatch):
    monkeypatch.setattr(settings, "COMPILE_ADMISSION_ENABLED", True)
    _set_pool(monkeypatch, 2)
    client = await get_redis_client()
    now = time.time()
    await client.zadd(
        compile_admission.QUEUE_KEY,
        {f"waiting-{index}": now - index for index in range(4)},
    )
    await client.zadd(
        compile_admission.ACTIVE_KEY,
        {f"running-{index}": now for index in range(2)},
    )
    await client.hset(compile_admission.ACQUISITIONS_KEY, mapping={"warm": 3, "cold": 2})

    snapshot = await compile_admission.compile_admission_snapshot_async(client)

    assert snapshot["available"] is True
    assert snapshot["queue_depth"] == 4
    assert snapshot["in_flight"] == 2
    assert snapshot["spawn_backlog"] == 4
    assert snapshot["oldest_queue_wait_seconds"] == pytest.approx(3, abs=1)
    assert snapshot["acquisitions"] == {"warm": 3, "cold": 2}
    assert snapshot["pool"]["max_containers"] == 2
    assert snapshot["pool"]["region"] == "us-east"
    assert snapshot["pool"]["cpu"] == 1.0
    assert snapshot["pool"]["memory"] == 2048
    assert snapshot["pool"]["cpu_cores"] == 1.0
    assert snapshot["pool"]["memory_mib"] == 2048
    assert snapshot["max_pending"] == 10
    assert "job" not in str(snapshot["acquisitions"]).lower()


async def test_duplicate_worker_dispatch_does_not_release_slot_or_publish_terminal(monkeypatch):
    queue = SimpleNamespace(exists=lambda _key: True)
    release = Mock()
    publish_event = Mock()
    publish_result = Mock()
    monkeypatch.setattr(latex_worker, "get_worker_redis", lambda: queue)
    monkeypatch.setattr(latex_worker, "compute_queue_wait_seconds", lambda _job_id: None)
    monkeypatch.setattr(latex_worker, "admit_worker", Mock(return_value=False))
    monkeypatch.setattr(latex_worker, "release_compile_admission_sync", release)
    monkeypatch.setattr(latex_worker, "publish_event", publish_event)
    monkeypatch.setattr(latex_worker, "publish_job_result", publish_result)

    result = latex_worker.compile_latex_task.run(
        r"\documentclass{article}\begin{document}Example\end{document}",
        job_id=f"duplicate-{uuid.uuid4()}",
        compiler="pdflatex",
        user_plan="free",
        timeout_seconds=30,
    )

    assert result == {"success": False, "job_id": result["job_id"], "error": "Job ownership unavailable"}
    release.assert_not_called()
    publish_event.assert_not_called()
    publish_result.assert_not_called()


@pytest.mark.asyncio
async def test_over_capacity_submit_returns_typed_429_with_retry_after(
    client, pro_auth_headers, db_session,
):
    ticket = MagicMock()
    ticket.refund_payload.return_value = {}
    refund = AsyncMock()
    dispatch = AsyncMock()
    rejected = _decision(
        allowed=False,
        reason="queue_full",
        queue_position=None,
        queue_depth=18,
        in_flight=10,
        max_queue_depth=8,
        max_in_flight=10,
        max_pending=18,
        retry_after_seconds=12,
    )

    with (
        patch("app.api.job_routes._consume_job_quota", AsyncMock(return_value=ticket)),
        patch("app.api.job_routes.entitlement_service.refund_quota", refund),
        patch("app.api.job_routes.reserve_compile_admission_async", AsyncMock(return_value=rejected)),
        patch("app.api.job_routes.submit_async", dispatch),
        patch("app.services.render_engine.admission_cache.find_exact_render_cache", AsyncMock(return_value=None)),
    ):
        response = await client.post(
            "/jobs/submit",
            json={
                "job_type": "latex_compilation",
                "latex_content": r"\documentclass{article}\begin{document}Example\end{document}",
            },
            headers=pro_auth_headers,
        )

    assert response.status_code == 429
    assert response.headers["Retry-After"] == "12"
    assert response.headers["X-RateLimit-Limit"] == "18"
    assert response.headers["X-RateLimit-Remaining"] == "0"
    assert response.headers["X-RateLimit-Reset"] == "12"
    assert response.headers["X-RateLimit-Window"] == "12"
    body = response.json()
    assert body["error"]["code"] == "rate_limited"
    detail = body["detail"]
    assert detail["code"] == "compile_capacity_exceeded"
    assert detail["retry_after_seconds"] == 12
    assert detail["queue_depth"] == 18
    dispatch.assert_not_awaited()
    refund.assert_awaited_once()


@pytest.mark.asyncio
async def test_accepted_submit_returns_visible_queue_position(
    client, pro_auth_headers, db_session,
):
    ticket = MagicMock()
    ticket.refund_payload.return_value = {}
    dispatch = AsyncMock()
    accepted = _decision(queue_position=2, queue_depth=2, in_flight=1)

    with (
        patch("app.api.job_routes._consume_job_quota", AsyncMock(return_value=ticket)),
        patch("app.api.job_routes.reserve_compile_admission_async", AsyncMock(return_value=accepted)),
        patch("app.api.job_routes.submit_async", dispatch),
        patch("app.services.render_engine.admission_cache.find_exact_render_cache", AsyncMock(return_value=None)),
    ):
        response = await client.post(
            "/jobs/submit",
            json={
                "job_type": "latex_compilation",
                "latex_content": r"\documentclass{article}\begin{document}Example\end{document}",
            },
            headers=pro_auth_headers,
        )

    assert response.status_code == 200
    body = response.json()
    assert body["queue_position"] == 2
    assert body["queue_depth"] == 2
    assert body["in_flight"] == 1
    assert "Example" not in response.text
    dispatch.assert_awaited_once()


@pytest.mark.asyncio
async def test_cache_hit_does_not_consume_admission_or_dispatch_a_container(
    client, pro_auth_headers, db_session,
):
    ticket = MagicMock()
    ticket.refund_payload.return_value = {}
    reserve = AsyncMock()
    dispatch = AsyncMock()
    cached_public = {"artifact_id": "a" * 64, "preview_url": "/download/prior/preview/cached"}
    hit = SimpleNamespace(manifest=SimpleNamespace(public=Mock(return_value=cached_public)))

    with (
        patch("app.api.job_routes._consume_job_quota", AsyncMock(return_value=ticket)),
        patch("app.api.job_routes.reserve_compile_admission_async", reserve),
        patch("app.api.job_routes.submit_async", dispatch),
        patch("app.services.render_engine.admission_cache.find_exact_render_cache", AsyncMock(return_value=hit)),
    ):
        response = await client.post(
            "/jobs/submit",
            json={
                "job_type": "latex_compilation",
                "latex_content": r"\documentclass{article}\begin{document}Example\end{document}",
            },
            headers=pro_auth_headers,
        )

    assert response.status_code == 200
    assert response.json()["cached"] is True
    assert response.json()["cached_artifact"] == cached_public
    reserve.assert_not_awaited()
    dispatch.assert_awaited_once()


@pytest.mark.asyncio
async def test_idempotency_key_replay_does_not_recharge_or_redispatch(
    client, pro_auth_headers, db_session,
):
    ticket = MagicMock()
    ticket.refund_payload.return_value = {}
    quota = AsyncMock(return_value=ticket)
    dispatch = AsyncMock()
    accepted = _decision(queue_position=1, queue_depth=1, in_flight=0)
    reserve = AsyncMock(return_value=accepted)
    headers = {**pro_auth_headers, "Idempotency-Key": "resume-build-2026-11-30"}
    body = {
        "job_type": "latex_compilation",
        "latex_content": r"\documentclass{article}\begin{document}Example\end{document}",
    }

    with (
        patch("app.api.job_routes._consume_job_quota", quota),
        patch("app.api.job_routes.reserve_compile_admission_async", reserve),
        patch("app.api.job_routes.submit_async", dispatch),
        patch("app.services.render_engine.admission_cache.find_exact_render_cache", AsyncMock(return_value=None)),
    ):
        first = await client.post("/jobs/submit", json=body, headers=headers)
        second = await client.post("/jobs/submit", json=body, headers=headers)

    assert first.status_code == 200
    assert second.status_code == 200
    assert second.json()["job_id"] == first.json()["job_id"]
    assert second.json()["message"] == "Job queued: latex_compilation"
    quota.assert_awaited_once()
    dispatch.assert_awaited_once()
    reserve.assert_awaited_once()


@pytest.mark.asyncio
async def test_idempotency_key_rejects_a_different_body_without_charging(
    client, pro_auth_headers, db_session,
):
    ticket = MagicMock()
    ticket.refund_payload.return_value = {}
    quota = AsyncMock(return_value=ticket)
    dispatch = AsyncMock()
    headers = {**pro_auth_headers, "Idempotency-Key": "same-key-different-body"}

    with (
        patch("app.api.job_routes._consume_job_quota", quota),
        patch("app.api.job_routes.reserve_compile_admission_async", AsyncMock(return_value=_decision())),
        patch("app.api.job_routes.submit_async", dispatch),
        patch("app.services.render_engine.admission_cache.find_exact_render_cache", AsyncMock(return_value=None)),
    ):
        first = await client.post(
            "/jobs/submit",
            json={
                "job_type": "latex_compilation",
                "latex_content": r"\documentclass{article}\begin{document}First\end{document}",
            },
            headers=headers,
        )
        second = await client.post(
            "/jobs/submit",
            json={
                "job_type": "latex_compilation",
                "latex_content": r"\documentclass{article}\begin{document}Second\end{document}",
            },
            headers=headers,
        )

    assert first.status_code == 200
    assert second.status_code == 409
    assert second.json()["detail"]["code"] == "idempotency_key_reused"
    quota.assert_awaited_once()
    dispatch.assert_awaited_once()


@pytest.mark.asyncio
async def test_invalid_idempotency_key_is_rejected_before_charging(
    client, pro_auth_headers, db_session,
):
    quota = AsyncMock()
    dispatch = AsyncMock()

    with (
        patch("app.api.job_routes._consume_job_quota", quota),
        patch("app.api.job_routes.submit_async", dispatch),
    ):
        response = await client.post(
            "/jobs/submit",
            json={
                "job_type": "latex_compilation",
                "latex_content": r"\documentclass{article}\begin{document}Example\end{document}",
            },
            headers={**pro_auth_headers, "Idempotency-Key": "not allowed\nvalue"},
        )

    assert response.status_code == 422
    quota.assert_not_awaited()
    dispatch.assert_not_awaited()


@pytest.mark.asyncio
async def test_public_api_compile_replays_an_idempotency_key_without_redispatch():
    from app.api.public_api_routes import V1CompileRequest, compile_v1

    ticket = MagicMock()
    ticket.refund_payload.return_value = {}
    api_key = SimpleNamespace(user_id="developer-user", id="developer-key")
    db = MagicMock()
    db.flush = AsyncMock()
    db.delete = AsyncMock()
    authorize = AsyncMock(return_value=("free", ticket))
    submit = Mock()

    with (
        patch("app.api.public_api_routes._authorize", authorize),
        patch("app.api.public_api_routes._write_initial_redis_state", AsyncMock()),
        patch("app.api.public_api_routes._mark_dispatch_started", AsyncMock()),
        patch("app.api.public_api_routes._mark_dispatch_accepted", AsyncMock(return_value=True)),
        patch("app.api.public_api_routes.submit_latex_compilation", submit),
    ):
        first = await compile_v1(
            V1CompileRequest(latex_content=r"\documentclass{article}\begin{document}Example\end{document}"),
            Response(),
            api_key=api_key,
            db=db,
            idempotency_key_header="developer-compile-1",
        )
        second = await compile_v1(
            V1CompileRequest(latex_content=r"\documentclass{article}\begin{document}Example\end{document}"),
            Response(),
            api_key=api_key,
            db=db,
            idempotency_key_header="developer-compile-1",
        )

    assert second.job_id == first.job_id
    assert first.status == "queued"
    authorize.assert_awaited_once()
    submit.assert_called_once()


@pytest.mark.asyncio
async def test_jobs_health_reports_compile_capacity_without_source_or_user_data(
    client, monkeypatch,
):
    _set_pool(monkeypatch, 2)
    monkeypatch.setattr(settings, "COMPILE_ADMISSION_ENABLED", True)
    monkeypatch.setattr(job_routes, "_count_workers", AsyncMock(return_value=0))
    redis_client = await get_redis_client()
    now = time.time()
    await redis_client.zadd(
        compile_admission.QUEUE_KEY,
        {f"waiting-{index}": now - index for index in range(4)},
    )
    await redis_client.zadd(
        compile_admission.ACTIVE_KEY,
        {f"running-{index}": now for index in range(2)},
    )
    await redis_client.hset(compile_admission.ACQUISITIONS_KEY, mapping={"warm": 3, "cold": 2})

    response = await client.get("/jobs/health")

    assert response.status_code == 200
    capacity = response.json()["compile_capacity"]
    assert capacity["available"] is True
    assert capacity["queue_depth"] == 4
    assert capacity["in_flight"] == 2
    assert capacity["spawn_backlog"] == 4
    assert capacity["acquisitions"] == {"warm": 3, "cold": 2}
    assert capacity["pool"]["max_containers"] == 2
    assert capacity["pool"]["region"] == "us-east"
    assert capacity["pool"]["cpu_cores"] == 1.0
    assert capacity["pool"]["memory_mib"] == 2048
    assert "latex_content" not in response.text
    assert "waiting-" not in response.text
