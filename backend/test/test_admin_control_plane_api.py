"""Admin Control Plane API tests (entitlements + users/roles + config).

Auth model: users now carry an RBAC ``role`` column. ``require_admin`` grants
access when ``role == 'admin'``, so these tests create admin users directly with
role='admin' (no ADMIN_EMAIL patching needed). Non-admin users get 403.

GLOBAL STATE: mutations here toggle global-disabled flags / matrix cells in the
shared test DB + Redis blob + cache. The autouse ``_reset`` fixture restores the
documented launch baseline AFTER every test.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.feature_registry import FEATURE_REGISTRY

from ._entitlement_reset import reset_entitlements_baseline


@pytest.fixture(autouse=True)
async def _reset():
    yield
    await reset_entitlements_baseline()


# ── Helpers ──────────────────────────────────────────────────────────────────

async def _create_user(
    db: AsyncSession,
    *,
    role: str = "user",
    plan: str = "free",
    name: str = "CP User",
    email: str | None = None,
) -> tuple[str, str]:
    user_id = str(uuid.uuid4())
    if email is None:
        email = f"test_{user_id.replace('-', '')}@example.com"
    await db.execute(
        text(
            "INSERT INTO users (id, email, name, role, email_verified, "
            "subscription_plan, subscription_status, trial_used) "
            "VALUES (:id, :email, :name, :role, true, :plan, 'active', false)"
        ),
        {"id": user_id, "email": email, "name": name, "role": role, "plan": plan},
    )
    await db.commit()
    return user_id, email


async def _create_session(db: AsyncSession, user_id: str) -> str:
    token = f"test_sess_{uuid.uuid4().hex}"
    expires_at = datetime.now(timezone.utc) + timedelta(days=1)
    await db.execute(
        text(
            'INSERT INTO session (id, "userId", "expiresAt", token) '
            "VALUES (:id, :uid, :exp, :tok)"
        ),
        {"id": str(uuid.uuid4()), "uid": user_id, "exp": expires_at, "tok": token},
    )
    await db.commit()
    return token


async def _admin_headers(db: AsyncSession) -> dict:
    user_id, _ = await _create_user(db, role="admin", name="Admin User")
    token = await _create_session(db, user_id)
    return {"Authorization": f"Bearer {token}"}


async def _user_headers(db: AsyncSession, role: str = "user") -> tuple[str, dict]:
    user_id, _ = await _create_user(db, role=role)
    token = await _create_session(db, user_id)
    return user_id, {"Authorization": f"Bearer {token}"}


async def _create_payment(
    db: AsyncSession, user_id: str, *, provider_payment_id: str | None = None
) -> str:
    payment_id = str(uuid.uuid4())
    await db.execute(
        text(
            "INSERT INTO payments (id, user_id, provider, provider_payment_id, "
            "amount, currency, status, created_at) "
            "VALUES (:id, :uid, 'dodo', :ppid, 59900, 'INR', 'paid', now())"
        ),
        {
            "id": payment_id,
            "uid": user_id,
            "ppid": provider_payment_id or f"pay_{uuid.uuid4().hex[:16]}",
        },
    )
    await db.commit()
    return payment_id


async def _create_subscription(
    db: AsyncSession,
    user_id: str,
    *,
    provider_subscription_id: str | None = None,
    checkout_session_id: str | None = None,
) -> str:
    subscription_id = str(uuid.uuid4())
    await db.execute(
        text(
            "INSERT INTO subscriptions (id, user_id, provider, "
            "provider_subscription_id, provider_checkout_session_id, plan_id, status) "
            "VALUES (:id, :uid, 'dodo', :psid, :chk, 'pro', 'active')"
        ),
        {
            "id": subscription_id,
            "uid": user_id,
            "psid": provider_subscription_id,
            "chk": checkout_session_id,
        },
    )
    await db.commit()
    return subscription_id


async def _create_refund_request(db: AsyncSession, payment_id: str) -> str:
    request_id = str(uuid.uuid4())
    await db.execute(
        text(
            "INSERT INTO admin_refund_requests (id, payment_id, status, reason, requested_by) "
            "VALUES (:id, :pid, 'pending', 'customer request', :reqby)"
        ),
        {"id": request_id, "pid": payment_id, "reqby": str(uuid.uuid4())},
    )
    await db.commit()
    return request_id


async def _create_payment_refund(
    db: AsyncSession, payment_id: str, *, provider_refund_id: str | None = None
) -> str:
    refund_id = str(uuid.uuid4())
    await db.execute(
        text(
            "INSERT INTO payment_refunds (id, payment_id, provider, provider_refund_id, "
            "status, amount, currency, reason, created_at) "
            "VALUES (:id, :pid, 'dodo', :prid, 'succeeded', 1000, 'INR', 'goodwill', now())"
        ),
        {
            "id": refund_id,
            "pid": payment_id,
            "prid": provider_refund_id or f"ref_{uuid.uuid4().hex[:16]}",
        },
    )
    await db.commit()
    return refund_id


# ── GET /admin/entitlements ──────────────────────────────────────────────────

class TestGetEntitlements:

    async def test_non_admin_403(self, client: AsyncClient, db_session: AsyncSession):
        _, headers = await _user_headers(db_session)
        resp = await client.get("/admin/entitlements", headers=headers)
        assert resp.status_code == 403

    async def test_admin_200_shape(self, client: AsyncClient, db_session: AsyncSession):
        headers = await _admin_headers(db_session)
        resp = await client.get("/admin/entitlements", headers=headers)
        assert resp.status_code == 200
        body = resp.json()
        assert set(body.keys()) == {
            "registry", "global_disabled", "matrix", "matrix_baseline",
            "plan_families", "plan_keys", "plan_family_by_key", "roles", "role_matrix",
        }
        assert body["plan_families"] == ["free", "basic", "pro", "byok", "team"]
        assert len(body["registry"]) == len(FEATURE_REGISTRY)


# ── PATCH /admin/entitlements/kill-switch/{key} ──────────────────────────────

class TestKillSwitch:

    async def test_toggle_reflected_in_get(self, client: AsyncClient, db_session: AsyncSession):
        headers = await _admin_headers(db_session)

        resp = await client.patch(
            "/admin/entitlements/kill-switch/cover_letters",
            json={"disabled": True, "reason": "Control-plane integration test"},
            headers=headers,
        )
        assert resp.status_code == 200
        assert resp.json()["global_disabled"]["cover_letters"] is True

        # Confirmed via a subsequent GET.
        get_resp = await client.get("/admin/entitlements", headers=headers)
        assert get_resp.json()["global_disabled"]["cover_letters"] is True

    async def test_security_invariant_key_404(self, client: AsyncClient, db_session: AsyncSession):
        headers = await _admin_headers(db_session)
        resp = await client.patch(
            "/admin/entitlements/kill-switch/a01",  # authentication is a security invariant
            json={"disabled": True, "reason": "Control-plane integration test"},
            headers=headers,
        )
        assert resp.status_code == 404

    async def test_unknown_key_404(self, client: AsyncClient, db_session: AsyncSession):
        headers = await _admin_headers(db_session)
        resp = await client.patch(
            "/admin/entitlements/kill-switch/no_such_key",
            json={"disabled": True, "reason": "Control-plane integration test"},
            headers=headers,
        )
        assert resp.status_code == 404

    async def test_kill_semantics_are_inverted_with_an_expected_state_guard(
        self, client: AsyncClient, db_session: AsyncSession
    ):
        headers = await _admin_headers(db_session)
        url = "/admin/entitlements/kill-switch/cover_letters"

        # The legacy enabled field is no longer accepted: true must never mean on.
        legacy = await client.patch(url, json={"enabled": True, "reason": "Legacy polarity probe"}, headers=headers)
        assert legacy.status_code == 422

        killed = await client.patch(
            url, json={"disabled": True, "reason": "Kill semantics test"}, headers=headers,
        )
        assert killed.status_code == 200
        assert killed.json()["global_disabled"]["cover_letters"] is True

        stale = await client.patch(
            url,
            json={"disabled": False, "expected_disabled": False, "reason": "Stale guard test"},
            headers=headers,
        )
        assert stale.status_code == 409
        assert "capability_conflict" in stale.text

        restored = await client.patch(
            url,
            json={"disabled": False, "expected_disabled": True, "reason": "Expected-state restore"},
            headers=headers,
        )
        assert restored.status_code == 200
        assert restored.json()["global_disabled"]["cover_letters"] is False

    async def test_export_and_restore_recovers_global_changes(
        self, client: AsyncClient, db_session: AsyncSession
    ):
        headers = await _admin_headers(db_session)
        exported = await client.get("/admin/entitlements/export", headers=headers)
        assert exported.status_code == 200, exported.text
        snapshot = exported.json()
        assert snapshot["global_disabled"]["d25"] is False

        killed = await client.patch(
            "/admin/entitlements/kill-switch/d25",
            json={"disabled": True, "reason": "Rollback test mutation"},
            headers=headers,
        )
        assert killed.status_code == 200
        assert killed.json()["global_disabled"]["d25"] is True

        restored = await client.post(
            "/admin/entitlements/restore",
            json={
                "snapshot": snapshot,
                "expected_hash": snapshot["sha256"],
                "reason": "Rollback test restore",
            },
            headers=headers,
        )
        assert restored.status_code == 200, restored.text
        assert restored.json()["state"]["global_disabled"]["d25"] is False
        assert restored.json()["sha256"] == snapshot["sha256"]


# ── PATCH /admin/entitlements/matrix ─────────────────────────────────────────

class TestMatrix:

    async def test_toggle_cell(self, client: AsyncClient, db_session: AsyncSession):
        headers = await _admin_headers(db_session)
        resp = await client.patch(
            "/admin/entitlements/matrix",
            json={
                "plan_family": "free",
                "feature_key": "cover_letters",
                "enabled": False,
                "reason": "Control-plane integration test",
            },
            headers=headers,
        )
        assert resp.status_code == 200
        assert resp.json()["matrix"]["free"]["cover_letters"] is False
        # Other families unaffected.
        assert resp.json()["matrix"]["pro"]["cover_letters"] is True

    async def test_invalid_family_400(self, client: AsyncClient, db_session: AsyncSession):
        headers = await _admin_headers(db_session)
        resp = await client.patch(
            "/admin/entitlements/matrix",
            json={
                "plan_family": "platinum",
                "feature_key": "cover_letters",
                "enabled": False,
                "reason": "Control-plane integration test",
            },
            headers=headers,
        )
        assert resp.status_code == 400

    async def test_security_invariant_key_404(self, client: AsyncClient, db_session: AsyncSession):
        headers = await _admin_headers(db_session)
        resp = await client.patch(
            "/admin/entitlements/matrix",
            json={
                "plan_family": "free",
                "feature_key": "a01",
                "enabled": False,
                "reason": "Control-plane integration test",
            },
            headers=headers,
        )
        assert resp.status_code == 404


# ── GET /admin/users ─────────────────────────────────────────────────────────

class TestListUsers:

    async def test_returns_created_users_with_role(
        self, client: AsyncClient, db_session: AsyncSession
    ):
        admin_headers = await _admin_headers(db_session)
        target_id, target_email = await _create_user(db_session, role="support")

        resp = await client.get("/admin/users?limit=200", headers=admin_headers)
        assert resp.status_code == 200
        body = resp.json()
        assert "users" in body and "total" in body
        found = {u["id"]: u for u in body["users"]}
        assert target_id in found
        assert found[target_id]["role"] == "support"
        # Masked by default even for an admin; the full address is only
        # available through the single-field audited reveal endpoint.
        assert found[target_id]["email"] != target_email
        assert "*" in found[target_id]["email"]
        assert found[target_id]["pii_masked"] is True

    async def test_search_filters(self, client: AsyncClient, db_session: AsyncSession):
        admin_headers = await _admin_headers(db_session)
        unique = uuid.uuid4().hex[:10]
        target_id, _ = await _create_user(
            db_session, name=f"Zephyr {unique}", email=f"test_{unique}@example.com"
        )

        resp = await client.get(f"/admin/users?q={unique}", headers=admin_headers)
        assert resp.status_code == 200
        ids = [u["id"] for u in resp.json()["users"]]
        assert target_id in ids
        # A non-matching query should not return the target.
        resp2 = await client.get("/admin/users?q=no_such_substring_xyzzy", headers=admin_headers)
        assert target_id not in [u["id"] for u in resp2.json()["users"]]

    async def test_pagination_bounds(self, client: AsyncClient, db_session: AsyncSession):
        admin_headers = await _admin_headers(db_session)
        # limit within bounds
        ok = await client.get("/admin/users?limit=1&offset=0", headers=admin_headers)
        assert ok.status_code == 200
        assert len(ok.json()["users"]) <= 1
        # limit above max (200) → 422 validation error
        too_big = await client.get("/admin/users?limit=500", headers=admin_headers)
        assert too_big.status_code == 422
        # negative offset → 422
        neg = await client.get("/admin/users?offset=-1", headers=admin_headers)
        assert neg.status_code == 422

    async def test_non_admin_403(self, client: AsyncClient, db_session: AsyncSession):
        _, headers = await _user_headers(db_session)
        resp = await client.get("/admin/users", headers=headers)
        assert resp.status_code == 403


class TestListUsersByIdentifier:

    async def test_user_uuid(self, client: AsyncClient, db_session: AsyncSession):
        admin_headers = await _admin_headers(db_session)
        target_id, target_email = await _create_user(db_session, name="UUID Target")

        resp = await client.get(f"/admin/users?id={target_id}", headers=admin_headers)
        assert resp.status_code == 200
        body = resp.json()
        assert [u["id"] for u in body["users"]] == [target_id]
        assert body["total"] == 1
        # Masked even when resolved by identifier.
        assert body["users"][0]["email"] != target_email
        assert body["users"][0]["name"] != "UUID Target"
        assert body["users"][0]["pii_masked"] is True

    async def test_payment_provider_id(self, client: AsyncClient, db_session: AsyncSession):
        admin_headers = await _admin_headers(db_session)
        target_id, _ = await _create_user(db_session, name="Payment Owner")
        provider_payment_id = f"pay_{uuid.uuid4().hex[:16]}"
        await _create_payment(db_session, target_id, provider_payment_id=provider_payment_id)
        other_id, _ = await _create_user(db_session, name="Other Owner")
        await _create_payment(db_session, other_id, provider_payment_id=f"pay_{uuid.uuid4().hex[:16]}")

        resp = await client.get(
            f"/admin/users?id={provider_payment_id}", headers=admin_headers
        )
        assert resp.status_code == 200
        ids = [u["id"] for u in resp.json()["users"]]
        assert ids == [target_id]
        assert other_id not in ids

    async def test_payment_uuid(self, client: AsyncClient, db_session: AsyncSession):
        admin_headers = await _admin_headers(db_session)
        target_id, _ = await _create_user(db_session, name="Payment UUID Owner")
        payment_id = await _create_payment(db_session, target_id)

        resp = await client.get(f"/admin/users?id={payment_id}", headers=admin_headers)
        assert resp.status_code == 200
        assert [u["id"] for u in resp.json()["users"]] == [target_id]

    async def test_subscription_provider_id(
        self, client: AsyncClient, db_session: AsyncSession
    ):
        admin_headers = await _admin_headers(db_session)
        target_id, _ = await _create_user(db_session, name="Subscription Owner")
        provider_subscription_id = f"sub_{uuid.uuid4().hex[:16]}"
        await _create_subscription(
            db_session, target_id, provider_subscription_id=provider_subscription_id
        )

        resp = await client.get(
            f"/admin/users?id={provider_subscription_id}", headers=admin_headers
        )
        assert resp.status_code == 200
        assert [u["id"] for u in resp.json()["users"]] == [target_id]

    async def test_subscription_uuid(self, client: AsyncClient, db_session: AsyncSession):
        admin_headers = await _admin_headers(db_session)
        target_id, _ = await _create_user(db_session, name="Subscription UUID Owner")
        subscription_id = await _create_subscription(db_session, target_id)

        resp = await client.get(f"/admin/users?id={subscription_id}", headers=admin_headers)
        assert resp.status_code == 200
        assert [u["id"] for u in resp.json()["users"]] == [target_id]

    async def test_checkout_session_id(self, client: AsyncClient, db_session: AsyncSession):
        admin_headers = await _admin_headers(db_session)
        target_id, _ = await _create_user(db_session, name="Checkout Owner")
        checkout_id = f"chk_{uuid.uuid4().hex[:16]}"
        await _create_subscription(db_session, target_id, checkout_session_id=checkout_id)

        resp = await client.get(f"/admin/users?id={checkout_id}", headers=admin_headers)
        assert resp.status_code == 200
        assert [u["id"] for u in resp.json()["users"]] == [target_id]

    async def test_refund_request_uuid(self, client: AsyncClient, db_session: AsyncSession):
        admin_headers = await _admin_headers(db_session)
        target_id, _ = await _create_user(db_session, name="Refund Request Owner")
        payment_id = await _create_payment(db_session, target_id)
        request_id = await _create_refund_request(db_session, payment_id)

        resp = await client.get(f"/admin/users?id={request_id}", headers=admin_headers)
        assert resp.status_code == 200
        assert [u["id"] for u in resp.json()["users"]] == [target_id]

    async def test_refund_provider_id(self, client: AsyncClient, db_session: AsyncSession):
        admin_headers = await _admin_headers(db_session)
        target_id, _ = await _create_user(db_session, name="Refund Owner")
        payment_id = await _create_payment(db_session, target_id)
        provider_refund_id = f"ref_{uuid.uuid4().hex[:16]}"
        await _create_payment_refund(db_session, payment_id, provider_refund_id=provider_refund_id)

        resp = await client.get(
            f"/admin/users?id={provider_refund_id}", headers=admin_headers
        )
        assert resp.status_code == 200
        assert [u["id"] for u in resp.json()["users"]] == [target_id]

    async def test_not_found(self, client: AsyncClient, db_session: AsyncSession):
        admin_headers = await _admin_headers(db_session)
        resp = await client.get(
            f"/admin/users?id=pay_{uuid.uuid4().hex[:16]}", headers=admin_headers
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["users"] == []
        assert body["total"] == 0

    async def test_support_can_search_by_identifier_masked(
        self, client: AsyncClient, db_session: AsyncSession
    ):
        _, support_headers = await _user_headers(db_session, role="support")
        target_id, target_email = await _create_user(db_session, name="Support Search Target")

        resp = await client.get(f"/admin/users?id={target_id}", headers=support_headers)
        assert resp.status_code == 200
        body = resp.json()
        assert [u["id"] for u in body["users"]] == [target_id]
        # Support access is unchanged: read-only and masked.
        assert body["users"][0]["email"] != target_email
        assert body["users"][0]["pii_masked"] is True

    async def test_malformed_uuid_400(self, client: AsyncClient, db_session: AsyncSession):
        admin_headers = await _admin_headers(db_session)
        resp = await client.get(
            "/admin/users?id=123e4567-e89b-12d3-a456-42661417400g", headers=admin_headers
        )
        assert resp.status_code == 400

    async def test_malformed_identifier_400(
        self, client: AsyncClient, db_session: AsyncSession
    ):
        admin_headers = await _admin_headers(db_session)
        resp = await client.get("/admin/users?id=hello", headers=admin_headers)
        assert resp.status_code == 400

    async def test_identifier_with_special_chars_400(
        self, client: AsyncClient, db_session: AsyncSession
    ):
        admin_headers = await _admin_headers(db_session)
        resp = await client.get(
            "/admin/users", params={"id": "pay_'; DROP TABLE users; --"}, headers=admin_headers
        )
        assert resp.status_code == 400

    async def test_identifier_over_max_length_422(
        self, client: AsyncClient, db_session: AsyncSession
    ):
        admin_headers = await _admin_headers(db_session)
        resp = await client.get(
            "/admin/users", params={"id": "pay_" + "a" * 300}, headers=admin_headers
        )
        assert resp.status_code == 422

    async def test_pagination_bounds_for_id(self, client: AsyncClient, db_session: AsyncSession):
        admin_headers = await _admin_headers(db_session)
        target_id, _ = await _create_user(db_session, name="Paged ID Owner")
        page1 = await client.get(
            f"/admin/users?id={target_id}&limit=1&offset=0", headers=admin_headers
        )
        assert page1.status_code == 200
        assert [u["id"] for u in page1.json()["users"]] == [target_id]
        page2 = await client.get(
            f"/admin/users?id={target_id}&limit=1&offset=1", headers=admin_headers
        )
        assert page2.status_code == 200
        assert page2.json()["users"] == []

    async def test_id_precedence_over_q(self, client: AsyncClient, db_session: AsyncSession):
        admin_headers = await _admin_headers(db_session)
        target_id, _ = await _create_user(db_session, name="Precedence Owner")
        resp = await client.get(
            f"/admin/users?id={target_id}&q=no_such_substring", headers=admin_headers
        )
        assert resp.status_code == 200
        assert [u["id"] for u in resp.json()["users"]] == [target_id]


# ── PATCH /admin/users/{id}/role ─────────────────────────────────────────────

class TestUpdateRole:

    async def test_change_role(self, client: AsyncClient, db_session: AsyncSession):
        admin_headers = await _admin_headers(db_session)
        target_id, _ = await _create_user(db_session, role="user")

        resp = await client.patch(
            f"/admin/users/{target_id}/role",
            json={"role": "support"},
            headers=admin_headers,
        )
        assert resp.status_code == 200
        assert resp.json()["role"] == "support"

    async def test_invalid_role_400(self, client: AsyncClient, db_session: AsyncSession):
        admin_headers = await _admin_headers(db_session)
        target_id, _ = await _create_user(db_session, role="user")
        resp = await client.patch(
            f"/admin/users/{target_id}/role",
            json={"role": "superuser"},
            headers=admin_headers,
        )
        assert resp.status_code == 400

    async def test_last_admin_guard_409(self, client: AsyncClient, db_session: AsyncSession):
        """Demoting the only admin returns 409.

        Guarantee there is exactly ONE admin: demote every pre-existing admin to
        'user' first (via a second admin), then attempt to demote the last one.
        """
        # Two admins so we can safely clear any other admins in the shared DB.
        admin_a_id, _ = await _create_user(db_session, role="admin", name="Admin A")
        token_a = await _create_session(db_session, admin_a_id)
        headers_a = {"Authorization": f"Bearer {token_a}"}

        admin_b_id, _ = await _create_user(db_session, role="admin", name="Admin B")

        # Demote all admins EXCEPT admin_a to 'user' so admin_a is the last admin.
        await db_session.execute(
            text("UPDATE users SET role = 'user' WHERE role = 'admin' AND id != :keep"),
            {"keep": admin_a_id},
        )
        await db_session.commit()
        # admin_b was just demoted in the DB; irrelevant now.
        assert admin_b_id  # referenced

        # Now demoting admin_a (the last admin) must 409.
        resp = await client.patch(
            f"/admin/users/{admin_a_id}/role",
            json={"role": "user"},
            headers=headers_a,
        )
        assert resp.status_code == 409

        # Restore admin_a so teardown / other tests are unaffected.
        await db_session.execute(
            text("UPDATE users SET role = 'admin' WHERE id = :id"), {"id": admin_a_id}
        )
        await db_session.commit()

    async def test_non_admin_403(self, client: AsyncClient, db_session: AsyncSession):
        _, headers = await _user_headers(db_session)
        target_id, _ = await _create_user(db_session, role="user")
        resp = await client.patch(
            f"/admin/users/{target_id}/role",
            json={"role": "admin"},
            headers=headers,
        )
        assert resp.status_code == 403


# ── GET /config/entitlements (auth optional) ─────────────────────────────────

class TestConfigEntitlements:

    async def test_authed_user(self, client: AsyncClient, db_session: AsyncSession):
        _, headers = await _user_headers(db_session)
        resp = await client.get("/config/entitlements", headers=headers)
        assert resp.status_code == 200
        body = resp.json()
        assert "features" in body
        assert len(body["features"]) == len(FEATURE_REGISTRY)
        assert body["features"]["compile"] is True

    async def test_authed_user_can_skip_quota_snapshot(self, client: AsyncClient, db_session: AsyncSession):
        _, headers = await _user_headers(db_session)
        resp = await client.get("/config/entitlements?include_quotas=false", headers=headers)
        assert resp.status_code == 200
        body = resp.json()
        assert len(body["features"]) == len(FEATURE_REGISTRY)
        assert body["features"]["compile"] is True
        assert "quotas" not in body

    async def test_anonymous(self, client: AsyncClient):
        resp = await client.get("/config/entitlements")
        assert resp.status_code == 200
        body = resp.json()
        assert "features" in body
        assert len(body["features"]) == len(FEATURE_REGISTRY)

    async def test_anonymous_reflects_free_matrix_disable(
        self, client: AsyncClient, db_session: AsyncSession
    ):
        from app.services.entitlement_service import entitlement_service

        await entitlement_service.set_matrix_cell("free", "cover_letters", False, db_session)
        resp = await client.get("/config/entitlements")
        assert resp.status_code == 200
        assert resp.json()["features"]["cover_letters"] is False


# ── require_role factory (optional coverage) ─────────────────────────────────

class TestRequireRole:

    async def test_require_role_support_admin_route_behaviour(
        self, client: AsyncClient, db_session: AsyncSession
    ):
        """A 'support' user is granted admin-plane read via the role path only if
        role=='admin'; here we assert a support user is still blocked from an
        admin-only route (require_admin requires role=='admin')."""
        _, headers = await _user_headers(db_session, role="support")
        resp = await client.get("/admin/entitlements", headers=headers)
        # support is NOT admin → 403 on the admin-only route.
        assert resp.status_code == 403
