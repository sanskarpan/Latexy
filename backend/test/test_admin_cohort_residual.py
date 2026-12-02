"""Residual #2304 coverage: every growth/funnel/export denominator shares the cohort."""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from unittest.mock import AsyncMock

import pytest
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

import app.services.admin_growth_service as admin_growth_module
from app.services import admin_export_service
from app.services.admin_growth_service import admin_growth_service
from app.services.signup_funnel_service import signup_funnel_service

PREFIX = "residualcohort"


def _email() -> str:
    return f"{PREFIX}_{uuid.uuid4().hex}@customer-domain.com"


async def _user(
    db: AsyncSession,
    *,
    is_test_account: bool,
    plan: str,
) -> str:
    user_id = str(uuid.uuid4())
    await db.execute(
        text(
            "INSERT INTO users (id, email, name, role, email_verified, "
            "subscription_plan, subscription_status, trial_used, created_at, is_test_account) "
            "VALUES (:id, :email, 'Residual Cohort User', 'user', true, :plan, 'active', "
            "false, :created, :is_test)"
        ),
        {
            "id": user_id,
            "email": _email(),
            "plan": plan,
            "created": datetime.now(timezone.utc),
            "is_test": is_test_account,
        },
    )
    await db.commit()
    return user_id


async def _event(
    db: AsyncSession,
    *,
    user_id: str,
    is_test_event: bool,
) -> None:
    await db.execute(
        text(
            "INSERT INTO usage_analytics "
            "(id, user_id, action, event_metadata, is_test_event, created_at) "
            "VALUES (:id, :uid, 'feature_usage', '{}', :is_test, :created)"
        ),
        {
            "id": str(uuid.uuid4()),
            "uid": user_id,
            "is_test": is_test_event,
            "created": datetime.now(timezone.utc),
        },
    )
    await db.commit()


async def _subscription(db: AsyncSession, *, user_id: str, plan: str) -> None:
    now = datetime.now(timezone.utc)
    await db.execute(
        text(
            "INSERT INTO subscriptions "
            "(id, user_id, provider, provider_subscription_id, plan_id, status, "
            "current_period_start, current_period_end, quoted_amount, created_at) "
            "VALUES (:id, :uid, 'dodo', :provider_sub, :plan, 'active', "
            ":start, :end, 59900, :created)"
        ),
        {
            "id": str(uuid.uuid4()),
            "uid": user_id,
            "provider_sub": f"sub_{uuid.uuid4().hex[:12]}",
            "plan": plan,
            "start": now,
            "end": now.replace(year=now.year + 1),
            "created": now,
        },
    )
    await db.commit()


async def _cleanup(db: AsyncSession, user_ids: list[str]) -> None:
    if not user_ids:
        return
    ids = {"ids": user_ids}
    await db.execute(
        text(
            "DELETE FROM payments WHERE user_id = ANY(CAST(:ids AS uuid[]))"
        ),
        ids,
    )
    for table in ("subscriptions", "usage_analytics", "compilations"):
        await db.execute(
            text(f"DELETE FROM {table} WHERE user_id = ANY(CAST(:ids AS uuid[]))"),
            ids,
        )
    await db.execute(
        text("DELETE FROM users WHERE id = ANY(CAST(:ids AS uuid[]))"),
        ids,
    )
    await db.commit()


async def _admin_headers(db: AsyncSession) -> tuple[dict[str, str], str]:
    user_id = await _user(
        db, is_test_account=False, plan=f"residual_admin_{uuid.uuid4().hex[:8]}"
    )
    await db.execute(
        text("UPDATE users SET role = 'admin' WHERE id = :id"),
        {"id": user_id},
    )
    token = f"residual_sess_{uuid.uuid4().hex}"
    await db.execute(
        text(
            'INSERT INTO session (id, "userId", "expiresAt", token) '
            "VALUES (:id, :uid, :exp, :tok)"
        ),
        {
            "id": str(uuid.uuid4()),
            "uid": user_id,
            "exp": datetime.now(timezone.utc).replace(year=datetime.now(timezone.utc).year + 1),
            "tok": token,
        },
    )
    await db.commit()
    return {"Authorization": f"Bearer {token}"}, user_id


@pytest.mark.asyncio
async def test_growth_timeseries_and_signup_funnel_exclude_the_internal_cohort(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(admin_growth_module, "_cache_get", AsyncMock(return_value=None))
    monkeypatch.setattr(admin_growth_module, "_cache_set", AsyncMock())
    plan = f"residual_plan_{uuid.uuid4().hex[:8]}"
    baseline_growth = await admin_growth_service.timeseries(
        db_session, days=1, metric="events"
    )
    baseline_signup = await signup_funnel_service.signup_funnel(db_session, days=1)
    user_ids: list[str] = []
    try:
        real_user = await _user(
            db_session, is_test_account=False, plan=plan
        )
        test_user = await _user(
            db_session, is_test_account=True, plan=plan
        )
        user_ids.extend([real_user, test_user])
        await _event(db_session, user_id=real_user, is_test_event=False)
        await _event(db_session, user_id=test_user, is_test_event=True)

        default_growth = await admin_growth_service.timeseries(
            db_session, days=1, metric="events"
        )
        included_growth = await admin_growth_service.timeseries(
            db_session, days=1, metric="events", include_internal=True
        )
        assert default_growth["total"] - baseline_growth["total"] == 1
        assert included_growth["total"] - baseline_growth["total"] == 2
        assert default_growth["cohort"]["include_test_accounts"] is False
        assert included_growth["cohort"]["include_test_accounts"] is True
        assert included_growth["cohort"]["excluded_test_accounts"] >= 1

        default_signup = await signup_funnel_service.signup_funnel(db_session, days=1)
        included_signup = await signup_funnel_service.signup_funnel(
            db_session, days=1, include_internal=True
        )
        assert default_signup["completed"] - baseline_signup["completed"] == 1
        assert included_signup["completed"] - baseline_signup["completed"] == 2
        assert default_signup["cohort"]["include_test_accounts"] is False
        assert included_signup["cohort"]["include_test_accounts"] is True
    finally:
        await _cleanup(db_session, user_ids)


@pytest.mark.asyncio
async def test_export_billing_and_users_share_the_cohort_predicate(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(admin_export_service, "MIN_GROUP_USERS", 1)
    plan = f"residual_export_{uuid.uuid4().hex[:8]}"
    user_ids: list[str] = []
    try:
        real_user = await _user(db_session, is_test_account=False, plan=plan)
        test_user = await _user(db_session, is_test_account=True, plan=plan)
        user_ids.extend([real_user, test_user])
        await _subscription(db_session, user_id=real_user, plan=plan)
        await _subscription(db_session, user_id=test_user, plan=plan)

        default_users = await admin_export_service.prepare_report(
            db_session,
            admin_export_service.normalize_spec(report="users", days=1),
        )
        included_users = await admin_export_service.prepare_report(
            db_session,
            admin_export_service.normalize_spec(
                report="users", days=1, include_internal=True
            ),
        )
        default_user_row = next(row for row in default_users.rows if row[1] == plan)
        included_user_row = next(row for row in included_users.rows if row[1] == plan)
        assert default_user_row[3] == 1
        assert included_user_row[3] == 2
        assert default_users.cohort["include_test_accounts"] is False
        assert included_users.cohort["include_test_accounts"] is True

        default_billing = await admin_export_service.prepare_report(
            db_session,
            admin_export_service.normalize_spec(report="billing", days=1),
        )
        included_billing = await admin_export_service.prepare_report(
            db_session,
            admin_export_service.normalize_spec(
                report="billing", days=1, include_internal=True
            ),
        )
        default_billing_row = next(
            row
            for row in default_billing.rows
            if row[0] == "subscriptions" and row[1] == plan
        )
        included_billing_row = next(
            row
            for row in included_billing.rows
            if row[0] == "subscriptions" and row[1] == plan
        )
        assert default_billing_row[6] == 1
        assert included_billing_row[6] == 2
        assert default_billing.cohort["include_test_accounts"] is False
        assert included_billing.cohort["include_test_accounts"] is True
    finally:
        await _cleanup(db_session, user_ids)


@pytest.mark.asyncio
async def test_admin_growth_and_export_routes_expose_the_toggle(
    client: AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(admin_growth_module, "_cache_get", AsyncMock(return_value=None))
    monkeypatch.setattr(admin_growth_module, "_cache_set", AsyncMock())
    headers, admin_id = await _admin_headers(db_session)
    plan = f"residual_route_{uuid.uuid4().hex[:8]}"
    user_ids: list[str] = [admin_id]
    try:
        real_user = await _user(db_session, is_test_account=False, plan=plan)
        test_user = await _user(db_session, is_test_account=True, plan=plan)
        user_ids.extend([real_user, test_user])
        await _event(db_session, user_id=real_user, is_test_event=False)
        await _event(db_session, user_id=test_user, is_test_event=True)

        default = await client.get(
            "/admin/analytics/timeseries?days=1&metric=events", headers=headers
        )
        included = await client.get(
            "/admin/analytics/timeseries?days=1&metric=events&include_internal=true",
            headers=headers,
        )

        assert default.status_code == 200, default.text
        assert included.status_code == 200, included.text
        assert included.json()["total"] - default.json()["total"] == 1
        assert default.json()["cohort"]["include_test_accounts"] is False
        assert included.json()["cohort"]["include_test_accounts"] is True
        assert included.json()["cohort"]["excluded_test_accounts"] >= 1

        export = await client.post(
            "/admin/exports",
            headers=headers,
            json={
                "report": "users",
                "format": "csv",
                "days": 1,
                "include_internal": True,
            },
        )
        assert export.status_code == 200, export.text
        metadata = export.json()["metadata"]
        assert metadata["include_test_accounts"] is True
        assert metadata["cohort"]["include_test_accounts"] is True
    finally:
        await _cleanup(db_session, user_ids)
