"""The job-submit response must not wait for the provider spawn."""

import asyncio

import pytest

from app.api import job_routes


@pytest.mark.asyncio
async def test_background_dispatch_returns_before_spawn_completes(monkeypatch):
    started = asyncio.Event()
    release = asyncio.Event()
    completed = []

    async def slow_submission(*_args, **_kwargs):
        started.set()
        await release.wait()
        completed.append("spawned")

    async def accepted(job_id):
        completed.append(job_id)

    monkeypatch.setattr(job_routes, "submit_async", slow_submission)
    monkeypatch.setattr(job_routes, "_mark_dispatch_accepted", accepted)
    job_routes._background_dispatch_tasks.clear()

    job_routes._schedule_background_dispatch("job-1", lambda: None)
    await asyncio.wait_for(started.wait(), timeout=1)
    assert completed == []

    release.set()
    await job_routes.drain_background_dispatches()
    assert completed == ["spawned", "job-1"]
    assert not job_routes._background_dispatch_tasks


@pytest.mark.asyncio
async def test_background_dispatch_swallows_spawn_failure(monkeypatch):
    async def failing_submission(*_args, **_kwargs):
        raise RuntimeError("synthetic spawn failure")

    monkeypatch.setattr(job_routes, "submit_async", failing_submission)
    job_routes._background_dispatch_tasks.clear()

    job_routes._schedule_background_dispatch("job-2", lambda: None, mark_accepted=False)
    await job_routes.drain_background_dispatches()

    assert not job_routes._background_dispatch_tasks
