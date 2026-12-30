"""Tenant branding completion checklist and platform aggregate (issue #2154).

Covers the shared completion definition (logo, primary color, configured plus
verified custom domain), the tenant-admin checklist, the platform-admin-only
aggregate, five-tenant suppression, privacy-safe payloads, and the migration
that records when branding was last saved.
"""

from __future__ import annotations

import importlib.util
import json
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from httpx import AsyncClient
from sqlalchemy import DateTime, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.tenant_routes import (
    TenantCreate,
    TenantUpdate,
    create_tenant,
    update_tenant,
    verify_domain,
)
from app.database.models import Tenant
from app.services.tenant_branding_service import (
    BRANDING_DEFINITIONS,
    BRANDING_FIELDS,
    BRANDING_NOTES,
    MIN_GROUP_SIZE,
    branding_adoption_report,
    branding_summary,
)

# ── Migration and model contract ─────────────────────────────────────────────


def _migration():
    path = (
        Path(__file__).parents[1]
        / "alembic"
        / "versions"
        / "0114_tenant_branding_updated_at.py"
    )
    spec = importlib.util.spec_from_file_location("tenant_branding_migration", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_migration_chains_from_entitlement_matrix_and_is_nullable():
    migration = _migration()
    calls: list[tuple] = []

    class FakeOp:
        def add_column(self, table: str, column) -> None:
            calls.append(("add_column", table, column.name, column.nullable, column.type))

        def drop_column(self, table: str, column: str) -> None:
            calls.append(("drop_column", table, column))

    migration.op = FakeOp()
    migration.upgrade()
    assert migration.revision == "0114_tenant_branding_updated_at"
    assert migration.down_revision == "0113_entitlement_matrix"
    assert len(calls) == 1
    kind, table, name, nullable, column_type = calls[0]
    assert (kind, table, name, nullable) == (
        "add_column",
        "tenants",
        "branding_updated_at",
        True,
    )
    assert isinstance(column_type, DateTime)
    assert column_type.timezone is True

    calls.clear()
    migration.downgrade()
    assert calls == [("drop_column", "tenants", "branding_updated_at")]


def test_tenant_model_declares_nullable_branding_timestamp():
    column = Tenant.__table__.c["branding_updated_at"]
    assert column.nullable is True
    assert isinstance(column.type, DateTime)
    assert column.type.timezone is True


# ── Shared completion definition / tenant checklist ──────────────────────────


def _tenant(
    *,
    logo_url=None,
    primary_color=None,
    custom_domain=None,
    domain_verified_at=None,
    branding_updated_at=None,
):
    return SimpleNamespace(
        logo_url=logo_url,
        primary_color=primary_color,
        custom_domain=custom_domain,
        domain_verified_at=domain_verified_at,
        branding_updated_at=branding_updated_at,
    )


def test_checklist_definitions_and_empty_tenant():
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    summary = branding_summary(_tenant(), now=now)

    assert summary["definitions"] == BRANDING_DEFINITIONS
    assert set(summary["definitions"]) == set(BRANDING_FIELDS)
    assert summary["total_fields"] == 3
    assert summary["completed_fields"] == []
    assert summary["missing_fields"] == ["logo_url", "primary_color", "custom_domain"]
    assert summary["completed_count"] == 0
    assert summary["completion_percent"] == 0.0
    assert summary["fully_complete"] is False
    assert summary["last_updated"] is None
    assert summary["notes"] == list(BRANDING_NOTES)
    assert "name-only" in summary["notes"][0]
    assert summary["generated_at"] == now.isoformat()
    assert summary["fields"]["custom_domain"] == {
        "complete": False,
        "configured": False,
        "verified": False,
    }


def test_checklist_domain_configured_unverified_is_not_complete():
    updated = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
    summary = branding_summary(
        _tenant(
            logo_url="https://cdn.example.com/logo.png",
            primary_color="#112233",
            custom_domain="careers.example.edu",
            domain_verified_at=None,
            branding_updated_at=updated,
        )
    )
    assert summary["completed_fields"] == ["logo_url", "primary_color"]
    assert summary["missing_fields"] == ["custom_domain"]
    assert summary["completion_percent"] == 66.67
    assert summary["fully_complete"] is False
    assert summary["last_updated"] == updated.isoformat()
    assert summary["fields"]["custom_domain"]["configured"] is True
    assert summary["fields"]["custom_domain"]["verified"] is False
    assert summary["fields"]["custom_domain"]["complete"] is False


def test_checklist_verified_domain_and_all_fields_complete():
    verified_at = datetime(2026, 1, 3, tzinfo=timezone.utc)
    summary = branding_summary(
        _tenant(
            logo_url="https://cdn.example.com/logo.png",
            primary_color="#112233",
            custom_domain="careers.example.edu",
            domain_verified_at=verified_at,
            branding_updated_at=verified_at,
        )
    )
    assert summary["completed_fields"] == [
        "logo_url",
        "primary_color",
        "custom_domain",
    ]
    assert summary["missing_fields"] == []
    assert summary["completion_percent"] == 100.0
    assert summary["fully_complete"] is True
    assert summary["fields"]["custom_domain"] == {
        "complete": True,
        "configured": True,
        "verified": True,
    }


def test_checklist_treats_blank_values_as_missing():
    summary = branding_summary(
        _tenant(
            logo_url="   ",
            primary_color="",
            custom_domain="  ",
        )
    )
    assert summary["completed_fields"] == []
    assert summary["missing_fields"] == list(BRANDING_FIELDS)


def test_checklist_is_compatible_with_mocked_tenant_spec():
    mocked = MagicMock(spec=Tenant)
    summary = branding_summary(mocked)
    assert summary["completed_fields"] == []
    assert summary["last_updated"] is None


# ── Tenant route behavior (mocked DB) ────────────────────────────────────────


def _route_tenant(**overrides) -> MagicMock:
    tenant = MagicMock(spec=Tenant)
    tenant.id = str(uuid.uuid4())
    tenant.slug = f"test-branding-{uuid.uuid4().hex[:12]}"
    tenant.name = "Branding Route Tenant"
    tenant.owner_id = str(uuid.uuid4())
    tenant.logo_url = None
    tenant.primary_color = None
    tenant.custom_domain = None
    tenant.domain_verified_at = None
    tenant.plan_id = "agency"
    tenant.max_members = 50
    tenant.active = True
    tenant.created_at = datetime(2026, 1, 1, tzinfo=timezone.utc)
    tenant.branding_updated_at = None
    for key, value in overrides.items():
        setattr(tenant, key, value)
    return tenant


def _route_db() -> AsyncMock:
    db = AsyncMock(spec=AsyncSession)
    db.add = MagicMock()
    db.commit = AsyncMock()
    db.refresh = AsyncMock()
    db.rollback = AsyncMock()
    return db


async def test_create_tenant_sets_initial_branding_timestamp():
    owner_id = str(uuid.uuid4())
    db = AsyncMock(spec=AsyncSession)
    provisioner = MagicMock()
    provisioner.one_or_none.return_value = SimpleNamespace(
        role="admin", subscription_plan="pro"
    )
    owned_count = MagicMock()
    owned_count.scalar.return_value = 0
    existing_slug = MagicMock()
    existing_slug.scalar_one_or_none.return_value = None
    db.execute = AsyncMock(side_effect=[provisioner, owned_count, existing_slug])
    added: list[object] = []
    db.add = MagicMock(side_effect=added.append)

    async def assign_id():
        tenant = next(obj for obj in added if isinstance(obj, Tenant))
        tenant.id = str(uuid.uuid4())

    db.flush = AsyncMock(side_effect=assign_id)

    async def refresh_tenant(tenant):
        tenant.id = tenant.id or str(uuid.uuid4())
        tenant.created_at = datetime.now(timezone.utc)
        tenant.active = True
        tenant.max_members = 50
        tenant.plan_id = "agency"

    db.refresh = AsyncMock(side_effect=refresh_tenant)
    before = datetime.now(timezone.utc)
    with patch("app.api.tenant_routes.invalidate_tenant_cache", new=AsyncMock()):
        response = await create_tenant(
            body=TenantCreate(
                name="Created Branding Tenant",
                slug="test-branding-created",
            ),
            db=db,
            user_id=owner_id,
        )
    tenant = next(obj for obj in added if isinstance(obj, Tenant))
    assert isinstance(tenant.branding_updated_at, datetime)
    assert tenant.branding_updated_at >= before
    assert response.branding.last_updated == tenant.branding_updated_at.isoformat()
    assert response.branding.completed_fields == []
    assert response.branding.notes == list(BRANDING_NOTES)


async def test_update_tenant_sets_branding_timestamp_only_on_branding_change():
    original = datetime(2020, 1, 1, tzinfo=timezone.utc)
    tenant = _route_tenant(branding_updated_at=original)
    db = _route_db()
    with (
        patch(
            "app.api.tenant_routes._require_tenant_owner_or_admin",
            new=AsyncMock(return_value=tenant),
        ),
        patch("app.api.tenant_routes.invalidate_tenant_cache", new=AsyncMock()),
    ):
        renamed = await update_tenant(
            tenant_id=tenant.id,
            body=TenantUpdate(name="Renamed Only"),
            db=db,
            user_id=tenant.owner_id,
        )
        assert renamed.name == "Renamed Only"
        assert tenant.branding_updated_at == original
        assert renamed.branding.last_updated == original.isoformat()

        noop = await update_tenant(
            tenant_id=tenant.id,
            body=TenantUpdate(logo_url=None, primary_color=None, custom_domain=None),
            db=db,
            user_id=tenant.owner_id,
        )
        assert tenant.branding_updated_at == original
        assert noop.branding.last_updated == original.isoformat()

        saved = await update_tenant(
            tenant_id=tenant.id,
            body=TenantUpdate(
                logo_url="https://cdn.example.com/logo.png",
                primary_color="#112233",
            ),
            db=db,
            user_id=tenant.owner_id,
        )
        first_stamp = tenant.branding_updated_at
        assert isinstance(first_stamp, datetime)
        assert first_stamp > original
        assert saved.branding.completed_fields == ["logo_url", "primary_color"]
        assert saved.branding.missing_fields == ["custom_domain"]
        assert saved.branding.last_updated == first_stamp.isoformat()

        # Re-saving identical branding values or PATCHing only the name/active
        # flag must not rewrite the completion timestamp.
        resaved = await update_tenant(
            tenant_id=tenant.id,
            body=TenantUpdate(
                logo_url="https://cdn.example.com/logo.png",
                primary_color="#112233",
            ),
            db=db,
            user_id=tenant.owner_id,
        )
        assert tenant.branding_updated_at == first_stamp
        assert resaved.branding.last_updated == first_stamp.isoformat()

        renamed_again = await update_tenant(
            tenant_id=tenant.id,
            body=TenantUpdate(name="Renamed Again"),
            db=db,
            user_id=tenant.owner_id,
        )
        assert renamed_again.name == "Renamed Again"
        assert tenant.branding_updated_at == first_stamp

        deactivated = await update_tenant(
            tenant_id=tenant.id,
            body=TenantUpdate(active=False),
            db=db,
            user_id=tenant.owner_id,
        )
        assert tenant.branding_updated_at == first_stamp
        assert deactivated.active is False
        assert deactivated.branding.last_updated == first_stamp.isoformat()

        # An actual branding value change still advances the timestamp.
        tenant.branding_updated_at = original
        recolored = await update_tenant(
            tenant_id=tenant.id,
            body=TenantUpdate(primary_color="#445566"),
            db=db,
            user_id=tenant.owner_id,
        )
        assert tenant.branding_updated_at > original
        assert recolored.branding.last_updated == tenant.branding_updated_at.isoformat()
        assert recolored.primary_color == "#445566"


async def test_verify_domain_response_includes_updated_branding_checklist():
    tenant = _route_tenant(
        logo_url="https://cdn.example.com/logo.png",
        primary_color="#112233",
        custom_domain="verify.example.edu",
    )
    db = _route_db()
    with (
        patch(
            "app.api.tenant_routes._require_tenant_owner_or_admin",
            new=AsyncMock(return_value=tenant),
        ),
        patch(
            "app.api.tenant_routes.guarded_async_client",
            return_value=_dns_context(f"latexy-verify={tenant.id}"),
        ),
        patch("app.api.tenant_routes.invalidate_tenant_cache", new=AsyncMock()),
    ):
        result = await verify_domain(
            tenant_id=tenant.id, db=db, user_id=tenant.owner_id
        )
    assert result["verified"] is True
    assert result["branding"]["completed_fields"] == [
        "logo_url",
        "primary_color",
        "custom_domain",
    ]
    assert result["branding"]["fully_complete"] is True
    assert result["branding"]["last_updated"] is not None
    assert tenant.branding_updated_at is not None


# ── Aggregate service (pure rows, suppression, privacy) ──────────────────────


class _FakeResult:
    def __init__(self, rows):
        self._rows = rows

    def all(self):
        return list(self._rows)


class _FakeDb:
    def __init__(self, rows):
        self._rows = rows
        self.queries = []

    async def execute(self, query):
        self.queries.append(query)
        return _FakeResult(self._rows)


async def test_aggregate_suppresses_overall_when_total_below_five():
    rows = [
        ("plan_a", "https://cdn.example.com/a.png", "#111111", None, None),
        ("plan_a", None, "#222222", None, None),
        ("plan_b", None, None, "a.example.edu", None),
        ("plan_b", None, None, None, None),
    ]
    report = await branding_adoption_report(
        _FakeDb(rows), now=datetime(2026, 1, 1, tzinfo=timezone.utc)
    )
    assert report["minimum_group_size"] == MIN_GROUP_SIZE == 5
    assert report["suppressed"] is True
    assert report["totals"] is None
    assert report["plans"] == []
    assert report["suppressed_plan_groups"] == 2
    assert report["suppression"]["totals_suppressed"] is True
    assert "plan_a" not in json.dumps(report)
    assert "plan_b" not in json.dumps(report)


async def test_aggregate_by_field_and_plan_suppresses_small_plan_groups():
    verified = datetime(2026, 1, 1, tzinfo=timezone.utc)
    rows = [
        # plan_big: 5 tenants, 3 logos, 4 colors, 2 configured+verified domains
        ("plan_big", "https://SECRET_LOGO_1.example/a.png", "#111111", "SECRET_DOMAIN_1.example.edu", verified),
        ("plan_big", "https://SECRET_LOGO_2.example/a.png", "#222222", "SECRET_DOMAIN_2.example.edu", verified),
        ("plan_big", "https://SECRET_LOGO_3.example/a.png", "#333333", "unverified.example.edu", None),
        ("plan_big", None, "#444444", None, None),
        ("plan_big", None, None, None, None),
        # plan_small: 4 tenants must be withheld entirely
        ("plan_small", "https://x.example/a.png", "#111111", None, None),
        ("plan_small", None, "#222222", None, None),
        ("plan_small", None, None, None, None),
        ("plan_small", None, None, None, None),
        # plan_tiny: 1 tenant keeps the combined hidden population at 5 so
        # complementary suppression does not need to hide plan_big.
        ("plan_tiny", None, None, None, None),
    ]
    report = await branding_adoption_report(
        _FakeDb(rows), now=datetime(2026, 1, 1, tzinfo=timezone.utc)
    )
    assert report["suppressed"] is False
    assert report["suppressed_plan_groups"] == 2
    assert [plan["plan_id"] for plan in report["plans"]] == ["plan_big"]

    plan = report["plans"][0]
    assert plan["suppressed"] is False
    assert plan["tenants"] == 5
    assert plan["fields"]["logo_url"]["complete"] == 3
    assert plan["fields"]["logo_url"]["incomplete"] == 2
    assert plan["fields"]["logo_url"]["complete_percent"] == 60.0
    assert plan["fields"]["logo_url"]["incomplete_percent"] == 40.0
    assert plan["fields"]["primary_color"]["complete"] == 4
    assert plan["fields"]["custom_domain"]["complete"] == 2
    assert plan["fields"]["custom_domain"]["configured"] == 3
    assert plan["fields"]["custom_domain"]["verified"] == 2
    assert plan["fields"]["custom_domain"]["complete_percent"] == 40.0
    assert plan["fully_complete"] == 2
    assert plan["fully_complete_percent"] == 40.0

    totals = report["totals"]
    assert totals["tenants"] == 10
    assert totals["fields"]["logo_url"]["complete"] == 4
    assert totals["fields"]["primary_color"]["complete"] == 6
    assert totals["fields"]["custom_domain"]["complete"] == 2

    serialized = json.dumps(report)
    assert "plan_small" not in serialized
    assert "plan_tiny" not in serialized
    for secret in (
        "SECRET_LOGO_1.example",
        "SECRET_DOMAIN_1.example.edu",
        "unverified.example.edu",
    ):
        assert secret not in serialized


async def test_aggregate_complementary_suppression_hides_smallest_visible_group():
    # One visible plan (5) plus suppressed plans totaling 4 would let a caller
    # subtract the visible row from totals to recover the suppressed population.
    # The visible group must be withheld too, leaving a hidden remainder >= 5.
    rows = []
    for index in range(5):
        rows.append(("plan_visible", "https://SECRET_VISIBLE.example/a.png", "#111111", None, None))
    for index in range(4):
        rows.append(("plan_small", None, "#222222" if index == 0 else None, None, None))
    report = await branding_adoption_report(
        _FakeDb(rows), now=datetime(2026, 1, 1, tzinfo=timezone.utc)
    )
    assert report["suppressed"] is False
    assert report["plans"] == []
    assert report["suppressed_plan_groups"] == 2
    assert report["suppression"]["suppressed_plan_groups"] == 2
    assert report["totals"] is not None
    assert report["totals"]["tenants"] == 9
    serialized = json.dumps(report)
    assert "plan_visible" not in serialized
    assert "plan_small" not in serialized
    assert "SECRET_VISIBLE.example" not in serialized
    assert "additional smallest visible plan groups" in report["suppression"]["rule"]


async def test_aggregate_complementary_suppression_picks_smallest_visible_group():
    rows = []
    for _ in range(7):
        rows.append(("plan_large", None, None, None, None))
    for _ in range(5):
        rows.append(("plan_medium", None, None, None, None))
    for _ in range(4):
        rows.append(("plan_small", None, None, None, None))
    report = await branding_adoption_report(
        _FakeDb(rows), now=datetime(2026, 1, 1, tzinfo=timezone.utc)
    )
    # Hidden population 4 < 5: hide the smallest visible group (plan_medium,
    # 5 tenants) rather than plan_large (7 tenants), leaving remainder 9 >= 5.
    assert [plan["plan_id"] for plan in report["plans"]] == ["plan_large"]
    assert report["suppressed_plan_groups"] == 2
    assert report["totals"]["tenants"] == 16
    assert report["totals"]["tenants"] - sum(plan["tenants"] for plan in report["plans"]) == 9


async def test_aggregate_multiple_suppressed_plans_totaling_five_may_keep_totals():
    rows = []
    for _ in range(5):
        rows.append(("plan_one", None, None, None, None))
    for _ in range(5):
        rows.append(("plan_two", None, None, None, None))
    for _ in range(3):
        rows.append(("plan_suppressed_a", None, None, None, None))
    for _ in range(2):
        rows.append(("plan_suppressed_b", None, None, None, None))
    report = await branding_adoption_report(
        _FakeDb(rows), now=datetime(2026, 1, 1, tzinfo=timezone.utc)
    )
    assert [plan["plan_id"] for plan in report["plans"]] == ["plan_one", "plan_two"]
    assert report["suppressed_plan_groups"] == 2
    assert report["totals"]["tenants"] == 15
    serialized = json.dumps(report)
    assert "plan_suppressed_a" not in serialized
    assert "plan_suppressed_b" not in serialized


async def test_aggregate_internal_filter_parameter_is_applied():
    db = _FakeDb([])
    report = await branding_adoption_report(db, include_internal=True)
    assert report["suppressed"] is True
    assert report["totals"] is None
    assert report["include_internal"] is True
    assert len(db.queries) == 1


# ── DB-backed helpers ─────────────────────────────────────────────────────────


async def _create_user(
    db: AsyncSession,
    *,
    role: str = "user",
    plan: str = "pro",
    is_test_account: bool = False,
) -> str:
    user_id = str(uuid.uuid4())
    await db.execute(
        text(
            "INSERT INTO users (id, email, name, role, email_verified, "
            "subscription_plan, subscription_status, trial_used, is_test_account) "
            "VALUES (:id, :email, 'Branding Owner', :role, true, :plan, 'active', false, :is_test)"
        ),
        {
            "id": user_id,
            "email": f"test_branding_{uuid.uuid4().hex}@example.com",
            "role": role,
            "plan": plan,
            "is_test": is_test_account,
        },
    )
    await db.commit()
    return user_id


async def _session_headers(db: AsyncSession, user_id: str) -> dict[str, str]:
    token = f"test_sess_branding_{uuid.uuid4().hex}"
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


async def _insert_tenant(
    db: AsyncSession,
    *,
    owner_id: str,
    plan_id: str,
    logo_url: str | None = None,
    primary_color: str | None = None,
    custom_domain: str | None = None,
    domain_verified_at: datetime | None = None,
    active: bool = True,
    branding_updated_at: datetime | None = None,
    name: str | None = None,
    slug: str | None = None,
) -> str:
    tenant_id = str(uuid.uuid4())
    await db.execute(
        text(
            "INSERT INTO tenants (id, slug, name, owner_id, plan_id, max_members, active, "
            "logo_url, primary_color, custom_domain, domain_verified_at, branding_updated_at) "
            "VALUES (:id, :slug, :name, :owner, :plan, 50, :active, :logo, :color, "
            ":domain, :verified, :updated)"
        ),
        {
            "id": tenant_id,
            "slug": slug or f"test-branding-{uuid.uuid4().hex[:16]}",
            "name": name or "Branding Test Tenant",
            "owner": owner_id,
            "plan": plan_id,
            "active": active,
            "logo": logo_url,
            "color": primary_color,
            "domain": custom_domain,
            "verified": domain_verified_at,
            "updated": branding_updated_at,
        },
    )
    await db.commit()
    return tenant_id


async def _seed_sacrificial_visible_plan(db: AsyncSession) -> str:
    """Keep target plans visible if shared CI data already has hidden groups.

    Top-level totals include any pre-existing active plan groups below the
    minimum size, which triggers complementary suppression of the smallest
    visible plan. A lexicographically first five-tenant plan absorbs that
    suppression instead of the unique plan under test.
    """

    owner_id = await _create_user(db)
    plan_id = f"000000-branding-helper-{uuid.uuid4().hex[:8]}"
    for _ in range(5):
        await _insert_tenant(db, owner_id=owner_id, plan_id=plan_id)
    return owner_id


async def _cleanup_users(db: AsyncSession, user_ids: list[str]) -> None:
    for user_id in user_ids:
        await db.execute(
            text('DELETE FROM session WHERE "userId" = :uid'), {"uid": user_id}
        )
        await db.execute(text("DELETE FROM users WHERE id = :uid"), {"uid": user_id})
    await db.commit()


def _dns_context(txt_value: str) -> MagicMock:
    response = MagicMock()
    response.raise_for_status = MagicMock()
    response.json.return_value = {"Answer": [{"type": 16, "data": f'"{txt_value}"'}]}
    client = AsyncMock()
    client.get = AsyncMock(return_value=response)
    context = MagicMock()
    context.__aenter__ = AsyncMock(return_value=client)
    context.__aexit__ = AsyncMock(return_value=None)
    return context


# ── Authz ─────────────────────────────────────────────────────────────────────


async def test_admin_branding_endpoint_requires_platform_admin(
    client: AsyncClient,
    db_session: AsyncSession,
    auth_headers: dict[str, str],
):
    anonymous = await client.get("/admin/tenants/branding")
    assert anonymous.status_code == 401

    forbidden = await client.get("/admin/tenants/branding", headers=auth_headers)
    assert forbidden.status_code == 403

    admin_id = await _create_user(db_session, role="admin")
    try:
        admin_headers = await _session_headers(db_session, admin_id)
        allowed = await client.get("/admin/tenants/branding", headers=admin_headers)
        assert allowed.status_code == 200, allowed.text
        body = allowed.json()
        assert body["minimum_group_size"] == 5
        assert "definitions" in body
        assert "plans" in body
        assert "suppressed_plan_groups" in body
    finally:
        await _cleanup_users(db_session, [admin_id])


# ── DB-backed checklist + aggregate ──────────────────────────────────────────


async def test_tenant_checklist_and_aggregate_update_after_saves(
    client: AsyncClient,
    db_session: AsyncSession,
):
    owner_id = await _create_user(db_session)
    admin_id = await _create_user(db_session, role="admin")
    helper_owner_id = await _seed_sacrificial_visible_plan(db_session)
    plan_id = f"branding_plan_{uuid.uuid4().hex[:10]}"
    tenant_ids: list[str] = []
    try:
        for _ in range(5):
            tenant_ids.append(
                await _insert_tenant(db_session, owner_id=owner_id, plan_id=plan_id)
            )
        owner_headers = await _session_headers(db_session, owner_id)
        admin_headers = await _session_headers(db_session, admin_id)

        # Tenant-admin checklist is attached to TenantResponse.
        mine = await client.get("/tenants/my", headers=owner_headers)
        assert mine.status_code == 200, mine.text
        listed = next(item for item in mine.json() if item["id"] == tenant_ids[0])
        assert listed["branding"]["definitions"] == BRANDING_DEFINITIONS
        assert listed["branding"]["completed_fields"] == []
        assert listed["branding"]["completion_percent"] == 0.0
        assert listed["branding"]["last_updated"] is None

        initial = await client.get("/admin/tenants/branding", headers=admin_headers)
        assert initial.status_code == 200, initial.text
        initial_plan = next(
            plan for plan in initial.json()["plans"] if plan["plan_id"] == plan_id
        )
        assert initial_plan["tenants"] == 5
        assert initial_plan["fields"]["logo_url"]["complete"] == 0

        # Save logo and color through the tenant PATCH route.
        with patch(
            "app.api.tenant_routes.invalidate_tenant_cache", new=AsyncMock()
        ):
            first_update = await update_tenant(
                tenant_id=tenant_ids[0],
                body=TenantUpdate(
                    logo_url="https://cdn.example.com/brand-logo.png",
                    primary_color="#123456",
                ),
                db=db_session,
                user_id=owner_id,
            )
        assert first_update.branding.completed_fields == [
            "logo_url",
            "primary_color",
        ]
        assert first_update.branding.missing_fields == ["custom_domain"]
        assert first_update.branding.completion_percent == 66.67
        assert first_update.branding.last_updated is not None
        stamp_row = await db_session.execute(
            text("SELECT branding_updated_at FROM tenants WHERE id = :id"),
            {"id": tenant_ids[0]},
        )
        assert stamp_row.scalar_one() is not None

        # Refetching the tenant list reflects the saved checklist immediately.
        refreshed = await client.get("/tenants/my", headers=owner_headers)
        assert refreshed.status_code == 200, refreshed.text
        refreshed_tenant = next(
            item for item in refreshed.json() if item["id"] == tenant_ids[0]
        )
        assert refreshed_tenant["branding"]["completed_fields"] == [
            "logo_url",
            "primary_color",
        ]
        assert refreshed_tenant["branding"]["completion_percent"] == 66.67
        assert (
            refreshed_tenant["branding"]["last_updated"]
            == first_update.branding.last_updated
        )

        after_branding = await client.get(
            "/admin/tenants/branding", headers=admin_headers
        )
        plan_after_branding = next(
            plan
            for plan in after_branding.json()["plans"]
            if plan["plan_id"] == plan_id
        )
        assert plan_after_branding["fields"]["logo_url"]["complete"] == 1
        assert plan_after_branding["fields"]["primary_color"]["complete"] == 1
        assert plan_after_branding["fields"]["custom_domain"]["complete"] == 0

        # Configure a custom domain on a second tenant: configured but unverified.
        domain = f"branding-{uuid.uuid4().hex[:10]}.example.edu"
        with patch(
            "app.api.tenant_routes.invalidate_tenant_cache", new=AsyncMock()
        ):
            second_update = await update_tenant(
                tenant_id=tenant_ids[1],
                body=TenantUpdate(
                    logo_url="https://cdn.example.com/second-logo.png",
                    primary_color="#654321",
                    custom_domain=domain,
                ),
                db=db_session,
                user_id=owner_id,
            )
        assert second_update.branding.completed_fields == [
            "logo_url",
            "primary_color",
        ]
        assert second_update.branding.fields["custom_domain"].configured is True
        assert second_update.branding.fields["custom_domain"].verified is False
        assert second_update.branding.fields["custom_domain"].complete is False

        # Verify DNS proof: the domain field becomes complete on verify response.
        with (
            patch(
                "app.api.tenant_routes.guarded_async_client",
                return_value=_dns_context(f"latexy-verify={tenant_ids[1]}"),
            ),
            patch(
                "app.api.tenant_routes.invalidate_tenant_cache", new=AsyncMock()
            ),
        ):
            verified = await verify_domain(
                tenant_id=tenant_ids[1], db=db_session, user_id=owner_id
            )
        assert verified["verified"] is True
        assert verified["branding"]["completed_fields"] == [
            "logo_url",
            "primary_color",
            "custom_domain",
        ]
        assert verified["branding"]["fully_complete"] is True
        assert verified["branding"]["completion_percent"] == 100.0
        assert verified["branding"]["last_updated"] is not None

        # Refetching the tenant list reflects the verified domain checklist.
        refreshed_after_verify = await client.get(
            "/tenants/my", headers=owner_headers
        )
        assert refreshed_after_verify.status_code == 200
        verified_tenant = next(
            item
            for item in refreshed_after_verify.json()
            if item["id"] == tenant_ids[1]
        )
        assert verified_tenant["branding"]["fully_complete"] is True
        assert verified_tenant["branding"]["completed_fields"] == [
            "logo_url",
            "primary_color",
            "custom_domain",
        ]
        assert verified_tenant["branding"]["fields"]["custom_domain"]["verified"] is True
        assert (
            verified_tenant["branding"]["last_updated"]
            == verified["branding"]["last_updated"]
        )

        after_verify = await client.get(
            "/admin/tenants/branding", headers=admin_headers
        )
        plan_after_verify = next(
            plan
            for plan in after_verify.json()["plans"]
            if plan["plan_id"] == plan_id
        )
        assert plan_after_verify["fields"]["custom_domain"]["complete"] == 1
        assert plan_after_verify["fields"]["custom_domain"]["configured"] == 1
        assert plan_after_verify["fields"]["custom_domain"]["verified"] == 1
        assert plan_after_verify["fully_complete"] == 1
        assert plan_after_verify["fully_complete_percent"] == 20.0
    finally:
        await _cleanup_users(db_session, [owner_id, admin_id, helper_owner_id])


async def test_active_only_patch_does_not_rewrite_branding_timestamp(
    db_session: AsyncSession,
):
    owner_id = await _create_user(db_session)
    original = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
    try:
        tenant_id = await _insert_tenant(
            db_session,
            owner_id=owner_id,
            plan_id="agency",
            primary_color="#112233",
            branding_updated_at=original,
        )
        with patch(
            "app.api.tenant_routes.invalidate_tenant_cache", new=AsyncMock()
        ):
            updated = await update_tenant(
                tenant_id=tenant_id,
                body=TenantUpdate(active=False),
                db=db_session,
                user_id=owner_id,
            )
        assert updated.active is False
        assert updated.branding.last_updated == original.isoformat()
        row = await db_session.execute(
            text("SELECT branding_updated_at FROM tenants WHERE id = :id"),
            {"id": tenant_id},
        )
        assert row.scalar_one() == original
    finally:
        await _cleanup_users(db_session, [owner_id])


async def test_aggregate_payload_excludes_tenant_identifiers_and_branding_values(
    client: AsyncClient,
    db_session: AsyncSession,
):
    owner_id = await _create_user(db_session)
    admin_id = await _create_user(db_session, role="admin")
    helper_owner_id = await _seed_sacrificial_visible_plan(db_session)
    plan_id = f"branding_privacy_{uuid.uuid4().hex[:10]}"
    secret = f"secretmarker{uuid.uuid4().hex[:10]}"
    tenant_ids: list[str] = []
    try:
        verified = datetime(2026, 1, 1, tzinfo=timezone.utc)
        for index in range(5):
            tenant_ids.append(
                await _insert_tenant(
                    db_session,
                    owner_id=owner_id,
                    plan_id=plan_id,
                    logo_url=f"https://{secret}-logo-{index}.example.com/a.png",
                    primary_color="#112233",
                    custom_domain=f"{secret}-domain-{index}.example.edu",
                    domain_verified_at=verified,
                    name=f"{secret} Tenant Name {index}",
                    slug=f"test-{secret}-slug-{index}",
                    branding_updated_at=verified,
                )
            )
        admin_headers = await _session_headers(db_session, admin_id)
        response = await client.get("/admin/tenants/branding", headers=admin_headers)
        assert response.status_code == 200, response.text
        body = response.json()
        plan = next(p for p in body["plans"] if p["plan_id"] == plan_id)
        assert plan["tenants"] == 5
        assert plan["fields"]["custom_domain"]["complete"] == 5
        assert plan["fully_complete"] == 5

        text_body = response.text
        assert secret not in text_body
        assert owner_id not in text_body
        for tenant_id in tenant_ids:
            assert tenant_id not in text_body
        assert "Tenant Name" not in text_body
        owner_row = await db_session.execute(
            text("SELECT email FROM users WHERE id = :id"), {"id": owner_id}
        )
        assert owner_row.scalar_one() not in text_body
    finally:
        await _cleanup_users(db_session, [owner_id, admin_id, helper_owner_id])
