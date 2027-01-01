"""/me single-query profile dependency: latency and auth failure semantics.

Normal authenticated GET /me must resolve the Better Auth session and only the
response fields from users in one SQL statement, while preserving 401/404
contracts, the legacy JWT migration fallback, request.state.user_id, and the
"preferences only" metadata projection.
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone

import jwt as pyjwt
import pytest
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

_JWT_SECRET = "test_jwt_secret_32chars_minimum_!"


def _make_jwt(user_id: str, *, expired: bool = False) -> str:
    delta = timedelta(hours=-1) if expired else timedelta(hours=1)
    return pyjwt.encode(
        {"sub": user_id, "exp": datetime.now(timezone.utc) + delta},
        _JWT_SECRET,
        algorithm="HS256",
    )


async def _create_user(
    db: AsyncSession,
    *,
    email: str | None = None,
    plan: str = "pro",
    role: str = "user",
    metadata: dict | None = None,
) -> tuple[str, str]:
    user_id = str(uuid.uuid4())
    email = email or f"test_{user_id.replace('-', '')}@example.com"
    await db.execute(
        text(
            "INSERT INTO users (id, email, name, email_verified, subscription_plan, "
            "subscription_status, trial_used, role, user_metadata) "
            "VALUES (:id, :email, 'Me Test', true, :plan, 'active', false, :role, "
            "CAST(:meta AS jsonb)) ON CONFLICT (id) DO NOTHING"
        ),
        {
            "id": user_id,
            "email": email,
            "plan": plan,
            "role": role,
            "meta": json.dumps(metadata) if metadata is not None else None,
        },
    )
    await db.commit()
    return user_id, email


async def _create_session(db: AsyncSession, user_id: str, *, expired: bool = False) -> str:
    token = f"test_sess_{uuid.uuid4().hex}"
    delta = timedelta(hours=-1) if expired else timedelta(days=1)
    await db.execute(
        text(
            'INSERT INTO session (id, "userId", "expiresAt", token) '
            "VALUES (:id, :uid, :exp, :tok)"
        ),
        {
            "id": str(uuid.uuid4()),
            "uid": user_id,
            "exp": datetime.now(timezone.utc) + delta,
            "tok": token,
        },
    )
    await db.commit()
    return token


def _count_executes(monkeypatch) -> list[str]:
    real_execute = AsyncSession.execute
    statements: list[str] = []

    async def _counting_execute(self, statement, *args, **kwargs):
        statements.append(str(statement))
        return await real_execute(self, statement, *args, **kwargs)

    monkeypatch.setattr(AsyncSession, "execute", _counting_execute)
    return statements


@pytest.mark.asyncio
async def test_get_me_normal_session_uses_one_sql_statement(
    client: AsyncClient,
    auth_headers: dict,
    monkeypatch,
):
    statements = _count_executes(monkeypatch)

    response = await client.get("/me", headers=auth_headers)

    assert response.status_code == 200
    assert len(statements) == 1
    sql = statements[0].lower()
    assert "from session" in sql
    assert "from users" in sql
    # No SELECT * and no raw metadata/token columns outside the projection.
    assert "select *" not in sql
    assert set(response.json()) == {"id", "email", "plan", "role", "preferences"}


@pytest.mark.asyncio
async def test_get_me_projects_only_preferences_and_no_sibling_metadata(
    client: AsyncClient,
    db_session: AsyncSession,
):
    user_id, email = await _create_user(
        db_session,
        plan="pro",
        role="support",
        metadata={
            "preferences": {"has_onboarded": True, "theme": "dark"},
            "zotero": "secret-zotero-token",
            "github": "ghp_secret_token",
        },
    )
    token = await _create_session(db_session, user_id)

    response = await client.get("/me", headers={"Authorization": f"Bearer {token}"})

    assert response.status_code == 200
    body = response.json()
    assert body == {
        "id": user_id,
        "email": email,
        "plan": "pro",
        "role": "support",
        "preferences": {"has_onboarded": True, "theme": "dark"},
    }
    assert "secret-zotero-token" not in response.text
    assert "ghp_secret_token" not in response.text


@pytest.mark.asyncio
async def test_get_me_missing_and_invalid_session_returns_401(client: AsyncClient):
    missing = await client.get("/me")
    assert missing.status_code == 401
    assert missing.json()["detail"] == "Authentication required"

    invalid = await client.get(
        "/me",
        headers={"Authorization": "Bearer not_a_real_session_token"},
    )
    assert invalid.status_code == 401
    assert invalid.json()["detail"] == "Authentication required"


@pytest.mark.asyncio
async def test_get_me_expired_session_returns_401(
    client: AsyncClient,
    expired_auth_headers: dict,
):
    response = await client.get("/me", headers=expired_auth_headers)
    assert response.status_code == 401
    assert response.json()["detail"] == "Authentication required"


@pytest.mark.asyncio
async def test_get_me_valid_session_with_missing_user_row_returns_404(
    client: AsyncClient,
    db_session: AsyncSession,
    monkeypatch,
):
    token = await _create_session(db_session, str(uuid.uuid4()))
    statements = _count_executes(monkeypatch)

    response = await client.get("/me", headers={"Authorization": f"Bearer {token}"})

    assert response.status_code == 404
    assert response.json()["detail"] == "User not found"
    assert len(statements) == 1


@pytest.mark.asyncio
async def test_get_me_legacy_jwt_fallback_when_enabled(
    client: AsyncClient,
    db_session: AsyncSession,
    monkeypatch,
):
    import app.middleware.auth_middleware as am

    user_id, email = await _create_user(db_session, plan="pro", role="user")
    jwt_token = _make_jwt(user_id)
    monkeypatch.setattr(am.settings, "LEGACY_JWT_ENABLED", True, raising=False)
    statements = _count_executes(monkeypatch)

    response = await client.get(
        "/me",
        headers={"Authorization": f"Bearer {jwt_token}"},
    )

    assert response.status_code == 200
    assert response.json()["id"] == user_id
    assert response.json()["email"] == email
    # Session miss (combined statement) followed by the legacy users lookup.
    assert len(statements) == 2
    assert "from session" in statements[0].lower()
    assert "from users" in statements[1].lower()
    assert "from session" not in statements[1].lower()


@pytest.mark.asyncio
async def test_get_me_legacy_jwt_rejected_when_disabled(
    client: AsyncClient,
    db_session: AsyncSession,
    monkeypatch,
):
    import app.middleware.auth_middleware as am

    user_id, _ = await _create_user(db_session)
    jwt_token = _make_jwt(user_id)
    monkeypatch.setattr(am.settings, "LEGACY_JWT_ENABLED", False, raising=False)

    response = await client.get(
        "/me",
        headers={"Authorization": f"Bearer {jwt_token}"},
    )

    assert response.status_code == 401
    assert response.json()["detail"] == "Authentication required"


@pytest.mark.asyncio
async def test_get_me_legacy_jwt_with_missing_user_row_returns_404(
    client: AsyncClient,
    monkeypatch,
):
    import app.middleware.auth_middleware as am

    jwt_token = _make_jwt(str(uuid.uuid4()))
    monkeypatch.setattr(am.settings, "LEGACY_JWT_ENABLED", True, raising=False)

    response = await client.get(
        "/me",
        headers={"Authorization": f"Bearer {jwt_token}"},
    )

    assert response.status_code == 404
    assert response.json()["detail"] == "User not found"


@pytest.mark.asyncio
async def test_get_me_session_lookup_db_failure_fails_closed(
    client: AsyncClient,
    auth_headers: dict,
    monkeypatch,
):
    import app.middleware.auth_middleware as am

    monkeypatch.setattr(am.settings, "LEGACY_JWT_ENABLED", False, raising=False)
    real_execute = AsyncSession.execute

    async def _failing_execute(self, statement, *args, **kwargs):
        if "from session" in str(statement).lower():
            raise RuntimeError("simulated database outage")
        return await real_execute(self, statement, *args, **kwargs)

    monkeypatch.setattr(AsyncSession, "execute", _failing_execute)

    response = await client.get("/me", headers=auth_headers)

    assert response.status_code == 401
    assert response.json()["detail"] == "Authentication required"


@pytest.mark.asyncio
async def test_get_me_users_lookup_db_failure_fails_closed(
    client: AsyncClient,
    auth_headers: dict,
    monkeypatch,
):
    import app.middleware.auth_middleware as am

    monkeypatch.setattr(am.settings, "LEGACY_JWT_ENABLED", False, raising=False)
    real_execute = AsyncSession.execute

    async def _failing_execute(self, statement, *args, **kwargs):
        if "from users" in str(statement).lower():
            raise RuntimeError("simulated database outage")
        return await real_execute(self, statement, *args, **kwargs)

    monkeypatch.setattr(AsyncSession, "execute", _failing_execute)

    response = await client.get("/me", headers=auth_headers)

    assert response.status_code == 401
    assert response.json()["detail"] == "Authentication required"


@pytest.mark.asyncio
async def test_get_me_legacy_users_lookup_db_failure_fails_closed(
    client: AsyncClient,
    db_session: AsyncSession,
    monkeypatch,
):
    import app.middleware.auth_middleware as am

    user_id, _ = await _create_user(db_session)
    jwt_token = _make_jwt(user_id)
    monkeypatch.setattr(am.settings, "LEGACY_JWT_ENABLED", True, raising=False)
    real_execute = AsyncSession.execute

    async def _failing_execute(self, statement, *args, **kwargs):
        sql = str(statement).lower()
        if "from users" in sql and "from session" not in sql:
            raise RuntimeError("simulated database outage")
        return await real_execute(self, statement, *args, **kwargs)

    monkeypatch.setattr(AsyncSession, "execute", _failing_execute)

    response = await client.get(
        "/me",
        headers={"Authorization": f"Bearer {jwt_token}"},
    )

    assert response.status_code == 401
    assert response.json()["detail"] == "Authentication required"


@pytest.mark.asyncio
async def test_get_current_user_profile_sets_request_state_user_id(
    db_session: AsyncSession,
):
    from starlette.requests import Request

    from app.middleware.auth_middleware import get_current_user_profile

    user_id, _ = await _create_user(db_session)
    token = await _create_session(db_session, user_id)

    class _Credentials:
        credentials = token

    request = Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/me",
            "query_string": b"",
            "headers": [],
            "scheme": "http",
            "server": ("testserver", 80),
            "client": ("testclient", 123),
        }
    )

    profile = await get_current_user_profile(
        request,
        credentials=_Credentials(),
        db=db_session,
    )

    assert profile.user_id == user_id
    assert request.state.user_id == user_id
