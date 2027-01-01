"""Request-path contracts for GET /config/entitlements.

The route must stay database-authoritative (no process cache), but one request
reuses a single dedicated read session and resolves the effective plan state
once, even when quota policy lookups are included.
"""
from __future__ import annotations

import json
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import (
    QUOTA_DIMENSIONS,
    get_plan_quota,
    get_plan_quota_window,
    resolve_plan_family,
)
from app.core.feature_registry import FEATURE_REGISTRY
from app.database import connection as db_connection
from app.services import entitlement_service as entitlement_module
from app.services.entitlement_service import (
    EffectivePlanState,
    EntitlementService,
    entitlement_service,
)
from app.services.quota_policy_service import quota_policy_service

from ._entitlement_reset import reset_entitlements_baseline


@pytest.fixture(autouse=True)
async def _reset():
    yield
    await reset_entitlements_baseline()


async def _create_user(
    db: AsyncSession,
    *,
    role: str = "user",
    plan: str = "free",
    status: str = "active",
    metadata: dict | None = None,
) -> str:
    user_id = str(uuid.uuid4())
    await db.execute(
        text(
            "INSERT INTO users (id, email, name, role, email_verified, "
            "subscription_plan, subscription_status, trial_used, user_metadata) "
            "VALUES (:id, :email, 'Optimization User', :role, true, :plan, :status, false, "
            "CAST(:metadata AS jsonb))"
        ),
        {
            "id": user_id,
            "email": f"test_opt_{user_id.replace('-', '')}@example.com",
            "role": role,
            "plan": plan,
            "status": status,
            "metadata": json.dumps(metadata or {}),
        },
    )
    await db.commit()
    return user_id


async def _create_billing_user(
    db: AsyncSession,
    *,
    role: str = "user",
    plan: str = "pro",
    status: str = "active",
    period_end: datetime | None = None,
) -> str:
    user_id = str(uuid.uuid4())
    subscription_id = str(uuid.uuid4())
    period_end = period_end or datetime.now(timezone.utc) + timedelta(days=20)
    await db.execute(
        text(
            "INSERT INTO users (id, email, name, role, email_verified, subscription_plan, "
            "subscription_status, subscription_id, trial_used) "
            "VALUES (:id, :email, 'Billing Optimization User', :role, true, :plan, :status, :sub_id, false)"
        ),
        {
            "id": user_id,
            "email": f"test_opt_{user_id.replace('-', '')}@example.com",
            "role": role,
            "plan": plan,
            "status": status,
            "sub_id": subscription_id,
        },
    )
    await db.execute(
        text(
            "INSERT INTO subscriptions (id, user_id, provider, plan_id, status, current_period_end) "
            "VALUES (:id, :user_id, 'dodo', :plan, :status, :period_end)"
        ),
        {
            "id": subscription_id,
            "user_id": user_id,
            "plan": plan,
            "status": status,
            "period_end": period_end,
        },
    )
    await db.commit()
    return user_id


async def _auth_headers(db: AsyncSession, user_id: str) -> dict[str, str]:
    token = f"test_sess_{uuid.uuid4().hex}"
    await db.execute(
        text(
            'INSERT INTO session (id, "userId", "expiresAt", token) '
            "VALUES (:id, :uid, :exp, :tok)"
        ),
        {
            "id": str(uuid.uuid4()),
            "uid": user_id,
            "exp": datetime.now(timezone.utc) + timedelta(days=1),
            "tok": token,
        },
    )
    await db.commit()
    return {"Authorization": f"Bearer {token}"}


class _CountingSession:
    """Delegate a real AsyncSession while recording executed SQL statements."""

    def __init__(self, session: AsyncSession):
        self._session = session
        self.statements: list[str] = []

    async def execute(self, statement, *args, **kwargs):
        self.statements.append(str(statement).lower())
        return await self._session.execute(statement, *args, **kwargs)

    def __getattr__(self, name):
        return getattr(self._session, name)


def _install_read_session_counter(monkeypatch):
    original = db_connection.get_async_db_session
    opened: list[_CountingSession] = []

    @asynccontextmanager
    async def counting_session():
        async with original() as session:
            wrapped = _CountingSession(session)
            opened.append(wrapped)
            yield wrapped

    monkeypatch.setattr(db_connection, "get_async_db_session", counting_session)
    return opened


def _install_plan_counter(monkeypatch):
    resolved: list[tuple] = []
    original = EntitlementService.resolve_effective_plan_state

    async def counting_resolve(self, *args, **kwargs):
        resolved.append(args)
        return await original(self, *args, **kwargs)

    monkeypatch.setattr(EntitlementService, "resolve_effective_plan_state", counting_resolve)
    return resolved


@pytest.mark.parametrize("include_quotas", [False, True])
async def test_config_entitlements_reuses_one_read_session_and_resolves_plan_once(
    include_quotas,
    client,
    db_session,
    monkeypatch,
):
    user_id = await _create_billing_user(db_session, role="user", plan="pro")
    headers = await _auth_headers(db_session, user_id)

    role, plan, blob = await entitlement_service._snapshot_for_user(user_id)
    expected_features = {
        feature.key: entitlement_service._decide(blob, feature.key, plan, role)
        for feature in FEATURE_REGISTRY
    }

    opened = _install_read_session_counter(monkeypatch)
    resolved = _install_plan_counter(monkeypatch)
    authority_calls: list = []

    async def authority_stub(session=None):
        authority_calls.append(session)
        return True

    monkeypatch.setattr(entitlement_module, "_quota_authority_active", authority_stub)
    forbidden_shim = AsyncMock(side_effect=AssertionError("duplicate plan resolution"))
    monkeypatch.setattr(entitlement_service, "_effective_plan_for_billing_status", forbidden_shim)

    suffix = "" if include_quotas else "?include_quotas=false"
    response = await client.get(f"/config/entitlements{suffix}", headers=headers)
    assert response.status_code == 200, response.text
    body = response.json()

    assert body["features"] == expected_features
    assert body["plan"] == "pro"
    assert body["plan_family"] == "pro"
    assert body["plan_sku"] == "pro"
    assert len(opened) == 1
    assert len(resolved) == 1
    forbidden_shim.assert_not_awaited()

    statements = opened[0].statements
    assert sum("from users" in statement for statement in statements) == 1
    assert sum("from subscriptions" in statement for statement in statements) == 1

    if include_quotas:
        assert body["quotas"]["dimensions"]["compilations"]["limit"] == get_plan_quota("pro", "compilations")
        assert body["quotas"]["authority_available"] is True
        assert body["quotas"]["policy_available"] is True
        assert len(authority_calls) == 1
        assert authority_calls[0] is opened[0]
        assert sum("from plan_quota_overrides" in statement for statement in statements) == 1
    else:
        assert "quotas" not in body
        assert authority_calls == []
        assert not any("from plan_quota_overrides" in statement for statement in statements)


async def test_effective_snapshot_standalone_uses_one_read_session_and_single_plan_resolution(
    db_session,
    monkeypatch,
):
    user_id = await _create_billing_user(db_session, role="support", plan="pro")
    opened = _install_read_session_counter(monkeypatch)
    resolved = _install_plan_counter(monkeypatch)

    snapshot = await entitlement_service.effective_snapshot(user_id)

    assert snapshot["available"] is True
    assert snapshot["plan"] == "pro"
    assert snapshot["plan_family"] == "pro"
    assert snapshot["effective_plan_state"].effective_plan == "pro"
    assert len(opened) == 1
    assert len(resolved) == 1
    statements = opened[0].statements
    assert sum("from users" in statement for statement in statements) == 1
    assert sum("from subscriptions" in statement for statement in statements) == 1


@pytest.mark.parametrize(
    ("role", "plan"),
    [
        ("user", "free"),
        ("user", "pro_annual"),
        ("user", "weekly"),
        ("support", "pro"),
        ("admin", "pro"),
        ("admin", "pro_annual"),
    ],
)
async def test_config_entitlements_include_quotas_false_matches_legacy_matrix_for_role_and_plan(
    role,
    plan,
    client,
    db_session,
):
    metadata = (
        {"entitlement_overrides": {"cover_letters": {"enabled": False}}}
        if (role, plan) == ("user", "pro_annual")
        else None
    )
    user_id = await _create_user(db_session, role=role, plan=plan, metadata=metadata)
    headers = await _auth_headers(db_session, user_id)

    legacy_role, legacy_plan, legacy_blob = await entitlement_service._snapshot_for_user(user_id)
    expected_features = {
        feature.key: entitlement_service._decide(legacy_blob, feature.key, legacy_plan, legacy_role)
        for feature in FEATURE_REGISTRY
    }

    response = await client.get("/config/entitlements?include_quotas=false", headers=headers)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["features"] == expected_features
    assert body["plan"] == resolve_plan_family(legacy_plan)
    assert body["plan_family"] == resolve_plan_family(legacy_plan)
    assert body["plan_sku"] == legacy_plan


async def test_quota_snapshot_uses_pre_resolved_state_and_supplied_session(monkeypatch):
    result = MagicMock()
    result.scalars.return_value.all.return_value = []
    db = MagicMock()
    db.execute = AsyncMock(return_value=result)
    authority = AsyncMock(return_value=True)
    monkeypatch.setattr(entitlement_module, "_quota_authority_active", authority)
    forbidden = AsyncMock(side_effect=AssertionError("duplicate plan resolution"))
    monkeypatch.setattr(entitlement_service, "_effective_plan_for_billing_status", forbidden)
    redis = AsyncMock()
    redis.mget = AsyncMock(return_value=[None] * len(QUOTA_DIMENSIONS))
    monkeypatch.setattr("app.core.redis.get_redis_cache_client", AsyncMock(return_value=redis))

    state = EffectivePlanState(stored_plan="pro", effective_plan="pro", subscription_status="active")
    snapshot = await entitlement_service.quota_snapshot(
        "user-id", effective_plan_state=state, session=db,
    )

    assert snapshot["authority_available"] is True
    assert snapshot["policy_available"] is True
    assert snapshot["dimensions"]["compilations"]["limit"] == get_plan_quota("pro", "compilations")
    authority.assert_awaited_once_with(db)
    forbidden.assert_not_awaited()
    db.execute.assert_awaited_once()


async def test_snapshot_failure_returns_503_and_skips_quota_work(client, db_session, monkeypatch):
    user_id = await _create_user(db_session, plan="free")
    headers = await _auth_headers(db_session, user_id)

    async def broken_snapshot(*args, **kwargs):
        raise ConnectionError("snapshot unavailable")

    monkeypatch.setattr(entitlement_service, "_subject_snapshot", broken_snapshot)
    quota = AsyncMock()
    monkeypatch.setattr(entitlement_service, "quota_snapshot", quota)

    response = await client.get("/config/entitlements", headers=headers)

    assert response.status_code == 503
    assert response.json()["detail"] == (
        "Feature availability is temporarily unavailable. Your saved data remains accessible."
    )
    quota.assert_not_awaited()


async def test_policy_failure_preserves_quota_flags_and_limits(client, db_session, monkeypatch):
    user_id = await _create_billing_user(db_session, plan="pro")
    headers = await _auth_headers(db_session, user_id)
    monkeypatch.setattr(entitlement_module, "_quota_authority_active", AsyncMock(return_value=True))
    monkeypatch.setattr(
        quota_policy_service,
        "resolve",
        AsyncMock(side_effect=RuntimeError("policy unavailable")),
    )

    response = await client.get("/config/entitlements", headers=headers)

    assert response.status_code == 200, response.text
    quotas = response.json()["quotas"]
    assert quotas["policy_available"] is False
    assert quotas["authority_available"] is True
    for dimension in QUOTA_DIMENSIONS:
        cell = quotas["dimensions"][dimension]
        assert cell["policy_available"] is False
        assert cell["limit"] == 0


async def test_authority_failure_preserves_policy_lookup_on_shared_session(
    client,
    db_session,
    monkeypatch,
):
    user_id = await _create_billing_user(db_session, plan="pro")
    headers = await _auth_headers(db_session, user_id)
    authority = AsyncMock(return_value=False)
    monkeypatch.setattr(entitlement_module, "_quota_authority_active", authority)

    response = await client.get("/config/entitlements", headers=headers)

    assert response.status_code == 200, response.text
    quotas = response.json()["quotas"]
    assert quotas["authority_available"] is False
    assert quotas["policy_available"] is True
    assert all(
        quotas["dimensions"][dimension]["used"] is None for dimension in QUOTA_DIMENSIONS
    )
    assert quotas["dimensions"]["compilations"]["limit"] == get_plan_quota("pro", "compilations")
    authority.assert_awaited_once()
    assert authority.await_args.args and authority.await_args.args[0] is not None


async def test_entitlement_mutation_is_visible_to_the_next_request_session(client, db_session):
    user_id = await _create_user(db_session, role="user", plan="free")
    headers = await _auth_headers(db_session, user_id)

    before = await client.get("/config/entitlements?include_quotas=false", headers=headers)
    assert before.status_code == 200
    assert before.json()["features"]["cover_letters"] is True

    await entitlement_service.set_matrix_cell("free", "cover_letters", False, db_session)
    disabled = await client.get("/config/entitlements?include_quotas=false", headers=headers)
    assert disabled.status_code == 200
    assert disabled.json()["features"]["cover_letters"] is False

    await entitlement_service.set_role_cell("user", "cover_letters", False, db_session)
    role_disabled = await client.get("/config/entitlements?include_quotas=false", headers=headers)
    assert role_disabled.status_code == 200
    assert role_disabled.json()["features"]["cover_letters"] is False


async def test_quota_policy_mutation_is_visible_to_the_next_request_session(client, db_session):
    user_id = await _create_billing_user(db_session, plan="pro")
    headers = await _auth_headers(db_session, user_id)
    await db_session.execute(
        text("DELETE FROM plan_quota_revisions WHERE sku = 'pro' AND dimension = 'ai_assists'")
    )
    await db_session.execute(
        text("DELETE FROM plan_quota_overrides WHERE sku = 'pro' AND dimension = 'ai_assists'")
    )
    await db_session.commit()
    try:
        await quota_policy_service.update(
            db_session, "pro", "ai_assists", limit=17, version=1, admin_id=user_id,
        )
        response = await client.get("/config/entitlements", headers=headers)
        assert response.status_code == 200, response.text
        assert response.json()["quotas"]["dimensions"]["ai_assists"]["limit"] == 17

        await quota_policy_service.update(
            db_session, "pro", "ai_assists", limit=23, version=2, admin_id=user_id,
        )
        updated = await client.get("/config/entitlements", headers=headers)
        assert updated.status_code == 200, updated.text
        assert updated.json()["quotas"]["dimensions"]["ai_assists"]["limit"] == 23
    finally:
        await db_session.rollback()
        await db_session.execute(
            text("DELETE FROM plan_quota_revisions WHERE sku = 'pro' AND dimension = 'ai_assists'")
        )
        await db_session.execute(
            text("DELETE FROM plan_quota_overrides WHERE sku = 'pro' AND dimension = 'ai_assists'")
        )
        await db_session.commit()


async def test_team_member_config_uses_single_plan_resolution_and_shared_session(
    client,
    db_session,
    monkeypatch,
):
    owner_id = await _create_billing_user(db_session, plan="team")
    member_id = await _create_user(db_session, plan="team_member", status="active")
    await db_session.execute(
        text(
            "INSERT INTO team_seats (id, owner_user_id, member_email, member_user_id, status) "
            "VALUES (:id, :owner_id, :email, :member_id, 'active')"
        ),
        {
            "id": str(uuid.uuid4()),
            "owner_id": owner_id,
            "email": f"test_opt_member_{member_id.replace('-', '')}@example.com",
            "member_id": member_id,
        },
    )
    await db_session.commit()
    headers = await _auth_headers(db_session, member_id)

    state = await entitlement_service.resolve_effective_plan_state(member_id, None)
    assert state.effective_plan == "team"
    assert state.reason == "team_seat_active"

    opened = _install_read_session_counter(monkeypatch)
    resolved = _install_plan_counter(monkeypatch)
    response = await client.get("/config/entitlements", headers=headers)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["plan"] == "team"
    assert body["plan_family"] == "team"
    assert body["plan_sku"] == "team"
    assert body["quotas"]["dimensions"]["compilations"]["limit"] == get_plan_quota("team", "compilations")
    assert len(opened) == 1
    assert len(resolved) == 1


@pytest.mark.parametrize("role", ["admin", "support"])
async def test_config_entitlements_quotas_match_enforcement_for_admin_roles(
    role,
    client,
    db_session,
):
    """Quota display must keep enforcement authority for admin/support rows.

    Product capabilities use product_capability=True (so a stored paid plan is
    evaluated), while quota enforcement resolves with plan=None and therefore
    meters admin/support accounts as Free. The config endpoint must match that
    quota authority for accounts with a stored paid plan.
    """
    user_id = await _create_billing_user(db_session, role=role, plan="pro")
    headers = await _auth_headers(db_session, user_id)

    response = await client.get("/config/entitlements", headers=headers)
    assert response.status_code == 200, response.text
    quotas = response.json()["quotas"]
    for dimension in QUOTA_DIMENSIONS:
        cell = quotas["dimensions"][dimension]
        assert cell["limit"] == get_plan_quota("free", dimension)
        assert cell["window"] == get_plan_quota_window("free", dimension)


async def test_shared_read_scope_rolls_back_aborted_transaction():
    from sqlalchemy import text as sql_text

    scope = entitlement_module.ReadSessionScope()
    session = await scope.get()
    try:
        with pytest.raises(Exception):
            async with entitlement_module._dedicated_read_session(scope) as db:
                await db.execute(sql_text("SELECT 1 / 0"))
        # The scope-owned read connection recovers after the statement error.
        assert (await session.execute(sql_text("SELECT 1"))).scalar_one() == 1
    finally:
        await scope.close()


async def test_effective_snapshot_passes_shared_scope_into_plan_resolver(db_session, monkeypatch):
    user_id = await _create_user(db_session, role="user", plan="pro")
    scope = entitlement_module.ReadSessionScope()
    captured: dict = {}
    real_resolve = entitlement_service.resolve_effective_plan_state

    async def spy(user_id_arg, plan, **kwargs):
        captured["session"] = kwargs.get("session")
        return await real_resolve(user_id_arg, plan, **kwargs)

    monkeypatch.setattr(entitlement_service, "resolve_effective_plan_state", spy)
    try:
        snapshot = await entitlement_service.effective_snapshot(user_id, session=scope)
    finally:
        await scope.close()

    assert snapshot["available"] is True
    # Passing the scope (rather than its raw AsyncSession) lets
    # _dedicated_read_session roll back scope-owned transactions when the
    # resolver catches a database error and returns a fail-closed fallback.
    assert isinstance(captured.get("session"), entitlement_module.ReadSessionScope)


async def test_effective_snapshot_does_not_touch_pending_caller_transaction(db_session):
    user_id = await _create_user(db_session, role="user", plan="free")
    pending_id = str(uuid.uuid4())
    await db_session.execute(
        text(
            "INSERT INTO users (id, email, name, email_verified, subscription_plan, "
            "subscription_status, trial_used) "
            "VALUES (:id, :email, 'Pending Optimization User', true, 'free', 'active', false)"
        ),
        {
            "id": pending_id,
            "email": f"test_opt_pending_{pending_id.replace('-', '')}@example.com",
        },
    )

    snapshot = await entitlement_service.effective_snapshot(user_id, db_session)
    assert snapshot["available"] is True

    row = (
        await db_session.execute(
            text("SELECT id FROM users WHERE id = :id"), {"id": pending_id},
        )
    ).fetchone()
    assert row is not None and str(row[0]) == pending_id
