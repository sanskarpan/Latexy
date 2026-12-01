"""historyRetention is enforced per effective plan, not copy-only (#2312 RET-01)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from sqlalchemy import text

from app.services.history_retention_service import (
    history_retention_cutoff,
    purge_expired_history,
)


async def _user_id(db, headers: str) -> str:
    return await db.scalar(
        text('SELECT "userId" FROM session WHERE token = :token'),
        {"token": headers["Authorization"].removeprefix("Bearer ")},
    )


async def _optimization(db, user_id: str, resume_id: str, *, age_days: int) -> str:
    optimization_id = str(uuid4())
    await db.execute(
        text(
            "INSERT INTO optimizations "
            "(id, user_id, resume_id, job_description, original_latex, optimized_latex, "
            "provider, model, ats_score, created_at) "
            "VALUES (:id, :user_id, :resume_id, 'job', 'old', 'new', 'openai', 'gpt-4o', 80, :created_at)"
        ),
        {
            "id": optimization_id, "user_id": user_id, "resume_id": resume_id,
            "created_at": datetime.now(timezone.utc) - timedelta(days=age_days),
        },
    )
    await db.commit()
    return optimization_id


def test_plan_cutoffs_match_pricing_copy():
    now = datetime.now(timezone.utc)
    assert history_retention_cutoff("free", now=now) == now
    assert history_retention_cutoff("basic", now=now) == now - timedelta(days=30)
    assert history_retention_cutoff("pro", now=now) == now - timedelta(days=365)
    assert history_retention_cutoff("student", now=now) == now - timedelta(days=365)
    assert history_retention_cutoff("byok_annual", now=now) == now - timedelta(days=365)
    assert history_retention_cutoff("team", now=now) == now - timedelta(days=365)


def test_plan_history_purge_is_scheduled_on_the_cleanup_queue():
    """Copy-only retention regressed once; the daily purge must stay wired."""
    from app.core.celery_app import celery_app

    entry = celery_app.conf.beat_schedule["plan-history-retention"]
    assert entry["task"] == "app.workers.history_retention_worker.purge_plan_history_task"
    assert entry["options"]["queue"] == "cleanup"
    assert entry["schedule"] == 86400.0


@pytest.mark.asyncio
async def test_read_path_hides_rows_outside_the_effective_window(client, db_session, auth_headers):
    user_id = await _user_id(db_session, auth_headers)
    resume = await client.post(
        "/resumes/", headers=auth_headers, json={"title": "Retention resume", "latex_content": "source"}
    )
    assert resume.status_code == 201, resume.text
    resume_id = resume.json()["id"]
    await _optimization(db_session, user_id, resume_id, age_days=1)

    free_history = await client.get(f"/resumes/{resume_id}/optimization-history", headers=auth_headers)
    assert free_history.status_code == 200, free_history.text
    assert free_history.json() == []

    await db_session.execute(
        text("UPDATE users SET subscription_plan='pro', subscription_status='active' WHERE id=:id"),
        {"id": user_id},
    )
    await db_session.commit()
    paid_history = await client.get(f"/resumes/{resume_id}/optimization-history", headers=auth_headers)
    assert paid_history.status_code == 200, paid_history.text
    assert len(paid_history.json()) == 1


@pytest.mark.asyncio
async def test_purge_deletes_free_history_and_only_expired_paid_history(
    db_session, auth_headers, auth_headers2,
):
    free_id = await _user_id(db_session, auth_headers)
    pro_id = await _user_id(db_session, auth_headers2)
    await db_session.execute(
        text("UPDATE users SET subscription_plan='pro', subscription_status='active' WHERE id=:id"),
        {"id": pro_id},
    )
    await db_session.commit()
    free_resume = str(uuid4())
    pro_resume = str(uuid4())
    await db_session.execute(
        text(
            "INSERT INTO resumes (id, user_id, title, latex_content) "
            "VALUES (:id, :user_id, 'Retention free', 'source'), (:pro_id, :pro_user, 'Retention pro', 'source')"
        ),
        {"id": free_resume, "user_id": free_id, "pro_id": pro_resume, "pro_user": pro_id},
    )
    await db_session.commit()
    await _optimization(db_session, free_id, free_resume, age_days=2)
    await _optimization(db_session, free_id, free_resume, age_days=10)
    await _optimization(db_session, pro_id, pro_resume, age_days=100)
    await _optimization(db_session, pro_id, pro_resume, age_days=400)

    result = await purge_expired_history(
        db_session, user_limit=20, batch_limit=50, only_user_ids=[free_id, pro_id],
    )
    assert result["deleted"] == 3
    assert result["by_plan"]["free"] == 2
    assert result["by_plan"]["pro"] == 1

    free_remaining = await db_session.scalar(
        text("SELECT count(*) FROM optimizations WHERE user_id = :id"), {"id": free_id}
    )
    pro_remaining = await db_session.scalar(
        text("SELECT count(*) FROM optimizations WHERE user_id = :id"), {"id": pro_id}
    )
    assert free_remaining == 0
    assert pro_remaining == 1
    # The document source is never deleted by history retention.
    assert await db_session.scalar(
        text("SELECT count(*) FROM resumes WHERE id = :id"), {"id": free_resume}
    ) == 1


async def _set_trial_billing(db, user_id: str, *, trial_end):
    subscription_id = str(uuid4())
    await db.execute(
        text(
            "INSERT INTO subscriptions (id, user_id, provider, plan_id, status, current_period_end) "
            "VALUES (:id, :user_id, 'dodo', 'pro', 'trialing', :trial_end)"
        ),
        {"id": subscription_id, "user_id": user_id, "trial_end": trial_end},
    )
    await db.execute(
        text(
            "UPDATE users SET subscription_plan='pro', subscription_status='trialing', "
            "subscription_id=:sub_id, trial_used=true, trial_plan='pro', "
            "trial_started_at=:started, trial_ends_at=:trial_end WHERE id=:id"
        ),
        {
            "id": user_id, "sub_id": subscription_id,
            "started": datetime.now(timezone.utc) - timedelta(days=2),
            "trial_end": trial_end,
        },
    )
    await db.commit()


async def _resume_id(client, headers) -> str:
    response = await client.post(
        "/resumes/", headers=headers,
        json={"title": "Trial retention resume", "latex_content": "source"},
    )
    assert response.status_code == 201, response.text
    return response.json()["id"]


@pytest.mark.asyncio
async def test_expired_trial_is_purged_at_free_retention(client, db_session, auth_headers):
    user_id = await _user_id(db_session, auth_headers)
    resume_id = await _resume_id(client, auth_headers)
    await _set_trial_billing(
        db_session, user_id, trial_end=datetime.now(timezone.utc) - timedelta(days=1),
    )
    await _optimization(db_session, user_id, resume_id, age_days=2)

    result = await purge_expired_history(
        db_session, user_limit=20, batch_limit=50, only_user_ids=[user_id],
    )
    assert result["deleted"] == 1
    assert result["by_plan"]["free"] == 1
    assert await db_session.scalar(
        text("SELECT count(*) FROM optimizations WHERE user_id = :id"), {"id": user_id}
    ) == 0


@pytest.mark.asyncio
async def test_active_trial_retains_the_paid_history_window(client, db_session, auth_headers):
    user_id = await _user_id(db_session, auth_headers)
    resume_id = await _resume_id(client, auth_headers)
    await _set_trial_billing(
        db_session, user_id, trial_end=datetime.now(timezone.utc) + timedelta(days=5),
    )
    await _optimization(db_session, user_id, resume_id, age_days=100)

    result = await purge_expired_history(
        db_session, user_limit=20, batch_limit=50, only_user_ids=[user_id],
    )
    assert result["deleted"] == 0
    assert await db_session.scalar(
        text("SELECT count(*) FROM optimizations WHERE user_id = :id"), {"id": user_id}
    ) == 1
