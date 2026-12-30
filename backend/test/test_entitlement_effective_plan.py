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


async def _set_billing(
    db, user_id: str, *, plan: str, status: str, period_end, trial_end=None,
    user_status: str | None = None,
):
    """Link a provider subscription and optionally leave stale user-row fields.

    ``user_status`` models the real webhook race where the Subscription row is
    newer than the denormalized ``users.subscription_status`` column.
    """
    subscription_id = str(uuid4())
    await db.execute(
        text(
            "INSERT INTO subscriptions (id, user_id, provider, plan_id, status, current_period_end) "
            "VALUES (:id, :user_id, 'dodo', :plan, :provider_status, :period_end)"
        ),
        {
            "id": subscription_id, "user_id": user_id, "plan": plan,
            "provider_status": status, "period_end": period_end,
        },
    )
    await db.execute(
        text(
            "UPDATE users SET subscription_plan = :plan, subscription_status = :user_status, "
            "subscription_id = :sub_id, trial_used = true, trial_plan = :plan, "
            "trial_started_at = :started, trial_ends_at = :trial_end WHERE id = :user_id"
        ),
        {
            "plan": plan, "user_status": user_status or status, "sub_id": subscription_id,
            "user_id": user_id,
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


@pytest.mark.asyncio
async def test_linked_trial_is_paid_even_when_the_user_row_is_stale(
    client, db_session, auth_headers,
):
    """The linked provider row, not a lagging user field, owns trial state."""
    user_id = await _user_id(db_session, auth_headers)
    future = datetime.now(timezone.utc) + timedelta(days=5)
    await _set_billing(
        db_session, user_id, plan="pro", status="trialing", period_end=future,
        trial_end=future, user_status="active",
    )

    current = await client.get("/subscription/current", headers=auth_headers)
    assert current.status_code == 200, current.text
    body = current.json()
    assert body["planId"] == "pro"
    assert body["effectivePlanId"] == "pro"
    assert body["storedPlanId"] == "pro"
    assert body["status"] == "trialing"
    assert body["trial"]["active"] is True
    assert body["trial"]["used"] is True
    assert body["trial"]["eligible"] is False
    assert body["trial"]["planId"] == "pro"
    assert body["trial"]["startedAt"] is not None
    assert body["trial"]["endsAt"] is not None
    assert body["trial"]["conversionPrompt"]["visible"] is True
    assert await _quota_limit(client, auth_headers) == get_plan_quota("pro", "compilations")

    entitlements = await client.get("/config/entitlements", headers=auth_headers)
    assert entitlements.status_code == 200, entitlements.text
    assert entitlements.json()["plan_sku"] == "pro"
    assert entitlements.json()["quotas"]["dimensions"]["compilations"]["limit"] == (
        get_plan_quota("pro", "compilations")
    )


@pytest.mark.asyncio
async def test_trial_without_an_end_date_fails_closed_and_prompts_conversion(
    client, db_session, auth_headers,
):
    """A trialing status with no verifiable term cannot grant a paid plan."""
    user_id = await _user_id(db_session, auth_headers)
    await _set_billing(
        db_session, user_id, plan="pro", status="trialing", period_end=None,
        trial_end=None,
    )

    current = await client.get("/subscription/current", headers=auth_headers)
    assert current.status_code == 200, current.text
    body = current.json()
    assert body["planId"] == "free"
    assert body["storedPlanId"] == "pro"
    assert body["status"] == "trialing"
    assert body["trial"]["active"] is False
    assert body["trial"]["endsAt"] is None
    assert body["trial"]["conversionPrompt"]["visible"] is True
    assert body["trial"]["conversionPrompt"]["reason"] == "trial_expired"
    assert await _quota_limit(client, auth_headers) == get_plan_quota("free", "compilations")


@pytest.mark.asyncio
async def test_converted_paid_account_keeps_historical_trial_dates_but_no_prompt(
    client, db_session, auth_headers,
):
    """A paid conversion must not keep prompting the user to leave their trial."""
    user_id = await _user_id(db_session, auth_headers)
    past = datetime.now(timezone.utc) - timedelta(days=3)
    future = datetime.now(timezone.utc) + timedelta(days=30)
    await _set_billing(
        db_session, user_id, plan="pro", status="active", period_end=future,
        trial_end=past,
    )

    current = await client.get("/subscription/current", headers=auth_headers)
    assert current.status_code == 200, current.text
    body = current.json()
    assert body["planId"] == "pro"
    assert body["status"] == "active"
    assert body["trial"]["active"] is False
    assert body["trial"]["endsAt"] is not None
    assert body["trial"]["conversionPrompt"]["visible"] is False
    assert body["trial"]["conversionPrompt"]["reason"] is None
    assert body["dunning"]["visible"] is False
    assert await _quota_limit(client, auth_headers) == get_plan_quota("pro", "compilations")


@pytest.mark.parametrize("plan", ["basic", "student", "team", "byok"])
@pytest.mark.asyncio
async def test_cancelled_display_and_quota_are_free_for_every_paid_family(
    client, db_session, auth_headers, plan,
):
    """A stale active user row cannot display a cancelled paid SKU as current."""
    user_id = await _user_id(db_session, auth_headers)
    future = datetime.now(timezone.utc) + timedelta(days=20)
    await _set_billing(
        db_session, user_id, plan=plan, status="cancelled", period_end=future,
        user_status="active",
    )

    current = await client.get("/subscription/current", headers=auth_headers)
    assert current.status_code == 200, current.text
    body = current.json()
    assert body["planId"] == "free"
    assert body["effectivePlanId"] == "free"
    assert body["storedPlanId"] == plan
    assert body["status"] == "cancelled"
    assert body["dunning"]["visible"] is True
    assert await _quota_limit(client, auth_headers) == get_plan_quota("free", "compilations")


@pytest.mark.asyncio
async def test_scheduled_cancellation_after_the_paid_term_reports_access_ended(
    client, db_session, auth_headers,
):
    user_id = await _user_id(db_session, auth_headers)
    past = datetime.now(timezone.utc) - timedelta(seconds=1)
    await _set_billing(
        db_session, user_id, plan="pro", status="cancel_scheduled", period_end=past,
        user_status="active",
    )

    current = await client.get("/subscription/current", headers=auth_headers)
    assert current.status_code == 200, current.text
    body = current.json()
    assert body["planId"] == "free"
    assert body["status"] == "cancel_scheduled"
    assert body["dunning"]["visible"] is True
    assert body["dunning"]["inGrace"] is False
    assert "has ended" in body["dunning"]["message"]
    assert "scheduled to end" not in body["dunning"]["message"]


@pytest.mark.asyncio
async def test_active_weekly_pass_grants_pro_until_verified_period_end(
    client, db_session, auth_headers,
):
    user_id = await _user_id(db_session, auth_headers)
    period_end = datetime.now(timezone.utc) + timedelta(days=7)
    await _set_billing(
        db_session, user_id, plan="weekly", status="active", period_end=period_end,
    )

    current = await client.get("/subscription/current", headers=auth_headers)
    assert current.status_code == 200, current.text
    body = current.json()
    assert body["planId"] == "weekly"
    assert body["effectivePlanId"] == "weekly"
    assert body["storedPlanId"] == "weekly"
    assert body["subscriptionId"] is None
    assert body["currentPeriodEnd"] is not None
    assert body["dunning"]["visible"] is False
    assert await _quota_limit(client, auth_headers) == get_plan_quota("pro", "compilations")


@pytest.mark.asyncio
async def test_expired_weekly_pass_fails_closed_to_free_with_reason(
    client, db_session, auth_headers,
):
    user_id = await _user_id(db_session, auth_headers)
    past = datetime.now(timezone.utc) - timedelta(seconds=1)
    await _set_billing(
        db_session, user_id, plan="weekly", status="active", period_end=past,
    )

    current = await client.get("/subscription/current", headers=auth_headers)
    assert current.status_code == 200, current.text
    body = current.json()
    assert body["planId"] == "free"
    assert body["effectivePlanId"] == "free"
    assert body["storedPlanId"] == "weekly"
    assert body["dunning"]["visible"] is True
    assert body["dunning"]["reason"] == "fixed_term_expired"
    assert await _quota_limit(client, auth_headers) == get_plan_quota("free", "compilations")


@pytest.mark.asyncio
async def test_weekly_pass_missing_period_fails_closed_to_free_with_reason(
    client, db_session, auth_headers,
):
    user_id = await _user_id(db_session, auth_headers)
    await _set_billing(
        db_session, user_id, plan="weekly", status="active", period_end=None,
    )

    current = await client.get("/subscription/current", headers=auth_headers)
    assert current.status_code == 200, current.text
    body = current.json()
    assert body["planId"] == "free"
    assert body["effectivePlanId"] == "free"
    assert body["storedPlanId"] == "weekly"
    assert body["dunning"]["visible"] is True
    assert body["dunning"]["reason"] == "fixed_term_period_missing"
    assert await _quota_limit(client, auth_headers) == get_plan_quota("free", "compilations")


@pytest.mark.asyncio
async def test_unverified_weekly_plan_without_linked_period_fails_closed(
    client, db_session, auth_headers,
):
    user_id = await _user_id(db_session, auth_headers)
    await db_session.execute(
        text(
            "UPDATE users SET subscription_plan = 'weekly', subscription_status = 'active', "
            "subscription_id = NULL, trial_used = true WHERE id = :user_id"
        ),
        {"user_id": user_id},
    )
    await db_session.commit()

    current = await client.get("/subscription/current", headers=auth_headers)
    assert current.status_code == 200, current.text
    body = current.json()
    assert body["planId"] == "free"
    assert body["effectivePlanId"] == "free"
    assert body["storedPlanId"] == "weekly"
    assert body["dunning"]["visible"] is True
    assert body["dunning"]["reason"] == "fixed_term_unverified"
    assert await _quota_limit(client, auth_headers) == get_plan_quota("free", "compilations")


@pytest.mark.asyncio
async def test_team_seat_lapse_display_matches_team_then_free_metering(
    client, db_session, auth_headers,
):
    """A member sees Team only while the owner's paid team term is active."""
    member_id = await _user_id(db_session, auth_headers)
    owner_id = str(uuid4())
    subscription_id = str(uuid4())
    seat_id = str(uuid4())
    future = datetime.now(timezone.utc) + timedelta(days=20)
    member_email = f"test_team_member_{member_id.replace('-', '')}@example.com"
    owner_email = f"test_team_owner_{owner_id.replace('-', '')}@example.com"
    await db_session.execute(
        text(
            "INSERT INTO users (id, email, name, email_verified, subscription_plan, "
            "subscription_status, subscription_id, trial_used) "
            "VALUES (:id, :email, 'Test Team Owner', true, 'team', 'active', :sub_id, false)"
        ),
        {"id": owner_id, "email": owner_email, "sub_id": subscription_id},
    )
    await db_session.execute(
        text(
            "INSERT INTO subscriptions (id, user_id, provider, plan_id, status, current_period_end) "
            "VALUES (:id, :owner_id, 'dodo', 'team', 'active', :period_end)"
        ),
        {"id": subscription_id, "owner_id": owner_id, "period_end": future},
    )
    await db_session.execute(
        text(
            "INSERT INTO team_seats (id, owner_user_id, member_email, member_user_id, status) "
            "VALUES (:id, :owner_id, :email, :member_id, 'active')"
        ),
        {"id": seat_id, "owner_id": owner_id, "email": member_email, "member_id": member_id},
    )
    await db_session.execute(
        text(
            "UPDATE users SET subscription_plan='team_member', subscription_status='active' "
            "WHERE id=:id"
        ),
        {"id": member_id},
    )
    await db_session.commit()

    active = await client.get("/subscription/current", headers=auth_headers)
    assert active.status_code == 200, active.text
    active_body = active.json()
    assert active_body["planId"] == "team"
    assert active_body["storedPlanId"] == "team_member"
    assert active_body["planName"] != "Team Member"
    assert await _quota_limit(client, auth_headers) == get_plan_quota("team", "compilations")

    await db_session.execute(
        text("UPDATE subscriptions SET status='cancelled' WHERE id=:id"),
        {"id": subscription_id},
    )
    await db_session.commit()

    lapsed = await client.get("/subscription/current", headers=auth_headers)
    assert lapsed.status_code == 200, lapsed.text
    lapsed_body = lapsed.json()
    assert lapsed_body["planId"] == "free"
    assert lapsed_body["effectivePlanId"] == "free"
    assert lapsed_body["storedPlanId"] == "team_member"
    assert lapsed_body["status"] == "team_seat_inactive"
    assert lapsed_body["dunning"]["visible"] is True
    assert await _quota_limit(client, auth_headers) == get_plan_quota("free", "compilations")
