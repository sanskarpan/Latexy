"""VPS-native Celery Beat parity for fast job reaping and admin alerts."""

from __future__ import annotations

from contextlib import asynccontextmanager

from app.core.celery_app import celery_app


def test_beat_schedule_runs_fast_reaper_and_admin_alert_evaluation():
    schedule = celery_app.conf.beat_schedule

    reaper = schedule["stuck-job-reaper"]
    assert reaper["task"] == "app.workers.cleanup_worker.reap_stuck_jobs_task"
    assert float(reaper["schedule"]) == 60.0
    assert reaper["options"] == {"queue": "cleanup"}

    alert_eval = schedule["admin-alert-evaluation"]
    assert alert_eval["task"] == "app.workers.cleanup_worker.evaluate_admin_alerts_task"
    assert float(alert_eval["schedule"]) == 300.0
    assert alert_eval["options"] == {"queue": "cleanup"}


def test_evaluate_admin_alerts_task_runs_evaluation_and_commits(monkeypatch):
    from app.database import connection
    from app.services import admin_alert_service
    from app.workers import cleanup_worker

    events = []

    class _Session:
        async def commit(self):
            events.append("commit")

    @asynccontextmanager
    async def _fake_session():
        events.append("open")
        yield _Session()

    async def _fake_close_db():
        events.append("close")

    async def _fake_evaluate(db):
        events.append("evaluate")
        return {"opened": 2, "updated": 1, "resolved": 0}

    monkeypatch.setattr(connection, "get_async_db_session", _fake_session)
    monkeypatch.setattr(connection, "close_db", _fake_close_db)
    monkeypatch.setattr(admin_alert_service, "evaluate_alerts", _fake_evaluate)

    result = cleanup_worker.evaluate_admin_alerts_task.apply(throw=False).get()

    assert result == {"opened": 2, "updated": 1, "resolved": 0}
    assert events == ["open", "evaluate", "commit", "close"]


def test_evaluate_admin_alerts_task_failure_is_sanitized(monkeypatch):
    from app.database import connection
    from app.services import admin_alert_service
    from app.workers import cleanup_worker

    events = []

    class _Session:
        async def commit(self):
            events.append("commit")

    @asynccontextmanager
    async def _fake_session():
        yield _Session()

    async def _fake_close_db():
        events.append("close")

    async def _failing_evaluate(db):
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(connection, "get_async_db_session", _fake_session)
    monkeypatch.setattr(connection, "close_db", _fake_close_db)
    monkeypatch.setattr(admin_alert_service, "evaluate_alerts", _failing_evaluate)

    result = cleanup_worker.evaluate_admin_alerts_task.apply(throw=False).get()

    assert result == {
        "opened": 0,
        "updated": 0,
        "resolved": 0,
        "status": "failed",
        "reason": "task_failed",
        "error_type": "RuntimeError",
    }
    assert events == ["close"]
