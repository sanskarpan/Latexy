"""Cross-tenant opt-in aggregate benchmark (#2156) backend coverage."""

from __future__ import annotations

import importlib.util
import json
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

OVERVIEW_ENDPOINT = "/admin/tenants/overview"
BENCHMARK_ENDPOINT = "/admin/tenants/benchmark"
OPTOIN_ENDPOINT = "/tenants/{tenant_id}/benchmark-opt-in"
ADMIN_DENIED_MESSAGE = "Access denied: owner or admin required"


def _error_signature(response) -> tuple[str, str]:
    error = response.json()["error"]
    return error["code"], error["message"]

_CREATE_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS tenant_benchmark_opt_ins (
    tenant_id uuid PRIMARY KEY REFERENCES tenants(id) ON DELETE CASCADE,
    opted_in boolean NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT now()
)
"""


@pytest.fixture(autouse=True)
async def benchmark_table(db_session: AsyncSession):
    """Ensure the 0123 table exists locally before parents merge, then isolate rows."""
    exists = await db_session.scalar(
        text("SELECT to_regclass('public.tenant_benchmark_opt_ins')")
    )
    if exists is None:
        await db_session.execute(text(_CREATE_TABLE_SQL))
        await db_session.execute(
            text(
                "CREATE INDEX IF NOT EXISTS idx_tenant_benchmark_opt_ins_opted_in "
                "ON tenant_benchmark_opt_ins (opted_in)"
            )
        )
        await db_session.commit()
    await db_session.execute(text("DELETE FROM tenant_benchmark_opt_ins"))
    await db_session.commit()
    yield
    await db_session.rollback()
    await db_session.execute(text("DELETE FROM tenant_benchmark_opt_ins"))
    await db_session.commit()


class BenchmarkSeed:
    def __init__(self, db: AsyncSession) -> None:
        self.db = db
        self.user_ids: list[str] = []
        self.tenant_ids: list[str] = []
        self.tokens: list[str] = []
        self.emails: list[str] = []
        self.names: list[str] = []
        self.workspace_ids: list[str] = []
        self.resume_ids: list[str] = []
        self.resume_titles: list[str] = []
        self.domains: list[str] = []

    async def user(
        self,
        *,
        role: str = "user",
        plan: str = "team",
        is_test_account: bool = False,
        name: str | None = None,
    ) -> str:
        user_id = str(uuid.uuid4())
        email = f"test_bench_{user_id.replace('-', '')}@example.com"
        display_name = name or f"Benchmark Secret User {user_id[:8]}"
        await self.db.execute(
            text(
                "INSERT INTO users (id, email, name, role, email_verified, "
                "subscription_plan, subscription_status, trial_used, is_test_account) "
                "VALUES (:id, :email, :name, :role, true, :plan, 'active', false, :is_test)"
            ),
            {
                "id": user_id,
                "email": email,
                "name": display_name,
                "role": role,
                "plan": plan,
                "is_test": is_test_account,
            },
        )
        await self.db.commit()
        self.user_ids.append(user_id)
        self.emails.append(email)
        self.names.append(display_name)
        return user_id

    async def headers(self, user_id: str) -> dict[str, str]:
        token = f"test_bench_sess_{uuid.uuid4().hex}"
        await self.db.execute(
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
        await self.db.commit()
        self.tokens.append(token)
        return {"Authorization": f"Bearer {token}"}

    async def tenant(
        self,
        owner_id: str,
        *,
        plan_id: str = "agency",
        max_members: int = 10,
        active: bool = True,
        custom_domain: str | None = None,
        domain_verified_at: datetime | None = None,
        name: str | None = None,
    ) -> str:
        tenant_id = str(uuid.uuid4())
        slug = f"test-bench-{tenant_id[:16]}"
        display_name = name or f"Benchmark Secret Tenant {tenant_id[:8]}"
        if custom_domain is None:
            custom_domain = f"test-bench-{tenant_id[:12]}.example.edu"
        self.domains.append(custom_domain)
        await self.db.execute(
            text(
                "INSERT INTO tenants (id, slug, name, owner_id, plan_id, max_members, "
                "active, custom_domain, domain_verified_at) "
                "VALUES (:id, :slug, :name, :owner, :plan, :cap, :active, :domain, :verified)"
            ),
            {
                "id": tenant_id,
                "slug": slug,
                "name": display_name,
                "owner": owner_id,
                "plan": plan_id,
                "cap": max_members,
                "active": active,
                "domain": custom_domain,
                "verified": domain_verified_at,
            },
        )
        await self.db.execute(
            text(
                "INSERT INTO tenant_members (tenant_id, user_id, role) "
                "VALUES (:tid, :uid, 'admin')"
            ),
            {"tid": tenant_id, "uid": owner_id},
        )
        await self.db.commit()
        self.tenant_ids.append(tenant_id)
        self.names.append(display_name)
        return tenant_id

    async def member(self, tenant_id: str, user_id: str, role: str = "member") -> None:
        await self.db.execute(
            text(
                "INSERT INTO tenant_members (tenant_id, user_id, role) "
                "VALUES (:tid, :uid, :role) ON CONFLICT (tenant_id, user_id) DO NOTHING"
            ),
            {"tid": tenant_id, "uid": user_id, "role": role},
        )
        await self.db.commit()

    async def opt_in(self, tenant_id: str, opted_in: bool) -> None:
        await self.db.execute(
            text(
                "INSERT INTO tenant_benchmark_opt_ins (tenant_id, opted_in, updated_at) "
                "VALUES (:tid, :opted, now()) "
                "ON CONFLICT (tenant_id) DO UPDATE SET opted_in = EXCLUDED.opted_in, "
                "updated_at = now()"
            ),
            {"tid": tenant_id, "opted": opted_in},
        )
        await self.db.commit()

    async def workspace(
        self,
        tenant_id: str,
        owner_id: str,
        *,
        member_ids: list[str] | None = None,
        max_members: int = 10,
    ) -> str:
        workspace_id = str(uuid.uuid4())
        await self.db.execute(
            text(
                "INSERT INTO workspaces (id, name, owner_id, tenant_id, plan_id, max_members) "
                "VALUES (:id, 'Benchmark Secret Cohort', :owner, :tenant, 'agency', :cap)"
            ),
            {
                "id": workspace_id,
                "owner": owner_id,
                "tenant": tenant_id,
                "cap": max_members,
            },
        )
        members = list(dict.fromkeys([owner_id, *(member_ids or [])]))
        for user_id in members:
            await self.db.execute(
                text(
                    "INSERT INTO workspace_members (workspace_id, user_id, role, joined_at) "
                    "VALUES (:wid, :uid, :role, now())"
                ),
                {
                    "wid": workspace_id,
                    "uid": user_id,
                    "role": "owner" if user_id == owner_id else "viewer",
                },
            )
        await self.db.commit()
        self.workspace_ids.append(workspace_id)
        return workspace_id

    async def submission(
        self,
        workspace_id: str,
        user_id: str,
        *,
        shared_at: datetime | None = None,
        opened: bool = False,
        downloaded: bool = False,
        title: str | None = None,
        latex: str = "\\documentclass{article}\\begin{document}Benchmark secret private document\\end{document}",
    ) -> str:
        resume_id = str(uuid.uuid4())
        shared = shared_at or datetime.now(timezone.utc)
        display_title = title or f"Benchmark Secret Resume {resume_id[:8]}"
        await self.db.execute(
            text(
                "INSERT INTO resumes (id, user_id, title, latex_content, content_source) "
                "VALUES (:id, :uid, :title, :latex, 'manual_latex')"
            ),
            {
                "id": resume_id,
                "uid": user_id,
                "title": display_title,
                "latex": latex,
            },
        )
        await self.db.execute(
            text(
                "INSERT INTO workspace_resumes (workspace_id, resume_id, shared_by, "
                "shared_at, opened_at, downloaded_at) "
                "VALUES (:wid, :rid, :uid, :shared, :opened, :downloaded)"
            ),
            {
                "wid": workspace_id,
                "rid": resume_id,
                "uid": user_id,
                "shared": shared,
                "opened": shared if opened else None,
                "downloaded": shared if downloaded else None,
            },
        )
        await self.db.commit()
        self.resume_ids.append(resume_id)
        self.resume_titles.append(display_title)
        return resume_id

    async def activity(self, user_id: str, *, at: datetime | None = None, is_test_event: bool = False) -> None:
        await self.db.execute(
            text(
                "INSERT INTO usage_analytics (id, user_id, action, created_at, is_test_event) "
                "VALUES (:id, :uid, 'benchmark_activity', :created, :is_test)"
            ),
            {
                "id": str(uuid.uuid4()),
                "uid": user_id,
                "created": at or datetime.now(timezone.utc),
                "is_test": is_test_event,
            },
        )
        await self.db.commit()

    async def domain_event(
        self,
        tenant_id: str,
        domain: str,
        event_type: str,
        *,
        checked_at: datetime | None = None,
        error_class: str | None = None,
    ) -> None:
        await self.db.execute(
            text(
                "INSERT INTO tenant_domain_events (tenant_id, domain, event_type, "
                "error_class, checked_at) VALUES (:tid, :domain, :type, :error, :checked)"
            ),
            {
                "tid": tenant_id,
                "domain": domain,
                "type": event_type,
                "error": error_class,
                "checked": checked_at or datetime.now(timezone.utc),
            },
        )
        await self.db.commit()

    async def cleanup(self) -> None:
        try:
            await self.db.rollback()
        except Exception:
            pass
        if self.tokens:
            await self.db.execute(
                text("DELETE FROM session WHERE token = ANY(:tokens)"),
                {"tokens": self.tokens},
            )
        if self.user_ids:
            await self.db.execute(
                text("DELETE FROM usage_analytics WHERE user_id = ANY(CAST(:ids AS uuid[]))"),
                {"ids": self.user_ids},
            )
        if self.workspace_ids:
            await self.db.execute(
                text("DELETE FROM workspace_resumes WHERE workspace_id = ANY(CAST(:ids AS uuid[]))"),
                {"ids": self.workspace_ids},
            )
        if self.tenant_ids:
            await self.db.execute(
                text("DELETE FROM workspaces WHERE tenant_id = ANY(CAST(:ids AS uuid[]))"),
                {"ids": self.tenant_ids},
            )
            await self.db.execute(
                text("DELETE FROM tenants WHERE id = ANY(CAST(:ids AS uuid[]))"),
                {"ids": self.tenant_ids},
            )
        if self.user_ids:
            await self.db.execute(
                text("DELETE FROM users WHERE id = ANY(CAST(:ids AS uuid[]))"),
                {"ids": self.user_ids},
            )
        await self.db.commit()


@pytest.fixture
async def seed(db_session: AsyncSession):
    fixture = BenchmarkSeed(db_session)
    yield fixture
    await fixture.cleanup()


async def _opt_in_tenant(
    fixture: BenchmarkSeed,
    *,
    plan_id: str = "agency",
    users: list[str] | None = None,
    active: bool = True,
    opt_in: bool | None = True,
    max_members: int = 10,
    slug_prefix: str = "Benchmark Secret",
) -> str:
    owned_users = users or []
    owner_id = owned_users[0] if owned_users else await fixture.user(plan="team")
    if owned_users and owner_id not in fixture.user_ids:
        raise AssertionError("owner must be created by the fixture")
    tenant_id = await fixture.tenant(
        owner_id,
        plan_id=plan_id,
        active=active,
        max_members=max_members,
        name=f"{slug_prefix} {tenant_id_suffix()}",
    )
    for user_id in owned_users[1:]:
        await fixture.member(tenant_id, user_id, "member")
    if opt_in is not None:
        await fixture.opt_in(tenant_id, opt_in)
    return tenant_id


def tenant_id_suffix() -> str:
    return uuid.uuid4().hex[:8]


async def _admin_headers(fixture: BenchmarkSeed) -> dict[str, str]:
    admin_id = await fixture.user(role="admin", plan="free")
    return await fixture.headers(admin_id)


# ── Auth matrix and non-disclosure ───────────────────────────────────────────


async def test_auth_matrix_and_non_disclosing_tenant_probe(client: AsyncClient, seed: BenchmarkSeed):
    owner_id = await seed.user(plan="team")
    tenant_admin_id = await seed.user(plan="team")
    member_id = await seed.user(plan="team")
    outsider_id = await seed.user(plan="team")
    platform_admin_id = await seed.user(role="admin", plan="free")
    support_id = await seed.user(role="support", plan="free")
    tenant_id = await _opt_in_tenant(seed, users=[owner_id], opt_in=None)
    await seed.member(tenant_id, tenant_admin_id, "admin")
    await seed.member(tenant_id, member_id, "member")
    missing_id = str(uuid.uuid4())

    owner_headers = await seed.headers(owner_id)
    tenant_admin_headers = await seed.headers(tenant_admin_id)
    member_headers = await seed.headers(member_id)
    outsider_headers = await seed.headers(outsider_id)
    admin_headers = await seed.headers(platform_admin_id)
    support_headers = await seed.headers(support_id)

    for method, path in (
        ("GET", OPTOIN_ENDPOINT.format(tenant_id=tenant_id)),
        ("PATCH", OPTOIN_ENDPOINT.format(tenant_id=tenant_id)),
        ("GET", OVERVIEW_ENDPOINT),
        ("GET", BENCHMARK_ENDPOINT),
    ):
        kwargs = {"json": {"opted_in": True}} if method == "PATCH" else {}
        anonymous = await client.request(method, path, **kwargs)
        assert anonymous.status_code == 401, (method, path, anonymous.text)

    for method in ("GET", "PATCH"):
        kwargs = {"json": {"opted_in": True}} if method == "PATCH" else {}
        existing = await client.request(
            method, OPTOIN_ENDPOINT.format(tenant_id=tenant_id), headers=outsider_headers, **kwargs
        )
        missing = await client.request(
            method, OPTOIN_ENDPOINT.format(tenant_id=missing_id), headers=outsider_headers, **kwargs
        )
        assert existing.status_code == missing.status_code == 403
        assert _error_signature(existing) == _error_signature(missing)
        assert existing.json()["error"]["message"] == ADMIN_DENIED_MESSAGE

        denied_member = await client.request(
            method, OPTOIN_ENDPOINT.format(tenant_id=tenant_id), headers=member_headers, **kwargs
        )
        assert denied_member.status_code == 403
        assert denied_member.json()["error"]["message"] == ADMIN_DENIED_MESSAGE

    invalid_id = await client.get(
        "/tenants/not-a-uuid/benchmark-opt-in", headers=owner_headers
    )
    missing_owner_probe = await client.get(
        OPTOIN_ENDPOINT.format(tenant_id=missing_id), headers=owner_headers
    )
    assert invalid_id.status_code == missing_owner_probe.status_code == 403
    assert _error_signature(invalid_id) == _error_signature(missing_owner_probe)

    # Owner and tenant-admin members may read/write the opt-in state.
    owner_get = await client.get(
        OPTOIN_ENDPOINT.format(tenant_id=tenant_id), headers=owner_headers
    )
    assert owner_get.status_code == 200, owner_get.text
    assert owner_get.json()["state"] == "unknown"
    assert owner_get.json()["opted_in"] is None
    assert owner_get.json()["updated_at"] is None
    owner_toggle = await client.patch(
        OPTOIN_ENDPOINT.format(tenant_id=tenant_id),
        headers=owner_headers,
        json={"opted_in": True},
    )
    assert owner_toggle.status_code == 200, owner_toggle.text
    assert owner_toggle.json()["state"] == "opted_in"
    assert owner_toggle.json()["opted_in"] is True
    admin_toggle = await client.patch(
        OPTOIN_ENDPOINT.format(tenant_id=tenant_id),
        headers=tenant_admin_headers,
        json={"opted_in": False},
    )
    assert admin_toggle.status_code == 200, admin_toggle.text
    assert admin_toggle.json()["state"] == "opted_out"
    assert admin_toggle.json()["opted_in"] is False

    # Platform admins can read both cross-tenant admin surfaces; support never can.
    for path in (OVERVIEW_ENDPOINT, BENCHMARK_ENDPOINT):
        allowed = await client.get(path, headers=admin_headers)
        assert allowed.status_code == 200, allowed.text
        denied_support = await client.get(path, headers=support_headers)
        assert denied_support.status_code == 403, denied_support.text
        denied_member = await client.get(path, headers=member_headers)
        assert denied_member.status_code == 403, denied_member.text


# ── Benchmark eligibility and suppression ───────────────────────────────────


async def test_benchmark_requires_explicit_true_opt_in_and_active_tenant(
    client: AsyncClient, seed: BenchmarkSeed
):
    headers = await _admin_headers(seed)
    included_user_ids = [await seed.user(plan="team") for _ in range(5)]
    for user_id in included_user_ids:
        tenant_id = await _opt_in_tenant(seed, users=[user_id], opt_in=True)
    inactive_user = await seed.user(plan="team")
    await _opt_in_tenant(seed, users=[inactive_user], active=False, opt_in=True)
    false_user = await seed.user(plan="team")
    await _opt_in_tenant(seed, users=[false_user], active=True, opt_in=False)
    unknown_user = await seed.user(plan="team")
    await _opt_in_tenant(seed, users=[unknown_user], active=True, opt_in=None)
    test_account = await seed.user(plan="team", is_test_account=True)
    await seed.member(tenant_id, test_account, "member")

    response = await client.get(BENCHMARK_ENDPOINT, headers=headers)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["suppressed"] is False
    assert body["summary"] is not None
    assert body["summary"]["tenant_count"] == 5
    assert body["summary"]["distinct_user_count"] == 5
    assert "groups" in body
    # The excluded inactive/false/unknown tenants and test account do not leak.
    assert inactive_user not in response.text
    assert false_user not in response.text
    assert unknown_user not in response.text
    assert test_account not in response.text


async def test_benchmark_suppresses_fewer_than_five_tenants_even_with_many_users(
    client: AsyncClient, seed: BenchmarkSeed
):
    headers = await _admin_headers(seed)
    for _ in range(4):
        users = [await seed.user(plan="team") for _ in range(5)]
        await _opt_in_tenant(seed, users=users, opt_in=True)
    response = await client.get(BENCHMARK_ENDPOINT, headers=headers)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["suppressed"] is True
    assert body["summary"] is None
    assert body["groups"] == []
    assert body["suppression"]["reason"] == "tenants_below_minimum"
    assert body["suppression"]["minimum_tenants"] == 5
    assert body["suppression"]["minimum_distinct_users"] == 5
    serialized = json.dumps(body)
    assert '"averages"' not in serialized
    assert '"percentiles"' not in serialized
    assert '"rates"' not in serialized


async def test_benchmark_suppresses_five_tenants_with_fewer_than_five_distinct_users(
    client: AsyncClient, seed: BenchmarkSeed
):
    headers = await _admin_headers(seed)
    real_users = [await seed.user(plan="team") for _ in range(4)]
    test_users = [await seed.user(plan="team", is_test_account=True) for _ in range(3)]
    for index in range(5):
        tenant_id = await _opt_in_tenant(seed, users=[real_users[index % len(real_users)]], opt_in=True)
        for user_id in real_users:
            await seed.member(tenant_id, user_id, "member")
        for user_id in test_users:
            await seed.member(tenant_id, user_id, "member")
        await seed.activity(real_users[0], is_test_event=True)

    response = await client.get(BENCHMARK_ENDPOINT, headers=headers)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["suppressed"] is True
    assert body["summary"] is None
    assert body["groups"] == []
    assert body["suppression"]["reason"] == "users_below_minimum"
    serialized = json.dumps(body)
    assert '"averages"' not in serialized
    assert '"percentiles"' not in serialized
    assert '"rates"' not in serialized


async def test_benchmark_group_suppression_complementary_and_valid_reconciliation(
    client: AsyncClient, seed: BenchmarkSeed
):
    headers = await _admin_headers(seed)

    # Valid cohort where both plan groups independently meet the floor.
    for plan_id in ("agency", "university"):
        for _ in range(5):
            user_id = await seed.user(plan="team")
            tenant_id = await _opt_in_tenant(seed, plan_id=plan_id, users=[user_id], opt_in=True)
            workspace_id = await seed.workspace(tenant_id, user_id, member_ids=[user_id])
            await seed.submission(workspace_id, user_id)
    valid = (await client.get(BENCHMARK_ENDPOINT, headers=headers)).json()
    assert valid["suppressed"] is False
    assert valid["summary"]["tenant_count"] == 10
    assert valid["summary"]["distinct_user_count"] == 10
    assert len(valid["groups"]) == 2
    assert valid["suppression"]["suppressed_groups"] == 0
    assert sum(group["tenant_count"] for group in valid["groups"]) == valid["summary"]["tenant_count"]
    assert sum(group["distinct_user_count"] for group in valid["groups"]) == valid["summary"]["distinct_user_count"]
    assert sum(group["totals"]["submission_count"] for group in valid["groups"]) == valid["summary"]["totals"]["submission_count"]
    assert valid["groups"][0]["rates"]["activation_rate"] is not None
    assert valid["groups"][0]["percentiles"]["seat_utilization"]["p50"] is not None

    # Clear and create a valid total with one small plan group. The one hidden
    # group triggers complementary suppression of the remaining publishable
    # group so totals cannot be differenced to recover it.
    await seed.db.execute(text("DELETE FROM tenant_benchmark_opt_ins"))
    await seed.db.commit()
    for _ in range(5):
        user_id = await seed.user(plan="team")
        await _opt_in_tenant(seed, plan_id="agency", users=[user_id], opt_in=True)
    small_user = await seed.user(plan="team")
    await _opt_in_tenant(seed, plan_id="university", users=[small_user], opt_in=True)
    suppressed = (await client.get(BENCHMARK_ENDPOINT, headers=headers)).json()
    assert suppressed["summary"]["tenant_count"] == 6
    assert suppressed["summary"]["distinct_user_count"] == 6
    assert suppressed["suppressed"] is False
    assert suppressed["groups"] == []
    assert suppressed["suppression"]["suppressed_groups"] == 2
    assert suppressed["suppression"]["complementary_suppressed_groups"] == 1
    assert suppressed["suppression"]["reason"] == "groups_below_minimum"


async def test_benchmark_multi_group_suppression_does_not_reconcile_to_hidden_group(
    client: AsyncClient, seed: BenchmarkSeed
):
    headers = await _admin_headers(seed)
    for plan_id in ("agency", "university"):
        for _ in range(5):
            user_id = await seed.user(plan="team")
            await _opt_in_tenant(seed, plan_id=plan_id, users=[user_id], opt_in=True)
    small_user = await seed.user(plan="team")
    await _opt_in_tenant(seed, plan_id="enterprise", users=[small_user], opt_in=True)

    body = (await client.get(BENCHMARK_ENDPOINT, headers=headers)).json()
    assert body["summary"]["tenant_count"] == 11
    assert len(body["groups"]) == 1
    assert body["suppression"]["suppressed_groups"] == 2
    assert body["suppression"]["complementary_suppressed_groups"] == 1
    visible_total = sum(group["tenant_count"] for group in body["groups"])
    assert visible_total == 5
    assert body["summary"]["tenant_count"] - visible_total == 6  # two hidden groups combined
    assert "enterprise" not in {group["plan_id"] for group in body["groups"]}


async def test_benchmark_two_naturally_small_groups_are_combined_with_complementary_hiding(
    client: AsyncClient, seed: BenchmarkSeed
):
    headers = await _admin_headers(seed)
    for plan_id, count in (("agency", 10), ("university", 5)):
        for _ in range(count):
            user_id = await seed.user(plan="team")
            await _opt_in_tenant(seed, plan_id=plan_id, users=[user_id], opt_in=True)
    for plan_id in ("enterprise", "pro"):
        user_id = await seed.user(plan="team")
        await _opt_in_tenant(seed, plan_id=plan_id, users=[user_id], opt_in=True)

    body = (await client.get(BENCHMARK_ENDPOINT, headers=headers)).json()
    assert body["suppressed"] is False
    assert body["summary"]["tenant_count"] == 17
    assert body["summary"]["distinct_user_count"] == 17
    assert [group["plan_id"] for group in body["groups"]] == ["agency"]
    assert body["groups"][0]["tenant_count"] == 10
    # two naturally small groups (2 tenants/users) are below the combined
    # floor, so the next-smallest publishable group (university, 5) is hidden.
    assert body["suppression"]["suppressed_groups"] == 3
    assert body["suppression"]["complementary_suppressed_groups"] == 1
    serialized = json.dumps(body["groups"])
    for hidden_plan in ("enterprise", "pro", "university"):
        assert hidden_plan not in serialized


async def test_benchmark_response_contains_no_identifiers_domains_or_documents(
    client: AsyncClient, seed: BenchmarkSeed
):
    headers = await _admin_headers(seed)
    tenant_ids: list[str] = []
    for index in range(5):
        user_id = await seed.user(plan="team", name=f"Benchmark Secret Owner Name {index}")
        domain = f"test-bench-secret-{index}.example.edu"
        tenant_id = await seed.tenant(
            user_id,
            plan_id="agency",
            custom_domain=domain,
            domain_verified_at=datetime.now(timezone.utc),
        )
        await seed.opt_in(tenant_id, True)
        await seed.domain_event(tenant_id, domain, "verified", checked_at=datetime.now(timezone.utc))
        workspace_id = await seed.workspace(tenant_id, user_id)
        await seed.submission(
            workspace_id,
            user_id,
            title=f"Benchmark Secret Resume Title {index}",
            latex=f"\\documentclass{{article}}\\begin{{document}}Secret Doc {index}\\end{{document}}",
        )
        tenant_ids.append(tenant_id)

    response = await client.get(BENCHMARK_ENDPOINT, headers=headers)
    assert response.status_code == 200, response.text
    body = response.json()
    serialized = json.dumps(body)
    for secret in (
        *seed.emails,
        *seed.names,
        *seed.domains,
        *seed.resume_titles,
        *tenant_ids,
        *seed.user_ids,
        *seed.resume_ids,
        "Secret Doc",
        "\\documentclass",
    ):
        assert secret not in serialized, secret
    forbidden_keys = {
        "tenant_id",
        "slug",
        "name",
        "domain",
        "custom_domain",
        "owner_id",
        "owner_email",
        "member_id",
        "members",
        "history",
        "expiry",
        "dns",
        "certificate",
        "resume_title",
        "latex_content",
    }

    def visit(value):
        if isinstance(value, dict):
            for key, child in value.items():
                assert key not in forbidden_keys, key
                visit(child)
        elif isinstance(value, list):
            for child in value:
                visit(child)

    visit(body)


async def test_benchmark_database_error_propagates_fail_closed(
    client: AsyncClient, seed: BenchmarkSeed, monkeypatch
):
    headers = await _admin_headers(seed)
    from app.services import tenant_benchmark_service

    async def boom(*_args, **_kwargs):
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(
        tenant_benchmark_service, "load_tenant_metrics_batch", boom
    )
    with pytest.raises(RuntimeError, match="database unavailable"):
        await client.get(BENCHMARK_ENDPOINT, headers=headers)


# ── Admin overview ──────────────────────────────────────────────────────────


async def test_admin_overview_is_batched_paginated_and_omits_sensitive_fields(
    client: AsyncClient,
    seed: BenchmarkSeed,
    monkeypatch,
):
    headers = await _admin_headers(seed)
    owner_id = await seed.user(plan="team", name="Overview Secret Owner")
    member_id = await seed.user(plan="team", name="Overview Secret Member")
    test_user_id = await seed.user(plan="team", is_test_account=True)
    verified_at = datetime.now(timezone.utc) - timedelta(days=1)
    domain = f"test-overview-secret-{uuid.uuid4().hex[:8]}.example.edu"
    tenant_id = await seed.tenant(
        owner_id,
        max_members=10,
        custom_domain=domain,
        domain_verified_at=verified_at,
        name="Overview Tenant Display Name",
    )
    await seed.member(tenant_id, member_id, "member")
    await seed.member(tenant_id, test_user_id, "member")
    await seed.domain_event(tenant_id, domain, "verified", checked_at=verified_at)
    workspace_id = await seed.workspace(
        tenant_id, owner_id, member_ids=[member_id, test_user_id]
    )
    await seed.submission(
        workspace_id,
        member_id,
        opened=True,
        downloaded=True,
        title="Overview Secret Resume Title",
        latex="\\documentclass{article}\\begin{document}Overview Secret Document\\end{document}",
    )
    await seed.activity(member_id)
    await seed.activity(test_user_id)
    await seed.activity(member_id, at=datetime.now(timezone.utc) - timedelta(days=60))

    async def should_not_run(*_args, **_kwargs):
        raise AssertionError("build_tenant_overview must not be called per tenant")

    monkeypatch.setattr(
        "app.services.tenant_overview_service.build_tenant_overview", should_not_run
    )
    monkeypatch.setattr(
        "app.api.tenant_routes.build_tenant_overview", should_not_run
    )

    response = await client.get(
        OVERVIEW_ENDPOINT, params={"limit": 200, "offset": 0}, headers=headers
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["limit"] == 200
    assert body["offset"] == 0
    assert body["total"] >= 1
    item = next(row for row in body["items"] if row["tenant_id"] == tenant_id)
    assert item["slug"].startswith("test-bench-")
    assert item["name"] == "Overview Tenant Display Name"
    assert item["plan_id"] == "agency"
    assert item["active"] is True
    assert item["seats_used"] == 2  # test account excluded
    assert item["seat_limit"] == 10
    assert item["seats_available"] == 8
    assert item["seat_utilization"] == 0.2
    assert item["accepted_members"] == 2
    assert item["active_members"] == 1  # recent real activity only
    assert item["cohort_count"] == 1
    assert item["workspace_count"] == 1
    assert item["cohort_member_count"] == 2  # test workspace member excluded
    assert item["cohorts_with_submissions"] == 1
    assert item["submission_count"] == 1
    assert item["resume_count"] == 1
    assert item["activation"]["submitted"] == 1
    assert item["activation"]["opened"] == 1
    assert item["activation"]["downloaded"] == 1
    assert item["activation"]["submitting_members"] == 1
    assert item["activation"]["activation_rate"] == 0.5
    assert item["domain_health"]["status"] == "healthy"
    assert item["domain_health"]["verified"] is True
    assert item["domain_health"]["last_checked_at"] is not None
    assert item["domain_health"]["verified_at"] is not None

    serialized = json.dumps(body)
    for secret in (
        domain,
        *seed.emails,
        "Overview Secret Owner",
        "Overview Secret Member",
        "Overview Secret Resume Title",
        "Overview Secret Document",
        "\\documentclass",
    ):
        assert secret not in serialized
    for key in ("custom_domain", "domain", "dns", "certificate", "latex_content", "owner_email", "member_email"):
        assert f'"{key}"' not in serialized

    # Bounded pagination and validation.
    page_one = await client.get(
        OVERVIEW_ENDPOINT, params={"limit": 1, "offset": 0}, headers=headers
    )
    page_two = await client.get(
        OVERVIEW_ENDPOINT, params={"limit": 1, "offset": 1}, headers=headers
    )
    assert page_one.status_code == page_two.status_code == 200
    assert len(page_one.json()["items"]) == 1
    assert len(page_two.json()["items"]) == 1
    assert page_one.json()["limit"] == 1
    assert page_two.json()["offset"] == 1
    assert page_one.json()["has_more"] is True
    assert page_one.json()["items"][0]["tenant_id"] != page_two.json()["items"][0]["tenant_id"]
    for params in ({"limit": 0}, {"limit": 201}, {"offset": -1}):
        invalid = await client.get(OVERVIEW_ENDPOINT, params=params, headers=headers)
        assert invalid.status_code == 422, (params, invalid.text)


# ── Opt-in route, audit and cache behavior ──────────────────────────────────


async def test_opt_in_toggle_audit_noop_rollback_and_unauth_writes_nothing(
    client: AsyncClient, seed: BenchmarkSeed, db_session: AsyncSession
):
    owner_id = await seed.user(plan="team")
    owner_headers = await seed.headers(owner_id)
    outsider_id = await seed.user(plan="team")
    outsider_headers = await seed.headers(outsider_id)
    tenant_id = await seed.tenant(owner_id)
    endpoint = OPTOIN_ENDPOINT.format(tenant_id=tenant_id)

    async def audit_rows():
        rows = (
            await db_session.execute(
                text(
                    "SELECT actor_user_id, action, target_type, target_id, reason, before, after "
                    "FROM admin_audit_log WHERE target_type = 'tenant' AND target_id = :tid "
                    "ORDER BY created_at ASC"
                ),
                {"tid": tenant_id},
            )
        ).mappings().all()
        return [dict(row) for row in rows]

    unknown = await client.get(endpoint, headers=owner_headers)
    assert unknown.status_code == 200
    assert unknown.json() == {
        "tenant_id": tenant_id,
        "opted_in": None,
        "state": "unknown",
        "updated_at": None,
    }

    with patch(
        "app.api.tenant_routes.invalidate_tenant_cache", new=AsyncMock()
    ) as invalidate:
        enabled = await client.patch(
            endpoint,
            headers=owner_headers,
            json={"opted_in": True, "reason": "Pilot participation"},
        )
        assert enabled.status_code == 200, enabled.text
        enabled_body = enabled.json()
        assert enabled_body["tenant_id"] == tenant_id
        assert enabled_body["opted_in"] is True
        assert enabled_body["state"] == "opted_in"
        assert enabled_body["updated_at"] is not None
        invalidate.assert_awaited_once()

        rows = await audit_rows()
        assert len(rows) == 1
        row = rows[0]
        assert row["actor_user_id"] == owner_id
        assert row["action"] == "tenant.benchmark_opt_in.update"
        assert row["target_type"] == "tenant"
        assert row["target_id"] == tenant_id
        assert row["reason"] == "Pilot participation"
        assert row["before"] == {"opted_in": None}
        assert row["after"] == {"opted_in": True}
        serialized_audit = json.dumps({"before": row["before"], "after": row["after"]})
        assert seed.emails[0] not in serialized_audit
        assert "Pilot participation" not in serialized_audit

        # Same-value PATCH is an explicit no-op: no row timestamp change, no
        # audit row and no cache invalidation.
        invalidate.reset_mock()
        noop = await client.patch(endpoint, headers=owner_headers, json={"opted_in": True})
        assert noop.status_code == 200, noop.text
        assert noop.json() == enabled_body
        assert len(await audit_rows()) == 1
        invalidate.assert_not_awaited()

        disabled = await client.patch(
            endpoint, headers=owner_headers, json={"opted_in": False}
        )
        assert disabled.status_code == 200, disabled.text
        assert disabled.json()["state"] == "opted_out"
        assert disabled.json()["opted_in"] is False
        invalidate.assert_awaited_once()
        rows = await audit_rows()
        assert len(rows) == 2
        assert rows[1]["before"] == {"opted_in": True}
        assert rows[1]["after"] == {"opted_in": False}

        # Audit failure rolls the opt-in mutation back atomically.
        async def failing_audit(*_args, **_kwargs):
            raise RuntimeError("audit store unavailable")

        with patch("app.api.tenant_routes.record_admin_audit", new=failing_audit):
            failed = await client.patch(
                endpoint, headers=owner_headers, json={"opted_in": True}
            )
        assert failed.status_code == 500
        current = await client.get(endpoint, headers=owner_headers)
        assert current.status_code == 200
        assert current.json()["opted_in"] is False
        assert current.json()["state"] == "opted_out"
        assert len(await audit_rows()) == 2
        invalidate.assert_awaited_once()

    # Unauthorized attempts never write opt-in rows or audit entries.
    for method, headers, body in (
        ("PATCH", outsider_headers, {"opted_in": True}),
        ("PATCH", {}, {"opted_in": True}),
        ("PATCH", owner_headers, {}),
        ("PATCH", owner_headers, {"opted_in": "not-a-boolean"}),
    ):
        kwargs = {"json": body} if headers else {"json": body}
        response = await client.request(method, endpoint, headers=headers, **kwargs)
        assert response.status_code in {401, 403, 422}
    assert len(await audit_rows()) == 2


async def test_opt_in_route_invalid_payload_and_tenant_validation(
    client: AsyncClient, seed: BenchmarkSeed
):
    owner_id = await seed.user(plan="team")
    headers = await seed.headers(owner_id)
    tenant_id = await seed.tenant(owner_id)
    endpoint = OPTOIN_ENDPOINT.format(tenant_id=tenant_id)
    for body in ({}, {"opted_in": "true"}, {"opted_in": 1}, {"opted_in": True, "extra": "no"}):
        response = await client.patch(endpoint, headers=headers, json=body)
        assert response.status_code == 422, (body, response.text)


# ── Migration contract ──────────────────────────────────────────────────────


def test_migration_contract_shape_and_reversibility():
    path = (
        Path(__file__).parents[1]
        / "alembic"
        / "versions"
        / "0123_tenant_benchmark_opt_in.py"
    )
    spec = importlib.util.spec_from_file_location("tenant_benchmark_opt_in_migration", path)
    assert spec and spec.loader
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    assert migration.revision == "0123_tenant_benchmark_opt_in"
    assert migration.down_revision == "0122_synthetic_checks"

    calls: list[tuple] = []

    class FakeOp:
        def create_table(self, name, *items, **kwargs):
            calls.append(("create_table", name, items, kwargs))

        def create_index(self, name, table, columns, **kwargs):
            calls.append(("create_index", name, table, columns, kwargs))

        def drop_index(self, name, table_name=None):
            calls.append(("drop_index", name, table_name))

        def drop_table(self, name):
            calls.append(("drop_table", name))

        def execute(self, sql):
            calls.append(("execute", str(sql)))

    migration.op = FakeOp()
    migration.upgrade()
    create = next(call for call in calls if call[0] == "create_table")
    _, table_name, items, _ = create
    assert table_name == "tenant_benchmark_opt_ins"
    columns = {
        item.name: item
        for item in items
        if hasattr(item, "name") and hasattr(item, "type")
    }
    assert set(columns) == {"tenant_id", "opted_in", "updated_at"}
    tenant_id_column = columns["tenant_id"]
    assert str(tenant_id_column.type) == "UUID"
    assert tenant_id_column.primary_key is True
    assert tenant_id_column.nullable is False
    foreign_keys = list(tenant_id_column.foreign_keys)
    assert len(foreign_keys) == 1
    assert foreign_keys[0].target_fullname == "tenants.id"
    assert foreign_keys[0].ondelete == "CASCADE"
    assert columns["opted_in"].nullable is False
    assert str(columns["opted_in"].type) == "BOOLEAN"
    updated_at = columns["updated_at"]
    assert updated_at.nullable is False
    assert updated_at.type.timezone is True
    assert updated_at.server_default.arg.text == "now()"
    index_calls = [call for call in calls if call[0] == "create_index"]
    assert index_calls and index_calls[0][2] == "tenant_benchmark_opt_ins"
    assert index_calls[0][3] == ["opted_in"]
    # No backfill/data mutation is allowed in the migration.
    assert not any(call[0] == "execute" for call in calls)

    calls.clear()
    migration.downgrade()
    assert any(call[0] == "drop_index" for call in calls)
    assert ("drop_table", "tenant_benchmark_opt_ins") in calls


def test_model_declares_opt_in_table():
    from app.database.models import TenantBenchmarkOptIn

    table = TenantBenchmarkOptIn.__table__
    assert table.name == "tenant_benchmark_opt_ins"
    assert set(table.c.keys()) == {"tenant_id", "opted_in", "updated_at"}
    assert table.c.tenant_id.primary_key is True
    assert table.c.opted_in.nullable is False
    assert table.c.updated_at.type.timezone is True
