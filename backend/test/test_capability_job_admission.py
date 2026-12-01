"""Real isolated DB/Redis admission and refund contract; no live provider calls."""

from __future__ import annotations

import asyncio
import json
from unittest.mock import MagicMock

import httpx
import openai

from app.api import job_routes
from app.core.redis import get_redis_cache_client, get_redis_client
from app.services.entitlement_service import entitlement_service
from app.workers import llm_worker


async def test_admitted_job_survives_toggle_and_worker_failure_refunds_once(
    client, auth_headers, db_session, monkeypatch,
):
    # Capture dispatch to a controlled queue. The real route persists admission,
    # consumes real quota and creates the normal durable ownership metadata.
    queued = MagicMock()
    monkeypatch.setattr(job_routes, "submit_resume_optimization", queued)
    monkeypatch.setattr(llm_worker.settings, "OPENAI_API_KEY", "")
    payload = {
        "job_type": "llm_optimization",
        "latex_content": r"\documentclass{article}\begin{document}Resume\end{document}",
        "job_description": "Software engineer with Python experience",
    }
    await entitlement_service.set_kill_switch("d01", True, db_session)
    try:
        admitted = await client.post("/jobs/submit", json=payload, headers=auth_headers)
        assert admitted.status_code == 200, admitted.text
        queued.assert_called_once()
        kwargs = queued.call_args.kwargs
        job_id = admitted.json()["job_id"]
        receipt = kwargs["quota_refund"]
        cache = await get_redis_cache_client()
        quota_key = f"latexy:quota:{receipt['dimension']}:{receipt['user_id']}:{receipt['period']}"
        assert int(await cache.get(quota_key)) == 1

        await entitlement_service.set_kill_switch("d01", False, db_session)
        blocked = await client.post("/jobs/submit", json=payload, headers=auth_headers)
        assert blocked.status_code == 403
        assert "feature_disabled" in blocked.text
        queued.assert_called_once()
        assert int(await cache.get(quota_key)) == 1

        # The real worker still owns the admitted job after the switch. Missing
        # provider config is a controlled terminal failure, before any network
        # call. Its ordinary finalizer/refund must settle this admitted credit.
        result = await asyncio.to_thread(llm_worker.optimize_resume_task.run, **kwargs)
        assert result["success"] is False
        assert result["error"] == "No OpenAI API key configured"
        assert int(await cache.get(quota_key)) == 0
        marker = f"latexy:quota-refund:{receipt['dimension']}:{job_id}"
        assert await cache.get(marker)

        # Redelivery cannot refund twice or drive the user's balance negative.
        await asyncio.to_thread(llm_worker.optimize_resume_task.run, **kwargs)
        assert int(await cache.get(quota_key)) == 0
        state = await client.get(f"/jobs/{job_id}/state", headers=auth_headers)
        historical = await client.get(f"/jobs/{job_id}/result", headers=auth_headers)
        assert state.status_code == 200
        assert historical.status_code == 200
        assert state.json()["status"] == "failed"
    finally:
        await entitlement_service.set_kill_switch("d01", True, db_session)


async def test_provider_400_refunds_once_and_one_terminal_event(
    client, auth_headers, db_session, monkeypatch,
):
    """#2296: deterministic provider failure is typed, refunded once, terminal once."""
    queued = MagicMock()
    monkeypatch.setattr(job_routes, "submit_resume_optimization", queued)
    monkeypatch.setattr(llm_worker, "record_llm_attempt_best_effort", lambda **_: None)
    monkeypatch.setattr(llm_worker.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(llm_worker.settings, "OPENAI_API_KEY", "synthetic-platform-key")
    monkeypatch.setattr(llm_worker.settings, "OPENAI_BASE_URL", "https://platform.example.test/v1")
    monkeypatch.setattr(llm_worker.settings, "OPENAI_MODEL", "synthetic-platform-model")

    request = httpx.Request("POST", "https://platform.example.test/v1/chat/completions")
    provider = MagicMock()
    provider.chat.completions.create.side_effect = openai.BadRequestError(
        "synthetic deterministic rejection",
        response=httpx.Response(400, request=request),
        body=None,
    )
    monkeypatch.setattr(llm_worker.openai, "OpenAI", MagicMock(return_value=provider))

    payload = {
        "job_type": "llm_optimization",
        "latex_content": r"\documentclass{article}\begin{document}Resume\end{document}",
        "job_description": "Software engineer with Python experience",
    }
    submitted = await client.post("/jobs/submit", json=payload, headers=auth_headers)
    assert submitted.status_code == 200, submitted.text
    queued.assert_called_once()
    kwargs = queued.call_args.kwargs
    job_id = submitted.json()["job_id"]
    receipt = kwargs["quota_refund"]
    cache = await get_redis_cache_client()
    quota_key = f"latexy:quota:{receipt['dimension']}:{receipt['user_id']}:{receipt['period']}"
    assert int(await cache.get(quota_key)) == 1

    result = await asyncio.to_thread(llm_worker.optimize_resume_task.run, **kwargs)
    assert result["success"] is False
    assert result["error_code"] == "llm_invalid_request"
    assert result["error_class"] == "invalid_request"
    provider.chat.completions.create.assert_called_once()
    assert int(await cache.get(quota_key)) == 0
    assert await cache.get(f"latexy:quota-refund:{receipt['dimension']}:{job_id}")

    queue = await get_redis_client()
    stream_key = f"latexy:stream:{job_id}"
    entries = await queue.xrange(stream_key)
    events = [json.loads(fields["payload"]) for _entry_id, fields in entries]
    failed = [event for event in events if event["type"] == "job.failed"]
    assert len(failed) == 1
    assert failed[0]["error_code"] == "llm_invalid_request"
    assert failed[0]["error_class"] == "invalid_request"
    assert "job.retrying" not in [event["type"] for event in events]

    # A duplicate broker delivery must not append a second terminal event or
    # refund the already-terminal job again.
    replay = await asyncio.to_thread(llm_worker.optimize_resume_task.run, **kwargs)
    assert replay["success"] is False
    assert replay["error"] == "Job ownership unavailable"
    assert int(await cache.get(quota_key)) == 0
    replayed_entries = await queue.xrange(stream_key)
    replayed_events = [json.loads(fields["payload"]) for _entry_id, fields in replayed_entries]
    assert [event["type"] for event in replayed_events].count("job.failed") == 1

    historical = await client.get(f"/jobs/{job_id}/result", headers=auth_headers)
    assert historical.status_code == 200
    assert historical.json()["success"] is False
    assert historical.json()["error_code"] == "llm_invalid_request"
