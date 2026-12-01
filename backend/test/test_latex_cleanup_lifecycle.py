"""Lifecycle tests for request-scheduled LaTeX artifact cleanup."""

from __future__ import annotations

import asyncio

import pytest

from app.services.latex_service import LaTeXService


@pytest.mark.asyncio
async def test_shutdown_cancels_and_awaits_delayed_cleanup(tmp_path) -> None:
    service = LaTeXService()
    started = asyncio.Event()
    cleanup_finished = asyncio.Event()

    async def _blocking_cleanup(_job_dir, _delay) -> None:
        started.set()
        try:
            await asyncio.sleep(3600)
        finally:
            await asyncio.sleep(0)
            cleanup_finished.set()

    service.cleanup_temp_files_delayed = _blocking_cleanup
    task = service.schedule_temp_cleanup(tmp_path / "job-1", delay=3600)
    await started.wait()

    await service.shutdown_cleanup_tasks()

    assert task.done()
    assert cleanup_finished.is_set()
    assert service._cleanup_tasks == set()


class _ForeignCleanup:
    """Minimal task double whose owning loop is not the running loop."""

    def __init__(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    def get_loop(self) -> asyncio.AbstractEventLoop:
        return self._loop

    def done(self) -> bool:
        return False

    def cancel(self) -> None:
        raise AssertionError("a foreign cleanup must not be cancelled from here")


@pytest.mark.asyncio
async def test_shutdown_ignores_cleanup_tasks_owned_by_another_loop(
    tmp_path,
) -> None:
    service = LaTeXService()
    live_loop = asyncio.new_event_loop()
    closed_loop = asyncio.new_event_loop()
    closed_loop.close()
    live_foreign = _ForeignCleanup(live_loop)
    dead_foreign = _ForeignCleanup(closed_loop)
    service._cleanup_tasks.update({live_foreign, dead_foreign})

    service.cleanup_temp_files_delayed = _never_finishes
    owned = service.schedule_temp_cleanup(tmp_path / "owned", delay=3600)

    try:
        await service.shutdown_cleanup_tasks()

        assert owned.cancelled()
        assert live_foreign in service._cleanup_tasks
        assert dead_foreign not in service._cleanup_tasks
    finally:
        service._cleanup_tasks.difference_update({live_foreign, dead_foreign})
        live_loop.close()


async def _never_finishes(_job_dir, _delay) -> None:
    await asyncio.sleep(3600)


@pytest.mark.asyncio
async def test_finished_cleanup_removes_itself_from_registry(tmp_path) -> None:
    service = LaTeXService()

    async def _instant_cleanup(_job_dir, _delay) -> None:
        return None

    service.cleanup_temp_files_delayed = _instant_cleanup
    task = service.schedule_temp_cleanup(tmp_path / "job-2", delay=0)
    await task
    await asyncio.sleep(0)

    assert service._cleanup_tasks == set()
