"""Aggregate surface usage instrumentation and admin snapshot (#2083).

Covers the migration/model boundary, ContextVar hooks, middleware recording
(auth, surface allowlist, canonical routes, status classes, fail-open fresh
session), admin-only snapshot, suppression and public API reconciliation.
"""

from __future__ import annotations

import importlib.util
import uuid
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi import FastAPI, HTTPException, Request
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.surface_context import (
    bind_surface_usage_context,
    current_surface_usage_context,
    record_surface_metered_request,
    record_surface_quota_units,
    reset_surface_usage_context,
)
from app.middleware.surface_usage import (
    SurfaceUsageMiddleware,
    canonical_route_path,
    resolve_surface,
    status_class_for,
)
from app.services.developer_key_service import developer_key_service
from app.services.entitlement_service import entitlement_service
from app.services.surface_usage_service import surface_usage_service


def _load_migration(filename: str):
    path = Path(__file__).parents[1] / "alembic" / "versions" / filename
    spec = importlib.util.spec_from_file_location("latexy_surface_migration", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_surface_usage_migration_and_model_boundary():
    migration = _load_migration("0129_surface_usage_daily.py")
    assert migration.revision == "0129_surface_usage_daily"
    assert migration.down_revision == "0124_campaign_cost_reporting"

    from app.database.models import SurfaceUsageDaily

    columns = set(SurfaceUsageDaily.__table__.c.keys())
    assert columns == {
        "id",
        "day",
        "surface",
        "route",
        "status_class",
        "user_id",
        "requests",
        "quota_units",
        "metered_requests",
        "last_request_at",
    }
    # No key/body/IP/UA/device/raw identifier columns exist by design.
    for forbidden in (
        "key_hash",
        "key_prefix",
        "token",
        "body",
        "ip_address",
        "user_agent",
        "device_fingerprint",
    ):
        assert forbidden not in columns
    constraint_names = {constraint.name for constraint in SurfaceUsageDaily.__table__.constraints}
    assert "uq_surface_usage_daily_dimension" in constraint_names
    assert "ck_surface_usage_daily_surface" in constraint_names
    assert "ck_surface_usage_daily_status_class" in constraint_names
    assert "ck_surface_usage_daily_requests_positive" in constraint_names
    index_names = {index.name for index in SurfaceUsageDaily.__table__.indexes}
    assert "idx_surface_usage_daily_surface_day" in index_names


def test_surface_usage_migration_upgrade_and_downgrade_are_additive_and_reversible():
    migration = _load_migration("0129_surface_usage_daily.py")
    calls: list[tuple] = []

    class FakeOp:
        def create_table(self, name, *columns, **kwargs):
            calls.append(("create_table", name, columns, kwargs))

        def create_index(self, name, table_name, columns, **kwargs):
            calls.append(("create_index", name, table_name, columns, kwargs))

        def drop_index(self, name, table_name):
            calls.append(("drop_index", name, table_name))

        def drop_table(self, name):
            calls.append(("drop_table", name))

    migration.op = FakeOp()
    migration.upgrade()
    migration.downgrade()
    assert calls[0][0] == "create_table"
    assert calls[0][1] == "surface_usage_daily"
    arguments = calls[0][2]
    constraint_names = {
        item.name for item in arguments if getattr(item, "name", None) is not None
    }
    assert {
        "ck_surface_usage_daily_surface",
        "ck_surface_usage_daily_status_class",
        "ck_surface_usage_daily_route",
        "ck_surface_usage_daily_requests_positive",
        "ck_surface_usage_daily_quota_units_nonnegative",
        "ck_surface_usage_daily_metered_requests_nonnegative",
        "uq_surface_usage_daily_dimension",
    } <= constraint_names
    assert calls[1] == (
        "create_index",
        "idx_surface_usage_daily_surface_day",
        "surface_usage_daily",
        ["surface", "day"],
        {},
    )
    assert calls[2] == (
        "drop_index",
        "idx_surface_usage_daily_surface_day",
        "surface_usage_daily",
    )
    assert calls[3] == ("drop_table", "surface_usage_daily")


def test_surface_resolution_and_status_classes_are_allowlisted():
    def request(path: str, headers: dict[str, str] | None = None) -> Request:
        raw_headers = [
            (key.lower().encode(), value.encode())
            for key, value in (headers or {}).items()
        ]
        return Request(
            {
                "type": "http",
                "method": "GET",
                "path": path,
                "raw_path": path.encode(),
                "root_path": "",
                "scheme": "http",
                "query_string": b"",
                "headers": raw_headers,
                "client": ("127.0.0.1", 1234),
                "server": ("test", 80),
            }
        )

    assert resolve_surface(request("/api/v1/compile")) == "public_api"
    assert resolve_surface(request("/api/v1")) == "public_api"
    assert resolve_surface(request("/me", {"X-Latexy-Client": "tui"})) == "tui"
    assert (
        resolve_surface(request("/me", {"X-Latexy-Client": "browser_extension"}))
        == "browser_extension"
    )
    assert resolve_surface(request("/me", {"X-Latexy-Client": "spoofed"})) is None
    assert resolve_surface(request("/me")) is None
    assert status_class_for(204) == "2xx"
    assert status_class_for(302) == "3xx"
    assert status_class_for(404) == "4xx"
    assert status_class_for(503) == "5xx"


def test_canonical_route_fallback_removes_raw_identifiers():
    raw = Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/api/v1/resumes/11111111-1111-4111-8111-111111111111/abcdef1234567890abcd",
            "raw_path": b"",
            "root_path": "",
            "scheme": "http",
            "query_string": b"",
            "headers": [],
            "client": ("127.0.0.1", 1234),
            "server": ("test", 80),
        }
    )
    assert canonical_route_path(raw) == "/api/v1/resumes/:id/:id"
    scoped = Request({**raw.scope, "route": SimpleNamespace(path="/api/v1/jobs/{job_id}")})
    assert canonical_route_path(scoped) == "/api/v1/jobs/{job_id}"


def test_surface_context_hooks_increment_only_inside_bound_context():
    token, context = bind_surface_usage_context("tui")
    try:
        assert current_surface_usage_context() is context
        record_surface_quota_units(2)
        record_surface_quota_units(0)
        record_surface_metered_request()
        assert context.quota_units == 2
        assert context.metered_requests == 1
    finally:
        reset_surface_usage_context(token)
    assert current_surface_usage_context() is None
    record_surface_quota_units(5)
    record_surface_metered_request(2)


async def test_developer_key_touch_usage_counts_metered_request():
    api_key = SimpleNamespace(last_used_at=None, request_count=2)
    db = AsyncMock()
    token, context = bind_surface_usage_context("public_api")
    try:
        await developer_key_service.touch_usage(api_key, db)
    finally:
        reset_surface_usage_context(token)
    assert api_key.request_count == 3
    assert api_key.last_used_at is not None
    db.commit.assert_awaited_once()
    assert context.metered_requests == 1


async def test_allowed_quota_consumption_counts_quota_units(monkeypatch):
    monkeypatch.setattr(
        "app.services.entitlement_service._quota_authority_active",
        AsyncMock(return_value=True),
    )
    monkeypatch.setattr(
        entitlement_service,
        "_effective_plan_for_billing_status",
        AsyncMock(side_effect=lambda user_id, plan, **kwargs: plan),
    )

    async def fake_policy(plan: str | None, dimension: str):
        return (None, "month") if plan == "pro" else (10, "day")

    monkeypatch.setattr(
        "app.services.quota_policy_service.resolve_quota_policy",
        fake_policy,
    )
    fake_redis = AsyncMock()
    fake_redis.eval = AsyncMock(return_value=1)
    monkeypatch.setattr(
        "app.core.redis.get_redis_cache_client",
        AsyncMock(return_value=fake_redis),
    )
    token, context = bind_surface_usage_context("tui")
    try:
        ticket = await entitlement_service.consume_quota(
            "compilations", user_id=str(uuid.uuid4()), plan="pro", cost=2
        )
    finally:
        reset_surface_usage_context(token)
    assert ticket.allowed is True
    assert context.quota_units == 2

    fake_redis.eval = AsyncMock(return_value=-1)
    token, context = bind_surface_usage_context("tui")
    try:
        denied = await entitlement_service.consume_quota(
            "compilations", user_id=str(uuid.uuid4()), plan="free", cost=3
        )
    finally:
        reset_surface_usage_context(token)
    assert denied.allowed is False
    assert context.quota_units == 0


def _recording_session_factory(captured: list[dict]) -> object:
    class FakeSession:
        async def execute(self, statement, params=None):
            captured.append({"sql": str(statement), "params": dict(params or {})})

        async def commit(self):
            captured.append({"committed": True})

    @asynccontextmanager
    async def fake_get_session():
        yield FakeSession()

    return fake_get_session


async def test_surface_middleware_records_authenticated_canonical_upsert(monkeypatch):
    import app.database.connection as connection

    captured: list[dict] = []
    monkeypatch.setattr(
        connection,
        "get_async_db_session",
        _recording_session_factory(captured),
    )

    test_app = FastAPI()
    test_app.add_middleware(SurfaceUsageMiddleware)
    user_id = str(uuid.uuid4())

    @test_app.get("/api/v1/items/{item_id}")
    async def get_item(request: Request, item_id: str):
        request.state.user_id = user_id
        record_surface_quota_units(2)
        record_surface_metered_request(1)
        return {"item": item_id}

    @test_app.get("/probe")
    async def probe(request: Request):
        request.state.user_id = user_id
        return {"ok": True}

    @test_app.get("/api/v1/fail")
    async def fail(request: Request):
        request.state.user_id = user_id
        raise HTTPException(status_code=503, detail="nope")

    @test_app.get("/unauthenticated")
    async def unauthenticated():
        return {"ok": True}

    async with AsyncClient(transport=ASGITransport(app=test_app), base_url="http://test") as client:
        response = await client.get("/api/v1/items/12345678-1234-4234-8234-123456789012")
        assert response.status_code == 200
        assert len(captured) == 2
        row = captured[0]["params"]
        assert row["surface"] == "public_api"
        assert row["route"] == "/api/v1/items/{item_id}"
        assert row["status_class"] == "2xx"
        assert row["user_id"] == user_id
        assert row["quota_units"] == 2
        assert row["metered_requests"] == 1
        assert captured[1] == {"committed": True}
        assert "ON CONFLICT (day, surface, route, status_class, user_id)" in captured[0]["sql"]

        captured.clear()
        response = await client.get("/probe", headers={"X-Latexy-Client": "tui"})
        assert response.status_code == 200
        assert captured[0]["params"]["surface"] == "tui"
        assert captured[0]["params"]["route"] == "/probe"

        captured.clear()
        response = await client.get("/probe", headers={"X-Latexy-Client": "browser_extension"})
        assert response.status_code == 200
        assert captured[0]["params"]["surface"] == "browser_extension"

        captured.clear()
        await client.get("/probe")
        await client.get("/probe", headers={"X-Latexy-Client": "not-allowed"})
        await client.get("/unauthenticated", headers={"X-Latexy-Client": "tui"})
        assert captured == []

        captured.clear()
        response = await client.get("/api/v1/fail")
        assert response.status_code == 503
        assert captured[0]["params"]["status_class"] == "5xx"


async def test_surface_middleware_write_failure_is_fail_open(monkeypatch):
    import app.database.connection as connection

    @asynccontextmanager
    async def broken_session():
        raise RuntimeError("database unavailable")
        yield  # pragma: no cover

    monkeypatch.setattr(connection, "get_async_db_session", broken_session)
    test_app = FastAPI()
    test_app.add_middleware(SurfaceUsageMiddleware)

    @test_app.get("/probe")
    async def probe(request: Request):
        request.state.user_id = str(uuid.uuid4())
        return {"ok": True}

    async with AsyncClient(transport=ASGITransport(app=test_app), base_url="http://test") as client:
        response = await client.get("/probe", headers={"X-Latexy-Client": "tui"})
    assert response.status_code == 200
    assert response.json() == {"ok": True}


# --------------------------------------------------------------------------- #
# Admin snapshot integration tests
# --------------------------------------------------------------------------- #


async def _ensure_surface_table(db: AsyncSession) -> None:
    await db.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS surface_usage_daily (
              id UUID PRIMARY KEY,
              day DATE NOT NULL,
              surface VARCHAR(32) NOT NULL,
              route VARCHAR(128) NOT NULL,
              status_class VARCHAR(3) NOT NULL,
              user_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
              requests BIGINT NOT NULL DEFAULT 1,
              quota_units BIGINT NOT NULL DEFAULT 0,
              metered_requests BIGINT NOT NULL DEFAULT 0,
              last_request_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
              CONSTRAINT uq_surface_usage_daily_dimension UNIQUE
                (day, surface, route, status_class, user_id)
            )
            """
        )
    )
    await db.commit()


async def _create_user(
    db: AsyncSession,
    *,
    plan: str,
    role: str = "user",
    is_test_account: bool = False,
) -> str:
    user_id = str(uuid.uuid4())
    await db.execute(
        text(
            "INSERT INTO users (id, email, name, role, email_verified, "
            "subscription_plan, subscription_status, trial_used, is_test_account) "
            "VALUES (:id, :email, 'Surface User', :role, true, :plan, 'active', false, :test)"
        ),
        {
            "id": user_id,
            "email": f"test_surface_{user_id.replace('-', '')}@example.com",
            "role": role,
            "plan": plan,
            "test": is_test_account,
        },
    )
    await db.commit()
    return user_id


async def _session_headers(db: AsyncSession, user_id: str) -> dict[str, str]:
    token = f"test_sess_surface_{uuid.uuid4().hex}"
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


async def _seed_surface_row(
    db: AsyncSession,
    *,
    user_id: str,
    surface: str,
    route: str,
    status_class: str,
    requests: int = 1,
    quota_units: int = 0,
    metered_requests: int = 0,
    day: date | None = None,
    last_request_at: datetime | None = None,
) -> None:
    await db.execute(
        text(
            "INSERT INTO surface_usage_daily "
            "(id, day, surface, route, status_class, user_id, requests, "
            "quota_units, metered_requests, last_request_at) "
            "VALUES (:id, :day, :surface, :route, :status, :uid, :requests, "
            ":quota, :metered, :last)"
        ),
        {
            "id": str(uuid.uuid4()),
            "day": day or datetime.now(timezone.utc).date(),
            "surface": surface,
            "route": route,
            "status": status_class,
            "uid": user_id,
            "requests": requests,
            "quota": quota_units,
            "metered": metered_requests,
            "last": last_request_at or datetime.now(timezone.utc),
        },
    )


async def _cleanup(db: AsyncSession, user_ids: list[str]) -> None:
    if not user_ids:
        return
    await db.execute(
        text("DELETE FROM surface_usage_daily WHERE user_id = ANY(CAST(:ids AS uuid[]))"),
        {"ids": user_ids},
    )
    await db.execute(
        text("DELETE FROM developer_api_keys WHERE user_id = ANY(CAST(:ids AS uuid[]))"),
        {"ids": user_ids},
    )
    await db.execute(
        text("DELETE FROM session WHERE token LIKE 'test_sess_surface_%'"),
    )
    await db.execute(
        text("DELETE FROM users WHERE id = ANY(CAST(:ids AS uuid[]))"),
        {"ids": user_ids},
    )
    await db.commit()


class TestSurfaceAdminSnapshot:
    async def test_admin_snapshot_aggregates_zero_rows_reconciliation_and_privacy(
        self, client: AsyncClient, db_session: AsyncSession
    ):
        await _ensure_surface_table(db_session)
        plan = f"surface_{uuid.uuid4().hex[:8]}"
        user_ids: list[str] = []
        try:
            user_ids = [
                await _create_user(db_session, plan=plan) for _ in range(5)
            ]
            # Two routes on public API with 2xx/4xx/5xx status classes.
            for index, user_id in enumerate(user_ids):
                await _seed_surface_row(
                    db_session,
                    user_id=user_id,
                    surface="public_api",
                    route="/api/v1/compile",
                    status_class="2xx",
                    requests=2,
                    quota_units=1,
                    metered_requests=1,
                )
                if index == 0:
                    await _seed_surface_row(
                        db_session,
                        user_id=user_id,
                        surface="public_api",
                        route="/api/v1/jobs/:id",
                        status_class="4xx",
                        requests=1,
                    )
                    await _seed_surface_row(
                        db_session,
                        user_id=user_id,
                        surface="public_api",
                        route="/api/v1/jobs/:id",
                        status_class="5xx",
                        requests=1,
                    )
            for user_id in user_ids:
                await _seed_surface_row(
                    db_session,
                    user_id=user_id,
                    surface="tui",
                    route="/jobs/submit",
                    status_class="2xx",
                    requests=3,
                    quota_units=2,
                )
                key_id = str(uuid.uuid4())
                await db_session.execute(
                    text(
                        "INSERT INTO developer_api_keys "
                        "(id, user_id, key_hash, key_prefix, name, last_used_at, "
                        "request_count, is_active) "
                        "VALUES (:id, :uid, :hash, :prefix, 'Surface key', :last, :count, true)"
                    ),
                    {
                        "id": key_id,
                        "uid": user_id,
                        "hash": f"secret_hash_{uuid.uuid4().hex}",
                        "prefix": f"lx_sk_SECRET_{uuid.uuid4().hex[:6]}",
                        "last": datetime.now(timezone.utc),
                        "count": 4,
                    },
                )
            await db_session.commit()

            admin_id = await _create_user(db_session, plan="pro", role="admin")
            user_ids.append(admin_id)
            admin_headers = await _session_headers(db_session, admin_id)

            response = await client.get(
                f"/admin/analytics/surface-usage?days=30&plan={plan}",
                headers=admin_headers,
            )
            assert response.status_code == 200, response.text
            payload = response.text
            assert "secret_hash_" not in payload
            assert "lx_sk_SECRET" not in payload
            for user_id in user_ids:
                assert user_id not in payload
            assert "password" not in payload.lower()
            body = response.json()

            assert {row["surface"] for row in body["surfaces"]} == {
                "public_api",
                "browser_extension",
                "tui",
            }
            by_surface = {row["surface"]: row for row in body["surfaces"]}
            api = by_surface["public_api"]
            assert api["active_users"] == 5
            assert api["active_accounts_clients"] == 5
            assert api["requests"] == 12  # 5*2 2xx + 1 4xx + 1 5xx
            assert api["requests_2xx"] == 10
            assert api["requests_4xx"] == 1
            assert api["requests_5xx"] == 1
            assert api["errors"] == 2
            assert api["error_rate"] == round(2 / 12 * 100, 2)
            assert api["quota_units"] == 5
            assert api["metered_requests"] == 5
            assert api["enabled_keys"] == 5
            assert api["active_keys"] == 5
            assert api["by_route"][0]["route"] == "/api/v1/compile"
            assert all(row["route"] != "/api/v1/jobs/123" for row in api["by_route"])
            assert len(api["by_route"]) <= 50

            tui = by_surface["tui"]
            assert tui["active_users"] == 5
            assert tui["active_accounts_clients"] == 5
            assert tui["requests"] == 15
            assert tui["quota_units"] == 10
            assert tui["metered_requests"] == 0
            assert tui["active_keys"] == 0 and tui["enabled_keys"] == 0

            extension = by_surface["browser_extension"]
            assert extension["suppressed"] is False
            assert extension["requests"] == 0
            assert extension["active_users"] == 0
            assert extension["by_route"] == []
            assert extension["last_activity"] is None

            reconciliation = body["public_api_reconciliation"]
            assert reconciliation["suppressed"] is False
            assert reconciliation["lifetime_authorization_successes"] == 20
            assert reconciliation["surface_requests"] == 12
            assert reconciliation["unattributed_lifetime_requests"] == 8
            assert reconciliation["history_complete"] is False
            assert reconciliation["backfilled"] is False

            # Plan filter isolates another plan (no rows -> zero surfaces).
            other = await client.get(
                "/admin/analytics/surface-usage?days=30&plan=not_the_surface_plan",
                headers=admin_headers,
            )
            assert other.status_code == 200
            assert all(row["requests"] == 0 for row in other.json()["surfaces"])
            # Surface filter only returns the requested surface.
            tui_only = await client.get(
                f"/admin/analytics/surface-usage?days=30&plan={plan}&surface=tui",
                headers=admin_headers,
            )
            assert [row["surface"] for row in tui_only.json()["surfaces"]] == ["tui"]
            # Invalid enum is a 422.
            invalid = await client.get(
                "/admin/analytics/surface-usage?surface=web",
                headers=admin_headers,
            )
            assert invalid.status_code == 422
            # Non-admin denied.
            non_admin = await _create_user(db_session, plan=plan)
            user_ids.append(non_admin)
            denied = await client.get(
                "/admin/analytics/surface-usage",
                headers=await _session_headers(db_session, non_admin),
            )
            assert denied.status_code == 403
        finally:
            await _cleanup(db_session, user_ids)

    async def test_small_surface_cohort_is_suppressed_and_internal_excluded(
        self, db_session: AsyncSession
    ):
        await _ensure_surface_table(db_session)
        plan = f"surface_small_{uuid.uuid4().hex[:8]}"
        user_ids: list[str] = []
        try:
            user_id = await _create_user(db_session, plan=plan)
            user_ids.append(user_id)
            await _seed_surface_row(
                db_session,
                user_id=user_id,
                surface="public_api",
                route="/api/v1/compile",
                status_class="2xx",
                requests=3,
                quota_units=2,
                metered_requests=1,
            )
            await _seed_surface_row(
                db_session,
                user_id=user_id,
                surface="tui",
                route="/jobs/submit",
                status_class="2xx",
                requests=1,
            )
            internal_user = await _create_user(
                db_session, plan=plan, is_test_account=True
            )
            user_ids.append(internal_user)
            await _seed_surface_row(
                db_session,
                user_id=internal_user,
                surface="tui",
                route="/jobs/submit",
                status_class="2xx",
                requests=10,
            )
            await db_session.commit()

            snapshot = await surface_usage_service.admin_snapshot(
                db_session, days=30, plan=plan, include_internal=False
            )
            by_surface = {row["surface"]: row for row in snapshot["surfaces"]}
            assert by_surface["public_api"]["suppressed"] is True
            assert by_surface["public_api"]["requests"] is None
            assert by_surface["public_api"]["active_users"] is None
            assert by_surface["public_api"]["by_route"] == []
            assert by_surface["tui"]["suppressed"] is True
            assert by_surface["tui"]["requests"] is None
            assert snapshot["public_api_reconciliation"]["suppressed"] is True
            assert snapshot["public_api_reconciliation"]["lifetime_authorization_successes"] is None

            included = await surface_usage_service.admin_snapshot(
                db_session, days=30, plan=plan, include_internal=True
            )
            included_tui = {row["surface"]: row for row in included["surfaces"]}["tui"]
            assert included_tui["suppressed"] is True
            # 2 active users (one internal) is still below the privacy floor.
            assert included_tui["active_users"] is None

            # Five real users make the surface visible; internal accounts stay
            # excluded from the default aggregate.
            more_users = [
                await _create_user(db_session, plan=plan) for _ in range(4)
            ]
            user_ids.extend(more_users)
            for extra in more_users:
                await _seed_surface_row(
                    db_session,
                    user_id=extra,
                    surface="tui",
                    route="/jobs/submit",
                    status_class="2xx",
                    requests=1,
                )
            await db_session.commit()
            visible = await surface_usage_service.admin_snapshot(
                db_session, days=30, plan=plan, include_internal=False
            )
            tui_row = {row["surface"]: row for row in visible["surfaces"]}["tui"]
            assert tui_row["suppressed"] is False
            assert tui_row["active_users"] == 5
            assert tui_row["requests"] == 5
        finally:
            await _cleanup(db_session, user_ids)
