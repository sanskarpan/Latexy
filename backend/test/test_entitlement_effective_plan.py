"""Effective-plan display, trial and dunning must match enforcement (#2311/#2312)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from sqlalchemy import text

from app.core.config import get_plan_quota


async def _user_id(db, headers: str) -> str:
    return await db.scalar(
        text('SELECT "userId" FROM session WHERE token = :token'),
        {"token": headers["Authorization"].removeprefix("Bearer ")},
    )


async def _set_billing(db, user_id: str, *, plan: str, status: str, period_end, trial_end=None):
    subscription_id = str(uuid4())
    await db.execute(
        text(
            "INSERT INTO subscriptions (id, user_id, provider, plan_id, status, current_period_end) "
            "VALUES (:id, :user_id, 'dodo', :plan, :status, :period_end)"
        ),
        {"id": subscription_id, "user_id": user_id, "plan": plan, "status": status, "period_end": period_end},
    )
    await db.execute(
        text(
            "UPDATE users SET subscription_plan = :plan, subscription_status = :status, "
            "subscription_id = :sub_id, trial_used = true, trial_plan = :plan, "
            "trial_started_at = :started, trial_ends_at = :trial_end WHERE id = :user_id"
        ),
        {
            "plan": plan, "status": status, "sub_id": subscription_id, "user_id": user_id,
            "started": datetime.now(timezone.utc) - timedelta(days=2),
            "trial_end": trial_end,
        },
    )
    await db.commit()
    return subscription_id


async def _quota_limit(client, headers) -> int | None:
    response = await client.get("/config/entitlements", headers=headers)
    assert response.status_code == 200, response.text
    return response.json()["quotas"]["dimensions"]["compilations"]["limit"]


@pytest.mark.asyncio
async def test_active_trial_displays_paid_plan_and_paid_quota(client, db_session, auth_headers):
    user_id = await _user_id(db_session, auth_headers)
    future = datetime.now(timezone.utc) + timedelta(days=5)
    await _set_billing(db_session, user_id, plan="pro", status="trialing", period_end=future, trial_end=future)

    current = await client.get("/subscription/current", headers=auth_headers)
    assert current.status_code == 200, current.text
    body = current.json()
    assert body["planId"] == "pro"
    assert body["status"] == "trialing"
    assert body["trial"]["active"] is True
    assert body["trial"]["conversionPrompt"]["visible"] is True
    assert body["trial"]["endsAt"] is not None
    assert body["planName"] != "Free"
    assert await _quota_limit(client, auth_headers) == get_plan_quota("pro", "compilations")


@pytest.mark.asyncio
async def test_expired_trial_displays_free_and_quota_prompt(client, db_session, auth_headers):
    user_id = await _user_id(db_session, auth_headers)
    past = datetime.now(timezone.utc) - timedelta(days=1)
    await _set_billing(db_session, user_id, plan="pro", status="trialing", period_end=past, trial_end=past)

    current = await client.get("/subscription/current", headers=auth_headers)
    assert current.status_code == 200, current.text
    body = current.json()
    assert body["planId"] == "free"
    assert body["storedPlanId"] == "pro"
    assert body["status"] == "trialing"
    assert body["trial"]["active"] is False
    assert body["trial"]["conversionPrompt"]["visible"] is True
    assert body["trial"]["conversionPrompt"]["reason"] == "trial_expired"
    assert await _quota_limit(client, auth_headers) == get_plan_quota("free", "compilations")


@pytest.mark.asyncio
async def test_past_due_display_tracks_paid_grace_then_free(client, db_session, auth_headers):
    user_id = await _user_id(db_session, auth_headers)
    future = datetime.now(timezone.utc) + timedelta(days=2)
    subscription_id = await _set_billing(
        db_session, user_id, plan="pro", status="past_due", period_end=future
    )

    current = await client.get("/subscription/current", headers=auth_headers)
    assert current.status_code == 200, current.text
    body = current.json()
    assert body["planId"] == "pro"
    assert body["status"] == "past_due"
    assert body["dunning"]["visible"] is True
    assert body["dunning"]["inGrace"] is True
    assert await _quota_limit(client, auth_headers) == get_plan_quota("pro", "compilations")

    await db_session.execute(
        text("UPDATE subscriptions SET current_period_end = :past WHERE id = :id"),
        {"past": datetime.now(timezone.utc) - timedelta(seconds=1), "id": subscription_id},
    )
    await db_session.commit()
    current = await client.get("/subscription/current", headers=auth_headers)
    body = current.json()
    assert body["planId"] == "free"
    assert body["status"] == "past_due"
    assert body["dunning"]["visible"] is True
    assert await _quota_limit(client, auth_headers) == get_plan_quota("free", "compilations")


@pytest.mark.asyncio
async def test_cancelled_subscription_never_displays_paid_plan(client, db_session, auth_headers):
    user_id = await _user_id(db_session, auth_headers)
    await _set_billing(
        db_session, user_id, plan="pro", status="cancelled",
        period_end=datetime.now(timezone.utc) + timedelta(days=30),
    )
    current = await client.get("/subscription/current", headers=auth_headers)
    assert current.status_code == 200, current.text
    body = current.json()
    assert body["planId"] == "free"
    assert body["effectivePlanId"] == "free"
    assert body["storedPlanId"] == "pro"
    assert body["dunning"]["visible"] is True
    assert await _quota_limit(client, auth_headers) == get_plan_quota("free", "compilations")
