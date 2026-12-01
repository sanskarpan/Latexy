"""Admin DLQ list/retry/resolve routes (#2319)."""

from __future__ import annotations

import fnmatch
import json
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from httpx import AsyncClient
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.api import admin_operations_routes
from app.database.models import AdminAuditLog
from app.services import admin_alert_service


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


def _entry(task_id: str, *, retry: dict | None) -> str:
    return json.dumps(
        {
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
        }
    )


async def _create_user(db: AsyncSession, *, role: str) -> str:
    user_id = str(uuid.uuid4())
    await db.execute(
        text(
            "INSERT INTO users (id, email, name, role, email_verified, "
            "subscription_plan, subscription_status, trial_used) "
            "VALUES (:id, :email, 'DLQ Operator', :role, true, 'free', 'active', false)"
        ),
        {
            "id": user_id,
            "email": f"test_dlq_{user_id.replace('-', '')}@example.com",
            "role": role,
        },
    )
    await db.commit()
    return user_id


async def _headers(db: AsyncSession, role: str = "admin") -> dict[str, str]:
    user_id = await _create_user(db, role=role)
    token = f"dlq_sess_{uuid.uuid4().hex}"
    await db.execute(
        text(
            'INSERT INTO session (id, "userId", "expiresAt", token) '
            "VALUES (:id, :uid, :exp, :tok)"
        ),
        {
            "id": str(uuid.uuid4()),
            "uid": user_id,
            "exp": datetime.now(timezone.utc) + timedelta(days=1),
            "tok": token,
        },
    )
    await db.commit()
    return {"Authorization": f"Bearer {token}"}


async def test_dlq_admin_surface_requires_an_admin(client: AsyncClient, db_session: AsyncSession):
    anonymous = await client.get("/admin/operations/dlq")
    assert anonymous.status_code == 401

    support_headers = await _headers(db_session, "support")
    supported = await client.get("/admin/operations/dlq", headers=support_headers)
    assert supported.status_code == 403
    denied = await client.post(
        "/admin/operations/dlq/app.workers.cleanup_worker.cleanup_temp_files_task/task-1/retry",
        headers=support_headers,
    )
    assert denied.status_code == 403


async def test_admin_can_list_retry_and_resolve_dead_letters(
    client: AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
):
    task_name = "app.workers.cleanup_worker.cleanup_temp_files_task"
    retry_entry = _entry("task-retry", retry={"args": [], "kwargs": {"max_age_hours": 2}})
    resolve_entry = _entry("task-resolve", retry=None)
    redis = _FakeRedis({f"latexy:dlq:{task_name}": [retry_entry, resolve_entry]})
    monkeypatch.setattr(
        admin_operations_routes, "get_sync_redis_client", lambda: redis
    )
    sent: list[tuple[str, dict | None]] = []
    monkeypatch.setattr(
        "app.core.celery_app.celery_app.send_task",
        lambda name, kwargs=None: sent.append((name, kwargs)),
    )
    admin_headers = await _headers(db_session)

    listed = await client.get("/admin/operations/dlq", headers=admin_headers)
    assert listed.status_code == 200
    body = listed.json()
    assert body["total_entries"] == 2
    assert body["total_tasks"] == 1
    assert body["tasks"][0]["retryable_entries"] == 1
    entries = {entry["task_id"]: entry for entry in body["entries"]}
    assert entries["task-retry"]["retryable"] is True
    assert entries["task-resolve"]["retryable"] is False

    retried = await client.post(
        f"/admin/operations/dlq/{task_name}/task-retry/retry",
        headers=admin_headers,
    )
    assert retried.status_code == 200
    assert retried.json()["retried"] is True
    assert sent == [(task_name, {"max_age_hours": 2})]

    resolved = await client.post(
        f"/admin/operations/dlq/{task_name}/task-resolve/resolve",
        headers=admin_headers,
    )
    assert resolved.status_code == 200
    assert resolved.json()["resolved"] is True
    assert redis.lists[f"latexy:dlq:{task_name}"] == []

    actions = (
        await db_session.execute(
            select(AdminAuditLog.action).where(
                AdminAuditLog.target_type == "dead_letter"
            ).order_by(AdminAuditLog.created_at)
        )
    ).scalars().all()
    assert "dlq.retry" in actions
    assert "dlq.resolve" in actions


async def test_unresolved_dead_letters_raise_a_durable_admin_alert(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(
        "app.core.redis.get_sync_redis_client", lambda: object()
    )
    monkeypatch.setattr(
        "app.services.dlq_service.list_entries",
        lambda _client, *, limit: {
            "total_entries": 4,
            "total_tasks": 2,
            "entries": [],
            "tasks": [
                {"task_name": "safe", "depth": 3, "retryable_entries": 2},
                {"task_name": "content", "depth": 1, "retryable_entries": 0},
            ],
        },
    )

    signals = await admin_alert_service.collect_signals(
        db_session, datetime.now(timezone.utc)
    )

    signal = next(item for item in signals if item["dedupe_key"] == "queue.dead_letters")
    assert signal["kind"] == "queue.dead_letters"
    assert signal["severity"] == "high"
    assert signal["owner"] == "Platform"
    assert signal["payload"] == {
        "count": 4,
        "tasks": 2,
        "retryable_entries": 2,
    }


async def test_dlq_retry_refuses_content_bearing_entries(
    client: AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
):
    task_name = "app.workers.cleanup_worker.cleanup_temp_files_task"
    redis = _FakeRedis(
        {f"latexy:dlq:{task_name}": [_entry("task-content", retry=None)]}
    )
    monkeypatch.setattr(
        admin_operations_routes, "get_sync_redis_client", lambda: redis
    )
    admin_headers = await _headers(db_session)

    response = await client.post(
        f"/admin/operations/dlq/{task_name}/task-content/retry",
        headers=admin_headers,
    )

    assert response.status_code == 422
    assert "resolve-only" in response.json()["detail"]
    assert redis.lists[f"latexy:dlq:{task_name}"]
