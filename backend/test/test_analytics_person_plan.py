"""PostHog person plan identity (#2307).

The effective plan family must come from the same entitlement snapshot that
drives feature gating, so the analytics provider can identify a person with
`plan=free|basic|pro|byok|team` instead of the old placeholder `unknown`.
"""

from __future__ import annotations

from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


async def _set_plan(db: AsyncSession, user_id: str, plan: str) -> None:
    await db.execute(
        text(
            "UPDATE users SET subscription_plan = :plan, subscription_status = 'active', "
            "subscription_id = NULL WHERE id = :user_id"
        ),
        {"plan": plan, "user_id": user_id},
    )
    await db.commit()


async def test_anonymous_entitlements_expose_the_free_plan_family(client: AsyncClient):
    response = await client.get("/config/entitlements?include_quotas=false")
    assert response.status_code == 200
    body = response.json()
    assert body["plan"] == "free"
    assert body["plan_family"] == "free"
    assert "plan_sku" not in body


async def test_effective_plan_family_follows_plan_changes(
    client: AsyncClient,
    auth_headers: dict,
    db_session: AsyncSession,
):
    me = await client.get("/me", headers=auth_headers)
    assert me.status_code == 200
    user_id = me.json()["id"]

    free = await client.get("/config/entitlements?include_quotas=false", headers=auth_headers)
    assert free.status_code == 200
    assert free.json()["plan"] == "free"
    assert free.json()["plan_family"] == "free"

    await _set_plan(db_session, user_id, "pro_annual")
    pro = await client.get("/config/entitlements?include_quotas=false", headers=auth_headers)
    assert pro.status_code == 200
    assert pro.json()["plan"] == "pro"
    assert pro.json()["plan_family"] == "pro"
    assert pro.json()["plan_sku"] == "pro_annual"

    await _set_plan(db_session, user_id, "team_monthly")
    team = await client.get("/config/entitlements?include_quotas=false", headers=auth_headers)
    assert team.status_code == 200
    assert team.json()["plan"] == "team"
    assert team.json()["plan_family"] == "team"
    assert team.json()["plan_sku"] == "team_monthly"
