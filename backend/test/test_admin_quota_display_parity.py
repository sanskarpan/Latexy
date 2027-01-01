"""Admin/support quota display must match enforcement authority.

Admin and support accounts are metered as Free by enforcement
(``_resolve_user_plan`` calls ``resolve_effective_plan_state(user_id, None)``)
regardless of any stored paid plan. Admin user 360, feature override, quota
reset and view-as snapshots must display those same Free limits while keeping
stored-plan and response fields unchanged for regular paid users.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.job_routes import _resolve_user_plan
from app.core.config import QUOTA_DIMENSIONS, get_plan_quota, get_plan_quota_window
from app.database import models
from app.services import admin_view_as_service
from app.services.entitlement_service import entitlement_service

ROLE_CASES = [
    ("admin", "free"),
    ("support", "free"),
    ("user", "pro"),
]


async def _create_user(
    db: AsyncSession,
    *,
    role: str = "user",
    plan: str = "free",
    status: str = "active",
) -> str:
    user_id = str(uuid.uuid4())
    await db.execute(
        text(
            "INSERT INTO users (id, email, name, role, email_verified, "
            "subscription_plan, subscription_status, trial_used) "
            "VALUES (:id, :email, 'Quota Parity User', :role, true, :plan, :status, false)"
        ),
        {
            "id": user_id,
            "email": f"test_quota_parity_{user_id.replace('-', '')}@example.com",
            "role": role,
            "plan": plan,
            "status": status,
        },
    )
    await db.commit()
    return user_id


async def _session_headers(db: AsyncSession, user_id: str) -> dict[str, str]:
    token = f"test_sess_{uuid.uuid4().hex}"
    await db.execute(
        text('INSERT INTO session (id, "userId", "expiresAt", token) VALUES (:id, :uid, :exp, :tok)'),
        {
            "id": str(uuid.uuid4()),
            "uid": user_id,
            "exp": datetime.now(timezone.utc) + timedelta(days=1),
            "tok": token,
        },
    )
    await db.commit()
    return {"Authorization": f"Bearer {token}"}


async def _admin_headers(db: AsyncSession) -> dict[str, str]:
    admin_id = await _create_user(db, role="admin", plan="free")
    return await _session_headers(db, admin_id)


def _assert_quota_limits(quota: dict, plan: str) -> None:
    assert quota["policy_available"] is True
    for dimension in QUOTA_DIMENSIONS:
        cell = quota["dimensions"][dimension]
        assert cell["limit"] == get_plan_quota(plan, dimension)
        assert cell["window"] == get_plan_quota_window(plan, dimension)


async def _assert_enforcement_plan(db: AsyncSession, target_id: str, expected_plan: str) -> None:
    assert await _resolve_user_plan(db, target_id) == expected_plan
    state = await entitlement_service.resolve_effective_plan_state(target_id, None)
    assert state.effective_plan == expected_plan


@pytest.mark.parametrize(("role", "expected_plan"), ROLE_CASES)
async def test_user_360_quota_matches_enforcement_authority(
    role: str,
    expected_plan: str,
    client: AsyncClient,
    db_session: AsyncSession,
):
    headers = await _admin_headers(db_session)
    target_id = await _create_user(db_session, role=role, plan="pro")
    await _assert_enforcement_plan(db_session, target_id, expected_plan)

    response = await client.get(f"/admin/users/{target_id}/360", headers=headers)
    assert response.status_code == 200, response.text
    body = response.json()

    assert body["user"]["role"] == role
    assert body["user"]["subscription_plan"] == "pro"
    assert {"entitlements", "quota", "trial", "billing", "timeline", "support"} <= set(body)
    assert "available_features" in body["entitlements"]
    _assert_quota_limits(body["quota"], expected_plan)


@pytest.mark.parametrize(("role", "expected_plan"), ROLE_CASES)
async def test_feature_override_quota_matches_enforcement_authority(
    role: str,
    expected_plan: str,
    client: AsyncClient,
    db_session: AsyncSession,
):
    headers = await _admin_headers(db_session)
    target_id = await _create_user(db_session, role=role, plan="pro")
    await _assert_enforcement_plan(db_session, target_id, expected_plan)
    payload = {
        "feature_key": "exports",
        "reason": "Quota display parity check",
        "confirm": True,
    }

    first = await client.post(f"/admin/users/{target_id}/features/grant", json=payload, headers=headers)
    assert first.status_code == 200, first.text
    changed = first.json()
    assert changed["changed"] is True
    assert changed["feature_key"] == "exports"
    assert {"override", "before", "after", "effective", "entitlement", "quota"} <= set(changed)
    _assert_quota_limits(changed["quota"], expected_plan)

    # The idempotent no-op branch returns the same quota authority and shape.
    repeated = await client.post(f"/admin/users/{target_id}/features/grant", json=payload, headers=headers)
    assert repeated.status_code == 200, repeated.text
    unchanged = repeated.json()
    assert unchanged["changed"] is False
    assert unchanged["feature_key"] == "exports"
    assert {"override", "before", "after", "effective", "entitlement", "quota"} <= set(unchanged)
    _assert_quota_limits(unchanged["quota"], expected_plan)


@pytest.mark.parametrize(("role", "expected_plan"), ROLE_CASES)
async def test_quota_reset_quota_matches_enforcement_authority(
    role: str,
    expected_plan: str,
    client: AsyncClient,
    db_session: AsyncSession,
):
    headers = await _admin_headers(db_session)
    target_id = await _create_user(db_session, role=role, plan="pro")
    await _assert_enforcement_plan(db_session, target_id, expected_plan)

    response = await client.post(
        f"/admin/users/{target_id}/quota/reset",
        json={
            "reason": "Quota display parity check",
            "dimension": "compilations",
            "confirm": True,
        },
        headers=headers,
    )
    assert response.status_code == 200, response.text
    body = response.json()

    assert body["dimensions"] == ["compilations"]
    assert body["deleted_keys"] == 0
    cell = body["results"][0]
    assert cell["dimension"] == "compilations"
    assert cell["limit"] == get_plan_quota(expected_plan, "compilations")
    assert cell["window"] == get_plan_quota_window(expected_plan, "compilations")
    _assert_quota_limits(body["quota"], expected_plan)


@pytest.mark.parametrize(("role", "expected_plan"), ROLE_CASES)
async def test_view_as_plan_state_quota_matches_enforcement_authority(
    role: str,
    expected_plan: str,
    db_session: AsyncSession,
):
    target_id = await _create_user(db_session, role=role, plan="pro")
    target = await db_session.get(models.User, target_id)
    assert target is not None
    await _assert_enforcement_plan(db_session, target_id, expected_plan)

    plan = await admin_view_as_service._plan_state(db_session, target)

    assert plan["subscription_plan"] == "pro"
    assert plan["subscription_status"] == "active"
    assert plan["trial_used"] is False
    assert {"features", "available"} <= set(plan["entitlements"])
    assert "subscriptions" in plan
    _assert_quota_limits(plan["quota"], expected_plan)


async def test_missing_user_admin_actions_keep_not_found_behavior(client: AsyncClient, db_session: AsyncSession):
    headers = await _admin_headers(db_session)
    missing_id = str(uuid.uuid4())

    view = await client.get(f"/admin/users/{missing_id}/360", headers=headers)
    assert view.status_code == 404

    override = await client.post(
        f"/admin/users/{missing_id}/features/grant",
        json={
            "feature_key": "exports",
            "reason": "Missing account check",
            "confirm": True,
        },
        headers=headers,
    )
    assert override.status_code == 404

    reset = await client.post(
        f"/admin/users/{missing_id}/quota/reset",
        json={
            "reason": "Missing account check",
            "dimension": "compilations",
            "confirm": True,
        },
        headers=headers,
    )
    assert reset.status_code == 404
