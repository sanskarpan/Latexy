"""BYOK key management is gated by d25, not just the coarse parent (#2311 CAP-02)."""
from __future__ import annotations

import pytest
from sqlalchemy import text

from app.services.entitlement_service import entitlement_service

from ._entitlement_reset import reset_entitlements_baseline


@pytest.fixture(autouse=True)
async def _reset():
    yield
    await reset_entitlements_baseline()


async def _user_id(db, headers: str) -> str:
    return await db.scalar(
        text('SELECT "userId" FROM session WHERE token = :token'),
        {"token": headers["Authorization"].removeprefix("Bearer ")},
    )


@pytest.mark.asyncio
async def test_api_key_management_is_denied_when_d25_is_denied(client, db_session, auth_headers):
    # Free resolves to a d25 denial by default.
    list_response = await client.get("/byok/api-keys", headers=auth_headers)
    assert list_response.status_code == 403, list_response.text
    assert "d25" in list_response.text

    create_response = await client.post(
        "/byok/api-keys",
        headers=auth_headers,
        json={"provider": "openai", "api_key": "sk-proj-invalid", "validate_key": False},
    )
    assert create_response.status_code == 403, create_response.text
    assert "d25" in create_response.text

    # Deleting an existing key is recovery and stays reachable without d25.
    delete_response = await client.delete("/byok/api-keys/not-a-real-key", headers=auth_headers)
    assert delete_response.status_code == 404, delete_response.text


@pytest.mark.asyncio
async def test_global_kill_also_blocks_lists_for_entitled_plan(client, db_session, auth_headers):
    user_id = await _user_id(db_session, auth_headers)
    await db_session.execute(
        text("UPDATE users SET subscription_plan='byok', subscription_status='active' WHERE id=:id"),
        {"id": user_id},
    )
    await db_session.commit()

    allowed = await client.get("/byok/api-keys", headers=auth_headers)
    assert allowed.status_code == 200, allowed.text

    await entitlement_service.set_global_disabled("d25", True, db_session)
    denied = await client.get("/byok/api-keys", headers=auth_headers)
    assert denied.status_code == 403, denied.text
    assert "d25" in denied.text

    await entitlement_service.set_global_disabled("d25", False, db_session)
    recovered = await client.get("/byok/api-keys", headers=auth_headers)
    assert recovered.status_code == 200, recovered.text
