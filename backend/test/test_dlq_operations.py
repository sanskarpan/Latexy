"""DLQ list/retry/resolve contract (#2319)."""

from __future__ import annotations

import fnmatch
import json

import pytest

from app.services import dlq_service


class _FakeRedis:
    def __init__(self, lists: dict[str, list[str]]):
        self.lists = {key: list(values) for key, values in lists.items()}

    def scan_iter(self, match: str = "*", count: int = 100):
        for key in list(self.lists):
            if fnmatch.fnmatch(key, match):
                yield key

    def keys(self, pattern: str):
        return [key for key in self.lists if fnmatch.fnmatch(key, pattern)]

    def llen(self, key: str) -> int:
        return len(self.lists.get(key, []))

    def lrange(self, key: str, start: int, end: int):
        values = self.lists.get(key, [])
        if end == -1:
            return values[start:]
        return values[start:end + 1]

    def lrem(self, key: str, count: int, value: str) -> int:
        values = self.lists.get(key, [])
        removed = 0
        remaining = []
        for item in values:
            if item == value and removed < count:
                removed += 1
                continue
            remaining.append(item)
        self.lists[key] = remaining
        return removed


def _entry(task_id: str, *, retry: dict | None, **extra) -> str:
    payload = {
        "task_id": task_id,
        "task_name": "app.workers.cleanup_worker.cleanup_temp_files_task",
        "job_id": None,
        "retries": 2,
        "max_retries": 2,
        "exception_type": "RuntimeError",
        "error": "Task failed after exhausting retries. Please try again.",
        "args": "<sequence: 0 items>",
        "kwargs": "<mapping: 1 fields; known fields: >",
        "retry": retry,
        "timestamp": 1000,
        **extra,
    }
    return json.dumps(payload)


def test_dlq_list_exposes_only_sanitized_entries_and_retryability():
    redis = _FakeRedis(
        {
            "latexy:dlq:app.workers.cleanup_worker.cleanup_temp_files_task": [
                _entry("task-safe", retry={"args": [], "kwargs": {"max_age_hours": 2}}),
                _entry(
                    "task-content",
                    retry=None,
                    error="private-resume-content must not leak",
                ),
            ]
        }
    )

    result = dlq_service.list_entries(redis, limit=50)

    assert result["total_tasks"] == 1
    assert result["total_entries"] == 2
    assert result["tasks"][0]["retryable_entries"] == 1
    safe = next(entry for entry in result["entries"] if entry["task_id"] == "task-safe")
    content = next(entry for entry in result["entries"] if entry["task_id"] == "task-content")
    assert safe["retryable"] is True
    assert safe["retry_kwargs"] == {"max_age_hours": 2}
    assert content["retryable"] is False
    # The stored diagnostic message is bounded structural text; user content in
    # the raw entry must never be copied into the API payload.
    assert "private-resume-content" not in json.dumps(result)


def test_dlq_retry_dispatches_allowlisted_task_and_removes_entry(monkeypatch):
    raw = _entry("task-safe", retry={"args": [], "kwargs": {"max_age_hours": 2}})
    redis = _FakeRedis(
        {"latexy:dlq:app.workers.cleanup_worker.cleanup_temp_files_task": [raw]}
    )
    sent = []
    monkeypatch.setattr(
        "app.core.celery_app.celery_app.send_task",
        lambda task_name, kwargs=None: sent.append((task_name, kwargs)),
    )

    result = dlq_service.retry_entry(
        redis,
        task_name="app.workers.cleanup_worker.cleanup_temp_files_task",
        task_id="task-safe",
    )

    assert result["retried"] is True
    assert result["resolved"] is True
    assert sent == [
        (
            "app.workers.cleanup_worker.cleanup_temp_files_task",
            {"max_age_hours": 2},
        )
    ]
    assert redis.lists["latexy:dlq:app.workers.cleanup_worker.cleanup_temp_files_task"] == []


def test_dlq_retry_refuses_entries_without_safe_replay_payload():
    redis = _FakeRedis(
        {
            "latexy:dlq:app.workers.cleanup_worker.cleanup_temp_files_task": [
                _entry("task-content", retry=None)
            ]
        }
    )

    with pytest.raises(dlq_service.DlqError) as exc:
        dlq_service.retry_entry(
            redis,
            task_name="app.workers.cleanup_worker.cleanup_temp_files_task",
            task_id="task-content",
        )

    assert exc.value.status_code == 422
    assert "resolve-only" in str(exc.value)


def test_dlq_resolve_removes_exactly_one_entry():
    raw = _entry("task-safe", retry=None)
    redis = _FakeRedis(
        {"latexy:dlq:app.workers.cleanup_worker.cleanup_temp_files_task": [raw, raw]}
    )

    result = dlq_service.resolve_entry(
        redis,
        task_name="app.workers.cleanup_worker.cleanup_temp_files_task",
        task_id="task-safe",
    )

    assert result["resolved"] is True
    remaining = redis.lists["latexy:dlq:app.workers.cleanup_worker.cleanup_temp_files_task"]
    assert len(remaining) == 1
