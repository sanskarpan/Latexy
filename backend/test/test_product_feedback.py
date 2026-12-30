"""Product feedback inbox: intake, consent, triage, export and GDPR (#2160)."""

from __future__ import annotations

import csv
import importlib.util
import io
import json
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from httpx import AsyncClient
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import models
from app.services import gdpr_service, rate_limit_service
from app.services import product_feedback_service as service
from app.services.product_feedback_service import clean_route


def _load_migration(filename: str):
    path = Path(__file__).parents[1] / "alembic" / "versions" / filename
    spec = importlib.util.spec_from_file_location("latexy_product_feedback_migration", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


async def _create_user(
    db: AsyncSession,
    *,
    role: str = "user",
    default_tenant_id: str | None = None,
) -> tuple[str, dict[str, str]]:
    user_id = str(uuid.uuid4())
    token = f"test_sess_feedback_{uuid.uuid4().hex}"
    email = f"test_feedback_{user_id.replace('-', '')}@example.com"
    await db.execute(
        text(
            "INSERT INTO users (id, email, name, role, email_verified, "
            "subscription_plan, subscription_status, trial_used, default_tenant_id) "
            "VALUES (:id, :email, 'Feedback User', :role, true, 'pro', 'active', false, :tenant)"
        ),
        {
            "id": user_id,
            "email": email,
            "role": role,
            "tenant": default_tenant_id,
        },
    )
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
    return user_id, {"Authorization": f"Bearer {token}"}


async def _create_tenant(db: AsyncSession, owner_id: str) -> str:
    tenant_id = str(uuid.uuid4())
    slug = f"test-fb-{uuid.uuid4().hex[:12]}"
    await db.execute(
        text(
            "INSERT INTO tenants (id, slug, name, owner_id, active) "
            "VALUES (:id, :slug, 'Feedback Tenant', :owner, true)"
        ),
        {"id": tenant_id, "slug": slug, "owner": owner_id},
    )
    await db.execute(
        text(
            "INSERT INTO tenant_members (tenant_id, user_id, role) "
            "VALUES (:tenant, :user, 'member')"
        ),
        {"tenant": tenant_id, "user": owner_id},
    )
    await db.commit()
    return tenant_id


async def _valid_feedback(
    client: AsyncClient,
    headers: dict[str, str],
    *,
    category: str = "bug",
    message: str = "test_feedback The PDF preview is slow on large documents.",
    **extra,
):
    body = {"category": category, "message": message, **extra}
    return await client.post("/feedback", json=body, headers=headers)


async def _insert_feedback(
    db: AsyncSession,
    *,
    submitter_id: str | None,
    tenant_id: str | None = None,
    category: str = "bug",
    message: str,
    status: str = "new",
    tags: list[str] | None = None,
    route: str | None = "/dashboard",
    created_at: datetime | None = None,
    assignee_id: str | None = None,
) -> str:
    feedback_id = str(uuid.uuid4())
    await db.execute(
        text(
            "INSERT INTO product_feedback (id, submitter_user_id, tenant_id, category, message, "
            "status, assignee_user_id, tags, route, version, created_at, updated_at) "
            "VALUES (:id, :submitter, :tenant, :category, :message, :status, :assignee, "
            "CAST(:tags AS jsonb), :route, 1, :created, :created)"
        ),
        {
            "id": feedback_id,
            "submitter": submitter_id,
            "tenant": tenant_id,
            "category": category,
            "message": message,
            "status": status,
            "assignee": assignee_id,
            "tags": json.dumps(tags or []),
            "route": route,
            "created": created_at or datetime.now(timezone.utc),
        },
    )
    await db.commit()
    return feedback_id


async def _insert_consent(
    db: AsyncSession,
    *,
    action: str,
    anonymous_id: str | None = None,
    session_id: str | None = None,
    created_at: datetime | None = None,
) -> None:
    metadata: dict[str, str] = {"decision": action.split("_", 1)[-1]}
    if anonymous_id:
        metadata["anonymous_id"] = anonymous_id
    if session_id:
        metadata["session_id"] = session_id
    await db.execute(
        text(
            "INSERT INTO usage_analytics (id, action, resource_type, event_metadata, created_at) "
            "VALUES (:id, :action, 'consent', CAST(:metadata AS jsonb), :created)"
        ),
        {
            "id": str(uuid.uuid4()),
            "action": action,
            "metadata": json.dumps(metadata),
            "created": created_at or datetime.now(timezone.utc),
        },
    )
    await db.commit()


@pytest.fixture(autouse=True)
async def _clean_feedback_rows(db_session: AsyncSession):
    yield
    await db_session.execute(text("DELETE FROM product_feedback WHERE message LIKE '%test_feedback%'"))
    await db_session.execute(text("DELETE FROM product_feedback WHERE message LIKE '=SUM(%'"))
    await db_session.execute(
        text(
            "DELETE FROM usage_analytics WHERE action = 'product_feedback_submitted' "
            "AND user_id IN (SELECT id FROM users WHERE email LIKE 'test_feedback_%')"
        )
    )
    await db_session.execute(text("DELETE FROM tenants WHERE slug LIKE 'test-fb-%'"))
    await db_session.commit()


@pytest.fixture(autouse=True)
async def _allow_intake(monkeypatch):
    async def _allow(*_args, **_kwargs):
        return True

    monkeypatch.setattr(service, "allow_feedback_intake", _allow)


async def _admin_headers(db: AsyncSession) -> tuple[dict[str, str], str]:
    return await _create_user(db, role="admin")


async def _support_headers(db: AsyncSession) -> tuple[dict[str, str], str]:
    return await _create_user(db, role="support")


def test_migration_revision_chain_and_schema_boundary():
    migration = _load_migration("0119_product_feedback.py")
    assert migration.revision == "0119_product_feedback"
    assert migration.down_revision == "0118_in_app_surveys"
    table = models.ProductFeedback.__table__
    columns = set(table.columns.keys())
    assert columns == {
        "id",
        "submitter_user_id",
        "tenant_id",
        "category",
        "message",
        "status",
        "assignee_user_id",
        "tags",
        "route",
        "analytics_session_id",
        "analytics_consent_granted",
        "consent_recorded_at",
        "version",
        "created_at",
        "updated_at",
        "resolved_at",
        "resolved_by",
    }
    assert not ({"ip_address", "ip", "user_agent", "email", "raw_secret"} & columns)
    index_names = {index.name for index in table.indexes}
    assert {
        "idx_product_feedback_status_created",
        "idx_product_feedback_assignee_created",
        "idx_product_feedback_tenant_created",
        "idx_product_feedback_tags",
    } <= index_names


@pytest.mark.asyncio
async def test_intake_requires_auth_and_extra_fields_are_forbidden(
    client: AsyncClient, db_session: AsyncSession
):
    anonymous = await client.post(
        "/feedback",
        json={"category": "bug", "message": "test_feedback anonymous attempt"},
    )
    assert anonymous.status_code == 401
    _user_id, headers = await _create_user(db_session)
    extra = await _valid_feedback(client, headers, tenant_id=str(uuid.uuid4()))
    assert extra.status_code == 422, extra.text
    missing = await client.post("/feedback", json={"category": "bug"}, headers=headers)
    assert missing.status_code == 422


@pytest.mark.asyncio
async def test_intake_sanitizes_and_resolves_tenant_server_side(
    client: AsyncClient, db_session: AsyncSession
):
    user_id, headers = await _create_user(db_session)
    tenant_id = await _create_tenant(db_session, user_id)
    await db_session.execute(
        text("UPDATE users SET default_tenant_id = :tenant WHERE id = :uid"),
        {"tenant": tenant_id, "uid": user_id},
    )
    await db_session.commit()

    response = await _valid_feedback(
        client,
        headers,
        category="billing",
        message="test_feedback\n\n\n\nBilling page needs a clearer invoice link.",
        route="/billing?token=should-not-persist#fragment",
    )
    assert response.status_code == 201, response.text
    body = response.json()
    assert set(body) == {"id", "category", "status", "version", "created_at"}
    assert body["category"] == "billing"
    assert body["status"] == "new"
    assert "test_feedback" not in response.text

    row = (
        await db_session.execute(
            text(
                "SELECT submitter_user_id, tenant_id, route, message, tags, "
                "analytics_session_id, analytics_consent_granted "
                "FROM product_feedback WHERE id = :id"
            ),
            {"id": body["id"]},
        )
    ).mappings().one()
    assert str(row["submitter_user_id"]) == user_id
    assert str(row["tenant_id"]) == tenant_id
    assert row["route"] == "/billing"
    assert "token" not in row["route"]
    assert row["message"] == "test_feedback\n\n\nBilling page needs a clearer invoice link."
    assert row["tags"] == []
    assert row["analytics_session_id"] is None
    assert row["analytics_consent_granted"] is False

    # Server-side route cleaning never persists share tokens/usernames or
    # document routes even if a client sends them directly.
    assert clean_route("/r/SHARETOKEN123") is None
    assert clean_route("/u/john.doe") is None
    assert clean_route("/workspace/abc/edit") is None
    assert clean_route("/share/token") is None
    assert clean_route("/application-signal/secret-token") is None
    assert clean_route("/portfolio/alice") is None
    assert clean_route("/templates/catalog?token=hidden") == "/templates/catalog"

    event = (
        await db_session.execute(
            text(
                "SELECT event_metadata FROM usage_analytics WHERE action = "
                "'product_feedback_submitted' AND resource_type = 'product_feedback' "
                "ORDER BY created_at DESC LIMIT 1"
            )
        )
    ).scalar_one()
    assert event == {"category": "billing"}
    assert "test_feedback" not in json.dumps(event)


@pytest.mark.asyncio
async def test_sanitizer_allows_hyphenated_words_and_plain_field_labels(
    client: AsyncClient, db_session: AsyncSession
):
    _user_id, headers = await _create_user(db_session)
    allowed = [
        "test_feedback The task-specific-tailoring button is broken.",
        "test_feedback The risk-assessment-score-panel crashes.",
        "test_feedback My password: field does not autofill.",
    ]
    for message in allowed:
        response = await _valid_feedback(client, headers, message=message)
        assert response.status_code == 201, (message, response.text)
    from app.services.user_content_safety import clean_slug_tag

    assert clean_slug_tag("task-management-issues") == "task-management-issues"
    assert clean_slug_tag("desk-integration-request") == "desk-integration-request"

    invalid = [
        "test_feedback Contact ｕser＠example.com for help.",
        "test_feedback Use rk_live_abcdef123456 as the key.",
        "test_feedback \\noindent hidden latex command.",
        'test_feedback {"password": "x"} should never be stored.',
        "test_feedback zero\u200bwidth marker.",
        "test_feedback bidi\u202etext is not allowed.",
        "test_feedback C1\x85control character.",
    ]
    for message in invalid:
        response = await _valid_feedback(client, headers, message=message)
        assert response.status_code == 422, (message, response.text)


@pytest.mark.asyncio
async def test_intake_rejects_secrets_markup_document_content_and_controls(
    client: AsyncClient, db_session: AsyncSession
):
    _user_id, headers = await _create_user(db_session)
    invalid_messages = [
        "short",
        "x" * 4001,
        "test_feedback Contact person@example.com for the issue.",
        "test_feedback Use sk_live_abcdefgh1234 to reproduce.",
        "test_feedback Password=supersecret123 should not be stored.",
        "test_feedback <script>alert('x')</script>",
        "test_feedback <b>bold html</b> should be rejected.",
        "test_feedback \\documentclass{article}",
        "test_feedback \\textbf{hello}",
        "test_feedback control\x00character",
    ]
    for message in invalid_messages:
        response = await _valid_feedback(client, headers, message=message)
        assert response.status_code == 422, (message, response.text)
        assert "test_feedback" not in response.text or "must not" in response.text
    rows = await db_session.scalar(text("SELECT count(*) FROM product_feedback WHERE message LIKE '%test_feedback%'"))
    assert rows == 0


@pytest.mark.asyncio
async def test_intake_retains_session_only_with_latest_granted_consent(
    client: AsyncClient, db_session: AsyncSession
):
    user_id, headers = await _create_user(db_session)
    anonymous_id = f"anon-{uuid.uuid4().hex}"
    session_id = f"sess-{uuid.uuid4().hex}"
    now = datetime.now(timezone.utc)
    await _insert_consent(
        db_session,
        action="consent_granted",
        anonymous_id=anonymous_id,
        session_id=session_id,
        created_at=now - timedelta(minutes=2),
    )

    posthog_session = f"ph-{uuid.uuid4().hex}"
    granted = await _valid_feedback(
        client,
        headers,
        message="test_feedback Replay session should be retained after grant.",
        analytics_session_id=posthog_session,
        consent_anonymous_id=anonymous_id,
        consent_session_id=session_id,
    )
    assert granted.status_code == 201, granted.text
    row = (
        await db_session.execute(
            text(
                "SELECT analytics_session_id, analytics_consent_granted, consent_recorded_at "
                "FROM product_feedback WHERE id = :id"
            ),
            {"id": granted.json()["id"]},
        )
    ).mappings().one()
    assert row["analytics_session_id"] == posthog_session
    assert row["analytics_consent_granted"] is True
    assert row["consent_recorded_at"] is not None

    # A newer withdrawal wins over the earlier grant.
    await _insert_consent(
        db_session,
        action="consent_withdrawn",
        anonymous_id=anonymous_id,
        session_id=session_id,
        created_at=now - timedelta(minutes=1),
    )
    withdrawn = await _valid_feedback(
        client,
        headers,
        message="test_feedback Replay session must not attach after withdrawal.",
        analytics_session_id=posthog_session,
        consent_anonymous_id=anonymous_id,
        consent_session_id=session_id,
    )
    assert withdrawn.status_code == 201, withdrawn.text
    row = (
        await db_session.execute(
            text(
                "SELECT analytics_session_id, analytics_consent_granted, consent_recorded_at "
                "FROM product_feedback WHERE id = :id"
            ),
            {"id": withdrawn.json()["id"]},
        )
    ).mappings().one()
    assert row["analytics_session_id"] is None
    assert row["analytics_consent_granted"] is False
    assert row["consent_recorded_at"] is None

    # A granted row for a different session id cannot authorize this one.
    other_session = f"sess-{uuid.uuid4().hex}"
    mismatch = await _valid_feedback(
        client,
        headers,
        message="test_feedback Another session id has no consent evidence.",
        analytics_session_id=posthog_session,
        consent_anonymous_id=anonymous_id,
        consent_session_id=other_session,
    )
    assert mismatch.status_code == 201
    row = (
        await db_session.execute(
            text(
                "SELECT analytics_session_id, analytics_consent_granted FROM product_feedback WHERE id = :id"
            ),
            {"id": mismatch.json()["id"]},
        )
    ).mappings().one()
    assert row["analytics_session_id"] is None
    assert row["analytics_consent_granted"] is False

    # No consent identifiers at all never stores the client session token.
    no_evidence = await _valid_feedback(
        client,
        headers,
        message="test_feedback Session without any consent identifiers.",
        analytics_session_id=other_session,
    )
    assert no_evidence.status_code == 201
    row = (
        await db_session.execute(
            text(
                "SELECT analytics_session_id, analytics_consent_granted FROM product_feedback WHERE id = :id"
            ),
            {"id": no_evidence.json()["id"]},
        )
    ).mappings().one()
    assert row["analytics_session_id"] is None
    assert row["analytics_consent_granted"] is False


@pytest.mark.asyncio
async def test_intake_rate_limited_and_helper_fails_open(
    client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
):
    _user_id, headers = await _create_user(db_session)

    async def _deny(*_args, **_kwargs):
        return False

    monkeypatch.setattr(service, "allow_feedback_intake", _deny)
    denied = await _valid_feedback(client, headers)
    assert denied.status_code == 429
    assert denied.headers["retry-after"] == "60"

    # The shared Redis helper fails open if the client cannot be created.
    async def _boom():
        raise RuntimeError("redis down")

    monkeypatch.setattr(rate_limit_service, "get_redis_client", _boom)
    assert await rate_limit_service.allow_rate_limits(
        [("test", "identity", [rate_limit_service.RateLimitRule("minute", 1, 60)])]
    ) is True


@pytest.mark.asyncio
async def test_rate_limit_helper_uses_atomic_multi_key_lua(monkeypatch):
    calls = []

    class FakeRedis:
        async def eval(self, script, numkeys, *args):
            calls.append((script, numkeys, args))
            return 0

    async def _client():
        return FakeRedis()

    monkeypatch.setattr(rate_limit_service, "get_redis_client", _client)
    allowed = await rate_limit_service.allow_rate_limits(
        [
            ("feedback:intake:user", "user-1", [rate_limit_service.RateLimitRule("minute", 3, 60)]),
            ("feedback:intake:ip", "ip:1.2.3.4", [rate_limit_service.RateLimitRule("day", 20, 86400)]),
        ]
    )
    assert allowed is False
    assert len(calls) == 1
    script, numkeys, args = calls[0]
    assert "INCR" in script and "EXPIRE" in script
    assert numkeys == 2
    # Two keys followed by two limits and two window durations.
    assert len(args) == 6
    keys, limits, windows = args[:2], args[2:4], args[4:]
    assert limits == (3, 20)
    assert windows == (60, 86400)
    # No raw user id or IP is used in the Redis keys.
    assert all("user-1" not in str(value) and "1.2.3.4" not in str(value) for value in args)
    assert any(str(value).startswith("ratelimit:feedback:intake:user:minute:") for value in keys)


@pytest.mark.asyncio
async def test_admin_auth_matrix_read_support_admin_mutate_export(
    client: AsyncClient, db_session: AsyncSession
):
    _customer_id, customer_headers = await _create_user(db_session)
    _support_id, support_headers = await _support_headers(db_session)
    _admin_id, admin_headers = await _admin_headers(db_session)

    created = await _valid_feedback(client, customer_headers)
    assert created.status_code == 201
    feedback_id = created.json()["id"]

    assert (await client.get("/admin/feedback")).status_code == 401
    assert (await client.get("/admin/feedback", headers=customer_headers)).status_code == 403
    assert (
        await client.get(f"/admin/feedback/{feedback_id}", headers=customer_headers)
    ).status_code == 403

    support_list = await client.get("/admin/feedback", headers=support_headers)
    assert support_list.status_code == 200, support_list.text
    assert support_list.json()["total"] >= 1
    support_detail = await client.get(f"/admin/feedback/{feedback_id}", headers=support_headers)
    assert support_detail.status_code == 200, support_detail.text
    support_item = support_detail.json()
    assert support_item["message"].startswith("test_feedback")
    assert support_item["submitter_user_id"] is None
    assert support_item["analytics_session_id"] is None
    assert support_item["replay_available"] is False
    assert support_item["replay_unavailable_reason"] == "admin_only"
    assert "email" not in support_detail.text

    patch = {
        "expected_version": 1,
        "status": "triaged",
        "reason": "Support cannot mutate feedback",
    }
    forbidden_patch = await client.patch(
        f"/admin/feedback/{feedback_id}", json=patch, headers=support_headers
    )
    assert forbidden_patch.status_code == 403
    forbidden_export = await client.get("/admin/feedback/export.csv", headers=support_headers)
    assert forbidden_export.status_code == 403

    admin_list = await client.get("/admin/feedback", headers=admin_headers)
    assert admin_list.status_code == 200
    admin_detail = await client.get(f"/admin/feedback/{feedback_id}", headers=admin_headers)
    assert admin_detail.status_code == 200
    assert admin_detail.json()["submitter_user_id"] is not None
    updated = await client.patch(
        f"/admin/feedback/{feedback_id}",
        json={"expected_version": 1, "status": "triaged", "reason": "Admin triage pass"},
        headers=admin_headers,
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["status"] == "triaged"
    exported = await client.get("/admin/feedback/export.csv", headers=admin_headers)
    assert exported.status_code == 200
    assert "test_feedback" in exported.text


@pytest.mark.asyncio
async def test_triage_version_conflict_transitions_assignee_tags_and_audit(
    client: AsyncClient, db_session: AsyncSession
):
    customer_id, customer_headers = await _create_user(db_session)
    admin_id, admin_headers = await _admin_headers(db_session)
    support_id, support_headers = await _support_headers(db_session)
    unprivileged_id, _ = await _create_user(db_session)
    secret_marker = "test_feedback confidential-body-marker"
    created = await _valid_feedback(client, customer_headers, message=secret_marker)
    feedback_id = created.json()["id"]

    # Invalid assignee role and invalid transition are rejected.
    bad_assignee = await client.patch(
        f"/admin/feedback/{feedback_id}",
        json={
            "expected_version": 1,
            "assignee_user_id": unprivileged_id,
            "reason": "Try assigning a regular user",
        },
        headers=admin_headers,
    )
    assert bad_assignee.status_code == 422
    bad_transition = await client.patch(
        f"/admin/feedback/{feedback_id}",
        json={"expected_version": 1, "status": "resolved", "reason": "Skip triage"},
        headers=admin_headers,
    )
    assert bad_transition.status_code == 422

    # Assign support user: action admin.feedback.assigned.
    assigned = await client.patch(
        f"/admin/feedback/{feedback_id}",
        json={
            "expected_version": 1,
            "assignee_user_id": support_id,
            "reason": "Assign to support rota",
        },
        headers=admin_headers,
    )
    assert assigned.status_code == 200, assigned.text
    assert assigned.json()["assignee_user_id"] == support_id
    assert assigned.json()["version"] == 2

    # Optimistic concurrency: stale version is 409.
    stale = await client.patch(
        f"/admin/feedback/{feedback_id}",
        json={"expected_version": 1, "status": "triaged", "reason": "Stale tab edit"},
        headers=admin_headers,
    )
    assert stale.status_code == 409
    assert "changed elsewhere" in stale.text

    # Tags: normalized/deduped lowercase slug, action admin.feedback.tagged.
    tagged = await client.patch(
        f"/admin/feedback/{feedback_id}",
        json={
            "expected_version": 2,
            "tags": ["ui", "UI", "billing-followup"],
            "reason": "Tag for triage",
        },
        headers=admin_headers,
    )
    assert tagged.status_code == 200, tagged.text
    assert tagged.json()["tags"] == ["ui", "billing-followup"]
    assert tagged.json()["version"] == 3

    invalid_tag = await client.patch(
        f"/admin/feedback/{feedback_id}",
        json={"expected_version": 3, "tags": ["Bad Tag!"], "reason": "Invalid tag"},
        headers=admin_headers,
    )
    assert invalid_tag.status_code == 422
    too_many_tags = await client.patch(
        f"/admin/feedback/{feedback_id}",
        json={
            "expected_version": 3,
            "tags": [f"tag-{index}" for index in range(9)],
            "reason": "Too many tags",
        },
        headers=admin_headers,
    )
    assert too_many_tags.status_code == 422

    # Status changes: triaged -> in_progress -> resolved; duplicate/closed need confirm.
    progress = await client.patch(
        f"/admin/feedback/{feedback_id}",
        json={"expected_version": 3, "status": "triaged", "reason": "Triage confirmed"},
        headers=admin_headers,
    )
    assert progress.status_code == 200
    in_progress = await client.patch(
        f"/admin/feedback/{feedback_id}",
        json={"expected_version": 4, "status": "in_progress", "reason": "Work started"},
        headers=admin_headers,
    )
    assert in_progress.status_code == 200
    unconfirmed = await client.patch(
        f"/admin/feedback/{feedback_id}",
        json={"expected_version": 5, "status": "closed", "reason": "Close without confirm"},
        headers=admin_headers,
    )
    assert unconfirmed.status_code == 422 and "confirm" in unconfirmed.text.lower()
    closed = await client.patch(
        f"/admin/feedback/{feedback_id}",
        json={
            "expected_version": 5,
            "status": "closed",
            "reason": "Closed after review",
            "confirm": True,
        },
        headers=admin_headers,
    )
    assert closed.status_code == 200, closed.text
    assert closed.json()["status"] == "closed"
    assert closed.json()["resolved_at"] is not None
    assert closed.json()["resolved_by"] == admin_id
    duplicate_unconfirmed = await client.patch(
        f"/admin/feedback/{feedback_id}",
        json={"expected_version": 6, "status": "duplicate", "reason": "Duplicate without confirm"},
        headers=admin_headers,
    )
    assert duplicate_unconfirmed.status_code == 422
    duplicate = await client.patch(
        f"/admin/feedback/{feedback_id}",
        json={
            "expected_version": 6,
            "status": "duplicate",
            "reason": "Duplicate of another thread",
            "confirm": True,
        },
        headers=admin_headers,
    )
    assert duplicate.status_code == 200
    assert duplicate.json()["status"] == "duplicate"
    invalid_transition = await client.patch(
        f"/admin/feedback/{feedback_id}",
        json={
            "expected_version": 7,
            "status": "resolved",
            "reason": "Illegal duplicate transition",
        },
        headers=admin_headers,
    )
    assert invalid_transition.status_code == 422

    # Combined update uses the generic updated action.
    combined = await client.patch(
        f"/admin/feedback/{feedback_id}",
        json={
            "expected_version": 7,
            "status": "triaged",
            "assignee_user_id": None,
            "tags": ["ui"],
            "reason": "Reopen and clear owner",
        },
        headers=admin_headers,
    )
    assert combined.status_code == 200, combined.text
    assert combined.json()["assignee_user_id"] is None

    audits = (
        await db_session.execute(
            text(
                "SELECT action, before, after, event_metadata, reason FROM admin_audit_log "
                "WHERE target_type = 'product_feedback' AND target_id = :id ORDER BY created_at"
            ),
            {"id": feedback_id},
        )
    ).mappings().all()
    actions = {row["action"] for row in audits}
    assert {
        "admin.feedback.assigned",
        "admin.feedback.tagged",
        "admin.feedback.status_changed",
        "admin.feedback.updated",
    } <= actions
    blob = json.dumps([dict(row) for row in audits], default=str)
    assert secret_marker not in blob
    assert "confidential-body-marker" not in blob
    for row in audits:
        if row["event_metadata"]:
            metadata = row["event_metadata"]
            assert metadata.get("message_length") == len(secret_marker)
            assert len(metadata.get("message_sha256", "")) == 64
            assert "message" not in metadata


@pytest.mark.asyncio
async def test_admin_list_filters_search_wildcards_pagination_and_validation(
    client: AsyncClient, db_session: AsyncSession
):
    customer_id, _headers = await _create_user(db_session)
    admin_id, admin_headers = await _admin_headers(db_session)
    support_id, _ = await _support_headers(db_session)
    tenant_id = await _create_tenant(db_session, customer_id)
    other_tenant = await _create_tenant(db_session, customer_id)
    now = datetime.now(timezone.utc)
    marker = f"test_feedback_{uuid.uuid4().hex[:8]}"
    first_id = await _insert_feedback(
        db_session,
        submitter_id=customer_id,
        tenant_id=tenant_id,
        category="bug",
        message=f"{marker} 100% done thing",
        status="new",
        tags=["alpha", "beta"],
        assignee_id=admin_id,
        created_at=now - timedelta(days=5),
    )
    second_id = await _insert_feedback(
        db_session,
        submitter_id=customer_id,
        tenant_id=other_tenant,
        category="ux",
        message=f"{marker} 100x done thing",
        status="triaged",
        tags=["alpha"],
        assignee_id=None,
        created_at=now - timedelta(days=2),
    )
    third_id = await _insert_feedback(
        db_session,
        submitter_id=customer_id,
        tenant_id=tenant_id,
        category="performance",
        message=f"{marker} snake_case literal",
        status="in_progress",
        tags=["gamma"],
        assignee_id=support_id,
        created_at=now - timedelta(days=1),
    )

    async def _ids(params: dict):
        response = await client.get("/admin/feedback", params=params, headers=admin_headers)
        assert response.status_code == 200, (params, response.text)
        return response, {item["id"] for item in response.json()["items"]}

    _, ids = await _ids({"status": "triaged", "search": marker})
    assert ids == {second_id}
    _, ids = await _ids({"category": "performance", "search": marker})
    assert ids == {third_id}
    _, ids = await _ids({"assignee": "me", "search": marker})
    assert ids == {first_id}
    _, ids = await _ids({"assignee": "unassigned", "search": marker})
    assert ids == {second_id}
    _, ids = await _ids({"assignee": support_id, "search": marker})
    assert ids == {third_id}
    _, ids = await _ids({"tag": "gamma", "search": marker})
    assert ids == {third_id}
    _, ids = await _ids({"tenant_id": tenant_id, "search": marker})
    assert ids == {first_id, third_id}
    _, ids = await _ids(
        {
            "start_date": (now - timedelta(days=3)).date().isoformat(),
            "end_date": now.date().isoformat(),
            "search": marker,
        }
    )
    assert ids == {second_id, third_id}

    # % and _ are literal search characters, not SQL wildcards.
    _, ids = await _ids({"search": f"{marker} 100%"})
    assert ids == {first_id}
    _, ids = await _ids({"search": f"{marker} snake_"})
    assert ids == {third_id}
    _, ids = await _ids({"search": f"{marker} 100x"})
    assert ids == {second_id}

    # Pagination returns stable order and has_more/next_offset metadata.
    response, _ = await _ids({"search": marker, "limit": 2, "offset": 0})
    body = response.json()
    assert body["total"] == 3
    assert len(body["items"]) == 2
    assert body["has_more"] is True
    assert body["next_offset"] == 2
    response2, _ = await _ids({"search": marker, "limit": 2, "offset": 2})
    assert len(response2.json()["items"]) == 1
    assert response2.json()["has_more"] is False

    # Invalid filters are 422, not silently ignored.
    for params in (
        {"status": "bogus"},
        {"category": "bogus"},
        {"assignee": "not-a-uuid"},
        {"tag": "Bad Tag!"},
        {"tenant_id": "not-a-uuid"},
        {"search": "x" * 101},
        {"start_date": "2026-02-30"},
        {"start_date": "2026-02-02", "end_date": "2026-02-01"},
    ):
        response = await client.get("/admin/feedback", params=params, headers=admin_headers)
        assert response.status_code == 422, (params, response.text)

    # Tenant filter and search round-trip through detail too.
    detail = await client.get(f"/admin/feedback/{first_id}", headers=admin_headers)
    assert detail.status_code == 200
    assert detail.json()["tags"] == ["alpha", "beta"]
    assert detail.json()["tenant_id"] == tenant_id


@pytest.mark.asyncio
async def test_csv_export_metadata_formula_safety_filters_headers_audit_and_rate_limit(
    client: AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
):
    customer_id, _headers = await _create_user(db_session)
    _admin_id, admin_headers = await _admin_headers(db_session)
    _support_id, support_headers = await _support_headers(db_session)
    marker = f"test_feedback_{uuid.uuid4().hex[:8]}"
    await _insert_feedback(
        db_session,
        submitter_id=customer_id,
        category="bug",
        message=f"=SUM(test_feedback_{uuid.uuid4().hex[:8]}) formula",
        status="new",
        tags=["export-me"],
    )
    exported_id = await _insert_feedback(
        db_session,
        submitter_id=customer_id,
        category="ux",
        message=f"{marker} exported item",
        status="triaged",
        tags=["export-me"],
    )
    await _insert_feedback(
        db_session,
        submitter_id=customer_id,
        category="ux",
        message=f"{marker} filtered out item",
        status="closed",
        tags=["other"],
    )

    response = await client.get(
        "/admin/feedback/export.csv",
        params={"tag": "export-me", "search": marker},
        headers=admin_headers,
    )
    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("text/csv")
    assert "charset=utf-8" in response.headers["content-type"].lower()
    assert response.headers["content-disposition"].startswith('attachment; filename="')
    assert response.headers["content-disposition"].endswith('.csv"')
    assert response.headers["cache-control"] == "private, no-store"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert "\r\n" not in response.text
    assert "#meta,generated_at" in response.text
    assert "#meta,filters" in response.text
    assert "#meta,row_cap,10000" in response.text
    assert marker in response.text
    assert "filtered out item" not in response.text

    parsed = list(csv.reader(io.StringIO(response.text)))
    meta = {row[1]: row[2] for row in parsed if row and row[0] == "#meta"}
    meta_filters = json.loads(meta["filters"])
    assert meta_filters["tag"] == "export-me"
    assert meta_filters["has_search"] is True
    assert "search" not in meta_filters
    assert marker not in json.dumps(meta_filters)
    assert meta["row_count"] == "1"
    data_rows = [row for row in parsed if row and row[0] != "#meta" and row[0] != "id"]
    assert len(data_rows) == 1
    header = next(row for row in parsed if row and row[0] == "id")
    message_index = header.index("message")
    assert data_rows[0][message_index] == f"{marker} exported item"

    # Formula cells are neutralized before CSV quoting.
    formula_response = await client.get(
        "/admin/feedback/export.csv",
        params={"search": "=SUM(test_feedback"},
        headers=admin_headers,
    )
    assert formula_response.status_code == 200, formula_response.text
    formula_rows = list(csv.reader(io.StringIO(formula_response.text)))
    formula_data = [
        row for row in formula_rows if row and row[0] not in {"#meta", "id"}
    ]
    assert formula_data
    assert formula_data[0][message_index].startswith("'=SUM(test_feedback")

    # Export audit stores filters/row metadata only, never message bodies.
    audit = (
        await db_session.execute(
            text(
                "SELECT action, event_metadata FROM admin_audit_log "
                "WHERE action = 'admin.feedback.exported' "
                "AND event_metadata->'filters'->>'tag' = 'export-me' "
                "ORDER BY created_at DESC LIMIT 1"
            )
        )
    ).mappings().one()
    assert audit["action"] == "admin.feedback.exported"
    metadata = audit["event_metadata"]
    assert metadata["filters"]["tag"] == "export-me"
    assert metadata["filters"]["has_search"] is True
    assert "search" not in metadata["filters"]
    assert marker not in json.dumps(metadata["filters"])
    assert metadata["row_count"] == 1
    audit_blob = json.dumps(metadata)
    assert "exported item" not in audit_blob
    assert "message" not in audit_blob

    # Invalid filters fail before streaming.
    invalid = await client.get(
        "/admin/feedback/export.csv", params={"status": "nope"}, headers=admin_headers
    )
    assert invalid.status_code == 422

    # Support/customer are forbidden; admin rate limit returns 429.
    assert (
        await client.get("/admin/feedback/export.csv", headers=support_headers)
    ).status_code == 403

    async def _deny(*_args, **_kwargs):
        return False

    monkeypatch.setattr(service, "allow_feedback_export", _deny)
    limited = await client.get("/admin/feedback/export.csv", headers=admin_headers)
    assert limited.status_code == 429
    assert limited.headers["retry-after"] == "60"

    # Truncation flag at the row cap.
    monkeypatch.setattr(service, "allow_feedback_export", lambda *_a, **_k: _truthy())
    monkeypatch.setattr(service, "MAX_EXPORT_ROWS", 1)
    truncated = await client.get(
        "/admin/feedback/export.csv",
        params={"tag": "export-me"},
        headers=admin_headers,
    )
    assert truncated.status_code == 200
    assert truncated.headers["x-export-truncated"] == "true"
    assert "#meta,truncated,true" in truncated.text


async def _truthy():
    return True


@pytest.mark.asyncio
async def test_gdpr_export_includes_feedback_and_deletion_steps_handle_links(
    client: AsyncClient, db_session: AsyncSession
):
    user_id, _headers = await _create_user(db_session)
    staff_id, _admin_headers_value = await _admin_headers(db_session)
    feedback_id = await _insert_feedback(
        db_session,
        submitter_id=user_id,
        message="test_feedback GDPR exportable message",
        tags=["gdpr"],
        assignee_id=staff_id,
    )
    staff_feedback_id = await _insert_feedback(
        db_session,
        submitter_id=None,
        message="test_feedback Staff triage note",
        assignee_id=staff_id,
    )
    await db_session.execute(
        text(
            "UPDATE product_feedback SET resolved_by = :staff WHERE id = :id"
        ),
        {"staff": staff_id, "id": feedback_id},
    )
    await db_session.commit()

    policy = gdpr_service.public_policy()
    assert "product_feedback" in policy["export_scope"]["included"]

    user = await db_session.get(models.User, user_id)
    request_row = models.GdprRequest(
        id=str(uuid.uuid4()),
        user_id=user_id,
        request_type="export",
        status="ready",
    )
    db_session.add(request_row)
    await db_session.flush()
    bundle = await gdpr_service._build_export_bundle(db_session, user, request_row)
    assert [str(item["id"]) for item in bundle["product_feedback"]] == [feedback_id]
    assert bundle["product_feedback"][0]["message"] == "test_feedback GDPR exportable message"
    await db_session.rollback()

    steps = {step.key: step for step in gdpr_service.DELETION_STEPS}
    assert "product_feedback_submitted" in steps
    assert "product_feedback_staff_links" in steps
    deleted = await gdpr_service._run_deletion_step(
        db_session, steps["product_feedback_submitted"], user_id
    )
    await db_session.commit()
    assert deleted == 1
    assert await db_session.scalar(
        select(models.ProductFeedback.id).where(models.ProductFeedback.id == feedback_id)
    ) is None
    assert await db_session.scalar(
        select(models.ProductFeedback.id).where(models.ProductFeedback.id == staff_feedback_id)
    ) is not None
    linked = await gdpr_service._run_deletion_step(
        db_session, steps["product_feedback_staff_links"], staff_id
    )
    await db_session.commit()
    assert linked == 1
    staff_row = await db_session.get(models.ProductFeedback, staff_feedback_id)
    assert staff_row is not None
    assert staff_row.assignee_user_id is None
    assert staff_row.resolved_by is None
