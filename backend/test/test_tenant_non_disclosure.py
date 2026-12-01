"""Tenant probes must not reveal whether an unauthorized tenant exists (#2312 ST-D05)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from sqlalchemy import text


@pytest.mark.asyncio
async def test_missing_and_existing_tenant_return_the_same_non_disclosing_response(client, db_session, auth_headers):
    owner_id = str(uuid4())
    tenant_id = str(uuid4())
    await db_session.execute(
        text(
            "INSERT INTO users (id, email, name, email_verified, subscription_plan, subscription_status, trial_used) "
            "VALUES (:id, :email, 'Tenant owner', true, 'team', 'active', false)"
        ),
        {"id": owner_id, "email": f"test_tenant_owner_{owner_id.replace('-', '')}@example.com"},
    )
    await db_session.execute(
        text(
            "INSERT INTO tenants (id, slug, name, owner_id, plan_id, max_members, active) "
            "VALUES (:id, :slug, 'Private tenant', :owner_id, 'agency', 50, true)"
        ),
        {"id": tenant_id, "slug": f"test-private-{uuid4().hex[:12]}", "owner_id": owner_id},
    )
    await db_session.commit()
    missing_id = str(uuid4())

    def assert_same_denial(existing, missing, probe: str, expected_message=None) -> None:
        assert existing.status_code == missing.status_code == 403, (
            probe, existing.text, missing.text
        )
        existing_error = existing.json()["error"]
        missing_error = missing.json()["error"]
        assert existing_error["message"] == missing_error["message"], (
            probe, existing.text, missing.text
        )
        assert existing_error["code"] == missing_error["code"], (
            probe, existing.text, missing.text
        )
        if expected_message is not None:
            assert existing_error["message"] == expected_message

    owner_denial = "Access denied: owner or admin required"
    for path in ("members", "billing", "stats", "cohorts", "domain/health"):
        existing = await client.get(f"/tenants/{tenant_id}/{path}", headers=auth_headers)
        missing = await client.get(f"/tenants/{missing_id}/{path}", headers=auth_headers)
        assert_same_denial(existing, missing, path, owner_denial)

    # Capability-gated writes deny a Free caller before the tenant lookup. The
    # two responses must still be indistinguishable, whichever gate answers.
    invite_body = {"email": "probe@example.com", "role": "member"}
    invite_existing = await client.post(
        f"/tenants/{tenant_id}/members/invite", headers=auth_headers, json=invite_body
    )
    invite_missing = await client.post(
        f"/tenants/{missing_id}/members/invite", headers=auth_headers, json=invite_body
    )
    assert_same_denial(invite_existing, invite_missing, "members/invite")

    leave_existing = await client.delete(f"/tenants/{tenant_id}/membership", headers=auth_headers)
    leave_missing = await client.delete(f"/tenants/{missing_id}/membership", headers=auth_headers)
    assert_same_denial(leave_existing, leave_missing, "membership", owner_denial)

    verify_existing = await client.post(f"/tenants/{tenant_id}/domain/verify", headers=auth_headers)
    verify_missing = await client.post(f"/tenants/{missing_id}/domain/verify", headers=auth_headers)
    assert_same_denial(verify_existing, verify_missing, "domain/verify")

    invalid = await client.get("/tenants/not-a-uuid/members", headers=auth_headers)
    assert invalid.status_code == 403
    assert invalid.json()["error"]["message"] == "Access denied: owner or admin required"

    patch_existing = await client.patch(f"/tenants/{tenant_id}", headers=auth_headers, json={"name": "Probe"})
    patch_missing = await client.patch(f"/tenants/{missing_id}", headers=auth_headers, json={"name": "Probe"})
    assert patch_existing.status_code == patch_missing.status_code == 403
    assert patch_existing.json()["error"]["message"] == patch_missing.json()["error"]["message"]

    # Owner access still works and is distinguishable only to an authorized caller.
    owner_token = f"test_sess_{uuid4().hex}"
    await db_session.execute(
        text(
            'INSERT INTO session (id, "userId", "expiresAt", token) '
            'VALUES (:id, :user_id, :expires_at, :token)'
        ),
        {
            "id": str(uuid4()), "user_id": owner_id,
            "expires_at": datetime.now(timezone.utc) + timedelta(days=1),
            "token": owner_token,
        },
    )
    await db_session.commit()
    owned = await client.get(
        f"/tenants/{tenant_id}/members", headers={"Authorization": f"Bearer {owner_token}"}
    )
    assert owned.status_code == 200, owned.text
