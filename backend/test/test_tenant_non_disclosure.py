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

    for path in ("members", "billing"):
        existing = await client.get(f"/tenants/{tenant_id}/{path}", headers=auth_headers)
        missing = await client.get(f"/tenants/{missing_id}/{path}", headers=auth_headers)
        assert existing.status_code == missing.status_code == 403, (path, existing.text, missing.text)
        assert existing.json()["error"]["message"] == missing.json()["error"]["message"] == (
            "Access denied: owner or admin required"
        )
        assert existing.json()["error"]["code"] == missing.json()["error"]["code"] == "http_error"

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
